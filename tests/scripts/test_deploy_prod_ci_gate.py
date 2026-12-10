"""scripts/railway/deploy_prod.sh: the CI gate a hand production deploy requires.

On main the deploy needs the standalone "Backend CI Status Gate" that
backend-ci.yml posts on a push. A pull request head only ever gets the gate
from PR Gate's reusable call, which the check-runs API names
"Backend CI / Backend CI Status Gate". With --allow-non-main on a feature
branch the script accepts that job too, but only a genuine one (GitHub
Actions, pr-gate.yml run of this repository, exact commit) whose newest
attempt completed with success. The aggregate "PR Gate: Backend" is never
evidence: it passes when no backend test ran.

Every test runs the real script with --dry-run inside a throwaway primary git
checkout (.git is a directory) holding a committed build-sha.txt placeholder.
A fake `gh`, first on PATH and kept outside that checkout, answers `gh api`
from JSON fixtures and refuses any lookup for a commit other than HEAD. No
railway CLI, token or network is used.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "railway" / "deploy_prod.sh"

STANDALONE = "Backend CI Status Gate"
PREFIXED = "Backend CI / Backend CI Status Gate"
ACTIONS_APP = {"id": 15368, "slug": "github-actions"}
REPO_NAME = "regengine/RegEngine"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("git") is None,
    reason="deploy_prod.sh needs git and jq",
)

# Answers `gh api` from $FAKE_GH_FIXTURE and logs each call to $FAKE_GH_LOG.
# check-runs: applies check_name like GitHub unless the fixture says
# "ignore_check_name" (to prove the script matches names itself), and prints
# one page per run, as `gh api --paginate` concatenates pages.
_FAKE_GH = r'''#!/usr/bin/env python3
import json, os, re, sys

args = sys.argv[1:]
fixture = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")

if not args or args[0] != "api":
    sys.stderr.write("fake gh: only 'gh api' is supported\n")
    sys.exit(97)

path = next(a for a in args[1:] if a.startswith("repos/"))
fields = {}
for i, a in enumerate(args):
    if a == "-f":
        k, _, v = args[i + 1].partition("=")
        fields[k] = v

m = re.fullmatch(r"repos/(?:\{owner\}/\{repo\}|regengine/RegEngine)/commits/([0-9a-f]{40})/check-runs", path)
if m:
    if m.group(1) != os.environ["FAKE_GH_EXPECT_SHA"]:
        sys.stderr.write("fake gh: check runs requested for the wrong commit\n")
        sys.exit(98)
    runs = fixture.get("check_runs", [])
    if not fixture.get("ignore_check_name"):
        runs = [r for r in runs if r.get("name") == fields.get("check_name")]
    pages = [[r] for r in runs] or [[]]
    for page in pages:
        print(json.dumps({"total_count": len(runs), "check_runs": page}))
    sys.exit(0)

# Actions provenance is only served for the named upstream repository: a
# lookup through the checkout's own remote ({owner}/{repo}) is unexpected.
m = re.fullmatch(r"repos/regengine/RegEngine/actions/(jobs|runs)/(\d+)", path)
if m:
    obj = fixture.get(m.group(1), {}).get(m.group(2))
    if obj is None:
        sys.stderr.write("fake gh: HTTP 404\n")
        sys.exit(1)
    print(json.dumps(obj))
    sys.exit(0)

sys.stderr.write("fake gh: unexpected call %r\n" % (args,))
sys.exit(99)
'''


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def env(tmp_path: Path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q", "-b", "main")
    _git(checkout, "config", "user.name", "Deploy Gate Test")
    _git(checkout, "config", "user.email", "deploy-gate-test@example.invalid")
    _git(checkout, "config", "commit.gpgsign", "false")
    (checkout / "build-sha.txt").write_text("unknown\n")
    _git(checkout, "add", "build-sha.txt")
    _git(checkout, "commit", "-q", "--no-gpg-sign", "-m", "placeholder")
    assert (checkout / ".git").is_dir()

    bin_dir = tmp_path / "bin"  # outside the checkout, so the tree stays clean
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    return {"checkout": checkout, "bin": bin_dir, "tmp": tmp_path}


def _feature(env) -> None:
    _git(env["checkout"], "checkout", "-q", "-b", "claude/feature")


def _head(env) -> str:
    return _git(env["checkout"], "rev-parse", "HEAD")


def check(name: str, sha: str, *, id: int, status: str = "completed",
          conclusion: Optional[str] = "success", started: Optional[str] = "2026-12-01T10:00:00Z",
          app: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": id,
        "name": name,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "started_at": started,
        "completed_at": "2026-12-01T10:30:00Z" if status == "completed" else None,
        "app": dict(ACTIONS_APP if app is None else app),
        "details_url": f"https://github.com/{REPO_NAME}/actions/runs/{id * 10}/job/{id}",
    }


def provenance(sha: str, job_id: int, *, run_id: Optional[int] = None,
               path: str = ".github/workflows/pr-gate.yml", head_repo: str = REPO_NAME,
               repo: str = REPO_NAME, job_sha: Optional[str] = None,
               job_status: str = "completed", job_conclusion: Optional[str] = "success") -> Dict[str, Any]:
    run_id = run_id or job_id * 10
    return {
        "jobs": {str(job_id): {
            "id": job_id, "run_id": run_id, "head_sha": job_sha or sha,
            "name": PREFIXED, "status": job_status,
            "conclusion": job_conclusion if job_status == "completed" else None,
        }},
        "runs": {str(run_id): {
            "id": run_id, "path": path, "event": "pull_request", "head_sha": sha,
            "head_branch": "claude/feature",
            "repository": {"full_name": repo},
            "head_repository": {"full_name": head_repo},
        }},
    }


def merge(*parts: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"jobs": {}, "runs": {}}
    for p in parts:
        out["jobs"].update(p.get("jobs", {}))
        out["runs"].update(p.get("runs", {}))
    return out


def run(env, fixture: Dict[str, Any], *flags: str, extra_env: Optional[Dict[str, str]] = None):
    fixture_path = env["tmp"] / "fixture.json"
    fixture_path.write_text(json.dumps(fixture))
    log = env["tmp"] / "gh.log"
    log.write_text("")
    e = {k: v for k, v in os.environ.items() if k != "CI_GATE_NAME"}
    e.update({
        "PATH": f"{env['bin']}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_GH_FIXTURE": str(fixture_path),
        "FAKE_GH_LOG": str(log),
        "FAKE_GH_EXPECT_SHA": _head(env),
    })
    e.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run", *flags],
        cwd=env["checkout"], env=e, capture_output=True, text=True, timeout=60,
    )
    calls = [json.loads(line) for line in log.read_text().splitlines() if line]
    # Whatever happened, the placeholder is back and the tree is clean.
    assert (env["checkout"] / "build-sha.txt").read_text() == "unknown\n"
    assert _git(env["checkout"], "status", "--porcelain", "--untracked-files=all") == ""
    return proc, calls


def _requested_names(calls: List[List[str]]) -> List[str]:
    names = []
    for c in calls:
        if any("/check-runs" in a for a in c):
            names += [c[i + 1].split("=", 1)[1] for i, a in enumerate(c)
                      if a == "-f" and c[i + 1].startswith("check_name=")]
    return names


# --- main keeps the standalone gate ----------------------------------------


def test_main_standalone_success_passes(env):
    sha = _head(env)
    proc, calls = run(env, {"check_runs": [check(STANDALONE, sha, id=1)]})
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    assert _requested_names(calls) == [STANDALONE]
    assert all("filter=all" in c for c in calls)


@pytest.mark.parametrize("flags", [(), ("--allow-non-main",)])
def test_main_does_not_accept_the_prefixed_job(env, flags):
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5)], **provenance(sha, 5)}
    proc, calls = run(env, fixture, *flags)
    assert proc.returncode == 1
    assert 'no "Backend CI Status Gate" check run exists' in proc.stderr
    assert _requested_names(calls) == [STANDALONE]


def test_main_newer_pending_attempt_supersedes_older_success(env):
    sha = _head(env)
    fixture = {"check_runs": [
        check(STANDALONE, sha, id=1, started="2026-12-01T10:00:00Z"),
        check(STANDALONE, sha, id=2, status="in_progress", started="2026-12-01T11:00:00Z"),
    ]}
    proc, _ = run(env, fixture)
    assert proc.returncode == 1
    assert "status 'in_progress'" in proc.stderr


def test_skip_ci_gate_makes_no_github_call(env):
    proc, calls = run(env, {}, "--skip-ci-gate")
    assert proc.returncode == 0, proc.stderr
    assert "ci gate:   skipped" in proc.stdout
    assert calls == []


# --- explicitly allowed feature branches -----------------------------------


def test_feature_branch_without_allow_is_refused_before_the_gate(env):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, {"check_runs": [check(STANDALONE, sha, id=1)]})
    assert proc.returncode == 1
    assert "not main" in proc.stderr
    assert calls == []


def test_feature_accepts_genuine_reusable_backend_job(env):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=148290094204)], **provenance(sha, 148290094204, run_id=48295892354)}
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {PREFIXED} = success" in proc.stdout
    assert "run 48295892354" in proc.stdout
    assert _requested_names(calls) == [STANDALONE, PREFIXED]
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/jobs/148290094204" in paths
    assert "repos/regengine/RegEngine/actions/runs/48295892354" in paths
    # The standalone name keeps the checkout's repository; the fallback is
    # looked up in the upstream repository by name.
    assert any(p.startswith("repos/{owner}/{repo}/commits/") for p in paths)
    assert any(p.startswith("repos/regengine/RegEngine/commits/") for p in paths)


def test_feature_standalone_manual_dispatch_still_passes(env):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, {"check_runs": [check(STANDALONE, sha, id=7)]}, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    assert not any("actions/" in a for c in calls for a in c)


def test_feature_with_no_backend_gate_is_refused(env):
    _feature(env)
    proc, _ = run(env, {"check_runs": []}, "--allow-non-main")
    assert proc.returncode == 1
    assert 'no "Backend CI Status Gate" or "Backend CI / Backend CI Status Gate" check run exists' in proc.stderr


@pytest.mark.parametrize("status,conclusion", [
    ("completed", "failure"),
    ("completed", "skipped"),
    ("completed", "cancelled"),
    ("completed", "neutral"),
    ("in_progress", None),
    ("queued", None),
])
def test_feature_prefixed_job_must_be_completed_success(env, status, conclusion):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5, status=status, conclusion=conclusion)],
               **provenance(sha, 5)}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "not a completed success" in proc.stderr


def test_feature_pr_gate_aggregate_and_frontend_gate_do_not_count(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "ignore_check_name": True,  # even if GitHub returned them, names must match exactly
        "check_runs": [
            check("PR Gate: Backend", sha, id=11),
            check("CI Status Gate", sha, id=12),
            check("Frontend CI / Frontend CI Status Gate", sha, id=13),
            check("Frontend CI Status Gate", sha, id=14),
            check("Backend CI / Backend CI Status Gate (extra)", sha, id=15),
        ],
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "check run exists" in proc.stderr


def test_feature_wrong_sha_check_is_ignored(env):
    _feature(env)
    sha = _head(env)
    other = "0" * 40
    fixture = {"check_runs": [check(PREFIXED, other, id=5)], **provenance(other, 5)}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "check run exists" in proc.stderr


def test_feature_prefixed_job_from_another_app_is_ignored(env):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5, app={"id": 999, "slug": "someone-else"})],
               **provenance(sha, 5)}
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "check run exists" in proc.stderr
    assert not any("actions/" in a for c in calls for a in c)


@pytest.mark.parametrize("kwargs,needle", [
    ({"path": ".github/workflows/other.yml"}, "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine"),
    ({"head_repo": "someone/RegEngine-fork"}, "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine"),
    ({"repo": "someone/RegEngine", "head_repo": "someone/RegEngine"}, "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine"),
    ({"job_sha": "1" * 40}, "1 ignored"),
    ({"job_conclusion": "failure"}, "is not a completed, successful job"),
])
def test_feature_prefixed_job_needs_matching_actions_run(env, kwargs, needle):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5)], **provenance(sha, 5, **kwargs)}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert needle in proc.stderr


def test_feature_missing_actions_job_is_refused(env):
    _feature(env)
    sha = _head(env)
    proc, _ = run(env, {"check_runs": [check(PREFIXED, sha, id=5)]}, "--allow-non-main")
    assert proc.returncode == 1
    assert "could not read GitHub Actions job 5" in proc.stderr
    assert "provenance is unknown, not ineligible" in proc.stderr


# --- provenance is checked before ranking (review 6273142601) ---------------


def test_newer_fork_lookalike_does_not_block_standalone_success(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(STANDALONE, sha, id=5),
            check(PREFIXED, sha, id=9, conclusion="failure"),
        ],
        **provenance(sha, 9, head_repo="someone/RegEngine-fork"),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout


def test_newer_unrelated_workflow_lookalike_does_not_block_eligible_fallback(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5),
            check(PREFIXED, sha, id=9, status="in_progress"),
        ],
        **merge(provenance(sha, 5),
                provenance(sha, 9, path=".github/workflows/other.yml", job_status="in_progress")),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 5" in proc.stdout


@pytest.mark.parametrize("status,conclusion", [("in_progress", None), ("completed", "failure")])
def test_newer_eligible_fallback_still_blocks_older_standalone_success(env, status, conclusion):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(STANDALONE, sha, id=5),
            check(PREFIXED, sha, id=9, status=status, conclusion=conclusion),
        ],
        **provenance(sha, 9, job_status=status, job_conclusion=conclusion),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 9" in proc.stderr and "not a completed success" in proc.stderr


def test_fork_run_that_vouches_for_itself_is_ineligible(env):
    """Run and head repository both the fork: equal to each other, not upstream."""
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5)],
               **provenance(sha, 5, repo="someone/RegEngine", head_repo="someone/RegEngine")}
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "1 ignored" in proc.stderr
    assert not any("{owner}/{repo}/actions" in a for c in calls for a in c)


@pytest.mark.parametrize("drop", ["jobs", "runs"])
def test_unknown_provenance_stops_rather_than_skipping(env, drop):
    """An API failure on a newer lookalike is not treated as ineligible."""
    _feature(env)
    sha = _head(env)
    prov = provenance(sha, 9)
    prov[drop] = {}
    fixture = {"check_runs": [check(STANDALONE, sha, id=5), check(PREFIXED, sha, id=9)], **prov}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "provenance is unknown, not ineligible" in proc.stderr


@pytest.mark.parametrize("newer", [
    {"status": "completed", "conclusion": "failure"},
    {"status": "in_progress", "conclusion": None},
    {"status": "queued", "conclusion": None, "started": None},
])
def test_feature_older_success_superseded_by_newer_attempt(env, newer):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, started="2026-12-01T10:00:00Z"),
            check(PREFIXED, sha, id=6, started=newer.pop("started", "2026-12-01T12:00:00Z"), **newer),
        ],
        # Both attempts are genuine, so the newer one is eligible and decides.
        **merge(provenance(sha, 5),
                provenance(sha, 6, job_status=newer["status"], job_conclusion=newer["conclusion"])),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 6" in proc.stderr


def test_older_never_started_cancellation_does_not_supersede_newer_success(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, conclusion="cancelled", started=None),
            check(PREFIXED, sha, id=6, started="2026-12-01T12:00:00Z"),
        ],
        **merge(provenance(sha, 5, job_conclusion="cancelled"), provenance(sha, 6)),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 6" in proc.stdout


def test_older_attempt_that_started_late_does_not_supersede_newer_failure(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, started="2026-12-01T13:00:00Z"),
            check(PREFIXED, sha, id=6, conclusion="failure", started="2026-12-01T12:00:00Z"),
        ],
        **merge(provenance(sha, 5), provenance(sha, 6, job_conclusion="failure")),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 6" in proc.stderr


def test_feature_newer_standalone_failure_supersedes_prefixed_success(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, started="2026-12-01T10:00:00Z"),
            check(STANDALONE, sha, id=9, conclusion="failure", started="2026-12-01T12:00:00Z"),
        ],
        **provenance(sha, 5),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "conclusion 'failure'" in proc.stderr


def test_feature_newer_success_after_failure_passes(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, conclusion="failure", started="2026-12-01T10:00:00Z"),
            check(PREFIXED, sha, id=6, started="2026-12-01T12:00:00Z"),
        ],
        **merge(provenance(sha, 5, job_conclusion="failure"), provenance(sha, 6)),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr


# --- an explicit CI_GATE_NAME is exact -------------------------------------


def test_explicit_gate_name_is_not_widened_on_feature_branch(env):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5), check(STANDALONE, sha, id=6)],
               **provenance(sha, 5)}
    proc, calls = run(env, fixture, "--allow-non-main", extra_env={"CI_GATE_NAME": "Custom Gate"})
    assert proc.returncode == 1
    assert 'no "Custom Gate" check run exists' in proc.stderr
    assert _requested_names(calls) == ["Custom Gate"]


def test_explicit_gate_name_success_passes(env):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, {"check_runs": [check("Custom Gate", sha, id=3)]}, "--allow-non-main",
                      extra_env={"CI_GATE_NAME": "Custom Gate"})
    assert proc.returncode == 0, proc.stderr
    assert "ci gate:   Custom Gate = success" in proc.stdout
    assert _requested_names(calls) == ["Custom Gate"]
