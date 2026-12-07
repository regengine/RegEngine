"""Conflict checks for fields omitted from historical content-dedup keys."""

from sqlalchemy import text


class EventIdentityConflict(ValueError):
    """A retry names an existing identity but changes immutable record data."""

    client_safe = True


def identity_fields(quantity, unit, product):
    return float(quantity), unit, product or ""


def assert_same_fields(previous, incoming) -> None:
    if previous != incoming:
        raise EventIdentityConflict(
            "E_EVENT_IDENTITY_CONFLICT: quantity, unit or product differs from the stored event; "
            "use an explicit amendment rather than a conflicting retry."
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
            "use an explicit amendment."
        )
