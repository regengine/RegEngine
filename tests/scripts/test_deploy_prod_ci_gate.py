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

Fixtures say what a test means, e.g. job(sha, 5, attempt=1) inside attempt 2
for a job that attempt carried over. as_github() turns that into what GitHub
returns for a re-run before the script sees it; the REAL_ATTEMPT_* rows near
the end are an actual listing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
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
# one page per run, as `gh api --paginate` concatenates pages. Entries of
# "late_check_runs" appear only from the second listing of the same name and
# repository on (a gate posted while the script was running); a late entry
# replaces an earlier one with the same id (a check run that changed state),
# and ids in "refresh_drops" are missing from those later listings.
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
    with open(os.environ["FAKE_GH_LOG"]) as seen:
        prior = sum(
            1
            for line in seen
            if path in json.loads(line) and "check_name=" + fields.get("check_name", "") in json.loads(line)
        )
    if prior > 1:
        late = fixture.get("late_check_runs", [])
        late_ids = {r.get("id") for r in late}
        drops = set(fixture.get("refresh_drops", [])) | late_ids
        runs = [r for r in runs if r.get("id") not in drops] + late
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
    own_started = run_started if run_attempt == job_attempt else job_attempt_started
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
                # Like every real job: it ran inside its own attempt.
                "started_at": _shift(own_started, 1) if own_started else None,
                "completed_at": _shift(own_started, 2) if own_started and job_status == "completed" else None,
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
    steps: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """One entry of an attempt-scoped jobs listing (steps as the jobs API lists them)."""
    out = {
        "id": id,
        "name": name,
        "head_sha": sha,
        "run_attempt": attempt,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "started_at": started,
    }
    if steps is not None:
        out["steps"] = steps
    return out


def merge(*parts: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"jobs": {}, "runs": {}, "attempt_jobs": {}, "attempts": {}}
    for p in parts:
        for key in ("jobs", "runs", "attempt_jobs", "attempts"):
            out[key].update(p.get(key, {}))
        if "local" in p:
            out["local"] = merge(out.get("local", {}), p["local"])
    return out


def _shift(ts: str, minutes: int) -> str:
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ") + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def copy_id(job_id: int, attempt: int) -> int:
    """The id GitHub gives job_id's copy in a later attempt's listing (see as_github)."""
    return 10_000_000 + job_id * 10 + attempt


def as_github(fixture: Dict[str, Any]) -> Dict[str, Any]:
    """Rewrite a fixture from what a test means to what GitHub returns.

    Tests list a job that an attempt carried over with the earlier attempt's
    number: job(sha, 5, attempt=1) inside attempt 2. GitHub does not (read
    from regengine/RegEngine re-runs on 2026-12-12, e.g. pr-gate.yml run
    48664400895): a re-run attempt lists every job of the run, and a job it
    did not re-run is a copy with a new job id, a new check run of its own,
    the listing attempt's run_attempt and a fresh created_at. Only started_at
    and completed_at stay as they were, before that attempt began. A skipped
    job gets fresh times in every attempt, carried or not.

    So here: a carried job becomes such a copy (copy_id), started one minute
    after the attempt it came from; its check run and single-job lookup are
    copied with it when the fixture has them; and a job an attempt ran itself
    never starts before that attempt. Attempt starts are the fixture's own;
    with none known for the listing attempt the jobs are left as written. A
    fixture marked "as_listed" already is what GitHub returned and is not
    touched.
    """
    out = json.loads(json.dumps(fixture))
    if out.pop("as_listed", False):
        return out
    listed = {
        str(r["id"]): r for runs in (out.get("workflow_runs") or {}).values() if isinstance(runs, list) for r in runs
    }

    def started(src, run_id, k, upstream):
        r = src.get("runs", {}).get(run_id) or (listed.get(run_id) if upstream else None)
        if r is not None and r.get("run_attempt") == k:
            return r.get("run_started_at")
        return (src.get("attempts", {}).get(f"{run_id}/{k}") or {}).get("run_started_at")

    for src, upstream in ((out, True), (out.get("local"), False)):
        if not src:
            continue
        for key, jobs in list(src.get("attempt_jobs", {}).items()):
            run_id, _, k = key.partition("/")
            k = int(k)
            t_k = started(src, run_id, k, upstream)
            if not t_k:
                continue
            for j in jobs:
                a = j.get("run_attempt")
                if not isinstance(a, int):
                    continue
                if a < k and j.get("conclusion") != "skipped":
                    t_a = started(src, run_id, a, upstream)
                    orig = j["id"]
                    j["id"] = copy_id(orig, k)
                    j["run_attempt"] = k
                    j["started_at"] = _shift(t_a, 1) if t_a and t_a < t_k else _shift(t_k, -30)
                    j["completed_at"] = j["started_at"]
                    j["status"] = "completed"
                    j["created_at"] = t_k
                    single = src.get("jobs", {}).get(str(orig))
                    if single is not None:
                        src["jobs"][str(j["id"])] = dict(
                            single,
                            id=j["id"],
                            run_attempt=k,
                            started_at=j["started_at"],
                            completed_at=j["completed_at"],
                        )
                    for listing in ("check_runs", "late_check_runs"):
                        rows = out.get(listing) or []
                        for c in [c for c in rows if c.get("id") == orig and c.get("name") == j.get("name")]:
                            rows.append(dict(c, id=j["id"]))
                else:
                    j["run_attempt"] = k
                    if j.get("conclusion") == "skipped" or (j.get("started_at") and j["started_at"] < t_k):
                        j["started_at"] = _shift(t_k, 1)
                    if j.get("status") == "completed":
                        j["completed_at"] = _shift(j["started_at"] or t_k, 1)
    return out


def run(env, fixture: Dict[str, Any], *flags: str, extra_env: Optional[Dict[str, str]] = None):
    fixture_path = env["tmp"] / "fixture.json"
    fixture_path.write_text(json.dumps(as_github(fixture)))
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
        ],
        # Mixed outcomes are ordered by their producing runs: run 20 is newer.
        **merge(
            local(sha, 1, run_id=10, run_started="2026-12-01T10:00:00Z"),
            local(
                sha,
                2,
                run_id=20,
                run_started="2026-12-01T11:00:00Z",
                job_status="in_progress",
                run_status="in_progress",
            ),
        ),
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
    # Its provenance is never looked up (only the workflow listings are read).
    assert not any("actions/jobs" in a or "actions/runs" in a for c in calls for a in c)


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
        # PR Gate run 90 started after standalone run 50: genuinely newer.
        **merge(
            provenance(sha, 9, job_status=status, job_conclusion=conclusion, run_started="2026-12-01T11:00:00Z"),
            local(sha, 5),
        ),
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
        **merge(
            provenance(sha, 5),
            provenance(
                sha,
                6,
                job_status=newer["status"],
                job_conclusion=newer["conclusion"],
                run_started="2026-12-01T12:00:00Z",
            ),
        ),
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
        **merge(provenance(sha, 5, job_conclusion="cancelled"), provenance(sha, 6, run_started="2026-12-01T12:00:00Z")),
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
        # Run 60 (gate 6) started validating after run 50 (gate 5), even
        # though gate 5's own job started later.
        **merge(provenance(sha, 5), provenance(sha, 6, job_conclusion="failure", run_started="2026-12-01T11:00:00Z")),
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
        **merge(provenance(sha, 5), local(sha, 9, job_conclusion="failure", run_started="2026-12-01T12:00:00Z")),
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
        # The runs that created the two gates started at different times:
        # run 60 (success) began validating after run 50 (failure).
        **merge(
            provenance(sha, 5, job_conclusion="failure", run_started="2026-12-01T10:00:00Z"),
            provenance(sha, 6, run_started="2026-12-01T12:00:00Z"),
        ),
    }
    assert fixture["runs"]["50"]["run_started_at"] < fixture["runs"]["60"]["run_started_at"]
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 6" in proc.stdout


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
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 202" in proc.stdout
    # Both gates share run 50: it is read once and ordered by attempt.
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert paths.count("repos/regengine/RegEngine/actions/runs/50") == 1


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
    # Attempt 2 lists its own copy of gate job 5; either is the same success.
    assert f"GitHub Actions job {copy_id(5, 2)}, " in proc.stdout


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


# --- posted gates are ordered by their producing validation (review 6273416873)
#
# A gate job's id only says when the gate appeared, after its whole
# validation. Gates of different runs are ordered by when the run attempt that
# produced each one started; equal or unknown order with a failed or pending
# gate refuses.


@pytest.mark.parametrize("old_gate", [PREFIXED, STANDALONE])
@pytest.mark.parametrize(
    "newer",
    [
        {"status": "completed", "conclusion": "failure"},
        {"status": "in_progress", "conclusion": None},
        {"status": "queued", "conclusion": None},
    ],
)
def test_older_validation_posting_its_gate_late_does_not_mask_newer_result(env, old_gate, newer):
    """Run 50 starts 10:00; run 60 starts 10:02 and posts gate 6 (not a success);
    run 50's success gate posts last, with the higher id 9."""
    _feature(env)
    sha = _head(env)
    old = (
        provenance(sha, 9, run_id=50, run_started="2026-12-01T10:00:00Z")
        if old_gate == PREFIXED
        else local(sha, 9, run_id=50, run_started="2026-12-01T10:00:00Z")
    )
    fixture = {
        "check_runs": [
            check(
                PREFIXED,
                sha,
                id=6,
                status=newer["status"],
                conclusion=newer["conclusion"],
                started="2026-12-01T10:03:00Z",
            ),
            check(old_gate, sha, id=9, started="2026-12-01T10:20:00Z"),
        ],
        **merge(
            old,
            provenance(
                sha,
                6,
                run_id=60,
                run_started="2026-12-01T10:02:00Z",
                job_status=newer["status"],
                job_conclusion=newer["conclusion"],
            ),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "the newest" in proc.stderr and "id 6" in proc.stderr
    assert "not a completed success" in proc.stderr


@pytest.mark.parametrize(
    "older",
    [
        {"status": "completed", "conclusion": "failure"},
        {"status": "in_progress", "conclusion": None},
    ],
)
def test_later_validation_success_supersedes_older_result_posted_later(env, older):
    """Run 90 (10:00) posts its non-success gate 9 late; run 60 (10:05) passed with gate 6."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=6),
            check(PREFIXED, sha, id=9, status=older["status"], conclusion=older["conclusion"]),
        ],
        **merge(
            provenance(sha, 6, run_id=60, run_started="2026-12-01T10:05:00Z"),
            provenance(
                sha,
                9,
                run_id=90,
                run_started="2026-12-01T10:00:00Z",
                run_status=older["status"],
                job_status=older["status"],
                job_conclusion=older["conclusion"],
            ),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 6" in proc.stdout


def test_later_standalone_success_supersedes_older_pr_gate_failure_posted_later(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=6), check(PREFIXED, sha, id=9, conclusion="failure")],
        **merge(
            local(sha, 6, run_id=60, run_started="2026-12-01T10:05:00Z"),
            provenance(sha, 9, run_id=90, run_started="2026-12-01T10:00:00Z", job_conclusion="failure"),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout


def test_gate_from_an_earlier_attempt_is_ordered_by_that_attempts_start(env):
    """Gate 9 is from attempt 1 of run 90 (09:00), whose latest attempt 2 (10:30)
    only carried it; run 60's failed gate 6 started validating at 10:00."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=6, conclusion="failure"), check(PREFIXED, sha, id=9)],
        **merge(
            provenance(sha, 6, run_id=60, run_started="2026-12-01T10:00:00Z", job_conclusion="failure"),
            provenance(
                sha,
                9,
                run_id=90,
                run_attempt=2,
                run_started="2026-12-01T10:30:00Z",
                job_attempt_started="2026-12-01T09:00:00Z",
                attempt_jobs={2: [job(sha, 9, attempt=1), job(sha, 910, FRONTEND_JOB, attempt=2)]},
            ),
        ),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 6" in proc.stderr
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/runs/90/attempts/1" in paths


@pytest.mark.parametrize("conflict", ["equal", "success_unknown", "failure_unknown", "not_actions"])
def test_unordered_gates_of_different_runs_refuse(env, conflict):
    _feature(env)
    sha = _head(env)
    good_started = "2026-12-01T10:00:00Z" if conflict == "equal" else "2026-12-01T10:05:00Z"
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=6, conclusion="failure"), check(PREFIXED, sha, id=9)],
        **merge(
            provenance(sha, 6, run_id=60, run_started="2026-12-01T10:00:00Z", job_conclusion="failure"),
            provenance(sha, 9, run_id=90, run_started=good_started),
        ),
    }
    if conflict == "success_unknown":
        del fixture["runs"]["90"]["run_started_at"]
    elif conflict == "failure_unknown":
        del fixture["runs"]["60"]["run_started_at"]
    elif conflict == "not_actions":
        # A passing standalone gate from another app has no Actions run to order.
        fixture["check_runs"][1] = check(STANDALONE, sha, id=9, app={"id": 999, "slug": "other-ci"})
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 6" in proc.stderr and "not provably older" in proc.stderr
    assert "passing gate id(s) 9" in proc.stderr


