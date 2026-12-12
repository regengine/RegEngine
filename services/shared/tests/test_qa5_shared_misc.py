"""QA5: miscellaneous shared-module fixes (infra layer).

Covers canonical_event, rate_limit, metrics_auth, error_handling,
kafka_auth, kafka_compat, kafka_consumer_base, jwt_key_registry,
secrets_manager, resilient_http, safe_http, idempotency, and
api_key_store unit-level behavior. No live DB, Redis, or network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

# --- canonical_event: integral float schema_version -------------------------


def _minimal_event() -> dict:
    from shared.canonical_event import CTEType, IngestionSource

    return dict(
        tenant_id=uuid4(),
        source_system=IngestionSource.WEBHOOK_API,
        event_type=CTEType.RECEIVING,
        event_timestamp="2026-04-20T12:00:00Z",
        traceability_lot_code="TLC-QA5",
        quantity=10.0,
        unit_of_measure="each",
    )


def test_schema_version_integral_float_accepted_as_v1() -> None:
    from shared.canonical_event import parse_traceability_event

    payload = _minimal_event()
    payload["schema_version"] = 1.0
    assert parse_traceability_event(payload).schema_version == 1


def test_schema_version_non_integral_float_rejected() -> None:
    from shared.canonical_event import parse_traceability_event

    payload = _minimal_event()
    payload["schema_version"] = 1.5
    with pytest.raises(Exception):
        parse_traceability_event(payload)


# --- rate_limit: corrupt counter and stale-count pruning --------------------


def _limiter(**kwargs):
    from shared.rate_limit import BruteForceLimiter

    kwargs.setdefault("namespace", "qa5")
    kwargs.setdefault("max_failures", 3)
    kwargs.setdefault("window_seconds", 60)
    use_memory = kwargs.get("redis_client", None) is None
    kwargs.setdefault("redis_client", None)
    limiter = BruteForceLimiter(**kwargs)
    if use_memory:
        limiter._redis = None
    return limiter


class _FakeRedis:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self.deleted: list = []

    def get(self, _key):
        return self._raw

    def delete(self, key):
        self.deleted.append(key)


def test_corrupt_redis_counter_resets_key_and_stays_open_by_default() -> None:
    fake = _FakeRedis(b"garbage")
    limiter = _limiter(redis_client=fake)
    assert limiter.is_limited("attacker") is False
    assert fake.deleted == [limiter._key("attacker")]


def test_corrupt_redis_counter_denies_in_closed_mode(monkeypatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_FAIL_MODE", "closed")
    fake = _FakeRedis(b"garbage")
    limiter = _limiter(redis_client=fake)
    assert limiter.is_limited("attacker") is True


def test_record_failure_prunes_expired_entries_first() -> None:
    limiter = _limiter()
    stale = time.time() - 3600
    limiter._mem_failures["s"] = [stale, stale, stale]
    assert limiter.record_failure("s") == 1


# --- metrics_auth: key read per call ----------------------------------------


def test_metrics_key_picks_up_rotated_env_value(monkeypatch) -> None:
    import shared.metrics_auth as metrics_auth

    monkeypatch.setenv("METRICS_API_KEY", "qa5-rotated")
    metrics_auth.require_metrics_key("qa5-rotated")


# --- error_handling: malformed sample-rate env ------------------------------


@pytest.fixture
def sentry_envelopes(monkeypatch):
    """Really initialise Sentry through ``init_sentry`` with a capturing transport.

    Yields the JSON text of every envelope item the client would send.
    Teardown removes ``SENTRY_DSN`` before re-initialising, so no client with
    a DSN outlives the test: a bare ``sentry_sdk.init()`` reads the variable.
    """
    import sentry_sdk
    from sentry_sdk.transport import Transport

    sent: list[str] = []

    class _Capture(Transport):
        def capture_envelope(self, envelope) -> None:
            for item in envelope.items:
                payload = item.payload
                sent.append(
                    json.dumps(payload.json, default=str)
                    if payload.json is not None
                    else (payload.get_bytes() or b"").decode("utf-8", "replace")
                )

    real_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: real_init(transport=_Capture, **kwargs))
    monkeypatch.setenv("SENTRY_DSN", "https://abc123@example.com/1")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "1.0")
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", "0")
    try:
        yield sent
    finally:
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        real_init()
        assert sentry_sdk.get_client().dsn is None


def test_init_sentry_tolerates_malformed_sample_rate(monkeypatch, sentry_envelopes) -> None:
    from shared import error_handling

    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "not-a-float")
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", "also-bad")
    error_handling.init_sentry()


def test_init_sentry_passes_only_options_the_sdk_accepts(monkeypatch) -> None:
    """sentry-sdk 3.x raises TypeError on an unknown init option (#3926)."""
    import sentry_sdk
    from sentry_sdk.consts import DEFAULT_OPTIONS
    from shared import error_handling

    captured: dict = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setenv("SENTRY_DSN", "https://abc123@example.com/1")
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", "0.25")
    error_handling.init_sentry()

    assert set(captured) <= set(DEFAULT_OPTIONS)
    assert captured["profile_session_sample_rate"] == 0.25
    assert captured["profile_lifecycle"] == "trace"


def test_sentry_sdk_requirement_excludes_the_next_major() -> None:
    """A new major can rename init options, and 3.x raises TypeError on an
    unknown one at startup, so a re-lock must not cross a major unreviewed."""
    from pathlib import Path

    from packaging.requirements import Requirement

    lines = (Path(__file__).resolve().parents[3] / "requirements.in").read_text().splitlines()
    (line,) = [ln for ln in lines if ln.startswith("sentry-sdk")]
    specifier = Requirement(line.split("#")[0].strip()).specifier
    assert specifier.contains("3.0.1")
    assert not specifier.contains("4.0.0")


def test_init_sentry_keeps_default_pii_collection_off(sentry_envelopes) -> None:
    """3.x dropped ``send_default_pii`` and collects these by default."""
    import copy

    import sentry_sdk
    from shared import error_handling

    policy_before = copy.deepcopy(error_handling._SENTRY_DATA_COLLECTION)
    error_handling.init_sentry()
    resolved = sentry_sdk.get_client().options["data_collection"]

    assert resolved["user_info"] is False
    assert resolved["database_query_data"] is False
    assert resolved["queues"] is False
    assert resolved["gen_ai"] == {"inputs": False, "outputs": False}
    assert resolved["mcp"] == {"inputs": False, "outputs": False}
    assert resolved["graphql"] == {"document": False, "variables": False}
    assert "-ip" in resolved["http_headers"]["request"]["terms"]
    # 3.x has no EventScrubber and no body scrubbing (#3926 review).
    assert resolved["http_bodies"] == []
    assert resolved["stack_frame_variables"]["mode"] == "denylist"
    # The SDK resolves into its own dict; the module policy is not mutated.
    assert error_handling._SENTRY_DATA_COLLECTION == policy_before
    assert resolved is not error_handling._SENTRY_DATA_COLLECTION


_SENTRY_PLANTED = {
    "body_password": "qa5-BODY-PW",  # pragma: allowlist secret
    "body_email": "qa5-user@example.test",
    "local_token": "qa5-LOCAL-TOKEN",
    "query_token": "qa5-QUERY-TOKEN",
    "cookie": "qa5-COOKIE-VALUE",
    "forwarded_ip": "203.0.113.77",
    "bearer": "qa5-BEARER-VALUE",
    "log_extra": "qa5-LOG-EXTRA-PW",
}


def _sentry_probe_app():
    """A FastAPI app with native telemetry on, as production runs it.

    FastAPI turns its telemetry on once an OpenTelemetry provider exists
    (``add_observability`` sets one). Its route frame then holds a
    ``telemetry_data`` local with the parsed request body. Passing a provider
    here makes the test see that frame whatever ran before it.
    """
    from fastapi import FastAPI
    from opentelemetry.sdk.trace import TracerProvider

    app = FastAPI(telemetry={"tracer_provider": TracerProvider()})

    @app.post("/login")
    async def login(body: dict):
        password = body["password"]
        api_token = _SENTRY_PLANTED["local_token"]
        harmless = "qa5-harmless-local"
        # An ERROR log becomes its own event, with the current stack attached.
        logging.getLogger("qa5.sentry").error("tenant_status_lookup_failed", extra={"attempt": 3})
        raise RuntimeError(f"qa5 boom {len(password)} {len(api_token)} {harmless}")

    return app


def test_sentry_events_carry_no_request_or_credential_data(sentry_envelopes) -> None:
    """A real 3.x event and its trace carry none of the request's secrets.

    sentry-sdk 2.x replaced ``password``-like keys in bodies and stack locals
    through its EventScrubber. 3.x removed it, so the policy in
    ``_SENTRY_DATA_COLLECTION`` has to keep them out (#3926 review).
    """
    import sentry_sdk
    from fastapi.testclient import TestClient
    from shared import error_handling

    error_handling.init_sentry()
    client = TestClient(_sentry_probe_app(), raise_server_exceptions=False)
    resp = client.post(
        f"/login?token={_SENTRY_PLANTED['query_token']}&page=2",
        json={"email": _SENTRY_PLANTED["body_email"], "password": _SENTRY_PLANTED["body_password"]},
        headers={
            "Cookie": f"sessionid={_SENTRY_PLANTED['cookie']}",
            "X-Forwarded-For": _SENTRY_PLANTED["forwarded_ip"],
            "Authorization": f"Bearer {_SENTRY_PLANTED['bearer']}",
        },
    )
    assert resp.status_code == 500
    sentry_sdk.flush()

    sent = "\n".join(sentry_envelopes)
    assert "qa5 boom" in sent, "the exception event was not captured"
    assert "tenant_status_lookup_failed" in sent, "the ERROR log event was not captured"
    assert "qa5-harmless-local" in sent, "ordinary stack locals should still be sent"
    leaked = sorted(name for name, value in _SENTRY_PLANTED.items() if value in sent)
    assert leaked == []

    frames = [
        frame
        for event in map(json.loads, sentry_envelopes)
        for key in ("exception", "threads")
        for value in (event.get(key) or {}).get("values", [])
        for frame in (value.get("stacktrace") or {}).get("frames", [])
    ]
    assert any(f.get("function") == "login" and "harmless" in f.get("vars", {}) for f in frames)
    library_frames = [f for f in frames if f.get("in_app") is not True]
    assert any((f.get("module") or "").startswith("fastapi") for f in library_frames)
    assert [f["module"] for f in library_frames if "vars" in f] == []


def test_sentry_reports_error_logs_as_events(sentry_envelopes) -> None:
    """3.x stopped enabling the logging integration by default (#3926 review).

    A failure that is logged at ERROR and answered with a handled response
    (``api_key_tenant_status_lookup_failed`` -> 503) must still reach Sentry,
    with sensitive ``extra`` keys filtered, and without turning on Sentry Logs.
    """
    import sentry_sdk
    from shared import error_handling

    error_handling.init_sentry()
    integration = sentry_sdk.get_client().get_integration("logging")
    assert integration is not None
    assert integration._logs_handler is None

    logging.getLogger("qa5.sentry").error(
        "qa5_handled_failure", extra={"api_key": _SENTRY_PLANTED["log_extra"], "attempt": 3}
    )
    sentry_sdk.flush()

    events = [json.loads(item) for item in sentry_envelopes if "qa5_handled_failure" in item]
    assert len(events) == 1
    assert events[0]["level"] == "error"
    assert events[0]["extra"]["api_key"] == "[Filtered]"
    assert events[0]["extra"]["attempt"] == 3
    assert _SENTRY_PLANTED["log_extra"] not in "\n".join(sentry_envelopes)


def test_sentry_before_send_filters_breadcrumb_log_fields() -> None:
    from shared.error_handling import _sentry_before_send

    event = {
        "breadcrumbs": {"values": [{"message": "m", "data": {"session_token": "s3cr3t", "rows": 2}}, {"message": "n"}]},
        "extra": {"Authorization": "Bearer x", "tenant": "t1"},
    }
    out = _sentry_before_send(event, {})
    assert out["breadcrumbs"]["values"][0]["data"] == {"session_token": "[Filtered]", "rows": 2}
    assert out["extra"] == {"Authorization": "[Filtered]", "tenant": "t1"}
    assert _sentry_before_send({"breadcrumbs": None, "extra": "not-a-dict"}, {}) is not None


def test_sentry_before_send_drops_locals_of_library_frames() -> None:
    """Only application frames keep their stack locals (#3926 CI failure)."""
    from shared.error_handling import _sentry_before_send

    def _frames():
        return [
            {"module": "fastapi.routing", "in_app": False, "vars": {"telemetry_data": "TelemetryData(body=...)"}},
            {"module": "anyio._backends", "vars": {"anything": "1"}},
            {"module": "app.routes", "in_app": True, "vars": {"harmless": "'ok'"}},
        ]

    event = {
        "exception": {"values": [{"stacktrace": {"frames": _frames()}}, {"type": "NoStack"}]},
        "threads": {"values": [{"stacktrace": {"frames": _frames()}}]},
    }
    out = _sentry_before_send(event, {})
    for section in ("exception", "threads"):
        frames = out[section]["values"][0]["stacktrace"]["frames"]
        assert [f["module"] for f in frames if "vars" in f] == ["app.routes"]
        assert frames[2]["vars"] == {"harmless": "'ok'"}
    assert _sentry_before_send({"exception": "odd", "threads": [None]}, {}) is not None


# --- jwt_key_registry: expiry filtering and listing redaction ---------------


def _registry_with(keys):
    from shared.jwt_key_registry import JWTKeyRegistry

    registry = JWTKeyRegistry(redis_client=None)
    registry._fallback_keys = list(keys)
    return registry


def test_verification_excludes_expired_keys() -> None:
    from shared.jwt_key_registry import SigningKey

    now = time.time()
    expired = SigningKey(kid="old", secret="s", created_at=now - 9999, expires_at=now - 10)
    current = SigningKey(kid="new", secret="s", created_at=now, expires_at=None)
    keys = asyncio.run(_registry_with([expired, current]).get_verification_keys())
    assert [k.kid for k in keys] == ["new"]


def test_admin_listing_keeps_kid_lifecycle_fields() -> None:
    from shared.jwt_key_registry import SigningKey

    key = SigningKey(kid="k1", secret="super-secret-value")
    keys = asyncio.run(_registry_with([key]).get_all_keys())
    assert keys[0].kid == "k1"
    assert keys[0].is_active is True
    assert keys[0].is_valid is True


# --- secrets_manager: cache invalidation ------------------------------------


def test_secret_cache_can_be_invalidated_after_rotation(monkeypatch) -> None:
    from shared.secrets_manager import SecretsManager

    manager = SecretsManager()
    monkeypatch.setenv("REGENGINE_SECRET_QA5_ROT", '{"token": "v1"}')
    assert manager.get_secret("qa5/rot") == {"token": "v1"}
    monkeypatch.setenv("REGENGINE_SECRET_QA5_ROT", '{"token": "v2"}')
    manager.invalidate_cache()
    assert manager.get_secret("qa5/rot") == {"token": "v2"}


# --- resilient_http: negative retries ---------------------------------------


def test_negative_retries_still_attempts_once() -> None:
    import httpx
    from shared.resilient_http import RetryTransport

    async def _run() -> httpx.Response:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        transport = RetryTransport(httpx.MockTransport(handler), retries=-1)
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.get("https://example.com/x")

    assert asyncio.run(_run()).status_code == 200


# --- safe_http: pin tries next address --------------------------------------


def test_pin_skips_private_address_for_public_one(monkeypatch) -> None:
    import socket

    import shared.safe_http as safe_http

    monkeypatch.setattr(safe_http, "validate_url", lambda url: url)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, None, None, None, ("10.0.0.1", 0)),
            (socket.AF_INET, None, None, None, ("93.184.216.34", 0)),
        ],
    )
    pinned, host = safe_http._validate_and_pin("http://example.com/x")
    assert pinned == "93.184.216.34"


