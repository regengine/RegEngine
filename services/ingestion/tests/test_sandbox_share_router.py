"""Regression tests for sandbox share endpoint error-handling paths.

Context: services/ingestion/app/sandbox/router.py previously used
`logging.getLogger("sandbox")` but called `logger.error("key", error=str(e))`
with kwargs that the stdlib Logger rejects. That meant every DB failure in
the /share POST or GET path raised TypeError from inside the except block,
masking the intended 503 with a 500.

These tests force the DB path to raise and assert we actually return 503.
Filed under #1342 test-coverage sweep / PR #1562.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

pytest.importorskip("fastapi")

import shared.database as shared_db

# #3825: the persisted share endpoints moved out of sandbox/router.py into
# their own module, under their own router owner.
from app.sandbox.share_router import router as sandbox_router


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(sandbox_router)
    return TestClient(app)


@pytest.fixture()
def exploding_db(monkeypatch: pytest.MonkeyPatch):
    """Replace shared.database.get_db with a contextmanager that raises."""

    @contextmanager
    def _boom():
        raise RuntimeError("db is down")
        yield  # pragma: no cover

    monkeypatch.setattr(shared_db, "get_db", _boom)
    return _boom


def _share_payload() -> dict:
    return {
        "csv": "cte_type,traceability_lot_code\nshipping,TLC-1\n",
        "result": {
            "total_events": 1,
            "compliant_events": 1,
            "non_compliant_events": 0,
            "total_kde_errors": 0,
            "total_rule_failures": 0,
            "submission_blocked": False,
            "blocking_reasons": [],
            "events": [],
        },
    }


def test_share_post_returns_503_when_db_fails(client: TestClient, exploding_db) -> None:
    resp = client.post("/api/v1/sandbox/share", json=_share_payload())
    assert resp.status_code == 503
    assert "temporarily unavailable" in resp.json()["detail"].lower()


def test_share_get_returns_503_when_db_fails(client: TestClient, exploding_db) -> None:
    resp = client.get("/api/v1/sandbox/share/abc123")
    assert resp.status_code == 503
    assert "temporarily unavailable" in resp.json()["detail"].lower()


def test_share_failure_logs_no_caller_text(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """#3903: the error log names the exception class, never its text.

    The database error for a failed insert can quote the statement's
    parameters, which here include the caller's CSV and result.
    """
    from app.sandbox import share_router

    logged: list = []

    class _Recorder:
        def error(self, event, **fields):
            logged.append((event, fields))

    monkeypatch.setattr(share_router, "logger", _Recorder())

    @contextmanager
    def _boom():
        raise RuntimeError("INSERT failed for CALLER_SECRET_CANARY")
        yield  # pragma: no cover

    # The handlers import shared.database when they run, so patch whatever
    # module object they will find now, not the one imported at collection.
    import importlib

    monkeypatch.setattr(importlib.import_module("shared.database"), "get_db", _boom)

    assert client.post("/api/v1/sandbox/share", json=_share_payload()).status_code == 503
    assert client.get("/api/v1/sandbox/share/abc123").status_code == 503

    assert [event for event, _ in logged] == ["sandbox_share_error", "sandbox_share_get_error"]
    assert "CALLER_SECRET_CANARY" not in repr(logged)
    # Proves the patched failure was the one that ran, so the canary check bites.
    assert all(fields == {"error_type": "RuntimeError"} for _, fields in logged)


def test_share_csv_cap_is_the_shared_sandbox_limit(client: TestClient, exploding_db) -> None:
    """The share cap must not drift from /evaluate and /trace (#3903).

    At the cap the request reaches the database (503 here, since the database is
    made to fail); one character over it is refused before any write (413).
    """
    from app.sandbox.limits import MAX_CSV_CHARS

    at_cap = _share_payload()
    at_cap["csv"] = "x" * MAX_CSV_CHARS
    assert client.post("/api/v1/sandbox/share", json=at_cap).status_code == 503

    over_cap = _share_payload()
    over_cap["csv"] = "x" * (MAX_CSV_CHARS + 1)
    resp = client.post("/api/v1/sandbox/share", json=over_cap)
    assert resp.status_code == 413
