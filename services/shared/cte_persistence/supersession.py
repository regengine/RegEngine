"""SQL for leaving out an event that a later event replaced (ADR-007).

``fsma.cte_events`` is append-only, so a completed EDI line keeps both its
first event and the event that completes it. ``fsma.cte_event_supersessions``
marks the first one, and every reader that reports events to a customer or a
regulator has to skip it. They all use the predicate built here.
"""

from __future__ import annotations

import re

_COLUMN = re.compile(r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?")


def not_superseded(event_id: str, tenant_id: str) -> str:
    """Return the predicate "no later event replaced this one".

    ``event_id`` and ``tenant_id`` are column references of the surrounding
    query (for example ``"e.id"`` and ``"e.tenant_id"``), never values.

    The tenant comparison goes through ``text`` on both sides and uses no bind
    parameter. The production catalog stores ``tenant_id`` as text on
    ``fsma.cte_events`` (see v128's ``_TEXT_TENANT_TABLES``), a database built
    by the alembic chain stores uuid, and the marker table is always uuid. A
    bind parameter shared with the event table takes the event table's type,
    so ``s.tenant_id = :tid`` fails with ``uuid = text`` on production.
    """
    for column in (event_id, tenant_id):
        if not _COLUMN.fullmatch(column):
            raise ValueError(f"not a column reference: {column!r}")
    return (
        "NOT EXISTS (SELECT 1 FROM fsma.cte_event_supersessions s"
        f" WHERE s.tenant_id::text = {tenant_id}::text AND s.superseded_event_id = {event_id})"
    )
