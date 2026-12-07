"""Conflict checks for fields omitted from historical content-dedup keys."""

from sqlalchemy import text


class EventIdentityConflict(ValueError):
    """A retry names an existing identity but changes immutable record data."""

    client_safe = True

    def __init__(self, message, *, event_id=None):
        super().__init__(message)
        self.event_id = str(event_id) if event_id is not None else None


def record_identity_rejection(*, tenant_id, conflict, source):
    """Persist static tenant-scoped evidence independently of ingestion rollback."""
    from fastapi import HTTPException
    from shared.rules.rejection_audit import RejectionAuditUnavailable, record_rejection
    from shared.tenant_context import tenant_scope

    try:
        with tenant_scope(str(tenant_id)):
            record_rejection(
                tenant_id=str(tenant_id),
                event_id=conflict.event_id,
                rule_id=None,
                rule_version=None,
                reasons={"code": "E_EVENT_IDENTITY_CONFLICT", "reason": "Immutable replay content differs"},
                source=source,
                enforcement_mode="identity_conflict",
            )
    except RejectionAuditUnavailable:
        raise HTTPException(status_code=503, detail="Rejection audit storage is unavailable") from None


def identity_fields(quantity, unit, product):
    return float(quantity), unit, product or ""


def assert_same_fields(previous, incoming, *, event_id=None) -> None:
    if previous != incoming:
        raise EventIdentityConflict(
            "E_EVENT_IDENTITY_CONFLICT: quantity, unit or product differs from the stored event; "
            "use an explicit amendment rather than a conflicting retry.",
            event_id=event_id,
        )


def assert_stored_identity(session, *, tenant_id, event_id, quantity, unit, product, canonical: bool) -> None:
    # Both statements are fixed SQL; table/column names never come from callers.
    statement = (
        """SELECT (quantity IS NOT DISTINCT FROM :quantity
                   AND unit_of_measure IS NOT DISTINCT FROM :unit
                   AND COALESCE(product_reference, '') = :product) AS replay_content_matches
           FROM fsma.traceability_events WHERE tenant_id=:tid AND event_id=:event_id"""
        if canonical else
        """SELECT (quantity IS NOT DISTINCT FROM :quantity
                   AND unit_of_measure IS NOT DISTINCT FROM :unit
                   AND COALESCE(product_description, '') = :product) AS replay_content_matches
           FROM fsma.cte_events WHERE tenant_id=:tid AND id=:event_id"""
    )
    row = session.execute(text(statement), {
        "quantity": float(quantity), "unit": unit, "product": product or "",
        "tid": tenant_id, "event_id": str(event_id),
    }).fetchone()
    if not row or not row[0]:
        raise EventIdentityConflict(
            "E_EVENT_IDENTITY_CONFLICT: retry content does not match its stored event; "
            "use an explicit amendment.",
            event_id=event_id,
        )
