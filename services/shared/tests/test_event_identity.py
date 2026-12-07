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
