"""Hardening tests for the integrations API router (findings 2-6).

Finding 1 (credential store) is deferred — see
``/workspace/devops/router-reviews/integ-cred-options.md``.

Covers (data-free, no live DB/network):

- Rate limits on configure / sync / csv-upload / disconnect / profile
  mutations and the inbound webhook (429 past the budget).
- Webhook verification failures return a uniform 401 body (no
  secret-state oracle); a repeated signature digest inside the nonce
  TTL is rejected as a replay.
- CSV upload returns values and keys exactly as the partner sent them;
  formula neutralization belongs to the spreadsheet exports.
- Request models are bounded (``extra="forbid"`` + max_length / ge/le).
- Successful mutations emit tenant-bound audit events attributed to
  ``ctx.principal_id`` / ``principal_kind`` / ``actor_email``, carrying
  field NAMES only (never secret values).
- Negative auth: unauthenticated mutations are rejected; a context
  pinned to one tenant cannot configure / sync / disconnect another
  tenant's connector, and writes land under ``ctx.tenant_id``.

Synthetic fixtures only; pragma allowlist used solely for fake secrets.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from shared.rate_limit import limiter
from shared.tenant_context import TenantContext
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

from app import integration_router as ir  # noqa: E402
from app.integration_router import (  # noqa: E402
    ConnectorConfigRequest,
    CreateIntegrationProfileRequest,
    SyncRequest,
    UpdateIntegrationProfileRequest,
    router,
)
from shared.external_connectors import registry as registry_mod  # noqa: E402
from shared.external_connectors.base import ConnectionStatus, ConnectorConfig  # noqa: E402

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
CONNECTOR_ID = "safetyculture"

# Synthetic only — never a real credential.
FAKE_API_KEY = (
    "sk_test_FAKE_INTEGRATION_DO_NOT_USE"  # pragma: allowlist secret
)
FAKE_WEBHOOK_SECRET = (
    "whsec_test_FAKE_DO_NOT_USE_0001"  # pragma: allowlist secret
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _build_app(*, pinned_tenant: str | None = TENANT_A, authed: bool = True) -> FastAPI:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(router)

    if authed:

        async def _ctx(request: Request) -> TenantContext:
            return TenantContext(
                tenant_id=pinned_tenant or TENANT_A,
                principal_kind="test",
                principal_id="router-test",
                actor_email="[email protected]",
            )

        app.dependency_overrides[ir.require_tenant_context] = _ctx
        # Also bypass the legacy API-key gate when present.
        try:
            from app.webhook_compat import _verify_api_key

            app.dependency_overrides[_verify_api_key] = lambda: None
        except Exception:  # pragma: no cover
            pass
    return app


def _reset_limiter() -> None:
    try:
        limiter.reset()
    except Exception:  # pragma: no cover
        storage = getattr(limiter, "_storage", None) or getattr(
            getattr(limiter, "limiter", None), "storage", None
        )
        if storage is not None and hasattr(storage, "reset"):
            storage.reset()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch):
    _reset_limiter()
    ir._reset_webhook_nonces_for_tests()
    ir._profile_store.clear()
    monkeypatch.setattr(registry_mod, "_CONNECTOR_CLASSES", {})
    monkeypatch.setattr(registry_mod, "_CONNECTOR_ALIASES", {})
    monkeypatch.setattr(registry_mod, "_ACTIVE_CONNECTORS", {})
    monkeypatch.setattr(ir, "get_db_safe", lambda: None)
    yield
    _reset_limiter()
    ir._reset_webhook_nonces_for_tests()
    ir._profile_store.clear()


class _FakeConnector:
    def __init__(self, status: ConnectionStatus = ConnectionStatus.CONNECTED):
        self.status = status
        self.handle_calls = 0

    async def test_connection(self):
        return True

    sync_errors: list = []
    sync_next_cursor = None

    async def sync(self, *, since=None, cursor=None, limit=100):
        self.sync_called_with = {"since": since, "cursor": cursor, "limit": limit}
        outer = self

        class _SyncResult:
            connector_id = CONNECTOR_ID
            events_fetched = 1
            events_accepted = 1
            events_rejected = 0
            errors: list = list(outer.sync_errors)
            duration_ms = 1
            success = not outer.sync_errors
            next_cursor = outer.sync_next_cursor

        return _SyncResult()

    async def handle_webhook(self, payload: bytes, headers: dict[str, str]):
        self.handle_calls += 1
        return []

    def get_connector_info(self):
        return {"category": "food_safety"}


def _register_fake(monkeypatch: pytest.MonkeyPatch, connector: _FakeConnector | None = None):
    connector = connector or _FakeConnector()

    class _Cls:
        def __init__(self, config):
            self.config = config
            self.status = ConnectionStatus.CONNECTED

        def get_connector_info(self):
            return {"category": "food_safety"}

    monkeypatch.setattr(
        registry_mod,
        "get_connector_class",
        lambda cid: _Cls if cid == CONNECTOR_ID else None,
    )
    monkeypatch.setattr(
        registry_mod,
        "resolve_connector_id",
        lambda cid: cid,
    )
    monkeypatch.setattr(
        registry_mod,
        "remove_connector",
        lambda tid, cid: None,
    )
    monkeypatch.setattr(
        registry_mod,
        "get_or_create_connector",
        lambda tid, cid, config: connector
        if isinstance(connector, _FakeConnector)
        else _FakeConnector(),
    )
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: connector} if tid == TENANT_A else {},
    )
    return connector


# ---------------------------------------------------------------------------
# Finding 5 — bounded request models
# ---------------------------------------------------------------------------


def test_configure_model_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ConnectorConfigRequest(connector_id=CONNECTOR_ID, unexpected="x")


def test_configure_model_bounds_connector_id() -> None:
    with pytest.raises(ValidationError):
        ConnectorConfigRequest(connector_id="x" * 121)


def test_configure_model_bounds_secret_length() -> None:
    with pytest.raises(ValidationError):
        ConnectorConfigRequest(connector_id=CONNECTOR_ID, api_key="k" * 4097)


def test_sync_model_bounds_limit() -> None:
    with pytest.raises(ValidationError):
        SyncRequest(connector_id=CONNECTOR_ID, limit=0)
    with pytest.raises(ValidationError):
        SyncRequest(connector_id=CONNECTOR_ID, limit=1001)
    ok = SyncRequest(connector_id=CONNECTOR_ID, limit=1000)
    assert ok.limit == 1000


def test_profile_create_forbids_extra() -> None:
    with pytest.raises(ValidationError):
        CreateIntegrationProfileRequest(display_name="Acme", rogue=True)


def test_profile_update_forbids_extra() -> None:
    with pytest.raises(ValidationError):
        UpdateIntegrationProfileRequest(notes="ok", not_a_field=1)


def test_configure_rejects_extra_with_422() -> None:
    # Validation is pre-handler; no registry stub required.
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/configure/{TENANT_A}",
        json={"connector_id": CONNECTOR_ID, "extra_field": "nope"},
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Finding 2 — rate limits
# ---------------------------------------------------------------------------


def test_configure_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_fake(monkeypatch)
    client = TestClient(_build_app())
    saw_429 = False
    for _ in range(20):
        resp = client.post(
            f"/api/v1/integrations/configure/{TENANT_A}",
            json={"connector_id": CONNECTOR_ID, "api_key": FAKE_API_KEY},
        )
        if resp.status_code == 429:
            saw_429 = True
            break
    assert saw_429


def test_sync_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_fake(monkeypatch)
    client = TestClient(_build_app())
    saw_429 = False
    for _ in range(20):
        resp = client.post(
            f"/api/v1/integrations/sync/{TENANT_A}",
            json={"connector_id": CONNECTOR_ID, "limit": 10},
        )
        if resp.status_code == 429:
            saw_429 = True
            break
    assert saw_429


def test_disconnect_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_fake(monkeypatch)
    client = TestClient(_build_app())
    saw_429 = False
    for _ in range(30):
        resp = client.delete(
            f"/api/v1/integrations/disconnect/{TENANT_A}/{CONNECTOR_ID}",
        )
        if resp.status_code == 429:
            saw_429 = True
            break
    assert saw_429


def test_profile_create_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(_build_app())
    saw_429 = False
    for i in range(40):
        resp = client.post(
            f"/api/v1/integrations/profiles/{TENANT_A}",
            json={"display_name": f"Profile {i}"},
        )
        if resp.status_code == 429:
            saw_429 = True
            break
    assert saw_429


def _rate_limit_request(client: TestClient, operation: str, tenant_path: str):
    base = "/api/v1/integrations"
    if operation == "configure":
        return client.post(
            f"{base}/configure/{tenant_path}", json={"connector_id": CONNECTOR_ID, "api_key": FAKE_API_KEY}
        )
    if operation == "sync":
        return client.post(f"{base}/sync/{tenant_path}", json={"connector_id": CONNECTOR_ID})
    if operation == "disconnect":
        return client.delete(f"{base}/disconnect/{tenant_path}/{CONNECTOR_ID}")
    if operation == "profile_create":
        return client.post(f"{base}/profiles/{tenant_path}", json={"display_name": "Acme CSV"})
    raise AssertionError(operation)


@pytest.mark.parametrize("with_middleware", [False, True])
@pytest.mark.parametrize(
    ("operation", "budget"),
    [("configure", 10), ("sync", 10), ("disconnect", 20), ("profile_create", 30)],
)
def test_equivalent_tenant_paths_share_one_rate_limit_budget(
    monkeypatch: pytest.MonkeyPatch, operation: str, budget: int, with_middleware: bool
) -> None:
    """A re-spelled tenant path that validates as the same tenant gets no fresh budget."""
    from shared.tenant_context import assert_tenant_claim_matches

    _register_fake(monkeypatch)
    ctx = TenantContext(tenant_id=TENANT_A, principal_kind="test", principal_id="router-test")
    # Premise: tenant validation accepts these spellings as tenant A.
    for spelling in (f"{TENANT_A} ", TENANT_A.upper()):
        assert_tenant_claim_matches(ctx, spelling, source="path_param.tenant_id")

    app = _build_app()
    if with_middleware:
        # Production shape: the limit is checked in middleware, before routing.
        from slowapi.middleware import SlowAPIMiddleware

        app.add_middleware(SlowAPIMiddleware)
    client = TestClient(app)
    for _ in range(budget):
        assert _rate_limit_request(client, operation, TENANT_A).status_code == 200
    assert _rate_limit_request(client, operation, TENANT_A).status_code == 429
    assert _rate_limit_request(client, operation, f"{TENANT_A}%20").status_code == 429
    assert _rate_limit_request(client, operation, TENANT_A.upper()).status_code == 429
    # Another tenant from the same address keeps its own budget.
    assert _rate_limit_request(client, operation, TENANT_B).status_code != 429


def test_profile_mutation_budget_is_not_per_profile_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unknown profile ids must not mint a fresh update budget each."""
    client = TestClient(_build_app())
    saw_429 = False
    for i in range(35):
        resp = client.patch(f"/api/v1/integrations/profiles/{TENANT_A}/prof_{i}", json={"notes": "x"})
        if resp.status_code == 429:
            saw_429 = True
            break
        assert resp.status_code == 404
    assert saw_429