def test_unordered_successes_of_different_runs_still_pass(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=6), check(PREFIXED, sha, id=9)],
        **merge(provenance(sha, 6, run_id=60), provenance(sha, 9, run_id=90)),
    }
    del fixture["runs"]["60"]["run_started_at"]
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr


def test_outstanding_rerun_of_the_later_run_still_blocks_its_success(env):
    """Run 60 (10:05) beats run 50's failure, but run 60 is re-running backend now."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5, conclusion="failure"), check(PREFIXED, sha, id=6)],
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z", job_conclusion="failure"),
            provenance(
                sha,
                6,
                run_id=60,
                run_attempt=2,
                run_status="queued",
                run_started="2026-12-01T10:40:00Z",
                job_attempt_started="2026-12-01T10:05:00Z",
                attempt_jobs={2: []},
            ),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "newer attempt 2 has not cleared backend CI" in proc.stderr


# --- a run that proves it needed no backend CI abstains (review 6273416873) --
#
# Current pr-gate.yml: area detection succeeds, the "Backend CI" call posts a
# single skipped check, "PR Gate: Backend" passes, and no "Backend CI / ..."
# job materializes. The older pr-gate.yml (docs PR #3884, run 48249179620)
# had no call: "PR Gate: Backend" itself detected no backend change, skipped
# its wait for the gate and took its "No backend-relevant changes" step.

AREA_JOB = "PR Gate: Area Detection"
CALL_JOB = "Backend CI"
AGG_JOB = "PR Gate: Backend"


def step(name: str, conclusion: Optional[str] = "success", status: str = "completed") -> Dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion if status == "completed" else None}


OLD_AGG_STEPS = [
    step("Set up job"),
    step("Detect backend-relevant changes"),
    step("Wait for Backend CI Status Gate", "skipped"),
    step("No backend-relevant changes"),
    step("Complete job"),
]


def _docs_only_jobs(sha, shape, attempt=1, base=600):
    if shape == "current":
        return [
            job(sha, base, AREA_JOB, attempt=attempt),
            job(sha, base + 1, CALL_JOB, attempt=attempt, conclusion="skipped", started=None),
            job(
                sha,
                base + 2,
                AGG_JOB,
                attempt=attempt,
                steps=[step("Set up job"), step("Check Backend CI Status Gate"), step("Complete job")],
            ),
            job(sha, base + 3, "Frontend CI / Frontend CI Status Gate", attempt=attempt),
            job(sha, base + 4, "CI Status Gate", attempt=attempt),
        ]
    return [
        job(sha, base, AREA_JOB, attempt=attempt),
        job(sha, base + 2, AGG_JOB, attempt=attempt, steps=[dict(s) for s in OLD_AGG_STEPS]),
        job(sha, base + 4, "CI Status Gate", attempt=attempt),
    ]


def _standalone_plus_pr_gate_run(sha, attempt_jobs, *, attempt=1, status="completed"):
    """Standalone gate 7 (backend-ci.yml run 70, 10:00) passed; PR Gate run 60 started 11:00."""
    earlier = {
        f"60/{k}": {"id": 60, "run_attempt": k, "head_sha": sha, "run_started_at": f"2026-12-01T10:4{k}:00Z"}
        for k in range(1, attempt)
    }
    return {
        "check_runs": [check(STANDALONE, sha, id=7)],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, attempt=attempt, status=status)]},
        **merge(
            local(sha, 7, run_id=70, run_started="2026-12-01T10:00:00Z"),
            {"attempt_jobs": attempt_jobs, "attempts": earlier},
        ),
    }


@pytest.mark.parametrize("shape", ["current", "old"])
def test_newer_docs_only_pr_gate_run_does_not_block_standalone_success(env, shape):
    _feature(env)
    sha = _head(env)
    fixture = _standalone_plus_pr_gate_run(sha, {"60/1": _docs_only_jobs(sha, shape)})
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    assert "run 60 needed no backend CI" in proc.stdout
    paths = [next(a for a in c if a.startswith("repos/")) for c in calls]
    assert "repos/regengine/RegEngine/actions/runs/60/attempts/1/jobs" in paths


@pytest.mark.parametrize("shape", ["current", "old"])
def test_newer_docs_only_pr_gate_run_does_not_block_reusable_success(env, shape):
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha, {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed")]}, {"60/1": _docs_only_jobs(sha, shape)}
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 5" in proc.stdout


@pytest.mark.parametrize("shape", ["current", "old"])
def test_docs_only_pr_gate_run_alone_does_not_authorize(env, shape):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed")]},
        "attempt_jobs": {"60/1": _docs_only_jobs(sha, shape)},
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "check run exists" in proc.stderr


def _mutate(jobs, name, **changes):
    for j in jobs:
        if j["name"] == name:
            j.update(changes)
    return jobs


def _set_step(jobs, step_name, conclusion, status="completed"):
    for j in jobs:
        for s in j.get("steps", []):
            if s["name"] == step_name:
                s.update(status=status, conclusion=conclusion if status == "completed" else None)
    return jobs


@pytest.mark.parametrize(
    "case",
    [
        "detect_failure",
        "detect_cancelled",
        "detect_running",
        "detect_missing",
        "detect_carried_only",
        "aggregate_failure",
        "aggregate_running",
        "aggregate_missing",
        "call_cancelled",
        "call_failure",
        "call_success",
        "call_running",
        "contradicting_wait_step",
        "carried_backend_job",
        "old_wait_step_ran",
        "old_no_backend_step_skipped",
        "old_no_steps",
        "old_detect_step_failed",
        "old_wait_step_missing",
        "detect_no_attempt",
        "aggregate_no_attempt",
        "call_no_attempt",
        "detect_other_sha",
        "call_other_sha",
        "unrelated_job_other_sha",
    ],
)
def test_unproven_or_contradictory_skip_still_blocks(env, case):
    _feature(env)
    sha = _head(env)
    # A first attempt carries nothing, so the two carried cases are attempt 2.
    attempt = 2 if case in ("detect_carried_only", "carried_backend_job") else 1
    jobs = _docs_only_jobs(sha, "old" if case.startswith("old_") else "current", attempt=attempt)
    status = "completed"
    if case == "detect_failure":
        _mutate(jobs, AREA_JOB, conclusion="failure")
    elif case == "detect_cancelled":
        _mutate(jobs, AREA_JOB, conclusion="cancelled")
    elif case == "detect_running":
        _mutate(jobs, AREA_JOB, status="in_progress", conclusion=None)
        status = "in_progress"
    elif case == "detect_missing":
        jobs = [j for j in jobs if j["name"] != AREA_JOB]
    elif case == "detect_carried_only":
        # Detection is carried from attempt 1; the aggregate ran in this
        # attempt, so the carried scope does not count.
        _mutate(jobs, AREA_JOB, run_attempt=1)
    elif case == "aggregate_failure":
        _mutate(jobs, AGG_JOB, conclusion="failure")
    elif case == "aggregate_running":
        _mutate(jobs, AGG_JOB, status="in_progress", conclusion=None)
        status = "in_progress"
    elif case == "aggregate_missing":
        jobs = [j for j in jobs if j["name"] != AGG_JOB]
    elif case == "call_cancelled":
        _mutate(jobs, CALL_JOB, conclusion="cancelled")
    elif case == "call_failure":
        _mutate(jobs, CALL_JOB, conclusion="failure")
    elif case == "call_success":
        _mutate(jobs, CALL_JOB, conclusion="success")
    elif case == "call_running":
        _mutate(jobs, CALL_JOB, status="in_progress", conclusion=None)
        status = "in_progress"
    elif case == "contradicting_wait_step":
        _mutate(jobs, AGG_JOB, steps=[step("Wait for Backend CI Status Gate"), step("No backend-relevant changes")])
    elif case == "carried_backend_job":
        jobs.append(job(sha, 650, "Backend CI / Backend tests", attempt=1, conclusion="failure"))
    elif case == "old_wait_step_ran":
        _set_step(jobs, "Wait for Backend CI Status Gate", "success")
    elif case == "old_no_backend_step_skipped":
        _set_step(jobs, "No backend-relevant changes", "skipped")
    elif case == "old_no_steps":
        _mutate(jobs, AGG_JOB, steps=[])
    elif case == "old_detect_step_failed":
        _set_step(jobs, "Detect backend-relevant changes", "failure")
    elif case == "old_wait_step_missing":
        _mutate(jobs, AGG_JOB, steps=[s for s in OLD_AGG_STEPS if s["name"] != "Wait for Backend CI Status Gate"])
    elif case.endswith("_no_attempt"):
        # A missing run_attempt counts as current, but is never proof.
        name = {"detect": AREA_JOB, "aggregate": AGG_JOB, "call": CALL_JOB}[case.split("_")[0]]
        for j in jobs:
            if j["name"] == name:
                del j["run_attempt"]
    elif case == "detect_other_sha":
        _mutate(jobs, AREA_JOB, head_sha="1" * 40)
    elif case == "call_other_sha":
        _mutate(jobs, CALL_JOB, head_sha="1" * 40)
    elif case == "unrelated_job_other_sha":
        _mutate(jobs, "CI Status Gate", head_sha="1" * 40)
    fixture = _standalone_plus_pr_gate_run(sha, {f"60/{attempt}": jobs}, attempt=attempt, status=status)
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1, proc.stdout
    assert "run 60" in proc.stderr and "backend scope is unknown" in proc.stderr
    assert "needed no backend CI" not in proc.stdout


def test_docs_only_attempt_does_not_hide_earlier_failed_backend_attempt(env):
    """Run 60's attempt 2 proves no backend scope; its attempt 1 failed backend tests."""
    _feature(env)
    sha = _head(env)
    fixture = _standalone_plus_pr_gate_run(
        sha,
        {
            "60/2": _docs_only_jobs(sha, "current", attempt=2, base=620),
            "60/1": [
                job(sha, 600, AREA_JOB, attempt=1),
                job(sha, 601, "Backend CI / Backend tests", attempt=1, conclusion="failure"),
                job(sha, 602, AGG_JOB, attempt=1, conclusion="failure"),
            ],
        },
        attempt=2,
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "attempt 1 has not cleared backend CI" in proc.stderr


def test_docs_only_rerun_keeps_the_gate_of_its_earlier_attempt(env):
    """Gate 5 passed in attempt 1 of run 50; attempt 2 needed no backend work."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(sha, {2: _docs_only_jobs(sha, "current", attempt=2)}, run_status="completed")
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 5" in proc.stdout


@pytest.mark.parametrize("first", ["docs_only", "backend_failed"])
def test_selective_rerun_defers_to_the_attempt_that_settled_scope(env, first):
    """Run 60 attempt 2 re-ran only frontend, carrying detection and the aggregate over."""
    _feature(env)
    sha = _head(env)
    if first == "docs_only":
        attempt1 = _docs_only_jobs(sha, "current")
        carried = [j for j in attempt1 if j["name"] in (AREA_JOB, CALL_JOB, AGG_JOB)]
    else:
        attempt1 = [
            job(sha, 600, AREA_JOB, attempt=1),
            job(sha, 601, "Backend CI / Backend tests", attempt=1, conclusion="cancelled"),
            job(sha, 602, AGG_JOB, attempt=1),
        ]  # inconsistent, but no gate
        carried = [attempt1[0], attempt1[2]]
    attempt2 = [dict(j) for j in carried] + [job(sha, 630, FRONTEND_JOB, attempt=2)]
    fixture = _standalone_plus_pr_gate_run(sha, {"60/2": attempt2, "60/1": attempt1}, attempt=2)
    proc, _ = run(env, fixture, "--allow-non-main")
    if first == "docs_only":
        assert proc.returncode == 0, proc.stderr
        assert "attempt 1 of GitHub Actions run 60 needed no backend CI" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "run 60" in proc.stderr and "attempt 1 has not cleared backend CI" in proc.stderr


def test_standalone_backend_run_is_never_scope_exempt(env):
    """A backend-ci.yml run has no area detection: any job of it is backend work."""
    _feature(env)
    sha = _head(env)
    fixture = _older_success_plus(
        sha,
        {"backend-ci.yml": [_pr_gate_run(sha, 70, path=".github/workflows/backend-ci.yml", status="completed")]},
        {"70/1": _docs_only_jobs(sha, "current", base=700)},
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 70" in proc.stderr


@pytest.mark.parametrize("first", ["docs_only", "other_sha", "no_attempt"])
def test_carried_scope_needs_consistent_metadata(env, first):
    """Run 60 attempt 2 re-ran only frontend; what it carried must be this commit's."""
    _feature(env)
    sha = _head(env)
    attempt1 = _docs_only_jobs(sha, "current")
    carried = [dict(j) for j in attempt1 if j["name"] in (AREA_JOB, CALL_JOB, AGG_JOB)]
    if first == "other_sha":
        _mutate(carried, AREA_JOB, head_sha="1" * 40)
    elif first == "no_attempt":
        for j in carried:
            if j["name"] == AREA_JOB:
                del j["run_attempt"]  # then it counts as re-run in attempt 2, unproven
    attempt2 = carried + [job(sha, 630, FRONTEND_JOB, attempt=2)]
    fixture = _standalone_plus_pr_gate_run(sha, {"60/2": attempt2, "60/1": attempt1}, attempt=2)
    proc, _ = run(env, fixture, "--allow-non-main")
    if first == "docs_only":
        assert proc.returncode == 0, proc.stderr
    else:
        assert proc.returncode == 1
        assert "run 60" in proc.stderr and "newer attempt 2" not in proc.stderr
        assert "attempt 2 has not cleared backend CI" in proc.stderr


# --- verified fallback job and anchor choice (follow-up to 6273416873) -------


@pytest.mark.parametrize("job_status,job_conclusion", [("completed", "failure"), ("in_progress", None)])
def test_fallback_whose_actions_job_did_not_pass_is_not_a_success_in_ranking(env, job_status, job_conclusion):
    """Check 5 says success but its Actions job did not pass; standalone 9 (higher id)
    passed in a run that started at the same time: the order is unknown."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5), check(STANDALONE, sha, id=9)],
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_started="2026-12-01T10:00:00Z",
                job_status=job_status,
                job_conclusion=job_conclusion,
            ),
            local(sha, 9, run_id=90, run_started="2026-12-01T10:00:00Z"),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 5" in proc.stderr and "not provably older" in proc.stderr
    assert "its GitHub Actions job is not a completed, successful job" in proc.stderr


def test_later_valid_success_supersedes_fallback_whose_actions_job_failed(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5), check(STANDALONE, sha, id=9)],
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z", job_conclusion="failure"),
            local(sha, 9, run_id=90, run_started="2026-12-01T11:00:00Z"),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout


def test_fallback_raw_success_alone_with_failed_actions_job_refuses(env):
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        **provenance(sha, 5, job_status="in_progress", job_conclusion=None),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "is not a completed, successful job" in proc.stderr
    assert "no other" in proc.stderr


def test_known_time_success_anchors_over_higher_id_unknown_time_success(env):
    """Gate 6 (run 60, 11:00) and gate 99 (another app, no Actions run) both pass.
    Run 70 started 10:30 and is still pending, so only the known 11:00 start
    shows it is older; gate 99's higher id must not hide that."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=6), check(STANDALONE, sha, id=99, app={"id": 999, "slug": "other-ci"})],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 70, started="2026-12-01T10:30:00Z")]},
        **merge(
            provenance(sha, 6, run_id=60, run_started="2026-12-01T11:00:00Z"),
            {"attempt_jobs": {"70/1": [job(sha, 700, "Backend CI / Backend tests", attempt=1, status="in_progress")]}},
        ),
    }
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 6" in proc.stdout
    assert not any("/runs/70/attempts/" in a for c in calls for a in c)


