"""Every reader that reports events skips a replaced EDI event the same way (ADR-007).

The predicate must not compare the marker table's ``tenant_id`` (uuid) with a
bind parameter that is also compared with ``fsma.cte_events.tenant_id``. The
production catalog stores that column as text (v128 ``_TEXT_TENANT_TABLES``),
so the shared parameter takes the text type and the statement fails with
``operator does not exist: uuid = text``. test_edi_line_completion_pg.py runs
the predicate against both column types on a real server.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from shared.cte_persistence.supersession import not_superseded

SERVICES = Path(__file__).resolve().parents[2]
MARKER_TABLE = "fsma.cte_event_supersessions"
# The one place that builds the predicate, and the registry that writes markers.
ALLOWED = {
    SERVICES / "shared/cte_persistence/supersession.py",
    SERVICES / "ingestion/app/edi_line_identity.py",
}
# Modules that read fsma.cte_events for a customer or a regulator.
READERS = (
    "shared/cte_persistence/queries.py",
    "ingestion/app/fda_export/queries.py",
    "ingestion/app/epcis_export.py",
    "ingestion/app/epcis/persistence.py",
    "ingestion/app/exchange_api.py",
)


def test_the_predicate_compares_tenants_as_text_without_a_bind_parameter() -> None:
    predicate = not_superseded("e.id", "e.tenant_id")
    assert predicate == (
        "NOT EXISTS (SELECT 1 FROM fsma.cte_event_supersessions s"
        " WHERE s.tenant_id::text = e.tenant_id::text AND s.superseded_event_id = e.id)"
    )
    assert ":" not in predicate.replace("::", "")


@pytest.mark.parametrize("column", ["e.id; DROP TABLE x", ":tid", "e.id)", "", "E.ID", "a.b.c"])
def test_only_a_column_reference_is_accepted(column: str) -> None:
    with pytest.raises(ValueError, match="not a column reference"):
        not_superseded(column, "e.tenant_id")
    with pytest.raises(ValueError, match="not a column reference"):
        not_superseded("e.id", column)


def test_no_module_writes_its_own_marker_predicate() -> None:
    offenders = [
        str(path.relative_to(SERVICES))
        for path in SERVICES.rglob("*.py")
        if "/tests/" not in path.as_posix()
        and path not in ALLOWED
        and MARKER_TABLE in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"use shared.cte_persistence.supersession.not_superseded in: {offenders}"


@pytest.mark.parametrize("reader", READERS)
def test_each_event_reader_uses_the_shared_predicate(reader: str) -> None:
    source = (SERVICES / reader).read_text(encoding="utf-8")
    assert re.search(r"\bnot_superseded\(", source), f"{reader} does not skip replaced events"


def test_the_registry_does_not_cast_an_event_table_tenant_to_uuid() -> None:
    """``fsma.cte_events`` and ``fsma.traceability_events`` may store tenant_id as text."""
    source = (SERVICES / "ingestion/app/edi_line_identity.py").read_text(encoding="utf-8")
    assert "e.tenant_id = CAST(" not in source
    assert "e.tenant_id = r.tenant_id" not in source
    assert "e.tenant_id = edi_line_identities.tenant_id" not in source
    assert "e.tenant_id = :" not in source
