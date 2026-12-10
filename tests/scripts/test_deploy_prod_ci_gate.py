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
_FAKE_GH = r"""#!/usr/bin/env python3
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

# Runs listed by workflow: only the upstream repository, only with the exact
# head_sha server filter, from fixture["workflow_runs"][<file>] (default none).
m = re.fullmatch(r"repos/regengine/RegEngine/actions/workflows/([\w.-]+)/runs", path)
if m:
    if fields.get("head_sha") != os.environ["FAKE_GH_EXPECT_SHA"] or "per_page" not in fields:
        sys.stderr.write("fake gh: workflow runs listed without the exact head_sha filter\n")
        sys.exit(98)
    wf = fixture.get("workflow_runs", {})
    if wf.get("error"):
        sys.stderr.write("fake gh: HTTP 502\n")
        sys.exit(1)
    runs = wf.get(m.group(1), [])
    print(json.dumps({"total_count": wf.get("total_count", len(runs)), "workflow_runs": runs}))
    sys.exit(0)

# Actions data for the named upstream repository comes from the top level of
# the fixture; the checkout's own remote ({owner}/{repo}, where the standalone
# gate lives) is served only from fixture["local"].
m = re.fullmatch(r"repos/(regengine/RegEngine|\{owner\}/\{repo\})/actions/runs/(\d+)/attempts/(\d+)/jobs", path)
if m:
    src = fixture if m.group(1) == "regengine/RegEngine" else fixture.get("local", {})
    jobs = src.get("attempt_jobs", {}).get(m.group(2) + "/" + m.group(3))
    if jobs is None:
        sys.stderr.write("fake gh: HTTP 404\n")
        sys.exit(1)
    for page in ([[j] for j in jobs] or [[]]):
        print(json.dumps({"total_count": len(jobs), "jobs": page}))
    sys.exit(0)

m = re.fullmatch(r"repos/(regengine/RegEngine|\{owner\}/\{repo\})/actions/runs/(\d+)/attempts/(\d+)", path)
if m:
    src = fixture if m.group(1) == "regengine/RegEngine" else fixture.get("local", {})
    obj = src.get("attempts", {}).get(m.group(2) + "/" + m.group(3))
    if obj is None:
        sys.stderr.write("fake gh: HTTP 404\n")
        sys.exit(1)
    print(json.dumps(obj))
    sys.exit(0)

m = re.fullmatch(r"repos/(regengine/RegEngine|\{owner\}/\{repo\})/actions/(jobs|runs)/(\d+)", path)
if m:
    src = fixture if m.group(1) == "regengine/RegEngine" else fixture.get("local", {})
    obj = src.get(m.group(2), {}).get(m.group(3))
    if obj is None:
        sys.stderr.write("fake gh: HTTP 404\n")
        sys.exit(1)
    print(json.dumps(obj))
    sys.exit(0)

sys.stderr.write("fake gh: unexpected call %r\n" % (args,))
sys.exit(99)
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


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


def check(
    name: str,
    sha: str,
    *,
    id: int,
    status: str = "completed",
    conclusion: Optional[str] = "success",
    started: Optional[str] = "2026-12-01T10:00:00Z",
    app: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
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


def provenance(
    sha: str,
    job_id: int,
    *,
    run_id: Optional[int] = None,
    path: str = ".github/workflows/pr-gate.yml",
    head_repo: str = REPO_NAME,
    repo: str = REPO_NAME,
    job_sha: Optional[str] = None,
    job_status: str = "completed",
    job_conclusion: Optional[str] = "success",
    job_attempt: int = 1,
    run_attempt: Optional[int] = None,
    run_status: str = "completed",
    run_started: str = "2026-12-01T10:00:00Z",
    attempt_jobs: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    name: str = PREFIXED,
    job_attempt_started: str = "2026-12-01T10:00:00Z",
) -> Dict[str, Any]:
    """Job and run as the upstream Actions API returns them.

    run_attempt is the run's latest attempt (default: the job's own), and
    attempt_jobs maps a newer attempt number to its attempt-scoped job list.
    job_attempt_started is when the job's own attempt started (served by the
    attempt endpoint when that attempt is no longer the latest).
    """
    run_id = run_id or job_id * 10
    run_attempt = run_attempt or job_attempt
    return {
        "attempts": {
            f"{run_id}/{job_attempt}": {
                "id": run_id,
                "run_attempt": job_attempt,
                "head_sha": sha,
                "run_started_at": run_started if run_attempt == job_attempt else job_attempt_started,
            }
        },
        "jobs": {
            str(job_id): {
                "id": job_id,
                "run_id": run_id,
                "run_attempt": job_attempt,
                "head_sha": job_sha or sha,
                "name": name,
                "status": job_status,
                "conclusion": job_conclusion if job_status == "completed" else None,
            }
        },
        "runs": {
            str(run_id): {
                "id": run_id,
                "path": path,
                "event": "pull_request",
                "head_sha": sha,
                "head_branch": "claude/feature",
                "run_attempt": run_attempt,
                "status": run_status,
                "run_started_at": run_started,
                "repository": {"full_name": repo},
                "head_repository": {"full_name": head_repo},
            }
        },
        "attempt_jobs": {f"{run_id}/{k}": v for k, v in (attempt_jobs or {}).items()},
    }


def local(sha: str, job_id: int, **kwargs: Any) -> Dict[str, Any]:
    """A standalone backend-ci.yml gate job in the checkout's own repository."""
    prov = provenance(sha, job_id, path=".github/workflows/backend-ci.yml", name=STANDALONE, **kwargs)
    return {"local": prov}