def test_pending_run_newer_than_every_known_success_still_blocks(env):
    """Same as above, but run 70 started 11:30: after the known success."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=6), check(STANDALONE, sha, id=99, app={"id": 999, "slug": "other-ci"})],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 70, started="2026-12-01T11:30:00Z")]},
        **merge(
            provenance(sha, 6, run_id=60, run_started="2026-12-01T11:00:00Z"),
            {"attempt_jobs": {"70/1": [job(sha, 700, "Backend CI / Backend tests", attempt=1, status="in_progress")]}},
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 70" in proc.stderr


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


# --- re-runs reported only by the workflow listing, and historical blockers
# ordered by their attempt's own start (review 6273774905) -------------------

BACKEND_TESTS = "Backend CI / Backend tests"


def _paths(calls: List[List[str]]) -> List[str]:
    return [next(a for a in c if a.startswith("repos/")) for c in calls]


@pytest.mark.parametrize(
    "attempt2_started,job_started,ok",
    [
        # Attempt 2 started before the standalone validation (11:00); its
        # backend job only started much later. The newer validation wins.
        ("2026-12-01T10:30:00Z", "2026-12-01T13:30:00Z", True),
        # Attempt 2 started after it, though its job reports an early start.
        ("2026-12-01T11:30:00Z", "2026-12-01T09:30:00Z", False),
    ],
)
def test_historical_blocker_is_ordered_by_its_attempts_run_started_at(env, attempt2_started, job_started, ok):
    """Run 50: gate 5 (attempt 1); attempt 2 cancelled its backend re-run; attempt 3 only carried gate 5."""
    _feature(env)
    sha = _head(env)
    attempts = {
        2: [job(sha, 201, BACKEND_TESTS, attempt=2, conclusion="cancelled", started=job_started)],
        3: [job(sha, 5, attempt=1), job(sha, 300, FRONTEND_JOB, attempt=3)],
    }
    fixture = _rerun_fixture(
        sha,
        attempts,
        run_status="completed",
        run_attempt=3,
        checks=[check(STANDALONE, sha, id=9)],
        extra=[local(sha, 9, run_id=90, run_started="2026-12-01T11:00:00Z")],
    )
    fixture["attempts"]["50/2"] = {"id": 50, "run_attempt": 2, "head_sha": sha, "run_started_at": attempt2_started}
    proc, calls = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    paths = _paths(calls)
    # One lookup for the blocking attempt; none for the carried-only attempt 3.
    assert paths.count("repos/regengine/RegEngine/actions/runs/50/attempts/2") == 1
    assert "repos/regengine/RegEngine/actions/runs/50/attempts/3" not in paths


@pytest.mark.parametrize("breakage", ["missing_time", "api_error"])
def test_historical_blocker_with_unknown_start_still_blocks(env, breakage):
    _feature(env)
    sha = _head(env)
    attempts = {
        2: [job(sha, 201, BACKEND_TESTS, attempt=2, conclusion="cancelled", started="2026-12-01T09:00:00Z")],
        3: [job(sha, 5, attempt=1), job(sha, 300, FRONTEND_JOB, attempt=3)],
    }
    fixture = _rerun_fixture(
        sha,
        attempts,
        run_status="completed",
        run_attempt=3,
        checks=[check(STANDALONE, sha, id=9)],
        extra=[local(sha, 9, run_id=90, run_started="2026-12-01T11:00:00Z")],
    )
    if breakage == "missing_time":
        fixture["attempts"]["50/2"] = {"id": 50, "run_attempt": 2, "head_sha": sha}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    # Without attempt 2's start, the copy of gate 5 in attempt 3 cannot be
    # traced to the attempt that ran it, which stops the deploy first.
    assert "GitHub Actions run 50" in proc.stderr
    assert f"job {copy_id(5, 3)}" in proc.stderr


def _seen_run_relisted(
    sha, listed_attempt, attempt_jobs, *, run_attempt=1, run_status="completed", listed_status="in_progress"
):
    """Gate 5 passed in attempt 1 of run 50 (10:00); its run lookup showed run_attempt;
    the pr-gate.yml listing now reports listed_attempt (started 11:00)."""
    return {
        "check_runs": [check(PREFIXED, sha, id=5)],
        "workflow_runs": {
            "pr-gate.yml": [
                _pr_gate_run(sha, 50, attempt=listed_attempt, status=listed_status, started="2026-12-01T11:00:00Z")
            ]
        },
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_attempt=run_attempt,
                run_status=run_status,
                run_started="2026-12-01T10:00:00Z" if run_attempt == 1 else "2026-12-01T10:30:00Z",
                attempt_jobs=attempt_jobs,
            )
        ),
    }


def test_newly_listed_rerun_of_a_seen_run_blocks_its_earlier_success(env):
    _feature(env)
    sha = _head(env)
    fixture = _seen_run_relisted(sha, 2, {2: [job(sha, 201, BACKEND_TESTS, attempt=2, status="in_progress")]})
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 50" in proc.stderr and "attempt 2 has not cleared backend CI" in proc.stderr
    paths = _paths(calls)
    # The cached run lookup is not repeated; only the new attempt is read.
    assert paths.count("repos/regengine/RegEngine/actions/runs/50") == 1
    assert "repos/regengine/RegEngine/actions/runs/50/attempts/1/jobs" not in paths


def test_seen_run_listed_at_an_already_examined_attempt_is_not_walked(env):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, _seen_run_relisted(sha, 1, {}), "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert not any("/attempts/" in p for p in _paths(calls))


@pytest.mark.parametrize(
    "attempt3", ["own_gate_success", "carried_gate", "docs_only", "other_run_pending", "other_run_pending_posted"]
)
def test_newly_listed_attempt_after_a_pending_rerun_of_a_seen_run(env, attempt3):
    """Run 50's lookup showed attempt 2 pending (a blocker); the listing then reports attempt 3."""
    _feature(env)
    sha = _head(env)
    third = {
        "own_gate_success": [job(sha, 302, BACKEND_TESTS, attempt=3), job(sha, 303, attempt=3)],
        "other_run_pending": [job(sha, 302, BACKEND_TESTS, attempt=3), job(sha, 303, attempt=3)],
        "other_run_pending_posted": [job(sha, 302, BACKEND_TESTS, attempt=3), job(sha, 303, attempt=3)],
        "carried_gate": [job(sha, 5, attempt=1), job(sha, 300, FRONTEND_JOB, attempt=3)],
        "docs_only": _docs_only_jobs(sha, "current", attempt=3, base=310),
    }[attempt3]
    attempts = {2: [job(sha, 201, BACKEND_TESTS, attempt=2, status="in_progress")], 3: third}
    fixture = _seen_run_relisted(sha, 3, attempts, run_attempt=2, run_status="in_progress", listed_status="completed")
    fixture["attempts"]["50/2"] = {
        "id": 50,
        "run_attempt": 2,
        "head_sha": sha,
        "run_started_at": "2026-12-01T10:30:00Z",
    }
    if attempt3 == "other_run_pending_posted":
        # Attempt 3's gate check has posted by the refresh: attempt 3 (11:00)
        # is newer than run 70 (10:10), so it supersedes that blocker too.
        fixture["late_check_runs"] = [check(PREFIXED, sha, id=303)]
        fixture["jobs"]["303"] = {
            "id": 303,
            "run_id": 50,
            "run_attempt": 3,
            "head_sha": sha,
            "name": PREFIXED,
            "status": "completed",
            "conclusion": "success",
        }
    if attempt3.startswith("other_run_pending"):
        fixture["workflow_runs"]["backend-ci.yml"] = [
            _pr_gate_run(sha, 70, path=".github/workflows/backend-ci.yml", started="2026-12-01T10:10:00Z")
        ]
        fixture["attempt_jobs"]["70/1"] = [job(sha, 700, "Backend tests", attempt=1, status="in_progress")]
    proc, _ = run(env, fixture, "--allow-non-main")
    if attempt3 == "own_gate_success":
        assert proc.returncode == 0, proc.stderr
        assert "GitHub Actions job 5" in proc.stdout
    elif attempt3 == "other_run_pending_posted":
        assert proc.returncode == 0, proc.stderr
        assert "GitHub Actions job 303" in proc.stdout
    elif attempt3 == "other_run_pending":
        # Attempt 3's own gate has posted no check run: it settles run 50
        # but supplies no evidence that outranks run 70.
        assert proc.returncode == 1
        assert "run 70" in proc.stderr
    else:
        assert proc.returncode == 1
        assert "job 5" in proc.stderr and "newer attempt 2 has not cleared backend CI" in proc.stderr