def test_pin_rejects_all_private_addresses(monkeypatch) -> None:
    import socket

    import shared.safe_http as safe_http
    from shared.url_validation import SSRFError

    monkeypatch.setattr(safe_http, "validate_url", lambda url: url)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, None, None, None, ("10.0.0.1", 0))],
    )
    with pytest.raises(SSRFError):
        safe_http._validate_and_pin("http://example.com/x")


# --- idempotency: naive expiry ----------------------------------------------


def test_idempotency_lookup_treats_naive_expiry_as_utc(monkeypatch) -> None:
    import shared.idempotency as idempotency

    naive_future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    # Current lookup shape: the key row carries revoked_at (#3242), and a
    # second query reads the key tenant's status (#3352).
    row = ("tenant-1", True, naive_future, "key-1", ["read"], ["US"], None)

    def execute(statement, *args, **kwargs):
        result = MagicMock()
        result.fetchone.return_value = ("active",) if "FROM tenants" in str(statement) else row
        return result

    session = MagicMock()
    session.execute.side_effect = execute
    monkeypatch.setattr("shared.database.SessionLocal", lambda: session)
    monkeypatch.setattr(
        "shared.api_key_store.set_api_key_lookup_context",
        lambda *a, **k: ("key-1", ["hash"]),
    )
    result = idempotency._lookup_api_key_context("rge_x.secret")
    assert result is not None
    assert result[0] == "tenant-1"