def job(
    sha: str,
    id: int,
    name: str = PREFIXED,
    *,
    attempt: int,
    status: str = "completed",
    conclusion: Optional[str] = "success",
    started: Optional[str] = "2026-12-01T12:00:00Z",
) -> Dict[str, Any]:
    """One entry of an attempt-scoped jobs listing."""
    return {
        "id": id,
        "name": name,
        "head_sha": sha,
        "run_attempt": attempt,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "started_at": started,
    }


def merge(*parts: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"jobs": {}, "runs": {}, "attempt_jobs": {}, "attempts": {}}
    for p in parts:
        for key in ("jobs", "runs", "attempt_jobs", "attempts"):
            out[key].update(p.get(key, {}))
        if "local" in p:
            out["local"] = merge(out.get("local", {}), p["local"])
    return out


def run(env, fixture: Dict[str, Any], *flags: str, extra_env: Optional[Dict[str, str]] = None):
    fixture_path = env["tmp"] / "fixture.json"
    fixture_path.write_text(json.dumps(fixture))
    log = env["tmp"] / "gh.log"
    log.write_text("")
    e = {k: v for k, v in os.environ.items() if k != "CI_GATE_NAME"}
    e.update(
        {
            "PATH": f"{env['bin']}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_GH_FIXTURE": str(fixture_path),
            "FAKE_GH_LOG": str(log),
            "FAKE_GH_EXPECT_SHA": _head(env),
        }
    )
    e.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--dry-run", *flags],
        cwd=env["checkout"],
        env=e,
        capture_output=True,
        text=True,
        timeout=60,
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
            names += [
                c[i + 1].split("=", 1)[1] for i, a in enumerate(c) if a == "-f" and c[i + 1].startswith("check_name=")
            ]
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
    fixture = {
        "check_runs": [
            check(STANDALONE, sha, id=1, started="2026-12-01T10:00:00Z"),
            check(STANDALONE, sha, id=2, status="in_progress", started="2026-12-01T11:00:00Z"),
        ]
    }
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
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=148290094204)],
        **provenance(sha, 148290094204, run_id=48295892354),
    }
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
    proc, calls = run(env, {"check_runs": [check(STANDALONE, sha, id=7)], **local(sha, 7)}, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    # Only the re-run check, in the checkout's own repository like the gate.
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/{owner}/{repo}/actions/jobs/7" in paths
    assert "repos/{owner}/{repo}/actions/runs/70" in paths
    # Upstream is only asked which runs exist for this commit, per workflow.
    assert {p for p in paths if p.startswith("repos/regengine/RegEngine/actions/")} == {
        "repos/regengine/RegEngine/actions/workflows/pr-gate.yml/runs",
        "repos/regengine/RegEngine/actions/workflows/backend-ci.yml/runs",
    }


def test_feature_with_no_backend_gate_is_refused(env):
    _feature(env)
    proc, _ = run(env, {"check_runs": []}, "--allow-non-main")
    assert proc.returncode == 1
    assert 'no "Backend CI Status Gate" or "Backend CI / Backend CI Status Gate" check run exists' in proc.stderr


@pytest.mark.parametrize(
    "status,conclusion",
    [
        ("completed", "failure"),
        ("completed", "skipped"),
        ("completed", "cancelled"),
        ("completed", "neutral"),
        ("in_progress", None),
        ("queued", None),
    ],
)
def test_feature_prefixed_job_must_be_completed_success(env, status, conclusion):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5, status=status, conclusion=conclusion)], **provenance(sha, 5)}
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
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5, app={"id": 999, "slug": "someone-else"})],
        **provenance(sha, 5),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "check run exists" in proc.stderr
    assert not any("actions/" in a for c in calls for a in c)