@pytest.mark.parametrize(
    "identity,ok",
    [
        ("upstream", True),  # the same upstream run seen through both routes
        ("upstream_other_case", True),  # repository names compare case-insensitively
        ("fork", False),  # another repository: same numeric id is not the same run
        ("unknown", False),  # no repository on the run: identity unknown, stays blocked
    ],
)
def test_standalone_run_identity_across_lookup_routes(env, identity, ok):
    """Standalone gate 7 (attempt 1 of run 70, read via {owner}/{repo}) saw attempt 2 pending;
    the upstream backend-ci.yml listing then reports attempt 3, whose own gate passed."""
    _feature(env)
    sha = _head(env)
    repo = {"upstream_other_case": "RegEngine/regengine", "fork": "someone/RegEngine-fork"}.get(identity, REPO_NAME)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=7)],
        "workflow_runs": {
            "backend-ci.yml": [
                _pr_gate_run(sha, 70, attempt=3, status="completed", path=".github/workflows/backend-ci.yml")
            ]
        },
        "attempt_jobs": {"70/3": [job(sha, 701, "Backend tests", attempt=3), job(sha, 702, STANDALONE, attempt=3)]},
        **local(
            sha,
            7,
            run_id=70,
            repo=repo,
            run_attempt=2,
            run_status="in_progress",
            run_started="2026-12-01T10:30:00Z",
            attempt_jobs={2: [job(sha, 700, "Backend tests", attempt=2, status="in_progress")]},
        ),
    }
    if identity == "unknown":
        del fixture["local"]["runs"]["70"]["repository"]
    proc, calls = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {STANDALONE} = success" in proc.stdout
        # Attempt 2 was already examined through the standalone route.
        assert "repos/regengine/RegEngine/actions/runs/70/attempts/2/jobs" not in _paths(calls)
    else:
        assert proc.returncode == 1
        assert "job 7" in proc.stderr and "newer attempt 2 has not cleared backend CI" in proc.stderr


# --- main and an explicit CI_GATE_NAME rank by producing validation, never by
# check-run id (review 6274047153, finding 2) --------------------------------

CUSTOM = "Custom Gate"


def _single_name(sha, name, job_id, **kwargs):
    """A GitHub Actions job of the selected name in the checkout's repository."""
    return {"local": provenance(sha, job_id, path=".github/workflows/backend-ci.yml", name=name, **kwargs)}


def _single_name_case(env, mode):
    """(flags, extra_env, gate name) for main, or a custom explicit name on a feature branch."""
    if mode == "main":
        return (), None, STANDALONE
    _feature(env)
    return ("--allow-non-main",), {"CI_GATE_NAME": CUSTOM}, CUSTOM


@pytest.mark.parametrize("mode", ["main", "explicit"])
@pytest.mark.parametrize("higher_id", ["older_success", "older_failure"])
def test_single_name_orders_by_producing_run_not_check_id(env, mode, higher_id):
    """Run 90 started 10:00, run 60 at 12:00. The higher-id check (9) is from the older run."""
    flags, extra, name = _single_name_case(env, mode)
    sha = _head(env)
    old_ok = higher_id == "older_success"
    fixture = {
        "check_runs": [
            check(name, sha, id=9, conclusion="success" if old_ok else "failure"),
            check(name, sha, id=6, conclusion="failure" if old_ok else "success"),
        ],
        **merge(
            _single_name(
                sha,
                name,
                9,
                run_id=90,
                run_started="2026-12-01T10:00:00Z",
                job_conclusion="success" if old_ok else "failure",
            ),
            _single_name(
                sha,
                name,
                6,
                run_id=60,
                run_started="2026-12-01T12:00:00Z",
                job_conclusion="failure" if old_ok else "success",
            ),
        ),
    }
    proc, calls = run(env, fixture, *flags, extra_env=extra)
    if old_ok:
        assert proc.returncode == 1
        assert "id 6" in proc.stderr and "conclusion 'failure'" in proc.stderr
    else:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {name} = success" in proc.stdout
    assert _requested_names(calls) == [name]
    paths = _paths(calls)
    assert {"repos/{owner}/{repo}/actions/jobs/9", "repos/{owner}/{repo}/actions/jobs/6"} <= set(paths)
    # Only the selected name in the checkout's repository; nothing upstream,
    # no workflow listing and no attempt walk.
    assert not any("regengine/RegEngine" in p or "/workflows/" in p or "/attempts/" in p for p in paths)


@pytest.mark.parametrize("mode", ["main", "explicit"])
@pytest.mark.parametrize("newer", ["failure", "pending", "equal_start", "unknown_start", "success_unknown_start"])
def test_single_name_newer_or_unordered_non_success_blocks(env, mode, newer):
    """Success 9 (run 90, 10:00, higher id) against non-success 6 (run 60)."""
    flags, extra, name = _single_name_case(env, mode)
    sha = _head(env)
    status = "in_progress" if newer == "pending" else "completed"
    started = {"equal_start": "2026-12-01T10:00:00Z"}.get(newer, "2026-12-01T11:00:00Z")
    fixture = {
        "check_runs": [
            check(name, sha, id=9),
            check(name, sha, id=6, status=status, conclusion="failure"),
        ],
        **merge(
            _single_name(sha, name, 9, run_id=90, run_started="2026-12-01T10:00:00Z"),
            _single_name(sha, name, 6, run_id=60, run_started=started, job_status=status, job_conclusion="failure"),
        ),
    }
    if newer == "unknown_start":
        del fixture["local"]["runs"]["60"]["run_started_at"]
    elif newer == "success_unknown_start":
        del fixture["local"]["runs"]["90"]["run_started_at"]
    proc, _ = run(env, fixture, *flags, extra_env=extra)
    assert proc.returncode == 1
    assert "id 6" in proc.stderr
    if newer in ("equal_start", "unknown_start", "success_unknown_start"):
        assert "not provably older" in proc.stderr and "passing gate id(s) 9" in proc.stderr


@pytest.mark.parametrize("mode", ["main", "explicit"])
@pytest.mark.parametrize("later", ["failure", "success"])
def test_single_name_attempts_of_one_run_order_by_attempt(env, mode, later):
    """Run 50: check 9 from attempt 1, check 6 from attempt 2 (lower id, later attempt)."""
    flags, extra, name = _single_name_case(env, mode)
    sha = _head(env)
    first = "success" if later == "failure" else "failure"
    fixture = {
        "check_runs": [check(name, sha, id=9, conclusion=first), check(name, sha, id=6, conclusion=later)],
        **merge(
            _single_name(
                sha,
                name,
                9,
                run_id=50,
                run_attempt=2,
                run_started="2026-12-01T11:00:00Z",
                job_attempt_started="2026-12-01T10:00:00Z",
                job_conclusion=first,
            ),
            _single_name(
                sha, name, 6, run_id=50, job_attempt=2, run_started="2026-12-01T11:00:00Z", job_conclusion=later
            ),
        ),
    }
    proc, _ = run(env, fixture, *flags, extra_env=extra)
    if later == "failure":
        assert proc.returncode == 1
        assert "id 6" in proc.stderr
    else:
        assert proc.returncode == 0, proc.stderr


def test_single_name_same_attempt_mixed_outcomes_refuse(env):
    sha = _head(env)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=9), check(STANDALONE, sha, id=6, conclusion="failure")],
        **merge(
            _single_name(sha, STANDALONE, 9, run_id=50),
            _single_name(sha, STANDALONE, 6, run_id=50, job_conclusion="failure"),
        ),
    }
    proc, _ = run(env, fixture)
    assert proc.returncode == 1
    assert "not provably older" in proc.stderr


def test_single_name_agreeing_results_need_no_lookup(env):
    sha = _head(env)
    proc, calls = run(env, {"check_runs": [check(STANDALONE, sha, id=9), check(STANDALONE, sha, id=6)]})
    assert proc.returncode == 0, proc.stderr
    assert not any("actions/" in a for c in calls for a in c)


