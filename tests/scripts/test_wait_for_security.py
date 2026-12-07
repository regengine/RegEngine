import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ci/wait_for_security.py"
spec = importlib.util.spec_from_file_location("wait_for_security", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
SHA = "a" * 40


def run(run_id=1, **values):
    return {"id": run_id, "head_sha": SHA, "event": "pull_request",
            "status": "completed", "conclusion": "success", **values}


def test_missing_wrong_sha_and_wrong_event_never_pass():
    assert module.latest_result([], SHA, "pull_request") == "pending"
    assert module.latest_result([run(head_sha="b" * 40)], SHA, "pull_request") == "pending"
    assert module.latest_result([run(event="push")], SHA, "pull_request") == "pending"


def test_newer_pending_or_failed_run_overrides_old_success():
    assert module.latest_result([run(), run(2, status="in_progress")], SHA, "pull_request") == "pending"
    for verdict in ("failure", "skipped", "cancelled", "neutral", "timed_out", None):
        assert module.latest_result([run(), run(2, conclusion=verdict)], SHA, "pull_request") == "failure"


def test_latest_success_is_required():
    assert module.latest_result([run(2), run(1, conclusion="failure")], SHA, "pull_request") == "success"