@pytest.mark.parametrize(
    "kwargs,needle",
    [
        (
            {"path": ".github/workflows/other.yml"},
            "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine",
        ),
        (
            {"head_repo": "someone/RegEngine-fork"},
            "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine",
        ),
        (
            {"repo": "someone/RegEngine", "head_repo": "someone/RegEngine"},
            "1 ignored: not a .github/workflows/pr-gate.yml run of regengine/RegEngine",
        ),
        ({"job_sha": "1" * 40}, "1 ignored"),
        ({"job_conclusion": "failure"}, "is not a completed, successful job"),
    ],
)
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
        **merge(provenance(sha, 9, head_repo="someone/RegEngine-fork"), local(sha, 5)),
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
        **merge(provenance(sha, 5), provenance(sha, 9, path=".github/workflows/other.yml", job_status="in_progress")),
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
        **merge(provenance(sha, 9, job_status=status, job_conclusion=conclusion), local(sha, 5)),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 9" in proc.stderr and "not a completed success" in proc.stderr


def test_fork_run_that_vouches_for_itself_is_ineligible(env):
    """Run and head repository both the fork: equal to each other, not upstream."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        **provenance(sha, 5, repo="someone/RegEngine", head_repo="someone/RegEngine"),
    }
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
    fixture = {"check_runs": [check(STANDALONE, sha, id=5), check(PREFIXED, sha, id=9)], **merge(prov, local(sha, 5))}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "provenance is unknown, not ineligible" in proc.stderr


@pytest.mark.parametrize(
    "newer",
    [
        {"status": "completed", "conclusion": "failure"},
        {"status": "in_progress", "conclusion": None},
        {"status": "queued", "conclusion": None, "started": None},
    ],
)
def test_feature_older_success_superseded_by_newer_attempt(env, newer):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, started="2026-12-01T10:00:00Z"),
            check(PREFIXED, sha, id=6, started=newer.pop("started", "2026-12-01T12:00:00Z"), **newer),
        ],
        # Both attempts are genuine, so the newer one is eligible and decides.
        **merge(provenance(sha, 5), provenance(sha, 6, job_status=newer["status"], job_conclusion=newer["conclusion"])),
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
        **merge(provenance(sha, 5), local(sha, 9, job_conclusion="failure")),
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


# --- re-run attempts (review 6273193199) ------------------------------------
#
# A re-run keeps the older attempt's check run, and the new attempt's gate
# appears only after its prerequisites finish. Attempt numbers are per run.

FRONTEND_JOB = "Frontend CI / Frontend CI Status Gate"
DETECT_JOB = "Detect changed areas"


def _rerun_fixture(sha, attempt_jobs, *, run_status="in_progress", run_attempt=2, checks=None, extra=None):
    """Job 5 passed in attempt 1 of PR Gate run 50; the run is now at run_attempt."""
    return {
        "check_runs": [check(PREFIXED, sha, id=5)] + (checks or []),
        **merge(
            provenance(
                sha,
                5,
                run_attempt=run_attempt,
                run_status=run_status,
                run_started="2026-12-01T11:00:00Z",
                attempt_jobs=attempt_jobs,
            ),
            *(extra or []),
        ),
    }


@pytest.mark.parametrize(
    "listed",
    [
        [],  # attempt just requested, nothing materialized yet
        [{"id": 200, "name": DETECT_JOB, "attempt": 2, "status": "in_progress"}],
        [
            {"id": 200, "name": DETECT_JOB, "attempt": 2},
            {"id": 201, "name": "Backend CI / Backend tests", "attempt": 2, "status": "in_progress"},
        ],
    ],
)
def test_pending_rerun_without_its_gate_blocks_older_success(env, listed):
    _feature(env)
    sha = _head(env)
    jobs = [job(sha, j.pop("id"), j.pop("name"), **j) for j in listed]
    proc, calls = run(env, _rerun_fixture(sha, {2: jobs}), "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "job 5" in proc.stderr and "run 50" in proc.stderr
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/runs/50/attempts/2/jobs" in paths


def test_completed_rerun_with_its_own_successful_gate_passes(env):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {2: [job(sha, 202, attempt=2)]},
        run_status="completed",
        checks=[check(PREFIXED, sha, id=202)],
        extra=[provenance(sha, 202, run_id=50, job_attempt=2, attempt_jobs={})],
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 202" in proc.stdout


@pytest.mark.parametrize("gate_status,gate_conclusion", [("in_progress", None), ("completed", "failure")])
def test_rerun_gate_that_has_not_succeeded_blocks(env, gate_status, gate_conclusion):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {2: [job(sha, 202, attempt=2, status=gate_status, conclusion=gate_conclusion)]},
        run_status="completed" if gate_status == "completed" else "in_progress",
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "its gate job 202" in proc.stderr


def test_completed_unrelated_selective_rerun_keeps_backend_success(env):
    _feature(env)
    sha = _head(env)
    # Proven unrelated: the attempt carried gate job 5 over.
    fixture = _rerun_fixture(
        sha,
        {
            2: [
                job(sha, 5, attempt=1),
                job(sha, 300, FRONTEND_JOB, attempt=2),
                job(sha, 301, "CI Status Gate", attempt=2),
            ]
        },
        run_status="completed",
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 5" in proc.stdout


def test_active_selective_rerun_that_carries_the_gate_over_keeps_success(env):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha, {2: [job(sha, 5, attempt=1), job(sha, 300, FRONTEND_JOB, attempt=2, status="in_progress")]}
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr


def test_carried_green_gate_does_not_clear_current_backend_work(env):
    """Attempt 2 lists job 5 carried over, but it is also re-running backend jobs."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha, {2: [job(sha, 5, attempt=1), job(sha, 201, "Backend CI / Backend tests", attempt=2, status="in_progress")]}
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "re-runs backend jobs" in proc.stderr