@pytest.mark.parametrize("mode", ["main", "explicit"])
def test_single_custom_provider_check_still_decides_alone(env, mode):
    flags, extra, name = _single_name_case(env, mode)
    sha = _head(env)
    fixture = {"check_runs": [check(name, sha, id=3, app={"id": 999, "slug": "other-ci"})]}
    proc, calls = run(env, fixture, *flags, extra_env=extra)
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {name} = success" in proc.stdout
    assert not any("actions/" in a for c in calls for a in c)


def test_custom_provider_mixed_outcomes_refuse(env):
    _feature(env)
    sha = _head(env)
    other = {"id": 999, "slug": "other-ci"}
    fixture = {
        "check_runs": [
            check(CUSTOM, sha, id=9, app=other),
            check(CUSTOM, sha, id=6, conclusion="failure", app=other),
        ]
    }
    proc, calls = run(env, fixture, "--allow-non-main", extra_env={"CI_GATE_NAME": CUSTOM})
    assert proc.returncode == 1
    assert "not provably older" in proc.stderr
    assert not any("actions/" in a for c in calls for a in c)


@pytest.mark.parametrize("newer", ["success", "failure"])
def test_explicit_reusable_name_is_ranked_in_the_checkout_repository(env, newer):
    _feature(env)
    sha = _head(env)
    older = "failure" if newer == "success" else "success"
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=9, conclusion=older), check(PREFIXED, sha, id=6, conclusion=newer)],
        **merge(
            _single_name(sha, PREFIXED, 9, run_id=90, run_started="2026-12-01T10:00:00Z", job_conclusion=older),
            _single_name(sha, PREFIXED, 6, run_id=60, run_started="2026-12-01T12:00:00Z", job_conclusion=newer),
        ),
    }
    proc, calls = run(env, fixture, "--allow-non-main", extra_env={"CI_GATE_NAME": PREFIXED})
    assert (proc.returncode == 0) == (newer == "success"), proc.stderr
    assert _requested_names(calls) == [PREFIXED]
    assert not any("regengine/RegEngine" in p for p in _paths(calls))


def test_unreadable_provenance_of_mixed_results_stops(env):
    sha = _head(env)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=9), check(STANDALONE, sha, id=6, conclusion="failure")],
        **_single_name(sha, STANDALONE, 9, run_id=90),
    }
    proc, _ = run(env, fixture)
    assert proc.returncode == 1
    assert "could not read GitHub Actions job 6" in proc.stderr


# --- a successful gate found while walking attempts enters the final ranking
# (review 6274047153, finding 1) --------------------------------------------


def _discovered(sha, *, blocker_started="2026-12-01T10:10:00Z", posted=None, late=None, gate_job=None, jobs_api=None):
    """Gate 5 (run 50, 10:00) is posted unless `posted` replaces it. PR Gate run 60
    (10:20, completed) is found by listing: its attempt 1 passed its own gate 602,
    whose check run appears only on the refresh (`late`). backend-ci.yml run 70
    started `blocker_started` and is still running backend tests."""
    run70 = _pr_gate_run(sha, 70, path=".github/workflows/backend-ci.yml", started=blocker_started)
    if blocker_started is None:
        del run70["run_started_at"]
    gate = gate_job if gate_job is not None else job(sha, 602, attempt=1)
    return {
        "check_runs": [check(PREFIXED, sha, id=5)] if posted is None else posted,
        "late_check_runs": [check(PREFIXED, sha, id=602)] if late is None else late,
        "workflow_runs": {
            "pr-gate.yml": [_pr_gate_run(sha, 60, status="completed", started="2026-12-01T10:20:00Z")],
            "backend-ci.yml": [run70],
        },
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z"),
            provenance(sha, 602, run_id=60, run_started="2026-12-01T10:20:00Z", **(jobs_api or {})),
            {
                "attempt_jobs": {
                    "60/1": [job(sha, 600, AREA_JOB, attempt=1), job(sha, 601, BACKEND_TESTS, attempt=1), gate],
                    "70/1": [job(sha, 700, "Backend tests", attempt=1, status="in_progress")],
                }
            },
        ),
    }


@pytest.mark.parametrize(
    "blocker_started,ok",
    [
        ("2026-12-01T10:10:00Z", True),  # intermediate: between gate 5 and the discovered success
        ("2026-12-01T10:20:00Z", False),  # same start as the discovered success
        ("2026-12-01T10:40:00Z", False),  # truly newer than every success
        (None, False),  # unknown start
    ],
)
def test_discovered_success_against_other_blocking_validation(env, blocker_started, ok):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, _discovered(sha, blocker_started=blocker_started), "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert "GitHub Actions job 602" in proc.stdout
        assert "check run verified in regengine/RegEngine" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "run 70" in proc.stderr
    paths = _paths(calls)
    # Bounded: one refreshed listing for the name, one job lookup.
    assert paths.count(f"repos/regengine/RegEngine/commits/{sha}/check-runs") == 2
    assert paths.count("repos/regengine/RegEngine/actions/jobs/602") == 1


def _bad_gate(sha, case):
    g = job(sha, 602, attempt=1)
    if case == "gate_no_attempt":
        del g["run_attempt"]
    elif case == "gate_other_run":
        g["run_id"] = 99
    elif case == "gate_skipped":
        g["conclusion"] = "skipped"
    return g


@pytest.mark.parametrize(
    "case",
    [
        "no_check",  # the check run never appears
        "other_app",  # a lookalike check from another app
        "check_skipped",  # the check run says skipped
        "job_other_attempt",  # the Actions job is from another attempt
        "job_no_attempt",  # the Actions job names no attempt
        "job_failed",  # the Actions job did not succeed
        "gate_no_attempt",  # the attempt listing gives the gate no run_attempt
        "gate_other_run",  # the attempt listing names another run
        "gate_skipped",  # the gate job was deliberately skipped
        "carried_only",  # the attempt only carried a gate over
    ],
)
def test_unverified_discovered_success_supplies_no_evidence(env, case):
    """Same as the intermediate case above, but run 60's success cannot be verified:
    run 70 (10:10, after gate 5) still blocks."""
    _feature(env)
    sha = _head(env)
    late = {
        "no_check": [],
        "other_app": [check(PREFIXED, sha, id=602, app={"id": 999, "slug": "someone-else"})],
        "check_skipped": [check(PREFIXED, sha, id=602, conclusion="skipped")],
    }.get(case)
    jobs_api = {"job_failed": {"job_conclusion": "failure"}}.get(case)
    gate = _bad_gate(sha, case)
    fixture = _discovered(sha, late=late, gate_job=gate, jobs_api=jobs_api)
    if case == "job_other_attempt":
        fixture["jobs"]["602"]["run_attempt"] = 2
    elif case == "job_no_attempt":
        del fixture["jobs"]["602"]["run_attempt"]
    elif case == "carried_only":
        fixture["workflow_runs"]["pr-gate.yml"][0]["run_attempt"] = 2
        fixture["attempt_jobs"]["60/2"] = [dict(gate, run_attempt=1), job(sha, 610, FRONTEND_JOB, attempt=2)]
        fixture["attempt_jobs"]["60/1"] = [job(sha, 600, AREA_JOB, attempt=1)]  # scope unknown: blocks
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1, proc.stdout
    assert "GitHub Actions job 602" not in proc.stdout
    # check_skipped: the refreshed snapshot also shows 602 as a newer
    # non-success gate, which itself refuses.
    assert "run 70" in proc.stderr or "run 60" in proc.stderr or "id 602" in proc.stderr


@pytest.mark.parametrize(
    "posted_started,ok",
    [
        ("2026-12-01T10:00:00Z", True),  # the posted failure is older than run 60
        ("2026-12-01T10:30:00Z", False),  # the posted failure is newer
    ],
)
def test_discovered_success_after_posted_failure(env, posted_started, ok):
    """Only a failed gate 5 has posted; run 60's success is found by listing."""
    _feature(env)
    sha = _head(env)
    fixture = _discovered(
        sha,
        posted=[check(PREFIXED, sha, id=5, conclusion="failure")],
        blocker_started="2026-12-01T09:00:00Z",
    )
    fixture["jobs"]["5"]["conclusion"] = "failure"
    fixture["runs"]["50"]["run_started_at"] = posted_started
    proc, _ = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert "GitHub Actions job 602" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "id 5" in proc.stderr and "conclusion 'failure'" in proc.stderr


@pytest.mark.parametrize("posted", ["none", "pending"])
def test_discovered_success_when_no_passing_gate_has_posted(env, posted):
    _feature(env)
    sha = _head(env)
    fixture = _discovered(
        sha,
        posted=[] if posted == "none" else [check(PREFIXED, sha, id=5, status="in_progress")],
        blocker_started="2026-12-01T09:00:00Z",
    )
    fixture["jobs"]["5"].update(status="in_progress", conclusion=None)
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 602" in proc.stdout


@pytest.mark.parametrize("identity,ok", [("upstream", True), ("fork", False), ("unknown", False)])
def test_discovered_standalone_success_is_scoped_to_the_checkout_repository(env, identity, ok):
    """backend-ci.yml run 80 (10:20) is listed upstream and passed its own gate 802; its
    check must be posted in the checkout's repository by the same run. PR Gate run 60
    (10:10) is still running backend tests after gate 5 (10:00)."""
    _feature(env)
    sha = _head(env)
    repo = {"fork": "someone/RegEngine-fork"}.get(identity, REPO_NAME)
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        "late_check_runs": [check(STANDALONE, sha, id=802)],
        "workflow_runs": {
            "pr-gate.yml": [_pr_gate_run(sha, 60, started="2026-12-01T10:10:00Z")],
            "backend-ci.yml": [
                _pr_gate_run(
                    sha, 80, status="completed", path=".github/workflows/backend-ci.yml", started="2026-12-01T10:20:00Z"
                )
            ],
        },
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z"),
            {
                "attempt_jobs": {
                    "60/1": [job(sha, 600, BACKEND_TESTS, attempt=1, status="in_progress")],
                    "80/1": [job(sha, 801, "Backend tests", attempt=1), job(sha, 802, STANDALONE, attempt=1)],
                }
            },
            local(sha, 802, run_id=80, repo=repo, run_started="2026-12-01T10:20:00Z"),
        ),
    }
    if identity == "unknown":
        del fixture["local"]["runs"]["80"]["repository"]
    proc, calls = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {STANDALONE} = success" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "run 60" in proc.stderr
    paths = _paths(calls)
    assert "repos/{owner}/{repo}/actions/jobs/802" in paths
    assert "repos/regengine/RegEngine/actions/jobs/802" not in paths


# --- the refreshed snapshot is reconciled with earlier evidence before the
# final ranking ----------------------------------------------------------------


def _reconcile(sha, *, initial_904=None, job_904=None, run_904=None, late_904=None):
    """Standalone gate 7 (run 70, 10:00) passed. PR Gate run 80 (10:30) is found by listing
    and its gate 803 posts by the refresh. Run 90's gate 904 may be posted initially
    (`initial_904`) and shows up in the same refreshed snapshot (`late_904`)."""
    late = [check(PREFIXED, sha, id=803)] + ([late_904] if late_904 else [])
    return {
        "check_runs": [check(STANDALONE, sha, id=7)] + ([initial_904] if initial_904 else []),
        "late_check_runs": late,
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 80, status="completed", started="2026-12-01T10:30:00Z")]},
        **merge(
            local(sha, 7, run_id=70, run_started="2026-12-01T10:00:00Z"),
            provenance(sha, 803, run_id=80, run_started="2026-12-01T10:30:00Z"),
            provenance(sha, 904, run_id=90, **(run_904 or {}), **(job_904 or {})),
            {
                "attempt_jobs": {
                    "80/1": [
                        job(sha, 800, AREA_JOB, attempt=1),
                        job(sha, 801, BACKEND_TESTS, attempt=1),
                        job(sha, 803, attempt=1),
                    ]
                }
            },
        ),
    }


