"""Conflict checks for fields omitted from historical content-dedup keys."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import text

# cte_events.quantity and traceability_events.quantity are NUMERIC(12, 4).
# PostgreSQL rounds half away from zero when a float is stored. Replay checks
# have to use that same scale: comparing the original float to the rounded
# column rejects an unchanged resend (1.23456 is stored as 1.2346).
_QUANTITY_QUANTUM = Decimal("0.0001")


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


def persisted_quantity(quantity):
    """Quantity as NUMERIC(12, 4) will store it.

    ``str(float)`` is the shortest round-trip PostgreSQL uses before it
    applies the column scale. Quantizing the exact binary value instead
    rounds 0.00015 to 0.0001 while the column stores 0.0002.
    """
    if isinstance(quantity, bool) or quantity is None:
        raise TypeError("quantity must be a real number")
    try:
        decimal_quantity = quantity if isinstance(quantity, Decimal) else Decimal(str(quantity))
        if not decimal_quantity.is_finite():
            raise TypeError("quantity must be finite")
        return decimal_quantity.quantize(_QUANTITY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"quantity must be numeric, got {quantity!r}") from exc


def identity_fields(quantity, unit, product):
    return persisted_quantity(quantity), unit, product or ""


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
        """SELECT (quantity IS NOT DISTINCT FROM CAST(:quantity AS numeric(12, 4))
                   AND unit_of_measure IS NOT DISTINCT FROM :unit
                   AND COALESCE(product_reference, '') = :product) AS replay_content_matches
           FROM fsma.traceability_events WHERE tenant_id=:tid AND event_id=:event_id"""
        if canonical else
        """SELECT (quantity IS NOT DISTINCT FROM CAST(:quantity AS numeric(12, 4))
                   AND unit_of_measure IS NOT DISTINCT FROM :unit
                   AND COALESCE(product_description, '') = :product) AS replay_content_matches
           FROM fsma.cte_events WHERE tenant_id=:tid AND id=:event_id"""
    )
    row = session.execute(text(statement), {
        "quantity": persisted_quantity(quantity), "unit": unit, "product": product or "",
        "tid": tenant_id, "event_id": str(event_id),
    }).fetchone()
    if not row or not row[0]:
        raise EventIdentityConflict(
            "E_EVENT_IDENTITY_CONFLICT: retry content does not match its stored event; "
            "use an explicit amendment.",
            event_id=event_id,
        )