def test_carried_green_from_intermediate_attempt_does_not_clear_current_backend_work(env):
    """Attempt 2's gate 202 passed; attempt 3 carries it but re-runs backend jobs."""
    _feature(env)
    sha = _head(env)
    attempts = {
        2: [job(sha, 202, attempt=2)],
        3: [job(sha, 202, attempt=2), job(sha, 301, "Backend CI / Backend tests", attempt=3, status="in_progress")],
    }
    fixture = _rerun_fixture(
        sha,
        attempts,
        run_attempt=3,
        checks=[check(PREFIXED, sha, id=202)],
        extra=[
            provenance(
                sha,
                202,
                run_id=50,
                job_attempt=2,
                run_attempt=3,
                run_status="in_progress",
                run_started="2026-12-01T11:00:00Z",
                attempt_jobs=attempts,
            )
        ],
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 3 has not cleared backend CI" in proc.stderr


def test_active_rerun_with_only_detection_so_far_waits(env):
    """Backend selection is not known yet: no carried gate, no backend job."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(sha, {2: [job(sha, 200, DETECT_JOB, attempt=2)]})
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr


def test_completed_backend_rerun_without_a_gate_blocks(env):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {2: [job(sha, 201, "Backend CI / Backend tests", attempt=2, conclusion="cancelled")]},
        run_status="completed",
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr


@pytest.mark.parametrize("carried", [False, True])
def test_unrelated_rerun_does_not_resurrect_success_before_failed_backend_rerun(env, carried):
    _feature(env)
    sha = _head(env)
    attempt3 = [job(sha, 300, FRONTEND_JOB, attempt=3)]
    if carried:
        attempt2 = [job(sha, 202, attempt=2, conclusion="failure")]
        attempt3.append(job(sha, 202, attempt=2, conclusion="failure"))
    else:  # backend re-run cancelled before its gate materialized
        attempt2 = [job(sha, 201, "Backend CI / Backend tests", attempt=2, conclusion="cancelled")]
    fixture = _rerun_fixture(sha, {2: attempt2, 3: attempt3}, run_status="completed", run_attempt=3)
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    # carried: attempt 3 is skipped and attempt 2's failed gate decides;
    # not carried: attempt 3's own scope is already unknown.
    assert ("newer attempt 2" if carried else "newer attempt 3") + " has not cleared backend CI" in proc.stderr


@pytest.mark.parametrize(
    "standalone_started,ok",
    [
        ("2026-12-01T11:30:00Z", True),  # dispatched after the PR Gate re-run started
        ("2026-12-01T10:30:00Z", False),  # older than the active re-run
    ],
)
def test_standalone_result_against_active_rerun_of_the_other_gate(env, standalone_started, ok):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {2: []},
        checks=[check(STANDALONE, sha, id=9, started=standalone_started)],
        extra=[local(sha, 9, run_started=standalone_started)],
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "newer attempt 2 has not cleared backend CI" in proc.stderr


def test_attempts_of_unrelated_runs_are_not_compared(env):
    """A higher run_attempt on another run does not outrank a current job."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5), check(PREFIXED, sha, id=9)],
        **merge(provenance(sha, 5, job_attempt=4), provenance(sha, 9, job_attempt=1)),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 9" in proc.stdout
    assert not any("/attempts/" in a for c in calls for a in c)


def test_pending_rerun_of_the_standalone_run_blocks(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=7)],
        **local(sha, 7, run_attempt=2, run_status="queued", attempt_jobs={2: []}),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/{owner}/{repo}/actions/runs/70/attempts/2/jobs" in paths