@pytest.mark.parametrize(
    "status,started,ok",
    [
        ("failure", "2026-12-01T10:35:00Z", False),  # newer than the discovered success
        ("pending", "2026-12-01T10:35:00Z", False),
        ("failure", "2026-12-01T10:15:00Z", True),  # older than the discovered success
    ],
)
def test_new_conflicting_gate_in_the_refreshed_snapshot_is_ranked(env, status, started, ok):
    _feature(env)
    sha = _head(env)
    st = "in_progress" if status == "pending" else "completed"
    fixture = _reconcile(
        sha,
        late_904=check(PREFIXED, sha, id=904, status=st, conclusion="failure"),
        run_904={"run_started": started, "run_status": st},
        job_904={"job_status": st, "job_conclusion": "failure"},
    )
    proc, calls = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert "GitHub Actions job 803" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "id 904" in proc.stderr
    assert "appeared on refresh" in proc.stdout
    paths = _paths(calls)
    # One refresh of the reusable name; 904's provenance is read once.
    assert paths.count(f"repos/regengine/RegEngine/commits/{sha}/check-runs") == 2
    assert paths.count("repos/regengine/RegEngine/actions/jobs/904") == 1
    assert paths.count("repos/regengine/RegEngine/actions/runs/90") == 1


@pytest.mark.parametrize("bad", ["wrong_workflow", "fork", "wrong_app", "wrong_sha_job"])
def test_ineligible_gate_in_the_refreshed_snapshot_is_ignored(env, bad):
    _feature(env)
    sha = _head(env)
    app = {"id": 999, "slug": "someone-else"} if bad == "wrong_app" else None
    run_904 = {"run_started": "2026-12-01T10:35:00Z"}
    if bad == "wrong_workflow":
        run_904["path"] = ".github/workflows/other.yml"
    elif bad == "fork":
        run_904["head_repo"] = "someone/RegEngine-fork"
    elif bad == "wrong_sha_job":
        run_904["job_sha"] = "1" * 40
    fixture = _reconcile(
        sha,
        late_904=check(PREFIXED, sha, id=904, conclusion="failure", app=app),
        run_904=run_904,
        job_904={"job_conclusion": "failure"},
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 803" in proc.stdout


@pytest.mark.parametrize(
    "now,job_now,ok",
    [
        ("success", "success", True),  # the snapshot and its Actions job agree
        ("failure", "failure", False),
        ("success", "in_progress", False),  # the job does not confirm the success: keep pending
    ],
)
def test_known_gate_whose_status_changed_on_refresh_is_updated(env, now, job_now, ok):
    """Gate 904 (run 90, 10:35) was pending at first, newer than every success."""
    _feature(env)
    sha = _head(env)
    job_status = "in_progress" if job_now == "in_progress" else "completed"
    fixture = _reconcile(
        sha,
        initial_904=check(PREFIXED, sha, id=904, status="in_progress"),
        late_904=check(PREFIXED, sha, id=904, conclusion=now),
        run_904={"run_started": "2026-12-01T10:35:00Z"},
        job_904={"job_status": job_status, "job_conclusion": job_now},
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    if ok:
        assert proc.returncode == 0, proc.stderr
        assert "(refreshed)" in proc.stdout
    else:
        assert proc.returncode == 1
        assert "id 904" in proc.stderr


def test_known_gate_missing_from_the_refreshed_snapshot_keeps_its_evidence(env):
    _feature(env)
    sha = _head(env)
    fixture = _reconcile(
        sha,
        initial_904=check(PREFIXED, sha, id=904, conclusion="failure"),
        run_904={"run_started": "2026-12-01T10:35:00Z"},
        job_904={"job_conclusion": "failure"},
    )
    fixture["refresh_drops"] = [904]
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "id 904" in proc.stderr


def test_new_gate_in_the_snapshot_walks_its_newer_attempts(env):
    """Gate 904 passed in attempt 1 of run 90 (10:35), but run 90 is re-running backend now."""
    _feature(env)
    sha = _head(env)
    fixture = _reconcile(
        sha,
        late_904=check(PREFIXED, sha, id=904),
        run_904={
            "run_started": "2026-12-01T10:40:00Z",
            "run_attempt": 2,
            "run_status": "in_progress",
            "job_attempt_started": "2026-12-01T10:35:00Z",
            "attempt_jobs": {2: [job(sha, 911, BACKEND_TESTS, attempt=2, status="in_progress")]},
        },
    )
    proc, calls = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 90" in proc.stderr and "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "repos/regengine/RegEngine/actions/runs/90/attempts/2/jobs" in _paths(calls)


# --- a posted gate that was pending is refreshed when a walk finds it passed,
# and a verified success retires its own attempt's stale blocker
# (review 6274480155) ---------------------------------------------------------


def _gate_job_api(sha, job_id, run_id, attempt, *, status="completed", conclusion="success"):
    return {
        "id": job_id,
        "run_id": run_id,
        "run_attempt": attempt,
        "head_sha": sha,
        "name": PREFIXED,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
    }


def _posted_pending(sha, *, first="success", late=None, job52=None):
    """Gate 5 (attempt 1 of PR Gate run 50, 10:00) posted `first`; gate 52 of attempt 2
    (11:00) was posted pending. Walking attempt 2 finds 52 passed; it is the only
    discovered success, and its id was in the first listing."""
    fixture = {
        "check_runs": [
            check(PREFIXED, sha, id=5, conclusion=first),
            check(PREFIXED, sha, id=52, status="in_progress"),
        ],
        "late_check_runs": [check(PREFIXED, sha, id=52)] if late is None else late,
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_attempt=2,
                run_status="completed",
                run_started="2026-12-01T11:00:00Z",
                job_attempt_started="2026-12-01T10:00:00Z",
                job_conclusion=first,
                attempt_jobs={2: [job(sha, 520, BACKEND_TESTS, attempt=2), job(sha, 52, attempt=2)]},
            )
        ),
    }
    fixture["jobs"]["52"] = _gate_job_api(sha, 52, 50, 2, **(job52 or {}))
    return fixture


@pytest.mark.parametrize("first", ["success", "failure"])
def test_posted_pending_gate_that_is_the_only_discovered_success_is_refreshed(env, first):
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, _posted_pending(sha, first=first), "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "GitHub Actions job 52" in proc.stdout
    assert "replaces its earlier status" in proc.stdout
    paths = _paths(calls)
    # One refresh of the reusable name; 52's job: provenance, then verification.
    assert paths.count(f"repos/regengine/RegEngine/commits/{sha}/check-runs") == 2
    assert paths.count("repos/regengine/RegEngine/actions/jobs/52") == 2


@pytest.mark.parametrize("case", ["still_pending", "now_failed", "job_unconfirmed", "other_app"])
def test_posted_pending_gate_without_verified_success_stays_pending(env, case):
    _feature(env)
    sha = _head(env)
    late = {
        "still_pending": [check(PREFIXED, sha, id=52, status="in_progress")],
        "now_failed": [check(PREFIXED, sha, id=52, conclusion="failure")],
        "other_app": [check(PREFIXED, sha, id=52, app={"id": 999, "slug": "someone-else"})],
    }.get(case)
    job52 = {"status": "in_progress"} if case == "job_unconfirmed" else None
    proc, _ = run(env, _posted_pending(sha, late=late, job52=job52), "--allow-non-main")
    assert proc.returncode == 1, proc.stdout
    assert "id 52" in proc.stderr
    assert "replaces its earlier status" not in proc.stdout
    assert "GitHub Actions job 52" not in proc.stdout


def _stale_blocker(sha, case):
    """Gate 5 passed in attempt 1 of PR Gate run 50 (10:00). Attempt 2 (11:00) was still
    running when walked, so it left a blocker. PR Gate run 60 (10:20) is listed and
    passed its own gate 602, whose refresh also shows run 50 attempt 2's gate 52 passed."""
    attempt2 = [job(sha, 520, BACKEND_TESTS, attempt=2)]
    if case != "no_gate_yet":
        attempt2.append(job(sha, 52, attempt=2, status="in_progress"))
    run_attempt, run_started, run_status = 2, "2026-12-01T11:00:00Z", "in_progress"
    attempt_jobs = {2: attempt2}
    if case == "newer_attempt":
        run_attempt, run_started = 3, "2026-12-01T11:30:00Z"
        attempt_jobs[3] = [job(sha, 530, BACKEND_TESTS, attempt=3, status="in_progress")]
    elif case == "completed_failure":
        run_status = "completed"
        attempt_jobs[2] = [attempt2[0], job(sha, 52, attempt=2, conclusion="failure")]
    checks = [check(PREFIXED, sha, id=5)]
    if case == "posted_pending":
        checks.append(check(PREFIXED, sha, id=52, status="in_progress"))
    fixture = {
        "check_runs": checks,
        "late_check_runs": [check(PREFIXED, sha, id=602), check(PREFIXED, sha, id=52)],
        "workflow_runs": {"pr-gate.yml": [_pr_gate_run(sha, 60, status="completed", started="2026-12-01T10:20:00Z")]},
        **merge(
            provenance(
                sha,
                5,
                run_id=50,
                run_attempt=run_attempt,
                run_status=run_status,
                run_started=run_started,
                job_attempt_started="2026-12-01T10:00:00Z",
                attempt_jobs=attempt_jobs,
            ),
            provenance(sha, 602, run_id=60, run_started="2026-12-01T10:20:00Z"),
            {
                "attempt_jobs": {
                    "60/1": [
                        job(sha, 600, AREA_JOB, attempt=1),
                        job(sha, 601, BACKEND_TESTS, attempt=1),
                        job(sha, 602, attempt=1),
                    ]
                }
            },
        ),
    }
    fixture["jobs"]["52"] = _gate_job_api(sha, 52, 50, 2)
    fixture["attempts"]["50/2"] = {
        "id": 50,
        "run_attempt": 2,
        "head_sha": sha,
        "run_started_at": "2026-12-01T11:00:00Z",
    }
    if case == "job_unconfirmed":
        fixture["jobs"]["52"] = _gate_job_api(sha, 52, 50, 2, status="in_progress")
    elif case in ("other_run_equal", "other_run_unknown"):
        run70 = _pr_gate_run(sha, 70, path=".github/workflows/backend-ci.yml", started="2026-12-01T11:00:00Z")
        if case == "other_run_unknown":
            del run70["run_started_at"]
        fixture["workflow_runs"]["backend-ci.yml"] = [run70]
        fixture["attempt_jobs"]["70/1"] = [job(sha, 700, "Backend tests", attempt=1, status="in_progress")]
    return fixture