# --- api_key_store: usage failures and uuid validation ----------------------


def test_validate_uuid_rejects_non_string() -> None:
    from shared.api_key_store import DatabaseAPIKeyStore

    store = DatabaseAPIKeyStore.__new__(DatabaseAPIKeyStore)
    assert store._validate_uuid(None) is None
    with pytest.raises(ValueError):
        store._validate_uuid(123)
    with pytest.raises(ValueError):
        store._validate_uuid("not-a-uuid")


def test_db_usage_record_failure_returns_response(monkeypatch) -> None:
    """validate_key returns metadata even when the usage UPDATE fails."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    import shared.api_key_store as store_module
    from shared.api_key_store import DatabaseAPIKeyStore

    raw_secret = "s" * 40
    key_id = "rge_live_qa5usage"
    raw_key = f"{key_id}.{raw_secret}"
    current_hash = store_module.hash_api_key(raw_key)

    api_key = store_module.APIKeyModel(
        key_id=key_id,
        key_hash=current_hash,
        key_prefix=raw_key[:12],
        name="qa5",
        tenant_id=None,
        enabled=True,
        expires_at=None,
        revoked_at=None,
        created_at=datetime.now(timezone.utc),
    )

    result = MagicMock()
    result.scalar_one_or_none.return_value = api_key
    session = AsyncMock()
    session.execute.return_value = result

    store = DatabaseAPIKeyStore.__new__(DatabaseAPIKeyStore)
    store._arm_sysadmin_rls = False
    store._pending_usage = {}
    store._last_usage_flush = {}

    @asynccontextmanager
    async def _session_cm():
        yield session

    store._session = _session_cm  # noqa: SLF001
    store._set_key_lookup_context = AsyncMock(return_value=None)

    async def _boom(_key_id, _session):
        raise RuntimeError("usage table down")

    store._record_key_usage = _boom  # noqa: SLF001
    monkeypatch.setattr(
        store_module, "api_key_hash_candidates", lambda _raw: [current_hash]
    )

    response = asyncio.run(store.validate_key(raw_key))
    assert response is not None


def test_db_validate_key_accepts_naive_future_expiry(monkeypatch) -> None:
    """Naive datetimes from SQLite are treated as UTC, not a TypeError."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone

    import shared.api_key_store as store_module
    from shared.api_key_store import DatabaseAPIKeyStore

    raw_secret = "t" * 40
    key_id = "rge_live_qa5naive"
    raw_key = f"{key_id}.{raw_secret}"
    current_hash = store_module.hash_api_key(raw_key)

    api_key = store_module.APIKeyModel(
        key_id=key_id,
        key_hash=current_hash,
        key_prefix=raw_key[:12],
        name="qa5",
        tenant_id=None,
        enabled=True,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
        revoked_at=None,
        created_at=datetime.now(timezone.utc),
    )

    result = MagicMock()
    result.scalar_one_or_none.return_value = api_key
    session = AsyncMock()
    session.execute.return_value = result

    store = DatabaseAPIKeyStore.__new__(DatabaseAPIKeyStore)
    store._arm_sysadmin_rls = False
    store._pending_usage = {}
    store._last_usage_flush = {}

    @asynccontextmanager
    async def _session_cm():
        yield session

    store._session = _session_cm  # noqa: SLF001
    store._set_key_lookup_context = AsyncMock(return_value=None)
    store._record_key_usage = AsyncMock(return_value=None)
    monkeypatch.setattr(
        store_module, "api_key_hash_candidates", lambda _raw: [current_hash]
    )

    assert asyncio.run(store.validate_key(raw_key)) is not None


def test_observability_metrics_key_picks_up_rotation(monkeypatch) -> None:
    import shared.observability.metrics_auth as obs_auth

    monkeypatch.setenv("METRICS_API_KEY", "qa5-obs-rotated")
    obs_auth.require_metrics_key("qa5-obs-rotated")


def test_record_failure_in_memory_counts_current_window_only() -> None:
    limiter = _limiter()
    limiter.record_failure("w")
    limiter.record_failure("w")
    assert limiter.is_limited("w") is False
    assert limiter.record_failure("w") == 3
    assert limiter.is_limited("w") is True
