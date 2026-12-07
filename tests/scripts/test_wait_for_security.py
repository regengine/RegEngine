import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ci/wait_for_security.py"
spec = importlib.util.spec_from_file_location("wait_for_security", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
SHA = "a" * 40


def run(run_id=1, **values):
    created = datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(seconds=run_id)
    return {"id": run_id, "head_sha": SHA, "event": "pull_request",
            "status": "completed", "conclusion": "success",
            "created_at": created.isoformat(), "run_started_at": created.isoformat(), **values}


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


def test_failed_retry_of_older_run_overrides_newer_run_success():
    retry = run(10, run_attempt=2, run_started_at="2026-12-01T00:00:30Z", conclusion="failure")
    assert module.latest_result([run(11), retry], SHA, "pull_request") == "failure"


def test_queued_retry_cannot_be_hidden_by_another_run_success():
    retry = run(10, run_attempt=2, status="queued", run_started_at=None)
    assert module.latest_result([run(11), retry], SHA, "pull_request") == "pending"


def test_unknown_attempt_time_cannot_prove_latest_success():
    assert module.latest_result([run(10, run_started_at=None), run(11)], SHA, "pull_request") == "pending"


def test_older_completed_retry_does_not_override_later_success():
    retry = run(10, run_attempt=2, run_started_at="2026-12-01T00:00:15Z", conclusion="failure")
    assert module.latest_result([retry, run(20)], SHA, "pull_request") == "success"


def test_tied_attempt_times_never_hide_a_failure():
    assert module.latest_result([
        run(10, conclusion="failure"), run(11, run_started_at="2026-12-01T00:00:10Z"),
    ], SHA, "pull_request") == "failure"
