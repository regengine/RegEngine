"""Offline regressions for the backend review boundaries in PR 3938."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from services.ingestion.tests.test_epcis_ledger_pg import _assert_disposable_urls, _event


@pytest.mark.parametrize("query", ["?host=remote.invalid", "?port=6543", "?service=external"])
def test_pg_guard_refuses_query_overrides(query, monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("REGENGINE_REQUIRE_DB", "1")
    runtime = make_url(f"postgresql://regengine@localhost/live_suite{query}")
    admin = make_url("postgresql://postgres@localhost/live_suite")
    with pytest.raises(AssertionError):
        _assert_disposable_urls(runtime, admin)
    with pytest.raises(AssertionError):
        _assert_disposable_urls(
            make_url("postgresql://regengine@localhost/live_suite"),
            make_url(f"postgresql://postgres@localhost/live_suite{query}"),
        )


def test_pg_guard_resolves_omitted_default_port(monkeypatch):
    monkeypatch.delenv("REGENGINE_REQUIRE_DB", raising=False)
    runtime = make_url("postgresql://regengine@localhost/live_suite")
    admin = make_url("postgresql://postgres@localhost/live_suite")
    with pytest.raises(AssertionError):
        _assert_disposable_urls(runtime, admin)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("REGENGINE_REQUIRE_DB", "1")
    _assert_disposable_urls(runtime, admin)
    with pytest.raises(AssertionError):
        _assert_disposable_urls(runtime.set(database="regengine"), admin.set(database="regengine"))


@pytest.mark.parametrize("covered", [None, True, False])
def test_real_ftl_normalization_keeps_epcis_ledger_binding(monkeypatch, covered):
    from app.epcis.persistence import _persist_prepared_event_in_session, _prepare_event_for_persistence
    from shared import canonical_persistence, cte_persistence, rules_engine
    from shared.cte_persistence.hashing import compute_canonical_event_hash

    tenant, event_id = str(uuid4()), str(uuid4())
    source = _event()
    source["productDescription"] = "Romaine lettuce"
    if covered is not None:
        source["ilmd"]["ftl_covered"] = covered
    prepared = _prepare_event_for_persistence(tenant, source)
    observed = {}

    class Legacy:
        def __init__(self, session):
            pass

        def store_event(self, **kwargs):
            projection = kwargs["canonical_event"]
            assert projection.kdes["ftl_covered"] is (True if covered is None else covered)
            observed["digest"] = compute_canonical_event_hash(event_id, tenant, projection)
            return SimpleNamespace(event_id=event_id, idempotent=False)

    class Canonical:
        def __init__(self, session, **kwargs):
            pass

        def set_tenant_context(self, tenant_id):
            assert tenant_id == tenant

        def persist_event(self, event):
            assert event.sha256_hash == observed["digest"] == event.compute_sha256_hash()
            assert str(event.event_id) == event_id
            assert event.normalized_payload["event_id"] == event_id
            assert event.idempotency_key == f"epcis-ledger-v1:{tenant}:{event_id}"
            return SimpleNamespace(success=True, event_id=event_id)

    monkeypatch.setenv("RULES_ENGINE_ENFORCE", "off")
    monkeypatch.setattr(cte_persistence, "CTEPersistence", Legacy)
    monkeypatch.setattr(canonical_persistence, "CanonicalEventStore", Canonical)
    monkeypatch.setattr(rules_engine, "RulesEngine", lambda _: SimpleNamespace(evaluate_event=lambda *a, **k: None))
    _, status = _persist_prepared_event_in_session(object(), tenant, prepared)
    assert status == 201