def test_webhook_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _register_fake(monkeypatch)

    # Vary the signature each call so the nonce cache does not 401 us first.
    class _Varying(_FakeConnector):
        def __init__(self):
            super().__init__()
            self.n = 0

        async def handle_webhook(self, payload, headers):
            self.n += 1
            return []

    varying = _Varying()
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: varying},
    )
    client = TestClient(_build_app())
    saw_429 = False
    for i in range(70):
        resp = client.post(
            f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
            content=b'{"n":%d}' % i,
            headers={"x-signature": f"sha256=sig{i}"},
        )
        if resp.status_code == 429:
            saw_429 = True
            break
    assert saw_429


# ---------------------------------------------------------------------------
# Finding 3 — webhook oracle + nonce replay
# ---------------------------------------------------------------------------


def test_webhook_value_error_uniform_401(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Bad(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            raise ValueError("webhook secret not configured for tenant")

    monkeypatch.setattr(
        registry_mod,
        "resolve_connector_id",
        lambda cid: cid,
    )
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: _Bad()},
    )
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
        content=b'{"ping":true}',
        headers={"x-signature": "sha256=abc"},
    )
    assert resp.status_code == 401
    detail = resp.json()["detail"]
    assert detail == {
        "error": "webhook_rejected",
        "message": "Webhook verification failed",
    }
    # Oracle check: connector-specific wording must not appear.
    dumped = str(detail).lower()
    assert "secret" not in dumped
    assert "not configured" not in dumped


