"""QA gate invariants for the suites wired into blocking CI by #3248.

The Backend CI Status Gate only proves what its pytest argv actually runs. A
strict xfail exits 0, an importorskip exits 0, and a directory with no
test_*.py files collects nothing, so each of those silently passes the gate
while proving nothing. These tests pin the argv shape so a future edit cannot
reintroduce that coverage theater without turning the gate red.

Pure stdlib and offline: safe for the repo-root offline step.
"""

from __future__ import annotations

import ast
import itertools
import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "backend-ci.yml"
PR_GATE = REPO_ROOT / ".github" / "workflows" / "pr-gate.yml"

DISCLOSURE_TEST = "tests/qa_sweep_20261002/test_portal_export_disclosure.py"

# Modules in the blocking contract step that must fail collection, never
# skip, when fastapi or httpx is missing (SSRF and compliance coverage).
NO_SKIP_MODULES = [
    "tests/ingestion/test_ingest_url.py",
    "tests/compliance/test_api_endpoints.py",
    "tests/compliance/test_validate_rules_engine_golden.py",
]


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _argv_lines(text: str) -> list[str]:
    """Lines that are pytest argv entries (not comments or shell)."""
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("tests/") and not line.strip().startswith("#")
    ]


def test_be011_disclosure_stays_out_of_blocking_argv_while_xfailed():
    """BE-011 is a strict xfail, so the gate must not claim to run it.

    While the test carries an xfail marker (the redacted FDA CSV still
    embeds the portal link token), the blocking argv must ignore the file:
    an expected failure exits 0 and proves nothing. Once the export is
    fixed and the marker is removed, this test requires the --ignore to go
    away too, so the live assertion rejoins the gate.
    """
    tree = ast.parse(
        (REPO_ROOT / DISCLOSURE_TEST).read_text(encoding="utf-8"),
        filename=DISCLOSURE_TEST,
    )
    has_xfail = any(isinstance(node, ast.Attribute) and node.attr == "xfail" for node in ast.walk(tree))
    ignored = f"--ignore={DISCLOSURE_TEST}" in _workflow_text()
    if has_xfail:
        assert ignored, (
            f"{DISCLOSURE_TEST} is still xfail-marked but is no longer "
            "excluded from the blocking argv: the gate would exit 0 over "
            "an expected failure"
        )
    else:
        assert not ignored, (
            f"{DISCLOSURE_TEST} no longer xfails, so the blocking argv must "
            "run it: drop the --ignore from backend-ci.yml"
        )


def test_audit_dir_matches_argv_membership():
    """tests/audit must be gated if and only if it holds real tests."""
    has_tests = any((REPO_ROOT / "tests" / "audit").glob("test_*.py"))
    argv_hit = any(line in {"tests/audit", "tests/audit \\"} for line in _argv_lines(_workflow_text()))
    if has_tests:
        assert argv_hit, "tests/audit now holds test_*.py files but is missing from the blocking argv"
    else:
        assert not argv_hit, (
            "tests/audit holds no test_*.py files, so pytest collects "
            "nothing there: remove it from the blocking argv instead of "
            "letting the gate comment claim it is asserted"
        )


