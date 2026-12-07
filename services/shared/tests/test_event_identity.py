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