def test_webhook_missing_secret_same_body_as_bad_sig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Missing(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            raise ValueError("missing webhook secret")

    class _BadSig(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            raise ValueError("invalid HMAC digest")

    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    client = TestClient(_build_app())

    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: _Missing()},
    )
    r1 = client.post(
        f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
        content=b'{"a":1}',
        headers={"x-signature": "sha256=one"},
    )
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: _BadSig()},
    )
    r2 = client.post(
        f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
        content=b'{"a":2}',
        headers={"x-signature": "sha256=two"},
    )
    assert r1.status_code == 401 and r2.status_code == 401
    assert r1.json() == r2.json()


def test_webhook_replay_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: connector},
    )
    client = TestClient(_build_app())
    headers = {"x-signature": "sha256=replay-me"}
    body = b'{"event":"inspection.completed"}'
    first = client.post(
        f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
        content=body,
        headers=headers,
    )
    assert first.status_code == 200
    assert first.json()["accepted"] == 0
    second = client.post(
        f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}",
        content=body,
        headers=headers,
    )
    assert second.status_code == 401
    assert second.json()["detail"]["error"] == "webhook_rejected"
    # Second call must not reach the connector again.
    assert connector.handle_calls == 1


def test_webhook_replay_with_decoy_header_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replayed SafetyCulture request cannot dodge the nonce with a decoy x-signature."""
    connector = _FakeConnector()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: connector},
    )
    client = TestClient(_build_app())
    body = b'{"event":"inspection.completed","id":"syn-1"}'
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    first = client.post(url, content=body, headers={"x-sc-signature": "ab" * 32})
    assert first.status_code == 200
    for decoy in (
        {"x-sc-signature": "ab" * 32, "x-signature": "decoy-1"},
        {"x-sc-signature": "sha256=" + "AB" * 32},
        {"X-SC-Signature": " " + "ab" * 32 + " ", "x-hub-signature-256": "decoy-2"},
    ):
        replay = client.post(url, content=body, headers=decoy)
        assert replay.status_code == 401
        assert replay.json()["detail"]["error"] == "webhook_rejected"
    assert connector.handle_calls == 1


def test_webhook_signature_for_nonce_prefers_connector_header() -> None:
    sig = ir._webhook_signature_for_nonce
    # A plain digest adds nothing to the key: the body determines it.
    assert sig({"x-signature": "t=1,v1=aa", "x-sc-signature": "AbC"}) == ""
    assert sig({"X-SafetyCulture-Signature": "sha256=Def"}) == ""
    assert sig({"x-signature": "t=1700000000,v1=aa"}) == "t=1700000000"
    assert sig({}) == ""


def test_webhook_nonce_key_same_for_every_accepted_signature_spelling() -> None:
    """Every header spelling the verifier accepts maps to one nonce key."""
    import time as _time

    from shared.webhook_auth import sign_webhook_payload, verify_webhook_signature

    body = b'{"event":"inspection.completed","id":"syn-2"}'
    now = int(_time.time())
    stamped = sign_webhook_payload(body, FAKE_WEBHOOK_SECRET, timestamp=now)
    t_part, v_part = stamped.split(",")
    plain = sign_webhook_payload(body, FAKE_WEBHOOK_SECRET)
    digest = plain.split("=", 1)[1]

    def key(value: str) -> str:
        # Same prefix strip the SafetyCulture connector applies.
        candidate = value.strip()
        if candidate.lower().startswith("sha256="):
            candidate = candidate[len("sha256=") :].strip()
        verify_webhook_signature(body, candidate, FAKE_WEBHOOK_SECRET)  # accepted
        return ir._webhook_nonce_key(
            TENANT_A, CONNECTOR_ID, body, ir._webhook_signature_for_nonce({"x-sc-signature": value})
        )

    stamped_keys = {
        key(v)
        for v in (
            stamped,
            stamped + ",unused=1",
            f"{v_part},{t_part}",
            f" {t_part} , {v_part} ",
            f"T={now},V1={v_part.split('=')[1]}",
        )
    }
    assert len(stamped_keys) == 1
    plain_keys = {key(v) for v in (plain, digest, f"sha256 ={digest}", f"SHA256= {digest}")}
    assert len(plain_keys) == 1
    # A different signed timestamp is a different delivery, not a replay.
    other = sign_webhook_payload(body, FAKE_WEBHOOK_SECRET, timestamp=now + 1)
    assert key(other) not in stamped_keys


def test_webhook_replay_with_respelled_signature_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _FakeConnector()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    client = TestClient(_build_app())
    body = b'{"event":"inspection.completed","id":"syn-3"}'
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    digest = "ab" * 32
    first = client.post(url, content=body, headers={"x-sc-signature": f"t=1700000000,v1={digest}"})
    assert first.status_code == 200
    for respelled in (
        f"t=1700000000,v1={digest},unused=1",
        f"v1={digest},t=1700000000",
        f"t = 1700000000 , v1 = {digest}",
    ):
        replay = client.post(url, content=body, headers={"x-sc-signature": respelled})
        assert replay.status_code == 401
    assert connector.handle_calls == 1


async def test_webhook_concurrent_replay_reaches_connector_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two in-flight copies of one signed request: only one is processed."""
    import asyncio

    import httpx

    release = asyncio.Event()
    entered = asyncio.Event()

    class _Slow(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            self.handle_calls += 1
            entered.set()
            await release.wait()
            return []

    connector = _Slow()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    transport = httpx.ASGITransport(app=_build_app())
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    kwargs = {"content": b'{"event":"inspection.completed"}', "headers": {"x-sc-signature": "ab" * 32}}
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = asyncio.create_task(client.post(url, **kwargs))
        await entered.wait()
        try:
            # A copy that is not rejected would block in the connector.
            second = await asyncio.wait_for(client.post(url, **kwargs), timeout=5)
        finally:
            release.set()
        first_resp = await first
    assert first_resp.status_code == 200
    assert second.status_code == 401
    assert second.json()["detail"] == ir._WEBHOOK_REJECTED_DETAIL
    assert connector.handle_calls == 1


def test_webhook_failed_attempt_does_not_burn_nonce(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rejected request frees its reservation and is logged server-side."""

    class _FailsOnce(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            self.handle_calls += 1
            if self.handle_calls == 1:
                raise ValueError("Invalid webhook signature for payload value 12345")
            return []

    connector = _FailsOnce()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    kwargs = {"content": b'{"a":1}', "headers": {"x-sc-signature": "ab" * 32}}
    with caplog.at_level("WARNING", logger=ir.logger.name):
        assert client.post(url, **kwargs).status_code == 401
    rejected = [r.getMessage() for r in caplog.records if "webhook_rejected" in r.getMessage()]
    assert len(rejected) == 1
    assert "reason=verification" in rejected[0] and "error_type=ValueError" in rejected[0]
    assert f"connector={CONNECTOR_ID}" in rejected[0] and "signature_present=True" in rejected[0]
    # Neither the exception message nor the payload reaches the log.
    assert "12345" not in rejected[0]
    # Same request again is processed, not treated as a replay.
    assert client.post(url, **kwargs).status_code == 200
    assert connector.handle_calls == 2
    with caplog.at_level("WARNING", logger=ir.logger.name):
        assert client.post(url, **kwargs).status_code == 401
    assert any("reason=replay" in r.getMessage() for r in caplog.records)


def test_webhook_auth_exposes_public_signature_parser() -> None:
    """The nonce key uses the verifier's public parser; the old private name still works."""
    import shared.webhook_auth as webhook_auth

    assert webhook_auth._parse_signature_header is webhook_auth.parse_signature_header
    assert webhook_auth.parse_signature_header("t=1700000000,v1=abc") == ("v1", ["abc"], 1700000000)
    assert webhook_auth.parse_signature_header("sha256=abc") == ("sha256", ["abc"], None)
    # The router no longer reaches for the private name.
    assert " _parse_signature_header" not in Path(ir.__file__).read_text(encoding="utf-8")


def _nonce_cache_size() -> int:
    return len(ir._webhook_nonce_seen) + len(getattr(ir, "_webhook_nonce_pending", ()))


def test_webhook_rejected_requests_do_not_grow_nonce_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unsigned and badly signed requests leave nothing behind in the cache."""

    class _Rejects(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            self.handle_calls += 1
            raise ValueError("Invalid webhook signature")

    connector = _Rejects()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    for i in range(20):
        headers = {"x-sc-signature": f"{i:064x}"} if i % 2 else {}
        assert client.post(url, content=b'{"n":%d}' % i, headers=headers).status_code == 401
    assert connector.handle_calls == 20
    assert _nonce_cache_size() == 0


def test_webhook_nonce_cache_is_bounded(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Accepted requests beyond the cap evict the oldest nonce instead of growing."""
    monkeypatch.setattr(ir, "_WEBHOOK_NONCE_MAX_ENTRIES", 3, raising=False)
    connector = _FakeConnector()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    with caplog.at_level("WARNING", logger=ir.logger.name):
        for i in range(8):
            assert client.post(url, content=b'{"n":%d}' % i, headers={"x-sc-signature": "ab" * 32}).status_code == 200
    assert _nonce_cache_size() == 3
    assert any("webhook_nonce_cache_full" in r.getMessage() for r in caplog.records)
    # The newest accepted request is still a replay.
    assert client.post(url, content=b'{"n":7}', headers={"x-sc-signature": "ab" * 32}).status_code == 401


def test_webhook_nonce_expired_entries_are_pruned(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(ir.time, "monotonic", lambda: clock["now"])
    for i in range(5):
        assert ir._webhook_nonce_reserve(f"k{i}")
        ir._webhook_nonce_commit(f"k{i}")
        clock["now"] += 1
    assert not ir._webhook_nonce_reserve("k4")
    clock["now"] += ir._WEBHOOK_NONCE_TTL_SECONDS - 2
    # k0..k2 are past the TTL, k3 and k4 are not.
    assert not ir._webhook_nonce_reserve("k4")
    assert list(ir._webhook_nonce_seen) == ["k3", "k4"]
    assert ir._webhook_nonce_reserve("k0")


def test_webhook_in_flight_requests_cannot_evict_accepted_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unverified in-flight requests never push an accepted nonce out of the cache."""
    monkeypatch.setattr(ir, "_WEBHOOK_NONCE_MAX_ENTRIES", 2, raising=False)
    for key in ("accepted-1", "accepted-2"):
        assert ir._webhook_nonce_reserve(key)
        ir._webhook_nonce_commit(key)
    for i in range(50):
        assert ir._webhook_nonce_reserve(f"unverified-{i}")
    assert not ir._webhook_nonce_reserve("accepted-1")
    assert not ir._webhook_nonce_reserve("accepted-2")
    for i in range(50):
        ir._webhook_nonce_release(f"unverified-{i}")
    assert _nonce_cache_size() == 2


async def test_webhook_six_parallel_copies_accept_exactly_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Six concurrent copies of one signed request: one accept, five replays."""
    import asyncio

    import httpx

    release = asyncio.Event()
    entered = asyncio.Event()

    class _Slow(_FakeConnector):
        async def handle_webhook(self, payload, headers):
            self.handle_calls += 1
            entered.set()
            await release.wait()
            return []

    connector = _Slow()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "get_tenant_connectors", lambda tid: {CONNECTOR_ID: connector})
    transport = httpx.ASGITransport(app=_build_app())
    url = f"/api/v1/integrations/webhook/{TENANT_A}/{CONNECTOR_ID}"
    kwargs = {"content": b'{"event":"inspection.completed"}', "headers": {"x-sc-signature": "ab" * 32}}
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        tasks = [asyncio.create_task(client.post(url, **kwargs)) for _ in range(6)]
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            # Let the other five reach the reservation while one is in flight.
            done, _pending = await asyncio.wait(tasks, timeout=5, return_when=asyncio.ALL_COMPLETED)
            assert len(done) == 5
        finally:
            release.set()
        responses = await asyncio.gather(*tasks)
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 401, 401, 401, 401, 401]
    assert connector.handle_calls == 1
    assert _nonce_cache_size() == 1
    # After the accept the same request is still a replay.
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.post(url, **kwargs)).status_code == 401
    assert connector.handle_calls == 1