@pytest.mark.parametrize("case", ["unposted", "posted_pending", "no_gate_yet"])
def test_verified_success_retires_its_own_attempts_stale_blocker(env, case):
    """The refresh is triggered by another discovered gate (602), not by 52 itself."""
    _feature(env)
    sha = _head(env)
    proc, calls = run(env, _stale_blocker(sha, case), "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "attempt 2 of GitHub Actions run 50 was pending" in proc.stdout
    assert "blocker is retired" in proc.stdout
    assert "GitHub Actions job 52" in proc.stdout
    assert _paths(calls).count(f"repos/regengine/RegEngine/commits/{sha}/check-runs") == 2


@pytest.mark.parametrize(
    "case,needle",
    [
        ("job_unconfirmed", "52"),  # the Actions job does not confirm the refreshed success
        ("newer_attempt", "attempt 3 has not cleared backend CI"),  # a newer attempt of run 50
        ("completed_failure", "attempt 2 has not cleared backend CI"),  # a final failure is never retired
        ("other_run_equal", "run 70"),  # another run that started at the same time
        ("other_run_unknown", "run 70"),  # another run whose start is unknown
    ],
)
def test_verified_success_does_not_retire_other_blockers(env, case, needle):
    _feature(env)
    sha = _head(env)
    proc, _ = run(env, _stale_blocker(sha, case), "--allow-non-main")
    assert proc.returncode == 1, proc.stdout
    assert needle in proc.stderr
    if case in ("job_unconfirmed", "newer_attempt", "completed_failure"):
        assert "blocker is retired" not in proc.stdout


# --- the unprefixed gate that PR Gate itself posts: backend scope comes from
# the workflow that produced the run, not from the gate's name (review
# 6275789604) ---------------------------------------------------------------

PR_GATE_PATH = ".github/workflows/pr-gate.yml"
BACKEND_CI_PATH = ".github/workflows/backend-ci.yml"


def _unprefixed_gate_run(sha, attempt2, *, path=PR_GATE_PATH, repo=REPO_NAME, head_repo=REPO_NAME):
    """Unprefixed gate job 6 passed in attempt 1 of run 50, read via {owner}/{repo}; the run completed attempt 2."""
    return {
        "local": provenance(
            sha,
            6,
            run_id=50,
            name=STANDALONE,
            path=path,
            repo=repo,
            head_repo=head_repo,
            run_attempt=2,
            run_status="completed",
            run_started="2026-12-01T11:00:00Z",
            attempt_jobs={2: attempt2},
        )
    }


def _frontend_only_attempt(sha, *carried):
    return [
        *carried,
        job(sha, 300, FRONTEND_JOB, attempt=2),
        job(sha, 301, "PR Gate: Frontend", attempt=2),
        job(sha, 302, "CI Status Gate", attempt=2),
    ]


def test_frontend_only_rerun_keeps_both_gates_of_one_pr_gate_run(env):
    """One PR Gate run posted both gate names in attempt 1; attempt 2 re-ran only frontend jobs."""
    _feature(env)
    sha = _head(env)
    attempt2 = _frontend_only_attempt(sha, job(sha, 5, attempt=1), job(sha, 6, STANDALONE, attempt=1))
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5), check(STANDALONE, sha, id=6)],
        **merge(
            provenance(
                sha,
                5,
                run_attempt=2,
                run_status="completed",
                run_started="2026-12-01T11:00:00Z",
                attempt_jobs={2: attempt2},
            ),
            _unprefixed_gate_run(sha, attempt2),
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert "has not cleared backend CI" not in proc.stderr


def test_frontend_only_rerun_keeps_the_unprefixed_gate_of_a_pr_gate_run(env):
    """The unprefixed gate alone: the other jobs of a PR Gate run are not backend work."""
    _feature(env)
    sha = _head(env)
    fixture = {
        "check_runs": [check(STANDALONE, sha, id=6)],
        **_unprefixed_gate_run(sha, _frontend_only_attempt(sha, job(sha, 6, STANDALONE, attempt=1))),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr
    assert f"ci gate:   {STANDALONE} = success" in proc.stdout


@pytest.mark.parametrize("status,conclusion", [("in_progress", None), ("completed", "failure")])
def test_backend_rerun_of_a_pr_gate_run_blocks_under_the_unprefixed_gate(env, status, conclusion):
    """Attempt 2 carried the unprefixed gate but re-ran backend jobs of its own."""
    _feature(env)
    sha = _head(env)
    attempt2 = [
        job(sha, 6, STANDALONE, attempt=1),
        job(sha, 201, BACKEND_TESTS, attempt=2, status=status, conclusion=conclusion),
    ]
    fixture = {"check_runs": [check(STANDALONE, sha, id=6)], **_unprefixed_gate_run(sha, attempt2)}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "re-runs backend jobs" in proc.stderr


@pytest.mark.parametrize(
    "case",
    [
        "backend_ci",  # backend-ci.yml: every job of the run is backend work
        "other_workflow",  # a workflow the script does not know
        "no_path",  # the run does not name its workflow
        "fork_run",  # pr-gate.yml, but a run of another repository
        "fork_head",  # pr-gate.yml of this repository, on a fork's branch
    ],
)
def test_any_rerun_job_still_blocks_outside_a_trusted_pr_gate_run(env, case):
    """Only a pr-gate.yml run of this repository narrows what counts as backend work."""
    _feature(env)
    sha = _head(env)
    kwargs = {
        "backend_ci": {"path": BACKEND_CI_PATH},
        "other_workflow": {"path": ".github/workflows/nightly.yml"},
        "no_path": {},
        "fork_run": {"repo": "someone/RegEngine-fork"},
        "fork_head": {"head_repo": "someone/RegEngine-fork"},
    }[case]
    attempt2 = [job(sha, 6, STANDALONE, attempt=1), job(sha, 300, "Lint", attempt=2)]
    fixture = {"check_runs": [check(STANDALONE, sha, id=6)], **_unprefixed_gate_run(sha, attempt2, **kwargs)}
    if case == "no_path":
        del fixture["local"]["runs"]["50"]["path"]
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr


@pytest.mark.parametrize("rerun", ["frontend_only", "backend"])
def test_unprefixed_pr_gate_gate_that_appears_on_refresh_is_scoped_by_its_workflow(env, rerun):
    """backend-ci.yml run 80 (10:20) passed its own gate 802, which triggers the refresh. The
    refreshed listing also shows unprefixed gate 906 from attempt 1 of PR Gate run 90 (10:40),
    which has completed attempt 2."""
    _feature(env)
    sha = _head(env)
    carried = job(sha, 906, STANDALONE, attempt=1)
    attempt2 = (
        _frontend_only_attempt(sha, carried)
        if rerun == "frontend_only"
        else [carried, job(sha, 907, BACKEND_TESTS, attempt=2, conclusion="failure")]
    )
    fixture = {
        "check_runs": [check(PREFIXED, sha, id=5)],
        "late_check_runs": [check(STANDALONE, sha, id=802), check(STANDALONE, sha, id=906)],
        "workflow_runs": {
            "backend-ci.yml": [
                _pr_gate_run(sha, 80, status="completed", path=BACKEND_CI_PATH, started="2026-12-01T10:20:00Z")
            ]
        },
        **merge(
            provenance(sha, 5, run_id=50, run_started="2026-12-01T10:00:00Z"),
            {
                "attempt_jobs": {
                    "80/1": [job(sha, 801, "Backend tests", attempt=1), job(sha, 802, STANDALONE, attempt=1)]
                }
            },
            local(sha, 802, run_id=80, run_started="2026-12-01T10:20:00Z"),
            {
                "local": provenance(
                    sha,
                    906,
                    run_id=90,
                    name=STANDALONE,
                    run_attempt=2,
                    run_status="completed",
                    run_started="2026-12-01T10:40:00Z",
                    job_attempt_started="2026-12-01T10:30:00Z",
                    attempt_jobs={2: attempt2},
                )
            },
        ),
    }
    proc, _ = run(env, fixture, "--allow-non-main")
    assert "check run 906 (GitHub Actions run 90, attempt 1) appeared on refresh" in proc.stdout
    if rerun == "frontend_only":
        assert proc.returncode == 0, proc.stderr
    else:
        assert proc.returncode == 1
        assert "run 90" in proc.stderr and "re-runs backend jobs" in proc.stderr


# --- what GitHub really lists for a partial re-run -------------------------
#
# pr-gate.yml run 48664400895 of regengine/RegEngine, read on 2026-12-12:
# attempt 1 failed two jobs and "Re-run failed jobs" made attempt 2. Rows are
# (id, name, conclusion, started_at, completed_at, created_at) of every job
# in each attempt's listing; every job of attempt 2 reports run_attempt 2.
# 18 of its 21 jobs were not re-run: new ids, but the times of attempt 1.

REAL_ATTEMPT_STARTED = {1: "2026-12-10T22:38:25Z", 2: "2026-12-10T23:00:40Z"}
REAL_ATTEMPT_1 = [
    (
        149573524959,
        "PR Gate: Area Detection",
        "success",
        "2026-12-10T22:38:27Z",
        "2026-12-10T22:38:35Z",
        "2026-12-10T22:38:26Z",
    ),
    (
        149573525387,
        "PR Gate: Secrets",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:42:12Z",
        "2026-12-10T22:38:26Z",
    ),
    (
        149573525408,
        "PR Gate: Path Detection",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:38:35Z",
        "2026-12-10T22:38:26Z",
    ),
    (
        149573525513,
        "PR Gate: Backend",
        "failure",
        "2026-12-10T22:38:27Z",
        "2026-12-10T22:58:50Z",
        "2026-12-10T22:38:26Z",
    ),
    (
        149573525556,
        "PR Gate: Security Workflows",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:42:48Z",
        "2026-12-10T22:38:26Z",
    ),
    (
        149573525586,
        "PR Gate: Workflow Contract",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:38:41Z",
        "2026-12-10T22:38:26Z",
    ),
    (149573525631, "PR Gate: Docs", "success", "2026-12-10T22:38:27Z", "2026-12-10T22:38:35Z", "2026-12-10T22:38:26Z"),
    (
        149573623602,
        "PR Gate: Frontend",
        "success",
        "2026-12-10T22:38:37Z",
        "2026-12-10T22:38:40Z",
        "2026-12-10T22:38:35Z",
    ),
    (149573625581, "Frontend CI", "skipped", "2026-12-10T22:38:35Z", "2026-12-10T22:38:35Z", "2026-12-10T22:38:35Z"),
    (149573626178, "PR Size Check", "success", "2026-12-10T22:38:42Z", "2026-12-10T22:38:50Z", "2026-12-10T22:38:35Z"),
    (149573626346, "Source Hygiene", "success", "2026-12-10T22:38:42Z", "2026-12-10T22:38:48Z", "2026-12-10T22:38:35Z"),
    (
        149573626351,
        "Copy Lint — ban A-F grade/verdict UIs in /tools",
        "success",
        "2026-12-10T22:39:01Z",
        "2026-12-10T22:39:05Z",
        "2026-12-10T22:38:35Z",
    ),
    (
        149573626418,
        "Supabase Query Patterns",
        "success",
        "2026-12-10T22:39:22Z",
        "2026-12-10T22:39:33Z",
        "2026-12-10T22:38:35Z",
    ),
    (
        149573626435,
        "Commit Message Check",
        "success",
        "2026-12-10T22:39:35Z",
        "2026-12-10T22:39:44Z",
        "2026-12-10T22:38:35Z",
    ),
    (149573626465, "Auto-Label PR", "success", "2026-12-10T22:39:47Z", "2026-12-10T22:39:58Z", "2026-12-10T22:38:35Z"),
    (
        149573626548,
        "SQL Injection Defense",
        "success",
        "2026-12-10T22:40:38Z",
        "2026-12-10T22:40:45Z",
        "2026-12-10T22:38:35Z",
    ),
    (149573626550, "React Patterns", "success", "2026-12-10T22:39:50Z", "2026-12-10T22:39:59Z", "2026-12-10T22:38:35Z"),
    (
        149573626600,
        "Audit Trail Protection",
        "success",
        "2026-12-10T22:38:58Z",
        "2026-12-10T22:39:07Z",
        "2026-12-10T22:38:35Z",
    ),
    (
        149573626636,
        "Tenant Isolation Check",
        "success",
        "2026-12-10T22:39:23Z",
        "2026-12-10T22:39:32Z",
        "2026-12-10T22:38:35Z",
    ),
    (
        149573626666,
        "PR Gate: Jev Evidence",
        "success",
        "2026-12-10T22:39:59Z",
        "2026-12-10T22:40:06Z",
        "2026-12-10T22:38:35Z",
    ),
    (149585635312, "CI Status Gate", "failure", "2026-12-10T22:58:52Z", "2026-12-10T22:58:55Z", "2026-12-10T22:58:50Z"),
]
REAL_ATTEMPT_2 = [
    (
        149586719947,
        "PR Gate: Backend",
        "failure",
        "2026-12-10T23:00:44Z",
        "2026-12-10T23:02:08Z",
        "2026-12-10T23:00:43Z",
    ),
    (149586723058, "PR Gate: Docs", "success", "2026-12-10T22:38:27Z", "2026-12-10T22:38:35Z", "2026-12-10T23:00:43Z"),
    (
        149586723631,
        "PR Gate: Secrets",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:42:12Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586724309,
        "Audit Trail Protection",
        "success",
        "2026-12-10T22:38:58Z",
        "2026-12-10T22:39:07Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586724469,
        "PR Gate: Workflow Contract",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:38:41Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586724877,
        "SQL Injection Defense",
        "success",
        "2026-12-10T22:40:38Z",
        "2026-12-10T22:40:45Z",
        "2026-12-10T23:00:43Z",
    ),
    (149586724929, "Frontend CI", "skipped", "2026-12-10T23:00:43Z", "2026-12-10T23:00:42Z", "2026-12-10T23:00:43Z"),
    (149586724930, "React Patterns", "success", "2026-12-10T22:39:50Z", "2026-12-10T22:39:59Z", "2026-12-10T23:00:43Z"),
    (149586724931, "Auto-Label PR", "success", "2026-12-10T22:39:47Z", "2026-12-10T22:39:58Z", "2026-12-10T23:00:43Z"),
    (149586725034, "PR Size Check", "success", "2026-12-10T22:38:42Z", "2026-12-10T22:38:50Z", "2026-12-10T23:00:43Z"),
    (
        149586725090,
        "Supabase Query Patterns",
        "success",
        "2026-12-10T22:39:22Z",
        "2026-12-10T22:39:33Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586725091,
        "Copy Lint — ban A-F grade/verdict UIs in /tools",
        "success",
        "2026-12-10T22:39:01Z",
        "2026-12-10T22:39:05Z",
        "2026-12-10T23:00:43Z",
    ),
    (149586725164, "Source Hygiene", "success", "2026-12-10T22:38:42Z", "2026-12-10T22:38:48Z", "2026-12-10T23:00:43Z"),
    (
        149586725305,
        "PR Gate: Jev Evidence",
        "success",
        "2026-12-10T22:39:59Z",
        "2026-12-10T22:40:06Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586725324,
        "Tenant Isolation Check",
        "success",
        "2026-12-10T22:39:23Z",
        "2026-12-10T22:39:32Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586725396,
        "PR Gate: Path Detection",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:38:35Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586725708,
        "PR Gate: Frontend",
        "success",
        "2026-12-10T22:38:37Z",
        "2026-12-10T22:38:40Z",
        "2026-12-10T23:00:43Z",
    ),
    (
        149586794871,
        "PR Gate: Area Detection",
        "success",
        "2026-12-10T22:38:27Z",
        "2026-12-10T22:38:35Z",
        "2026-12-10T23:00:50Z",
    ),
    (
        149586800607,
        "PR Gate: Security Workflows",
        "success",
        "2026-12-10T22:38:28Z",
        "2026-12-10T22:42:48Z",
        "2026-12-10T23:00:51Z",
    ),
    (
        149586810163,
        "Commit Message Check",
        "success",
        "2026-12-10T22:39:35Z",
        "2026-12-10T22:39:44Z",
        "2026-12-10T23:00:51Z",
    ),
    (149587565628, "CI Status Gate", "failure", "2026-12-10T23:02:11Z", "2026-12-10T23:02:13Z", "2026-12-10T23:02:09Z"),
]
REAL_CARRIED = "PR Gate: Workflow Contract"  # carried over into attempt 2
REAL_RERUN = "PR Gate: Backend"  # failed, and re-run by attempt 2


def _real_jobs(sha, rows, attempt, rename):
    return [
        {
            "id": i,
            "name": rename.get(name, name),
            "head_sha": sha,
            "run_id": 60,
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": conclusion,
            "started_at": started,
            "completed_at": completed,
            "created_at": created,
        }
        for i, name, conclusion, started, completed, created in rows
    ]


def _real_rerun(sha, rename):
    """The real run as PR Gate run 60, with jobs renamed to play a gate or a backend job."""
    a1 = _real_jobs(sha, REAL_ATTEMPT_1, 1, rename)
    a2 = _real_jobs(sha, REAL_ATTEMPT_2, 2, rename)
    run60 = _pr_gate_run(sha, 60, attempt=2, status="completed", started=REAL_ATTEMPT_STARTED[2])
    gates = [j for j in a1 + a2 if j["name"] == PREFIXED]
    return {
        "as_listed": True,
        "check_runs": [check(PREFIXED, sha, id=j["id"], conclusion=j["conclusion"]) for j in gates],
        "workflow_runs": {"pr-gate.yml": [run60]},
        "runs": {"60": dict(run60, event="pull_request")},
        "jobs": {str(j["id"]): j for j in gates},
        "attempts": {"60/1": {"id": 60, "run_attempt": 1, "head_sha": sha, "run_started_at": REAL_ATTEMPT_STARTED[1]}},
        "attempt_jobs": {"60/1": a1, "60/2": a2},
    }


def test_real_listing_reports_every_job_under_the_new_attempt():
    """The premise the script once relied on, that a carried job keeps its attempt number, does not hold."""
    before = {name: (started, completed) for _, name, _, started, completed, _ in REAL_ATTEMPT_1}
    carried = [r for r in REAL_ATTEMPT_2 if r[2] != "skipped" and r[3] < REAL_ATTEMPT_STARTED[2]]
    assert len(REAL_ATTEMPT_2) == len(REAL_ATTEMPT_1) == 21 and len(carried) == 18
    assert all(before[name] == (started, completed) for _, name, _, started, completed, _ in carried)
    assert {r[0] for r in REAL_ATTEMPT_1}.isdisjoint(r[0] for r in REAL_ATTEMPT_2)
    assert all(created >= REAL_ATTEMPT_STARTED[2] for *_, created in REAL_ATTEMPT_2)
    skipped = [r for r in REAL_ATTEMPT_2 if r[2] == "skipped"]
    assert skipped and all(r[3] >= REAL_ATTEMPT_STARTED[2] for r in skipped)


@pytest.mark.parametrize("backend_rerun", [False, True])
def test_real_partial_rerun_is_read_by_start_times(env, backend_rerun):
    """The carried job plays the reusable gate. Attempt 2 carried it over; whether that
    clears the deploy depends on whether the job attempt 2 re-ran is backend work."""
    _feature(env)
    sha = _head(env)
    rename = {REAL_CARRIED: PREFIXED}
    if backend_rerun:
        rename[REAL_RERUN] = BACKEND_TESTS
    proc, _ = run(env, _real_rerun(sha, rename), "--allow-non-main")
    if backend_rerun:
        assert proc.returncode == 1
        assert "newer attempt 2 has not cleared backend CI" in proc.stderr
        assert "re-runs backend jobs" in proc.stderr
    else:
        assert proc.returncode == 0, proc.stderr
        assert f"ci gate:   {PREFIXED} = success" in proc.stdout


def test_real_partial_rerun_without_a_gate_has_unknown_scope(env):
    """As listed: attempt 2 re-ran the aggregate but not detection, and no backend gate exists."""
    _feature(env)
    sha = _head(env)
    fixture = _real_rerun(sha, {})
    fixture["check_runs"] = [check(STANDALONE, sha, id=7)]
    fixture = {**fixture, **merge(fixture, local(sha, 7, run_id=70, run_started="2026-12-10T22:00:00Z"))}
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "run 60" in proc.stderr and "attempt 2 has not cleared backend CI" in proc.stderr
    assert "its backend scope is unknown" in proc.stderr


def test_skipped_backend_job_of_a_selective_rerun_is_not_backend_work(env):
    """GitHub lists a skipped job with fresh times in every attempt; it shows no work."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(
        sha,
        {
            2: [
                job(sha, 5, attempt=1),
                job(sha, 210, "Backend CI / Optional check", attempt=2, conclusion="skipped"),
                job(sha, 300, FRONTEND_JOB, attempt=2),
            ]
        },
        run_status="completed",
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("mode", ["main", "explicit"])
def test_single_name_copy_of_an_old_success_does_not_outrank_a_newer_failure(env, mode):
    """Run 70 passed (check 7, 10:00). Run 80 failed later (check 8, 10:30). A re-run of
    another job of run 70 at 11:00 then lists a copy of check 7 under attempt 2."""
    flags, extra, name = _single_name_case(env, mode)
    sha = _head(env)
    copy = copy_id(7, 2)
    fixture = {
        "as_listed": True,
        "check_runs": [check(name, sha, id=7), check(name, sha, id=8, conclusion="failure"), check(name, sha, id=copy)],
        **merge(
            _single_name(
                sha,
                name,
                7,
                run_id=70,
                run_attempt=2,
                run_started="2026-12-01T11:00:00Z",
                job_attempt_started="2026-12-01T10:00:00Z",
            ),
            _single_name(sha, name, 8, run_id=80, run_started="2026-12-01T10:30:00Z", job_conclusion="failure"),
        ),
    }
    jobs = fixture["local"]["jobs"]
    jobs["7"]["started_at"] = "2026-12-01T10:20:00Z"
    jobs[str(copy)] = dict(jobs["7"], id=copy, run_attempt=2)
    proc, _ = run(env, fixture, *flags, extra_env=extra)
    assert proc.returncode == 1
    assert "id 8" in proc.stderr


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_unfinished_job_with_an_old_start_is_the_attempts_own(env, status):
    """Only a job that completed before the attempt began was carried over."""
    _feature(env)
    sha = _head(env)
    fixture = _rerun_fixture(sha, {2: [job(sha, 5, attempt=1)]})
    fixture = as_github(fixture)
    fixture["as_listed"] = True
    fixture["attempt_jobs"]["50/2"].append(
        dict(job(sha, 201, BACKEND_TESTS, attempt=2, status=status, started="2026-12-01T10:05:00Z"), completed_at=None)
    )
    proc, _ = run(env, fixture, "--allow-non-main")
    assert proc.returncode == 1
    assert "newer attempt 2 has not cleared backend CI" in proc.stderr
    assert "re-runs backend jobs" in proc.stderr