def test_main_does_not_look_up_attempts(env):
    sha = _head(env)
    proc, calls = run(
        env,
        {
            "check_runs": [check(STANDALONE, sha, id=1)],
            **local(sha, 1, run_attempt=2, run_status="in_progress", attempt_jobs={2: []}),
        },
        "--allow-non-main",
    )
    assert proc.returncode == 0, proc.stderr
    assert not any("actions/" in a for c in calls for a in c)


@pytest.mark.parametrize("breakage", ["no_job_attempt", "no_run_attempt", "attempt_api_error"])
def test_unknown_attempt_data_stops(env, breakage):
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(sha, {2: []})
    if breakage == "no_job_attempt":
        del fixture["jobs"]["5"]["run_attempt"]
    elif breakage == "no_run_attempt":
        del fixture["runs"]["50"]["run_attempt"]
    else:
        fixture["attempt_jobs"] = {}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run_attempt" in proc.stderr or "could not read the jobs of attempt 2" in proc.stderr


def test_dry_run_with_rerun_check_leaves_tree_clean(env):
    _feature(env)
    sha = _head(env)
    proc, _ = run(env, _rerun_fixture(sha, {2: [job(sha, 5, attempt=1)]}), "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "dry run:   would run: railway up" in proc.stdout


# --- scope detection and runs without a gate yet (review on 2811955c) ------


@pytest.mark.parametrize("detect_conclusion", ["failure", "cancelled"])
def test_completed_rerun_whose_detection_failed_blocks(env, detect_conclusion):
    """A full re-run that failed area detection never starts the backend call."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {
            2: [
                job(sha, 200, DETECT_JOB, attempt=2, conclusion=detect_conclusion),
                job(sha, 201, "Backend CI", attempt=2, conclusion="skipped"),
                job(sha, 202, "PR Gate: Backend", attempt=2),
            ]
        },
        run_status="completed",
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "backend scope is unknown" in proc.stderr


def _pr_gate_run(
    sha,
    run_id,
    *,
    attempt=1,
    status="in_progress",
    started="2026-12-01T11:00:00Z",
    path=".github/workflows/pr-gate.yml",
    head_repo=REPO_NAME,
):
    """A workflow_runs entry as the head_sha-filtered list returns it."""
    return {
        "id": run_id,
        "path": path,
        "head_sha": sha,
        "run_attempt": attempt,
        "status": status,
        "run_started_at": started,
        "repository": {"full_name": REPO_NAME},
        "head_repository": {"full_name": head_repo},
    }


def _older_success_plus(sha, workflow_runs, attempt_jobs, *, checks=None, extra=None):
    """Gate job 5 (run 50, attempt 1, started 10:00) passed; other runs listed per workflow."""
    return {
        "check_runs": [check(PREFIXED, sha, id=5)] + (checks or []),
        "workflow_runs": workflow_runs,
        **merge(provenance(sha, 5), {"attempt_jobs": attempt_jobs}, *(extra or [])),
    }


@pytest.mark.parametrize(
    "listed",
    [
        [],
        [{"id": 600, "name": DETECT_JOB, "attempt": 1, "status": "in_progress"}],
        [
            {"id": 600, "name": DETECT_JOB, "attempt": 1},
            {"id": 601, "name": "Backend CI / Backend tests", "attempt": 1, "status": "in_progress"},
        ],
    ],
)
def test_newer_pr_gate_run_without_a_gate_check_blocks(env, listed):
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"pr-gate.yml": [_pr_gate_run(sha, 60), _pr_gate_run(sha, 50, started="2026-12-01T12:00:00Z")]},
        {"60/1": [job(sha, j.pop("id"), j.pop("name"), **j) for j in listed]},
    )
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "attempt 1 has not cleared backend CI" in proc.stderr
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/runs/60/attempts/1/jobs" in paths
    # Run 50 was already judged through gate job 5: not walked again.
    assert not any("/runs/50/attempts/" in p for p in paths)


def test_newer_pr_gate_run_whose_detection_failed_blocks(env):
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed")]},
        {
            "60/1": [
                job(sha, 600, DETECT_JOB, attempt=1, conclusion="failure"),
                job(sha, 601, "Backend CI", attempt=1, conclusion="skipped"),
            ]
        },
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "backend scope is unknown" in proc.stderr


def test_newer_pr_gate_run_rerun_after_failed_detection_is_walked_to_its_first_attempt(env):
    """Run 60: attempt 1 failed detection, attempt 2 is a carried-gate-free frontend re-run."""
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"pr-gate.yml": [_pr_gate_run(sha, 60, attempt=2, status="completed")]},
        {
            "60/2": [job(sha, 610, FRONTEND_JOB, attempt=2)],
            "60/1": [job(sha, 600, DETECT_JOB, attempt=1, conclusion="failure")],
        },
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "has not cleared backend CI" in proc.stderr


def test_newer_pr_gate_run_whose_own_gate_passed_does_not_block(env):
    """Its gate check is not in the check-runs answer yet, but the run lists it."""
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed")]},
        {"60/1": [job(sha, 600, DETECT_JOB, attempt=1), job(sha, 602, attempt=1)]},
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 5" in proc.stdout


@pytest.mark.parametrize(
    "other",
    [
        {"started": "2026-12-01T09:00:00Z"},  # older than the chosen gate (e.g. cancelled by concurrency)
        {"head_repo": "someone/RegEngine-fork"},  # not a trusted upstream run
        {"path": ".github/workflows/other.yml"},  # not pr-gate.yml
    ],
)
def test_older_or_untrusted_listed_runs_are_not_walked(env, other):
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(sha, {"pr-gate.yml": [_pr_gate_run(sha, 60, **other)]}, {})
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert not any("/attempts/" in a for c in calls for a in c)


def test_newer_standalone_backend_run_without_a_gate_blocks(env):
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"backend-ci.yml": [_pr_gate_run(sha, 70, path=".github/workflows/backend-ci.yml")]},
        {"70/1": [job(sha, 700, "Backend tests", attempt=1, status="in_progress")]},
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 70" in proc.stderr and '"Backend CI Status Gate"' in proc.stderr


def test_later_genuine_standalone_success_supersedes_older_active_pr_gate_run(env):
    """The standalone gate started after PR Gate run 60 did: run 60 is older work."""
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"pr-gate.yml": [_pr_gate_run(sha, 60, started="2026-12-01T11:00:00Z")]},
        {"60/1": []},
        checks=[check(STANDALONE, sha, id=9, started="2026-12-01T11:30:00Z")],
        extra=[local(sha, 9, run_started="2026-12-01T11:30:00Z")],
    )
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    assert not any("/runs/60/attempts/" in a for c in calls for a in c)


@pytest.mark.parametrize("broken", ["error", "overflow"])
def test_unlistable_runs_stop_the_deploy(env, broken):
    _feature(env)
    sha = _head(env)
    wf = {"error": True} if broken == "error" else {"total_count": 21, "pr-gate.yml": []}
    proc, _ = run(env, _older_success_plus(sha, wf, {}), "--allow-non-main")
    assert proc.returncode == 1
    assert ("could not list pr-gate.yml runs" if broken == "error" else "more than 20 pr-gate.yml runs") in proc.stderr


# --- order is anchored on the run attempt behind the chosen gate ----------
#
# The gate aggregates every backend job, so it starts only after that run's
# validation finished. Its own start must not hide a newer run that began
# validating in between.


@pytest.mark.parametrize(
    "workflow,path,gate",
    [
        ("pr-gate.yml", ".github/workflows/pr-gate.yml", PREFIXED),
        ("backend-ci.yml", ".github/workflows/backend-ci.yml", STANDALONE),
    ],
)
def test_newer_run_overlapping_a_late_old_gate_blocks(env, workflow, path, gate):
    """Old run 50 starts 10:00; newer run 60 starts 10:02; old gate job starts 10:04 and passes."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5, started="2026-12-01T10:04:00Z")],
        "workflow_runs": {workflow: [_pr_gate_run(sha, 60, path=path, started="2026-12-01T10:02:00Z")]},
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z"),
            {
                "attempt_jobs": {
                    "60/1": [
                        job(
                            sha,
                            600,
                            "Backend tests" if gate == STANDALONE else "Backend CI / Backend tests",
                            attempt=1,
                            status="in_progress",
                        )
                    ]
                }
            },
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and f'no "{gate}" check yet' in proc.stderr


def test_later_completed_independent_validation_supersedes_older_active_attempt(env):
    """Run 50 re-runs backend from 10:01; run 60 started 10:05 and its gate passed."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5), check(PREFIXED, sha, id=602, started="2026-12-01T10:20:00Z")],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed", started="2026-12-01T10:05:00Z")]},
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_attempt=2,
                run_started="2026-12-01T10:01:00Z",
                attempt_jobs={2: [job(sha, 501, "Backend CI / Backend tests", attempt=2, status="in_progress")]},
            ),
            provenance(sha, 602, run_id=60, run_started="2026-12-01T10:05:00Z"),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 602" in proc.stdout


def test_carried_gate_is_ordered_by_its_own_attempt_not_the_latest(env):
    """Gate 5 is from attempt 1 (10:00); attempt 2 (10:30) only carried it; run 60 began 10:10."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, started="2026-12-01T10:10:00Z")]},
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_attempt=2,
                run_status="completed",
                run_started="2026-12-01T10:30:00Z",
                job_attempt_started="2026-12-01T10:00:00Z",
                attempt_jobs={2: [job(sha, 5, attempt=1), job(sha, 510, FRONTEND_JOB, attempt=2)]},
            ),
            {"attempt_jobs": {"60/1": []}},
        ),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/runs/50/attempts/1" in paths