# ---------------------------------------------------------------------------
# Finding 4 — CSV upload returns partner values unchanged
# ---------------------------------------------------------------------------

# Values that start with a spreadsheet formula character. They are data
# here (a lot code, a phone number, a handle), so ingest must not alter them.
_FORMULA_LOOKING_VALUES = ["-LOT42", "=SUM(A1)", "+1", "@x"]


def test_csv_upload_returns_formula_looking_values_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = {
        "traceability_lot_code": "-LOT42",
        "product_description": "=CMD|' /C calc'!A0",
        "notes": "+1234+0",
        "nested": {"lot": "@SUM(A1:A2)", "=key": "=SUM(A1)"},
        "kdes": {
            "temperature": "-18.5",
            "delta": "+4",
            "expr": "-1+1",
            "=hdr": "=SUM(A1)",
            "+hdr": "+1",
            "-hdr": "-LOT42",
            "@hdr": "@x",
        },
        "codes": list(_FORMULA_LOOKING_VALUES),
    }

    class _CsvConn:
        def __init__(self, config):
            self.config = config

        def parse_csv(self, csv_text, source_file=None):
            class _Evt:
                def to_ingest_dict(self):
                    return sent

            return [_Evt()]

    monkeypatch.setattr(
        "shared.external_connectors.csv_sftp.CSVSFTPConnector",
        _CsvConn,
    )
    client = TestClient(_build_app())
    csv_bytes = b"product_description,notes\nplain,plain\n"
    resp = client.post(
        f"/api/v1/integrations/csv-upload/{TENANT_A}",
        files={"file": ("upload.csv", io.BytesIO(csv_bytes), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["events"] == [sent]


@pytest.mark.parametrize("value", _FORMULA_LOOKING_VALUES)
def test_csv_upload_round_trips_formula_looking_cells_and_headers(value: str) -> None:
    """Through the real CSV connector: a lot code and an unmapped column whose
    header and value both start with a formula character come back as sent."""
    header = f"{value[0]}hdr"
    csv_text = (
        f"traceability_lot_code,product_description,quantity,unit_of_measure,{header}\n"
        f"{value},Romaine,5,cases,{value}\n"
    )
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/csv-upload/{TENANT_A}",
        files={"file": ("upload.csv", io.BytesIO(csv_text.encode()), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    events = resp.json()["events"]
    assert len(events) == 1
    assert events[0]["traceability_lot_code"] == value
    assert events[0]["kdes"][header] == value


# ---------------------------------------------------------------------------
# Finding 6 — audit events with signed-in principal
# ---------------------------------------------------------------------------


class _FakeAuditLogger:
    def __init__(self, sink: list) -> None:
        self._sink = sink

    def log(self, **kwargs):
        self._sink.append(kwargs)

        async def _noop() -> None:
            return None

        return _noop()


def _install_fake_audit(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    import shared.audit_logging as audit_mod

    sink: list[dict] = []
    fake = _FakeAuditLogger(sink)
    monkeypatch.setattr(
        audit_mod.AuditLogger, "get_instance", classmethod(lambda cls: fake)
    )
    return sink


def test_configure_emits_audit_with_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_fake(monkeypatch)
    sink = _install_fake_audit(monkeypatch)
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/configure/{TENANT_A}",
        json={
            "connector_id": CONNECTOR_ID,
            "api_key": FAKE_API_KEY,
            "webhook_secret": FAKE_WEBHOOK_SECRET,
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(sink) == 1
    call = sink[0]
    actor = call["actor"]
    assert actor.actor_id == "router-test"
    assert actor.actor_type == "test"
    assert actor.email == "[email protected]"
    assert actor.tenant_id == TENANT_A
    # Field NAMES only — never the synthetic secret values.
    details = call["details"]
    assert "api_key" in details["changed_fields"]
    assert "webhook_secret" in details["changed_fields"]
    blob = str(details) + str(call.get("message", ""))
    assert FAKE_API_KEY not in blob
    assert FAKE_WEBHOOK_SECRET not in blob


def test_configure_audit_names_fields_cleared_by_reconfigure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconfigure replaces the whole config: a secret dropped by omission is audited by name."""

    class _Cls:
        def __init__(self, config):
            self.config = config
            self.status = ConnectionStatus.CONNECTED

        def get_connector_info(self):
            return {"category": "food_safety"}

    # Real registry functions over the isolated (empty) registry dicts.
    registry_mod._CONNECTOR_CLASSES[CONNECTOR_ID] = _Cls
    sink = _install_fake_audit(monkeypatch)
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/configure/{TENANT_A}"
    first = client.post(
        url,
        json={
            "connector_id": CONNECTOR_ID,
            "api_key": FAKE_API_KEY,
            "webhook_secret": FAKE_WEBHOOK_SECRET,
            "base_url": "https://api.example.com",
        },
    )
    assert first.status_code == 200, first.text
    assert sink[0]["details"]["cleared_fields"] == []

    # Only api_key is sent: webhook_secret and base_url are wiped.
    second = client.post(url, json={"connector_id": CONNECTOR_ID, "api_key": FAKE_API_KEY})
    assert second.status_code == 200, second.text
    assert registry_mod._ACTIVE_CONNECTORS[TENANT_A][CONNECTOR_ID].config.webhook_secret == ""
    details = sink[1]["details"]
    assert details["changed_fields"] == ["api_key"]
    assert details["cleared_fields"] == ["webhook_secret", "base_url"]
    blob = str(sink)
    assert FAKE_API_KEY not in blob
    assert FAKE_WEBHOOK_SECRET not in blob
    assert "api.example.com" not in blob


def test_disconnect_emits_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_fake(monkeypatch)
    sink = _install_fake_audit(monkeypatch)
    client = TestClient(_build_app())
    resp = client.delete(
        f"/api/v1/integrations/disconnect/{TENANT_A}/{CONNECTOR_ID}",
    )
    assert resp.status_code == 200
    assert len(sink) == 1
    assert sink[0]["action"] == "disconnect"
    assert sink[0]["actor"].actor_id == "router-test"


def test_profile_create_emits_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _install_fake_audit(monkeypatch)
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/profiles/{TENANT_A}",
        json={"display_name": "Acme CSV"},
    )
    assert resp.status_code == 200, resp.text
    assert len(sink) == 1
    assert sink[0]["action"] == "profile_create"
    assert sink[0]["actor"].actor_id == "router-test"
    assert "display_name" in sink[0]["details"]["changed_fields"]


def test_sync_failure_is_audited_as_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _install_fake_audit(monkeypatch)
    connector = _register_fake(monkeypatch)
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/sync/{TENANT_A}"

    resp = client.post(url, json={"connector_id": CONNECTOR_ID})
    assert resp.status_code == 200 and resp.json()["success"] is True
    assert sink[-1]["action"] == "sync" and sink[-1]["outcome"] == "success"

    connector.sync_errors = ["Connection test failed"]
    resp = client.post(url, json={"connector_id": CONNECTOR_ID})
    assert resp.status_code == 200 and resp.json()["success"] is False
    assert sink[-1]["action"] == "sync" and sink[-1]["outcome"] == "failure"


def test_sync_passes_cursor_and_returns_next_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _register_fake(monkeypatch)
    connector.sync_next_cursor = "page-2"
    client = TestClient(_build_app())
    url = f"/api/v1/integrations/sync/{TENANT_A}"

    resp = client.post(url, json={"connector_id": CONNECTOR_ID, "limit": 1000})
    assert resp.status_code == 200
    assert resp.json()["next_cursor"] == "page-2"
    assert connector.sync_called_with["cursor"] is None

    resp = client.post(url, json={"connector_id": CONNECTOR_ID, "cursor": "page-2"})
    assert resp.status_code == 200
    assert connector.sync_called_with["cursor"] == "page-2"


def test_sync_rejects_malformed_since_with_422(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _register_fake(monkeypatch)
    client = TestClient(_build_app())
    resp = client.post(
        f"/api/v1/integrations/sync/{TENANT_A}",
        json={"connector_id": CONNECTOR_ID, "since": "not-a-date"},
    )
    assert resp.status_code == 422
    assert not hasattr(connector, "sync_called_with")
    assert SyncRequest(connector_id="x", since="2026-01-01T00:00:00Z").since == "2026-01-01T00:00:00Z"


async def test_audit_task_is_strongly_referenced_until_done(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    _install_fake_audit(monkeypatch)
    ir._audit_tasks.clear()
    ir._audit_integration_event(
        ctx=TenantContext(tenant_id=TENANT_A, principal_kind="test", principal_id="router-test"),
        event_type_name="CONFIG_CHANGE",
        action="configure",
        tenant_id=TENANT_A,
        connector_or_profile_id=CONNECTOR_ID,
        resource_type="integration_connector",
        changed_fields=["api_key"],
    )
    assert len(ir._audit_tasks) == 1
    await asyncio.gather(*ir._audit_tasks)
    await asyncio.sleep(0)
    assert not ir._audit_tasks


async def test_failed_audit_write_is_logged_with_traceback(caplog: pytest.LogCaptureFixture) -> None:
    import asyncio

    async def _boom() -> None:
        raise RuntimeError("audit store unavailable")

    task = asyncio.get_running_loop().create_task(_boom())
    ir._audit_tasks.add(task)
    await asyncio.wait([task])
    with caplog.at_level("ERROR", logger=ir.logger.name):
        ir._audit_task_done(task)
    assert task not in ir._audit_tasks
    records = [r for r in caplog.records if "integration_audit_write_failed" in r.getMessage()]
    assert len(records) == 1
    assert "error_type=RuntimeError" in records[0].getMessage()
    # The traceback travels with the record, not just str(exc).
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is RuntimeError
    assert records[0].exc_info[2] is not None


# ---------------------------------------------------------------------------
# Negative auth + wrong-tenant
# ---------------------------------------------------------------------------


def test_unauthenticated_configure_rejected() -> None:
    client = TestClient(_build_app(authed=False))
    resp = client.post(
        f"/api/v1/integrations/configure/{TENANT_A}",
        json={"connector_id": CONNECTOR_ID, "api_key": FAKE_API_KEY},
    )
    assert resp.status_code == 401


def test_unauthenticated_sync_rejected() -> None:
    client = TestClient(_build_app(authed=False))
    resp = client.post(
        f"/api/v1/integrations/sync/{TENANT_A}",
        json={"connector_id": CONNECTOR_ID},
    )
    assert resp.status_code == 401


def test_unauthenticated_disconnect_rejected() -> None:
    client = TestClient(_build_app(authed=False))
    resp = client.delete(
        f"/api/v1/integrations/disconnect/{TENANT_A}/{CONNECTOR_ID}",
    )
    assert resp.status_code == 401


def test_wrong_tenant_cannot_sync_other_tenant_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinned ctx.tenant_id=TENANT_B must not see TENANT_A's connectors,
    even when the path says TENANT_A."""
    connector = _FakeConnector()
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    # Registry only has TENANT_A's connector.
    monkeypatch.setattr(
        registry_mod,
        "get_tenant_connectors",
        lambda tid: {CONNECTOR_ID: connector} if tid == TENANT_A else {},
    )
    # Pin context to TENANT_B — path still says TENANT_A.
    client = TestClient(_build_app(pinned_tenant=TENANT_B))
    resp = client.post(
        f"/api/v1/integrations/sync/{TENANT_A}",
        json={"connector_id": CONNECTOR_ID},
    )
    # Handler uses ctx.tenant_id, so lookup is under B → 404.
    assert resp.status_code == 404


def test_configure_writes_under_ctx_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class _Cls:
        def __init__(self, config):
            self.config = config
            self.status = ConnectionStatus.CONNECTED

        def get_connector_info(self):
            return {"category": "food_safety"}

    def _create(tid, cid, config):
        seen["tenant_id"] = tid
        seen["config_tenant"] = config.tenant_id
        c = _FakeConnector()
        c.status = ConnectionStatus.CONNECTED
        return c

    monkeypatch.setattr(registry_mod, "get_connector_class", lambda cid: _Cls)
    monkeypatch.setattr(registry_mod, "resolve_connector_id", lambda cid: cid)
    monkeypatch.setattr(registry_mod, "remove_connector", lambda tid, cid: None)
    monkeypatch.setattr(registry_mod, "get_or_create_connector", _create)

    # Path claims TENANT_B, but ctx is pinned to TENANT_A.
    client = TestClient(_build_app(pinned_tenant=TENANT_A))
    resp = client.post(
        f"/api/v1/integrations/configure/{TENANT_B}",
        json={"connector_id": CONNECTOR_ID, "api_key": FAKE_API_KEY},
    )
    assert resp.status_code == 200, resp.text
    assert seen["tenant_id"] == TENANT_A
    assert seen["config_tenant"] == TENANT_A


def test_profile_create_writes_and_audits_under_ctx_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler pins to ctx.tenant_id: a path naming tenant B writes nothing for B."""
    sink = _install_fake_audit(monkeypatch)
    client = TestClient(_build_app(pinned_tenant=TENANT_A))
    resp = client.post(f"/api/v1/integrations/profiles/{TENANT_B}", json={"display_name": "Acme CSV"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["tenant_id"] == TENANT_A
    assert TENANT_B not in ir._profile_store
    assert list(ir._profile_store) == [TENANT_A]
    assert len(sink) == 1
    assert sink[0]["actor"].tenant_id == TENANT_A
    assert sink[0]["resource"].tenant_id == TENANT_A
    assert sink[0]["details"]["tenant_id"] == TENANT_A


def test_profile_create_for_other_tenant_rejected_by_tenant_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the real tenant guard, a tenant A key on tenant B's path is refused: no write, no audit."""
    from types import SimpleNamespace

    import app.webhook_compat as webhook_compat

    async def _key_for_tenant_a(*, request, x_regengine_api_key=None):
        key = SimpleNamespace(key_id="key-tenant-a", tenant_id=TENANT_A, scopes=["*"])
        request.state.api_key = key
        return key

    # Only authentication is faked; _verify_api_key, require_tenant_context
    # and resolve_tenant_context run for real.
    monkeypatch.setattr(webhook_compat, "require_api_key", _key_for_tenant_a)
    sink = _install_fake_audit(monkeypatch)
    app = _build_app(authed=False)
    client = TestClient(app)

    rejected = client.post(f"/api/v1/integrations/profiles/{TENANT_B}", json={"display_name": "Acme CSV"})
    assert rejected.status_code == 409, rejected.text
    assert "E_TENANT_MISMATCH" in rejected.text
    assert ir._profile_store == {}
    assert sink == []

    # A body-level tenant claim for B is refused the same way.
    body_claim = client.post(
        f"/api/v1/integrations/profiles/{TENANT_A}",
        json={"display_name": "Acme CSV", "tenant_id": TENANT_B},
    )
    assert body_claim.status_code in (409, 422), body_claim.text
    assert ir._profile_store == {}
    assert sink == []

    # The same key on its own tenant's path works and is attributed to A.
    ok = client.post(f"/api/v1/integrations/profiles/{TENANT_A}", json={"display_name": "Acme CSV"})
    assert ok.status_code == 200, ok.text
    assert list(ir._profile_store) == [TENANT_A]
    assert [call["details"]["tenant_id"] for call in sink] == [TENANT_A]


def test_integration_stays_out_of_production_enabled() -> None:
    """Regression guard: do not silently enable the held integration router."""
    from server.router_policy import PRODUCTION_ENABLED_ROUTERS, VALID_ROUTER_NAMES

    assert "integration" in VALID_ROUTER_NAMES
    assert "integration" not in PRODUCTION_ENABLED_ROUTERS
