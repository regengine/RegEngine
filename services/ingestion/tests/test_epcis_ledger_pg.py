"""Opt-in real PostgreSQL proof; only disposable loopback databases are accepted."""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from shared.db_url import sync_postgres_url
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

DATABASE = os.getenv("REGENGINE_EPCIS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE, reason="Explicit disposable PostgreSQL required")


def _assert_disposable_urls(runtime_url, admin_url):
    # libpq query parameters override URL host/port and may select a service
    # file. Refuse all query overrides before constructing either engine.
    assert not runtime_url.query and not admin_url.query
    assert runtime_url.username == "regengine"
    assert runtime_url.host == admin_url.host and runtime_url.host in {"127.0.0.1", "localhost"}
    runtime_port, admin_port = runtime_url.port or 5432, admin_url.port or 5432
    assert runtime_port == admin_port
    assert runtime_url.database == admin_url.database
    assert runtime_url.database not in {None, "", "postgres", "template0", "template1", "regengine"}
    if runtime_port == 5432:
        assert os.getenv("CI") == "true" and os.getenv("REGENGINE_REQUIRE_DB") == "1"
        assert runtime_url.database == "live_suite" and admin_url.username == "postgres"


@pytest.fixture
def epcis_session(monkeypatch):
    from shared.tenant_context import set_tenant_guc

    runtime_url = make_url(sync_postgres_url(DATABASE))
    admin_url = make_url(sync_postgres_url(os.environ["REGENGINE_EPCIS_ADMIN_DATABASE_URL"]))
    _assert_disposable_urls(runtime_url, admin_url)
    runtime, admin = create_engine(runtime_url), create_engine(admin_url)
    tenant = str(uuid4())
    with admin.begin() as connection:
        connection.execute(text(
            "INSERT INTO public.tenants(id,name,slug,status) VALUES (:id,:name,:slug,'active')"
        ), {"id": tenant, "name": "Synthetic EPCIS regression", "slug": f"epcis-{tenant}"})
    monkeypatch.setenv("RULES_ENGINE_ENFORCE", "off")
    monkeypatch.setenv("ENABLE_NEO4J_SYNC", "false")
    with Session(runtime) as session:
        set_tenant_guc(session, tenant)
        role = session.execute(text(
            "SELECT current_user,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )).one()
        assert tuple(role) == ("regengine", False, False)
        yield session, tenant
        session.rollback()
    runtime.dispose()
    admin.dispose()


def _event():
    return {
        "type": "ObjectEvent",
        "eventID": f"urn:uuid:{uuid4()}",
        "eventTime": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "eventTimeZoneOffset": "+00:00",
        "action": "OBSERVE",
        "bizStep": "urn:epcglobal:cbv:bizstep:shipping",
        "epcList": [f"urn:epc:id:sgtin:0614141.107346.{uuid4().hex}"],
        "readPoint": {"id": "urn:epc:id:sgln:0614141.07346.0"},
        "bizLocation": {"id": "urn:epc:id:sgln:0614141.07346.0"},
        "productDescription": "Synthetic traceability fixture",
        "ilmd": {"fsma:traceabilityLotCode": f"TEST-{uuid4()}"},
        "extension": {"quantityList": [{"quantity": 10, "uom": "KGM"}]},
    }


@pytest.mark.parametrize("variant", ["identical", "eventID", "productDescription"])
@pytest.mark.parametrize("product", ["Synthetic traceability fixture", "Romaine lettuce"])
def test_epcis_has_one_shared_id_and_bound_canonical_content(epcis_session, variant, product):
    from app.epcis.persistence import _persist_prepared_event_in_session, _prepare_event_for_persistence
    from shared.canonical_persistence import CanonicalEventStore

    session, tenant = epcis_session
    source = _event()
    source["productDescription"] = product
    prepared = _prepare_event_for_persistence(tenant, source)
    payload, status = _persist_prepared_event_in_session(session, tenant, prepared)
    assert status == 201
    session.flush()
    row = session.execute(text(
        """SELECT c.id,t.event_id,h.cte_event_id,c.sha256_hash,t.sha256_hash,h.event_hash,
                  c.chain_hash,t.chain_hash,h.chain_hash,t.idempotency_key
           FROM fsma.cte_events c
           JOIN fsma.traceability_events t ON t.tenant_id=c.tenant_id AND t.event_id=c.id
           JOIN fsma.hash_chain h ON h.tenant_id=t.tenant_id AND h.cte_event_id=t.event_id
           WHERE c.tenant_id=:tid"""
    ), {"tid": tenant}).one()
    assert str(row[0]) == str(row[1]) == str(row[2]) == payload["cte_id"]
    assert row[3] == row[4] == row[5]
    assert row[6] == row[7] == row[8]
    assert row[9] == f"epcis-ledger-v1:{tenant}:{payload['cte_id']}"
    verification = CanonicalEventStore(session, dual_write=False, meter_usage=False).verify_chain_canonical(tenant)
    assert verification.valid, verification.errors
    assert verification.events_without_chain_row == 0
    replay, replay_status = _persist_prepared_event_in_session(session, tenant, prepared)
    assert replay_status == 200 and replay["cte_id"] == payload["cte_id"]
    assert session.execute(text(
        "SELECT COUNT(*) FROM fsma.hash_chain WHERE tenant_id=:tid"
    ), {"tid": tenant}).scalar_one() == 1
    if variant != "identical":
        changed = {**source, variant: (
            f"urn:uuid:{uuid4()}" if variant == "eventID" else f"synthetic-distinct-{uuid4()}"
        )}
        _, changed_status = _persist_prepared_event_in_session(
            session, tenant, _prepare_event_for_persistence(tenant, changed),
        )
        assert changed_status == 201
        verification = CanonicalEventStore(session, dual_write=False, meter_usage=False).verify_chain_canonical(tenant)
        assert verification.valid, verification.errors
        assert verification.traceability_events_count == verification.chain_length == 2
    session.commit()
    from shared.tenant_context import set_tenant_guc

    set_tenant_guc(session, tenant)
    verification = CanonicalEventStore(session, dual_write=False, meter_usage=False).verify_chain_canonical(tenant)
    assert verification.valid, verification.errors
    assert verification.events_without_chain_row == 0


@pytest.mark.parametrize("canonical", [True, False], ids=["canonical", "legacy"])
@pytest.mark.parametrize("batch", [True, False], ids=["batch", "single"])
@pytest.mark.parametrize("field", ["quantity", "unit", "product"])
def test_conflicting_replay_preserves_existing_record(epcis_session, canonical, batch, field):
    from shared.canonical_event import normalize_epcis_event
    from shared.canonical_persistence import CanonicalEventStore
    from shared.cte_persistence import CTEPersistence
    from shared.event_identity import EventIdentityConflict

    session, tenant = epcis_session
    if canonical:
        event = normalize_epcis_event(_event(), tenant)
        store = CanonicalEventStore(session, dual_write=False, meter_usage=False)

        def write(value):
            return store.persist_events_batch([value]) if batch else store.persist_event(value)

        write(event)
        key = event.idempotency_key
        updates = {
            "event_id": uuid4(), "sha256_hash": None,
            {"quantity": "quantity", "unit": "unit_of_measure", "product": "product_reference"}[field]:
                {"quantity": 20, "unit": "LB", "product": "synthetic changed product"}[field],
        }
        variant = event.model_copy(update=updates, deep=True)
        variant.prepare_for_persistence()
        assert variant.idempotency_key == key, "Historical content keys must remain unchanged"
        count_query = "SELECT COUNT(*) FROM fsma.traceability_events WHERE tenant_id=:tid"
    else:
        event = {
            "event_type": "shipping", "traceability_lot_code": f"TEST-{uuid4()}",
            "quantity": 10, "unit_of_measure": "kg", "product_description": "synthetic product",
            "event_timestamp": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        }
        store = CTEPersistence(session)

        def write(value):
            return store.store_events_batch(tenant, [value]) if batch else store.store_event(tenant_id=tenant, **value)

        write(event)
        variant = {
            **event, {"quantity": "quantity", "unit": "unit_of_measure", "product": "product_description"}[field]:
                {"quantity": 20, "unit": "LB", "product": "synthetic changed product"}[field],
        }
        count_query = "SELECT COUNT(*) FROM fsma.cte_events WHERE tenant_id=:tid"
    with pytest.raises(EventIdentityConflict, match="E_EVENT_IDENTITY_CONFLICT"):
        with session.begin_nested():
            write(variant)
    assert session.execute(text(count_query), {"tid": tenant}).scalar_one() == 1


def test_identity_rejection_evidence_survives_ingest_rollback(epcis_session, monkeypatch):
    from shared import database
    from shared.event_identity import EventIdentityConflict, record_identity_rejection
    from shared.tenant_context import set_tenant_guc

    session, tenant = epcis_session

    def independent_session():
        audit = Session(session.get_bind())
        set_tenant_guc(audit, tenant)
        return audit

    monkeypatch.setattr(database, "SessionLocal", independent_session)
    savepoint = session.begin_nested()
    record_identity_rejection(
        tenant_id=tenant, conflict=EventIdentityConflict("synthetic"), source="webhook_compat",
    )
    savepoint.rollback()
    session.rollback()
    # The production-shaped runtime role may INSERT audit evidence but may not
    # read this audit table. Inspect the independently committed row using only
    # the already validated scratch-cluster administrator, not wider app grants.
    audit_admin = create_engine(sync_postgres_url(os.environ["REGENGINE_EPCIS_ADMIN_DATABASE_URL"]))
    try:
        with audit_admin.connect() as connection:
            row = connection.execute(text(
                """SELECT reasons, result FROM fsma.rule_rejections
                   WHERE tenant_id=:tid AND source='webhook_compat'"""
            ), {"tid": tenant}).one()
    finally:
        audit_admin.dispose()
    assert row[0]["code"] == "E_EVENT_IDENTITY_CONFLICT"
    assert row[1] == "rejected"
