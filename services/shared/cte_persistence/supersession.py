"""SQL for leaving out an event that a later event replaced (ADR-007).

``fsma.cte_events`` is append-only, so a completed EDI line keeps both its
first event and the event that completes it. ``fsma.cte_event_supersessions``
marks the first one, and every reader that reports events to a customer or a
regulator has to skip it. They all use the predicate built here.
"""

from __future__ import annotations

import re

_COLUMN = re.compile(r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?")

# The bind parameter the predicate compares the marker table's tenant with.
SUPERSEDED_TENANT_PARAM = "superseded_tenant_id"


def not_superseded(event_id: str) -> str:
    """Return the predicate "no later event replaced this one".

    ``event_id`` is a column reference of the surrounding query (for example
    ``"e.id"``), never a value. The query must also be given the parameters
    from :func:`superseded_params`.

    The marker table's tenant has a bind parameter of its own. The production
    catalog stores ``tenant_id`` as text on ``fsma.cte_events`` (see v128's
    ``_TEXT_TENANT_TABLES``), a database built by the alembic chain stores
    uuid, and the marker table is always uuid. A parameter takes the type of
    the first column it is compared with, so one parameter shared by both
    tables fails with ``uuid = text`` on production.
    """
    if not _COLUMN.fullmatch(event_id):
        raise ValueError(f"not a column reference: {event_id!r}")
    return (
        "NOT EXISTS (SELECT 1 FROM fsma.cte_event_supersessions s"
        f" WHERE s.tenant_id = :superseded_tenant_id AND s.superseded_event_id = {event_id})"
    )


def superseded_params(tenant_id: object) -> dict[str, str]:
    """Return the parameters :func:`not_superseded` needs, for one tenant.

    The value is sent as a string so that PostgreSQL gives it the marker
    table's uuid type, whatever type the caller holds the tenant id in.
    """
    return {SUPERSEDED_TENANT_PARAM: str(tenant_id)}