def test_unknown_order_of_the_chosen_gate_waits_for_every_listed_run(env):
    """No start time for the gate's run attempt: even an early-listed run is walked and blocks."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, started="2026-12-01T09:00:00Z")]},
        **merge(provenance(sha, 5, run_id=50), {"attempt_jobs": {"60/1": []}}),
    }
    del fixture["runs"]["50"]["run_started_at"]
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr


# --- an explicit CI_GATE_NAME is exact -------------------------------------


def test_explicit_gate_name_is_not_widened_on_feature_branch(env):
    _feature(env)
    sha = _head(env)
    fixture = {"check_runs": [check(PREFIXED, sha, id=5), check(STANDALONE, sha, id=6)], **provenance(sha, 5)}
    proc, calls = run(env, fixture, "--allow-non-main", extra_env={"CI_GATE_NAME": "Custom Gate"})
    assert proc.returncode == 1
    assert 'no "Custom Gate" check run exists' in proc.stderr
    assert _requested_names(calls) == ["Custom Gate"]
    assert not any("actions/" in a for c in calls for a in c)


def test_explicit_gate_name_success_passes(env):
    _feature(env)
    sha = _head(env)
    proc, calls = run(
        env,
        {"check_runs": [check("Custom Gate", sha, id=3)]},
        "--allow-non-main",
        extra_env={"CI_GATE_NAME": "Custom Gate"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "ci gate:   Custom Gate = success" in proc.stdout
    assert _requested_names(calls) == ["Custom Gate"]
