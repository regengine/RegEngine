from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from shared.event_identity import (
    EventIdentityConflict,
    assert_same_fields,
    assert_stored_identity,
    identity_fields,
)


@pytest.mark.parametrize("canonical", [True, False])
@pytest.mark.parametrize("matches", [False, None])
def test_conflicting_or_missing_stored_identity_is_not_an_idempotent_success(canonical, matches):
    session = MagicMock()
    session.execute.return_value.fetchone.return_value = (matches,) if matches is not None else None
    with pytest.raises(EventIdentityConflict, match="E_EVENT_IDENTITY_CONFLICT"):
        assert_stored_identity(
            session, tenant_id="synthetic-tenant", event_id="synthetic-id",
            quantity=5, unit="kg", product="synthetic", canonical=canonical,
        )
    statement, params = session.execute.call_args.args
    assert "tenant_id=:tid" in str(statement)
    assert "synthetic-tenant" not in str(statement)
    assert params["tid"] == "synthetic-tenant"


@pytest.mark.parametrize("changed", [(2.0, "kg", "p"), (1.0, "lb", "p"), (1.0, "kg", "other")])
def test_pending_batch_conflicts_are_rejected(changed):
    with pytest.raises(EventIdentityConflict):
        assert_same_fields(identity_fields(1, "kg", "p"), changed)


def test_identical_fields_allow_safe_replay():
    assert_same_fields(identity_fields(1, "kg", None), identity_fields(1.0, "kg", ""))


def test_replay_quantity_uses_numeric_12_4_scale():
    """An unchanged resend must match the quantity the column actually stored.

    NUMERIC(12, 4) rounds 1.23456 to 1.2346 and 0.00015 to 0.0002. Comparing
    the original float to that stored value used to raise
    E_EVENT_IDENTITY_CONFLICT on the automatic retry. A difference that
    survives the scale, such as 1.23456 versus 1.2347, is still a conflict.
    """
    stored = identity_fields(Decimal("1.2346"), "kg", "lot")
    assert identity_fields(1.23456, "kg", "lot") == stored
    assert identity_fields(0.00015, "kg", "lot")[0] == Decimal("0.0002")
    assert identity_fields(7.00005, "kg", "lot")[0] == Decimal("7.0001")
    assert_same_fields(stored, identity_fields(1.23456, "kg", "lot"))
    with pytest.raises(EventIdentityConflict):
        assert_same_fields(stored, identity_fields(Decimal("1.2347"), "kg", "lot"))
    with pytest.raises(EventIdentityConflict):
        assert_same_fields(identity_fields(10, "kg", "lot"), identity_fields(20, "kg", "lot"))


@pytest.mark.parametrize("canonical", [True, False])
def test_stored_identity_binds_quantity_at_column_scale(canonical):
    session = MagicMock()
    session.execute.return_value.fetchone.return_value = (True,)
    assert_stored_identity(
        session, tenant_id="synthetic-tenant", event_id="synthetic-id",
        quantity=1.23456, unit="kg", product="synthetic", canonical=canonical,
    )
    statement, params = session.execute.call_args.args
    assert "CAST(:quantity AS numeric(12, 4))" in str(statement)
    assert params["quantity"] == Decimal("1.2346")


def test_conflict_audit_uses_static_reasons_and_authenticated_tenant(monkeypatch):
    from shared.event_identity import record_identity_rejection
    from shared.rules import rejection_audit
    from shared.tenant_context import get_rls_tenant_id

    tenant = "11111111-1111-1111-1111-111111111111"
    record = MagicMock(side_effect=lambda **kwargs: assert_tenant(kwargs))

    def assert_tenant(kwargs):
        assert get_rls_tenant_id() == tenant
        assert kwargs["tenant_id"] == tenant
        assert kwargs["reasons"]["code"] == "E_EVENT_IDENTITY_CONFLICT"
        assert "private" not in str(kwargs)

    monkeypatch.setattr(rejection_audit, "record_rejection", record)
    record_identity_rejection(
        tenant_id=tenant, conflict=EventIdentityConflict("private submitted contents"), source="webhook_compat",
    )
    record.assert_called_once()


def test_conflict_audit_failure_must_not_report_successful_rejection(monkeypatch):
    from fastapi import HTTPException
    from shared.event_identity import record_identity_rejection
    from shared.rules import rejection_audit

    monkeypatch.setattr(
        rejection_audit, "record_rejection",
        MagicMock(side_effect=rejection_audit.RejectionAuditUnavailable("synthetic failure")),
    )
    with pytest.raises(HTTPException) as exc:
        record_identity_rejection(
            tenant_id="11111111-1111-1111-1111-111111111111",
            conflict=EventIdentityConflict("synthetic conflict"), source="webhook_router_v2",
        )
    assert exc.value.status_code == 503