def test_gated_modules_cannot_silently_skip_imports():
    """No importorskip in modules the blocking gate relies on."""
    offenders = []
    for relative in NO_SKIP_MODULES:
        tree = ast.parse(
            (REPO_ROOT / relative).read_text(encoding="utf-8"),
            filename=relative,
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "importorskip":
                    offenders.append(f"{relative}:{node.lineno}")
    assert not offenders, (
        "importorskip in blocking-gate modules exits 0 without running the "
        "SSRF/compliance assertions; fail collection instead:\n" + "\n".join(offenders)
    )


def test_backend_ci_triggers_on_published_spec_changes():
    """The OpenAPI contract gate must run when the spec it reads changes.

    Pushes run backend-ci.yml through its own `push: paths:`. Pull requests
    and merge groups run it through PR Gate, which calls it when a path in
    its BACKEND_PATHS list changed. scripts/check_workflow_inventory.py
    keeps the two lists equal; this pins the spec in both.
    """
    assert "      - 'frontend/src/lib/public-openapi.ts'" in _workflow_text(), (
        "backend-ci.yml must list frontend/src/lib/public-openapi.ts in its "
        "push paths, or a spec-only merge never runs the contract test that "
        "compares it"
    )
    gate = (REPO_ROOT / ".github" / "workflows" / "pr-gate.yml").read_text(encoding="utf-8")
    assert '"frontend/src/lib/public-openapi.ts"' in gate, (
        "PR Gate's BACKEND_PATHS must list frontend/src/lib/public-openapi.ts, "
        "or a spec-only pull request never runs Backend CI"
    )


# --- "Backend CI Status Gate" on a pull request head --------------------------
#
# scripts/railway/deploy_prod.sh reads the check named "Backend CI Status Gate"
# on a commit and takes the newest one. Backend CI runs inside PR Gate for pull
# requests, where its own gate posts as "Backend CI / Backend CI Status Gate",
# so PR Gate's `backend-status-gate` job repeats the result under the bare name.

GATE_JOB = "backend-status-gate"
GATE_JOB_NAME = (
    """    name: "${{ (needs.detect.result == 'success' && needs.detect.outputs.backend == 'false')"""
    """ && 'Backend CI not needed' || 'Backend CI Status Gate' }}\""""
)
GATE_JOB_IF = (
    "    if: always() && !cancelled() && !(needs.detect.result == 'success' && needs.detect.outputs.backend == 'false')"
)
GATE_CALL = "uses: ./.github/workflows/backend-ci.yml"

_RESULTS = ("success", "failure", "cancelled", "skipped", "")
_CHANGED = ("true", "false", "", "TRUE", "maybe")
_GATES = ("success", "failure", "", "Success", "skipped")


def _job_block(text: str, job_id: str) -> str:
    """The lines of one job in a workflow file, or "" when it has no such job."""
    match = re.search(rf"^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:[ \t]*$|\Z)", text, re.S | re.M)
    return match.group(1) if match else ""


def _run_script(block: str) -> str:
    """The one `run: |` script of a job block, without its indentation."""
    lines = block.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "run: |"]
    assert len(starts) == 1, f"expected one `run: |` step, found {len(starts)}"
    indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip()) + 2
    script: list[str] = []
    for line in lines[starts[0] + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        script.append(line[indent:])
    return "\n".join(script).strip() + "\n"


def _verdicts(script: str) -> dict[tuple[str, str, str, str], bool]:
    """Run a gate script for every combination of its four inputs.

    One bash process runs them all; each combination gets its own subshell
    with `set -e`, which is how the runner executes a `run:` step.
    """
    bash = shutil.which("bash")
    assert bash, "bash is needed to run the gate scripts"
    combos = list(itertools.product(_RESULTS, _CHANGED, _RESULTS, _GATES))
    driver = (
        "check() (\nset -e\n" + script + ")\n"
        "while IFS='|' read -r DETECT CHANGED CALL GATE _; do\n"
        "  export DETECT CHANGED CALL GATE\n"
        "  if check >/dev/null 2>&1; then echo pass; else echo fail; fi\n"
        "done\n"
    )
    stdin = "".join("|".join(combo) + "|end\n" for combo in combos)
    proc = subprocess.run([bash, "-c", driver], input=stdin, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    results = proc.stdout.split()
    assert len(results) == len(combos), f"{len(results)} results for {len(combos)} combinations"
    return {combo: result == "pass" for combo, result in zip(combos, results)}


def _pr_gate_text() -> str:
    """pr-gate.yml, after checking that it still calls Backend CI.

    The two tests below are about that call. If PR Gate stops calling
    backend-ci.yml, remove the `backend-status-gate` job and these tests in
    the same change, instead of letting them pass without checking anything.
    """
    gate = PR_GATE.read_text(encoding="utf-8")
    assert GATE_CALL in gate, (
        f"pr-gate.yml no longer calls backend-ci.yml; remove the `{GATE_JOB}` job and its tests in the same change"
    )
    return gate


def test_pr_gate_reposts_the_backend_gate_under_its_bare_name():
    """A pull request head must carry "Backend CI Status Gate" when Backend CI ran.

    The job's name is an expression on purpose. A skipped job still posts a
    check, and under a fixed name that skipped check would be the newest
    "Backend CI Status Gate" on the commit, which deploy_prod.sh would read
    as "not success". GitHub works out a job name only when the job starts, so
    a job that never starts is listed under the expression's own text and
    posts nothing under the gate's name.

    The condition leaves the job out in two cases only: area detection
    succeeded and found no backend path, or the run was cancelled. In every
    other state, a failed or timed-out detection included, it runs under the
    gate's name. `!cancelled()` stays: a job that runs after a cancel keeps
    the run that replaced it pending until that job has finished.
    """
    gate = _pr_gate_text()
    block = _job_block(gate, GATE_JOB)
    assert block, (
        f"pr-gate.yml calls backend-ci.yml but has no `{GATE_JOB}` job, so a pull "
        'request head gets no "Backend CI Status Gate" check and '
        "deploy_prod.sh --allow-non-main cannot see a failed backend run on it"
    )
    lines = block.splitlines()
    assert GATE_JOB_NAME in lines, (
        f"`{GATE_JOB}` must keep its name expression exactly: a fixed name makes "
        "a skipped run post a skipped check under the gate's name"
    )
    assert GATE_JOB_IF in lines, (
        f"`{GATE_JOB}` must run unless detection succeeded with backend=false or "
        "the run was cancelled: a failed detection has to post a failure under "
        "the gate's name, and a job that runs after a cancel holds up the next run"
    )
    assert "    needs: [detect, backend-ci]" in lines, (
        f"`{GATE_JOB}` must read detection and the call directly, not wait behind another job"
    )
    needs = [line for line in _job_block(gate, "ci-status-gate").splitlines() if line.startswith("    needs:")]
    assert needs and GATE_JOB not in needs[0], (
        f"`{GATE_JOB}` is not a merge requirement; keep it out of CI Status Gate's needs"
    )


def test_backend_status_gate_passes_only_on_a_real_backend_pass():
    """The repeated gate passes exactly when Backend CI ran and its gate passed.

    "PR Gate: Backend" also passes when no backend path changed. The repeated
    gate must not: its pass is deploy evidence. So over every combination of
    detection result, `backend=` value, call result and `gate` output, it
    passes exactly where "PR Gate: Backend" passes for a change that touched
    backend paths.
    """
    gate = _pr_gate_text()
    repeated = _verdicts(_run_script(_job_block(gate, GATE_JOB)))
    required = _verdicts(_run_script(_job_block(gate, "backend")))
    passing = sorted(combo for combo, ok in repeated.items() if ok)
    assert passing == [
        ("success", "true", "skipped", "success"),
        ("success", "true", "success", "success"),
    ], f"unexpected passing combinations: {passing}"
    for combo, ok in repeated.items():
        assert ok == (required[combo] and combo[1] == "true"), (
            f'`{GATE_JOB}` and "PR Gate: Backend" disagree for detect/changed/call/gate = {combo}'
        )
    assert sum(required.values()) == 27, "the required gate's own pass set changed"
