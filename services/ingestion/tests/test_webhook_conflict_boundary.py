from importlib import import_module
from types import SimpleNamespace

import pytest
from shared.event_identity import EventIdentityConflict


def test_required_canonical_wrapper_does_not_turn_content_conflicts_into_500(monkeypatch):
    helper = import_module("app.webhook_router_v2.rules_eval")
    conflict = EventIdentityConflict("E_EVENT_IDENTITY_CONFLICT")

    def persist(*args, **kwargs):
        raise conflict

    monkeypatch.setattr(helper._pkg, "_persist_canonical_and_eval", persist)
    with pytest.raises(EventIdentityConflict) as error:
        helper._persist_required_canonical_and_eval(
            None, SimpleNamespace(traceability_lot_code="synthetic"), "synthetic-tenant", None,
        )
    assert error.value is conflict
