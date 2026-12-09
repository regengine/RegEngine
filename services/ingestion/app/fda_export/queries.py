"""
SQL query builders and data-fetching helpers for FDA exports.

Extracted from fda_export_router.py — pure structural refactor.
"""

from __future__ import annotations

import logging
import os
from datetime import date as _date, datetime, time as _time, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException
from shared.cte_persistence.supersession import not_superseded, superseded_params
from shared.data_gap_tracking import fetch_gaps_open_at
from shared.tenant_context import set_tenant_guc_if_uuid
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..fda_export_service import CELL_RENDERING_VERSION

logger = logging.getLogger("fda-export")

# A completed EDI line's replaced event is not a record of its own (ADR-007).
_NOT_SUPERSEDED = not_superseded("e.id")


def _end_bound_utc(end_date: str) -> str:
    """Convert a user-supplied ``YYYY-MM-DD`` end-date to a strict
    UTC-based upper bound for the next day at 00:00.

    Callers use the returned value in a strict ``<`` comparison, which
    captures every event with ``event_timestamp`` on ``end_date`` in
    any timezone and avoids the server-timezone-dependent boundary
    drift from the old ``end_date + "T23:59:59"`` string concatenation
    (issue #1224). If the supplied value is not ISO ``YYYY-MM-DD`` we
    fall back to the raw string so upstream validation remains the
    authoritative source of 4xx responses.
    """
    try:
        parsed = _date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return end_date
    bound = datetime.combine(parsed + timedelta(days=1), _time(0, 0, 0), tzinfo=timezone.utc)
    return bound.isoformat()


def fetch_export_log_history(
    db_session,
    tenant_id: str,
    limit: int,
) -> list:
    """Query the FDA export audit log for a tenant."""
    rows = db_session.execute(
        text("""
            SELECT id, export_type, query_tlc, query_start_date, query_end_date,
                   record_count, export_hash, generated_by, generated_at
            FROM fsma.fda_export_log
            WHERE tenant_id = :tid
            ORDER BY generated_at DESC
            LIMIT :lim
        """),
        {"tid": tenant_id, "lim": limit},
    ).fetchall()
    return rows


def format_export_log_rows(rows, tenant_id: str) -> dict:
    """Convert raw export-log rows to the API response shape."""
    return {
        "tenant_id": tenant_id,
        "exports": [
            {
                "id": str(r[0]),
                "export_type": r[1],
                "query_tlc": r[2],
                "query_start_date": str(r[3]) if r[3] else None,
                "query_end_date": str(r[4]) if r[4] else None,
                "record_count": r[5],
                "export_hash": r[6],
                "generated_by": r[7],
                "generated_at": r[8].isoformat() if r[8] else None,
            }
            for r in rows
        ],
        "total": len(rows),
    }


def build_recall_where_clause(
    tenant_id: str,
    product: Optional[str],
    location: Optional[str],
    tlc: Optional[str],
    event_type: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[str, dict]:
    """Build a parameterized WHERE clause for recall-filtered queries.

    Returns (where_clause_sql, params_dict).
    """
    # #2897: ``rejected`` events have no KDE rows and no fsma.hash_chain
    # entry — writes.py states they must never be "included in FDA export".
    # ``warning`` events stay in: they are chained, complete records.
    conditions = ["e.tenant_id = :tid", "e.validation_status != 'rejected'"]
    params: dict = {"tid": tenant_id}

    if product:
        conditions.append("LOWER(e.product_description) LIKE LOWER(:product)")
        params["product"] = f"%{product}%"

    if location:
        conditions.append("(LOWER(e.location_name) LIKE LOWER(:loc) OR e.location_gln LIKE :loc_exact)")
        params["loc"] = f"%{location}%"
        params["loc_exact"] = f"%{location}%"

    if tlc:
        conditions.append("e.traceability_lot_code LIKE :tlc")
        params["tlc"] = f"%{tlc}%" if "%" not in tlc else tlc

    if event_type:
        conditions.append("e.event_type = :etype")
        params["etype"] = event_type

    if start_date:
        conditions.append("e.event_timestamp >= :start")
        params["start"] = start_date

    if end_date:
        # Use a strict ``<`` upper bound at the *next day* boundary in
        # UTC so we capture every event whose timestamp falls on
        # ``end_date`` regardless of server timezone (issue #1224).
        conditions.append("e.event_timestamp < :end")
        params["end"] = _end_bound_utc(end_date)

    where_clause = " AND ".join(conditions)
    return where_clause, params


def fetch_recall_events(db_session, where_clause: str, params: dict, limit: int = 10001) -> list:
    """Execute the recall-filtered query and return raw rows.

    Legacy-store reader, used when ``FDA_EXPORT_V1_READ_CANONICAL`` is off.
    Its canonical twin (:func:`fetch_recall_events_canonical`, proven
    byte-identical by tests/invariants/test_fda_export_v1_golden.py) is
    live in production since 2026-07-17; this path remains as the flag-off
    fallback until the default flips after the soak (WS-1, #1335 —
    docs/persistence/dual-write-cutover.md).

    ``limit`` defaults to 10001 so callers can detect overflow past the
    10000-row synchronous recall cap. Bind the limit; never interpolate it.
    """
    bound = dict(params)
    bound["lim"] = limit
    bound.update(superseded_params(params["tid"]))
    rows = db_session.execute(
        text(f"""
            SELECT
                e.id, e.event_type, e.traceability_lot_code, e.product_description,
                e.quantity, e.unit_of_measure, e.event_timestamp,
                e.location_gln, e.location_name, e.source, e.sha256_hash,
                h.chain_hash,
                (SELECT jsonb_object_agg(k.kde_key, k.kde_value)
                 FROM fsma.cte_kdes k WHERE k.cte_event_id = e.id AND k.tenant_id = :tid) AS kdes,
                e.ingested_at
            FROM fsma.cte_events e
            LEFT JOIN fsma.hash_chain h ON h.event_hash = e.sha256_hash AND h.tenant_id = :tid
            WHERE e.tenant_id = :tid AND {where_clause}
              -- A completed EDI line's replaced event is not a record of its own (ADR-007).
              AND {_NOT_SUPERSEDED}
            ORDER BY e.event_timestamp ASC
            LIMIT :lim
        """),
        bound,
    ).fetchall()
    return rows


def rows_to_event_dicts(rows) -> list[dict]:
    """Convert recall-query rows to FDA export event dicts."""
    events = []
    for row in rows:
        # SQLAlchemy Row objects — use tuple() for safe index access
        r = tuple(row)
        kdes = r[12] if r[12] else {}
        ts = r[6]
        if hasattr(ts, "isoformat"):
            ts = ts.isoformat()
        ingested = r[13]
        events.append(
            {
                "id": str(r[0]),
                "event_type": r[1],
                "traceability_lot_code": r[2],
                "product_description": r[3],
                "quantity": r[4],
                "unit_of_measure": r[5],
                "event_timestamp": str(ts) if ts else "",
                "location_gln": r[7],
                "location_name": r[8],
                "source": r[9],
                "sha256_hash": r[10],
                "chain_hash": r[11] or "",
                "kdes": kdes,
                "ingested_at": ingested.isoformat() if hasattr(ingested, "isoformat") else str(ingested or ""),
            }
        )
    return events


# ---------------------------------------------------------------------------
# WS-1b (#1335): canonical read path for the v1 recall export, behind a flag.
# ---------------------------------------------------------------------------
#
# ``fetch_recall_events`` reads the legacy ``fsma.cte_events``/``cte_kdes``
# store. Every legacy row is produced from a canonical event by
# ``shared.canonical_persistence.legacy_dual_write.dual_write_legacy``, whose
# mapping is deterministic and invertible from the canonical columns:
#
#     cte_events.id                  = event_id (verbatim)
#     product_description            = COALESCE(product_reference, '')
#     location_gln = location_name   = COALESCE(from_facility_reference,
#                                               to_facility_reference)  (#2535)
#     source                         = source_system
#     kdes (cte_kdes agg)            = kdes JSONB minus NULL-valued keys
#                                      (dual_write skips None values)
#     ingested_at                    = ingested_at (both DEFAULT now();
#                                      same transaction => same timestamp)
#     sha256_hash / chain_hash       = identical by construction (#1277)
#
# The canonical reader below applies that mapping in SQL so its output is
# byte-identical to the legacy reader on dual-written data — proven by the
# golden test (tests/invariants/test_fda_export_v1_golden.py) which runs
# BOTH readers over the same seeded corpus and asserts exact equality.
#
# Flag: FDA_EXPORT_V1_READ_CANONICAL (default OFF). Flipping it is a
# release/soak decision — see docs/persistence/dual-write-cutover.md.

FDA_EXPORT_V1_READ_CANONICAL_ENV = "FDA_EXPORT_V1_READ_CANONICAL"


def export_v1_reads_canonical() -> bool:
    """Is the v1 recall export flagged onto the canonical store?"""
    return os.getenv(FDA_EXPORT_V1_READ_CANONICAL_ENV, "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def build_recall_where_clause_canonical(
    tenant_id: str,
    product: Optional[str],
    location: Optional[str],
    tlc: Optional[str],
    event_type: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[str, dict]:
    """Canonical-store twin of ``build_recall_where_clause``.

    Same parameters, same semantics, filtered on the canonical columns the
    dual-write mapping derives the legacy columns from — so a filter that
    matched a legacy row matches its canonical twin and vice versa.
    """
    # #2897: only the current head of an amendment chain is exportable.
    # ``superseded`` is the pre-correction version the writer deliberately
    # leaves in place, ``rejected``/``draft`` were never exportable.
    conditions = ["e.tenant_id = :tid", "e.status = 'active'"]
    params: dict = {"tid": tenant_id}

    location_expr = "COALESCE(e.from_facility_reference, e.to_facility_reference)"

    if product:
        conditions.append("LOWER(COALESCE(e.product_reference, '')) LIKE LOWER(:product)")
        params["product"] = f"%{product}%"

    if location:
        conditions.append(f"(LOWER({location_expr}) LIKE LOWER(:loc) OR {location_expr} LIKE :loc_exact)")
        params["loc"] = f"%{location}%"
        params["loc_exact"] = f"%{location}%"

    if tlc:
        conditions.append("e.traceability_lot_code LIKE :tlc")
        params["tlc"] = f"%{tlc}%" if "%" not in tlc else tlc

    if event_type:
        conditions.append("e.event_type = :etype")
        params["etype"] = event_type

    if start_date:
        conditions.append("e.event_timestamp >= :start")
        params["start"] = start_date

    if end_date:
        conditions.append("e.event_timestamp < :end")
        params["end"] = _end_bound_utc(end_date)

    where_clause = " AND ".join(conditions)
    return where_clause, params


def fetch_recall_events_canonical(db_session, where_clause: str, params: dict, limit: int = 10001) -> list:
    """Canonical-store twin of ``fetch_recall_events``.

    Column order and shapes match the legacy SELECT exactly so
    ``rows_to_event_dicts`` consumes either reader's rows unchanged.
    NULL-valued KDEs are stripped to mirror dual_write_legacy's skip of
    ``None`` values.
    """
    bound = dict(params)
    bound["lim"] = limit
    rows = db_session.execute(
        text(f"""
            SELECT
                e.event_id, e.event_type, e.traceability_lot_code,
                COALESCE(e.product_reference, '') AS product_description,
                e.quantity, e.unit_of_measure, e.event_timestamp,
                COALESCE(e.from_facility_reference, e.to_facility_reference) AS location_gln,
                COALESCE(e.from_facility_reference, e.to_facility_reference) AS location_name,
                e.source_system AS source, e.sha256_hash,
                h.chain_hash,
                (SELECT jsonb_object_agg(kv.key, kv.value)
                 FROM jsonb_each(COALESCE(e.kdes, '{{}}'::jsonb)) kv
                 WHERE kv.value <> 'null'::jsonb) AS kdes,
                e.ingested_at
            FROM fsma.traceability_events e
            LEFT JOIN fsma.hash_chain h ON h.event_hash = e.sha256_hash AND h.tenant_id = :tid
            WHERE e.tenant_id = :tid AND {where_clause}
            ORDER BY e.event_timestamp ASC
            LIMIT :lim
        """),
        bound,
    ).fetchall()
    return rows


def attach_open_gaps(
    db_session,
    tenant_id: str,
    events: list[dict],
    *,
    as_of: Optional[datetime] = None,
) -> datetime:
    """Set ``open_data_gaps`` on each event and return the moment it describes.

    A gap belongs to a lot and CTE, so every row for that pair carries it.
    ``as_of`` defaults to now. Exporters record the returned moment as the
    audit row's ``generated_at`` and ``/export/verify`` passes that value back,
    so a gap that closes after the export does not change the regenerated
    bytes.

    A blank cell states that no gap was open, so a failed lookup stops the
    export with a 503 rather than emit rows it cannot vouch for. Scoped twice:
    the ``tenant_id`` predicate here and forced RLS on the table.
    """
    as_of = as_of or datetime.now(timezone.utc)
    lot_codes = {str(event.get("traceability_lot_code") or "") for event in events}
    try:
        set_tenant_guc_if_uuid(db_session, tenant_id)
        gaps = fetch_gaps_open_at(db_session, tenant_id, lot_codes, as_of)
    except SQLAlchemyError as exc:
        logger.error(
            "fda_export_open_gap_lookup_failed",
            extra={"tenant_id": tenant_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "FDA export halted: open data gaps could not be read, so the "
                "export cannot state which rows have an outstanding item."
            ),
        ) from exc
    for event in events:
        lot_code = str(event.get("traceability_lot_code") or "").strip()
        cte_type = str(event.get("event_type") or "").strip().lower()
        event["open_data_gaps"] = list(gaps.get((lot_code, cte_type), ()))
    return as_of


def _verify_chain_for_export(persistence, db_session, tenant_id: str):
    """Chain verification for export handlers, honoring the WS-1b flag.

    ``CHAIN_VERIFY_READ_CANONICAL`` defaults ON since #3039: the
    export's X-Chain-Integrity evidence verifies the canonical chain
    (``verify_chain_canonical``, #2506), which recomputes event digests
    from row content — the legacy verifier only re-links stored hashes
    and cannot detect content tampering. Both result types expose
    ``.valid``/``.errors``, which is all the export handlers consume.
    ``=0`` remains as an emergency rollback —
    docs/persistence/dual-write-cutover.md.
    """
    from shared.canonical_persistence.verification import chain_verify_reads_canonical

    if chain_verify_reads_canonical():
        from shared.canonical_persistence import CanonicalEventStore

        return CanonicalEventStore(db_session, dual_write=False).verify_chain_canonical(tenant_id)
    return persistence.verify_chain(tenant_id=tenant_id)


# Row cap for the full-tenant export. Shared so the exporter and
# ``/export/verify`` can never truncate at different points (#2898).
FULL_EXPORT_LIMIT = 10000

# ``fda_export_log.export_type`` values whose rows are full-tenant exports
# (no ``query_tlc``) and are therefore reproducible via
# :func:`reconstruct_full_export_events`. The ``fda_spreadsheet`` /
# ``fda_package`` pair predates the ``fda_export_all*`` names and is kept
# so historical audit rows stay verifiable.
FULL_EXPORT_TYPES = frozenset(
    {
        "fda_export_all",
        "fda_export_all_package",
        "fda_spreadsheet",
        "fda_package",
    }
)


class ExportOverflowError(RuntimeError):
    """The ``/export/all`` package cannot be delivered complete (#2860).

    ``query_events_by_tlcs`` truncates server-side with ``LIMIT`` and returns a
    bare list, so a package cut at the limit was indistinguishable from one that
    fit. Worse, the ``X-Truncated`` header was computed from the *seed* count
    while the bytes were built from the strictly larger transformation-link
    expansion — so the common case was an incomplete FSMA 204 records-request
    package that reported itself complete.

    Refusing with 413 matches the rest of the export surface (``/export/v2`` and
    ``/v1/fsma/audit/spreadsheet`` both refuse rather than truncate). For a
    regulatory package a refusal the caller must handle is strictly safer than a
    silent partial the recipient would have to notice a header to detect.
    """

    def __init__(self, *, available: int, limit: int, stage: str) -> None:
        self.available = available
        self.limit = limit
        self.stage = stage
        super().__init__(
            f"FDA export exceeds the {limit}-event synchronous limit "
            f"(at least {available} events matched at the {stage} stage)."
        )


def reconstruct_full_export_events(
    persistence,
    *,
    tenant_id: str,
    start_date: Optional[str],
    end_date: Optional[str],
    event_type: Optional[str],
    limit: int = FULL_EXPORT_LIMIT,
) -> tuple[list[dict], int]:
    """Build the ``/export/all`` event set. Single source of truth (#2898).

    ``/export/verify`` must regenerate the exporter's bytes exactly, so both
    sides call this one function. Previously the exporter used the set-based
    ``query_events_by_tlcs`` (#2515) while the verifier re-derived the set
    with a per-seed ``query_events_by_tlc`` fan-out; the two produced the
    same rows in a different order, and the resulting hash difference was
    reported to auditors as ``MISMATCH_DETECTED`` on untampered data.

    Seed order is preserved (``dict.fromkeys``, not ``set``) so the
    reconstruction is deterministic across processes.

    Returns ``(deduplicated_events, total_seed_events)``.
    """
    seed_events, total = persistence.query_all_events(
        tenant_id=tenant_id,
        start_date=start_date,
        end_date=end_date,
        event_type=event_type,
        limit=limit,
    )
    # ``total`` is a true COUNT(*), independent of ``limit`` — so a seed set
    # larger than the limit means the package would be built from a partial
    # seed list. Refuse rather than deliver it (#2860).
    # ``total`` is Optional in practice: some persistence backends (and the
    # spreadsheet path's stub) return None rather than a count. Only refuse on a
    # count we actually have — the expansion guard below is unconditional and
    # still bounds the delivered package.
    if total is not None and total > limit:
        raise ExportOverflowError(available=total, limit=limit, stage="seed query")

    # Expand every distinct seed TLC through transformation_links in a
    # bounded number of round-trips.
    tlcs = list(dict.fromkeys(evt["traceability_lot_code"] for evt in seed_events))
    # Request one row past the limit purely as an overflow sentinel: the
    # expansion returns strictly more events than the seed set, so a seed count
    # within the limit does not bound this query (#2860).
    full_events = persistence.query_events_by_tlcs(
        tenant_id=tenant_id,
        tlcs=tlcs,
        start_date=start_date,
        end_date=end_date,
        limit=limit + 1,
    )
    if len(full_events) > limit:
        raise ExportOverflowError(available=len(full_events), limit=limit, stage="transformation-link expansion")

    # Deduplicate by event id (defensive — the set-based query returns each
    # event once, but a transformation link shared by two seeds must not
    # double-count).
    seen: set = set()
    deduped: list[dict] = []
    for event in full_events:
        event_id = event["id"]
        if event_id in seen:
            continue
        seen.add(event_id)
        deduped.append(event)

    return deduped, total


class AuditLogWriteError(RuntimeError):
    """Raised when the FDA export audit log write fails.

    FSMA 204 audit-integrity controls require that every export be paired
    with an immutable audit-trail row. Silently swallowing a log write
    failure would produce an export with no record of who or when —
    exactly the chain-of-custody gap §1.1455(c) is meant to prevent.
    """


def log_recall_export(
    db_session,
    tenant_id: str,
    events: list[dict],
    export_hash: str,
    format: str,
    tlc: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    *,
    user_id: Optional[str] = None,
    user_email: Optional[str] = None,
    request_id: Optional[str] = None,
    user_agent: Optional[str] = None,
    source_ip: Optional[str] = None,
    product: Optional[str] = None,
    location: Optional[str] = None,
    event_type: Optional[str] = None,
    include_pii: bool = False,
    generated_at: Optional[datetime] = None,
) -> None:
    """Write the recall-export audit log entry.

    Raises :class:`AuditLogWriteError` on any DB failure. Callers must
    surface the error as a 5xx so the export does not succeed without
    its log row (issue #1215).

    Extra identity fields (``user_id``, ``user_email``, ``request_id``,
    ``user_agent``, ``source_ip``) and filter metadata are written to
    ``fda_export_log`` columns when available and logged at INFO level
    unconditionally so the chain-of-custody is preserved even if the
    underlying column schema has not yet been migrated (issue #1205).
    """
    filters_applied = {
        "product": product,
        "location": location,
        "tlc": tlc,
        "event_type": event_type,
        "start_date": start_date,
        "end_date": end_date,
    }
    try:
        # Best-effort INSERT into fda_export_log with the canonical
        # columns. Rich identity / filter metadata goes through
        # ``initiated_at``, ``user_id``, ``user_agent`` etc. when the
        # columns exist; callers that run against an older schema will
        # simply raise and get caught below, and the structured logger
        # emission still captures the full record for downstream
        # shipping to the audit backend.
        db_session.execute(
            text("""
                INSERT INTO fsma.fda_export_log
                (tenant_id, export_type, record_count, export_hash,
                 generated_by, query_tlc, query_start_date, query_end_date,
                 include_pii, generated_at, cell_rendering_version)
                VALUES (:tid, :etype, :cnt, :hash, :generated_by,
                        :tlc, :sd, :ed, :pii,
                        COALESCE(CAST(:generated_at AS timestamptz), now()),
                        :cell_rendering_version)
            """),
            {
                "tid": tenant_id,
                "cnt": len(events),
                "hash": export_hash,
                "etype": "recall_package" if format == "package" else "recall",
                "generated_by": user_id or ("api_recall_package" if format == "package" else "api_recall"),
                "tlc": tlc,
                "sd": start_date,
                "ed": end_date,
                "pii": bool(include_pii),
                "generated_at": generated_at,
                # Recall CSVs and packages are rendered by the current cell
                # rendering, so record it like log_v2_export does. Without it
                # the row reads as pre-#3947 and the verifier would also accept
                # hashes from older renderings (SEL-665).
                "cell_rendering_version": CELL_RENDERING_VERSION,
            },
        )
        db_session.commit()
    except Exception as exc:
        logger.error(
            "fda_recall_export_audit_log_failed",
            extra={
                "tenant_id": tenant_id,
                "user_id": user_id,
                "request_id": request_id,
                "export_hash": export_hash[:16] if export_hash else None,
                "record_count": len(events),
                "error": str(exc),
            },
            exc_info=True,
        )
        try:
            db_session.rollback()  # Clean session state for subsequent ops
        except Exception:
            pass
        raise AuditLogWriteError(
            "FDA recall export audit log write failed; export aborted to preserve FSMA 204 chain-of-custody."
        ) from exc

    # Structured audit trail line — captured by log shippers even when
    # the DB write succeeds, so the full identity + filter context is
    # always preserved (issue #1205).
    logger.info(
        "fda_recall_export_audit",
        extra={
            "tenant_id": tenant_id,
            "user_id": user_id,
            "user_email": user_email,
            "request_id": request_id,
            "user_agent": user_agent,
            "source_ip": source_ip,
            "export_type": "recall_package" if format == "package" else "recall",
            "export_hash": export_hash,
            "record_count": len(events),
            "filters_applied": filters_applied,
            "pii_included": bool(include_pii),
            "initiated_at_utc": datetime.now(timezone.utc).isoformat(),
        },
    )


def build_v2_where_clause(
    tenant_id: str,
    tlc: Optional[str],
    event_type: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[str, dict[str, Any]]:
    """Build a parameterized WHERE clause for the v2 canonical model query.

    Returns (where_clause_sql, params_dict).
    """
    # #2897: same canonical lifecycle filter as
    # ``build_recall_where_clause_canonical`` — without it every amended
    # event is emitted twice (superseded row beside its active correction).
    conditions = ["e.tenant_id = :tid", "e.status = 'active'"]
    params: dict[str, Any] = {"tid": tenant_id}

    if tlc:
        if "%" in tlc:
            conditions.append("e.traceability_lot_code LIKE :tlc")
        else:
            conditions.append("e.traceability_lot_code = :tlc")
        params["tlc"] = tlc

    if event_type:
        conditions.append("e.event_type = :etype")
        params["etype"] = event_type

    if start_date:
        conditions.append("e.event_timestamp >= :start")
        params["start"] = start_date

    if end_date:
        # Strict next-day UTC bound, see :func:`_end_bound_utc`
        # (issue #1224).
        conditions.append("e.event_timestamp < :end")
        params["end"] = _end_bound_utc(end_date)

    where_clause = " AND ".join(conditions)
    return where_clause, params


def fetch_v2_events(db_session, where_clause: str, params: dict) -> list:
    """Execute the v2 canonical-model query with rule evaluations.

    ``fsma.traceability_events`` has no ``product_description`` /
    ``location_gln`` / ``location_name`` / ``source`` / ``provenance``
    columns — those are legacy ``cte_events`` names. The canonical
    columns are aliased back to the legacy names here using the same
    dual-write mapping as :func:`fetch_recall_events_canonical`, so
    ``v2_rows_to_event_dicts`` and the CSV/package builders consume the
    rows unchanged. Likewise ``fsma.rule_definitions`` has ``title``
    (not ``rule_name``) and ``fsma.rule_evaluations`` has a text
    ``result`` (not a boolean ``passed``).

    Each ``rule_results`` entry carries the raw ``result`` enum
    (pass/fail/warn/skip/error) alongside a fail-closed ``passed``
    boolean (false for ``fail`` AND ``error``). The event-level
    ``evaluation_verdict`` / ``no_verdict_reason`` columns (v121) are
    projected so the CSV/package builders can distinguish a non-FTL
    no-verdict from a genuine PASS — per-rule rows alone cannot.
    """
    rows = db_session.execute(
        text(f"""
            SELECT
                e.event_id,
                e.event_type,
                e.traceability_lot_code,
                COALESCE(e.product_reference, '') AS product_description,
                e.quantity,
                e.unit_of_measure,
                e.event_timestamp,
                COALESCE(e.from_facility_reference, e.to_facility_reference) AS location_gln,
                COALESCE(e.from_facility_reference, e.to_facility_reference) AS location_name,
                e.source_system AS source,
                e.sha256_hash,
                e.chain_hash,
                e.kdes,
                e.provenance_metadata AS provenance,
                -- aggregate rule evaluation results per event
                COALESCE(
                    jsonb_agg(
                        jsonb_build_object(
                            'rule_name', rd.title,
                            'result', re.result,
                            -- fail-closed boolean: 'error' is an evaluator
                            -- crash and must never read as passed. warn/skip
                            -- are not failures (auditor_router semantics).
                            'passed', (re.result NOT IN ('fail', 'error')),
                            'why_failed', re.why_failed
                        )
                    ) FILTER (WHERE re.rule_id IS NOT NULL),
                    '[]'::jsonb
                ) AS rule_results,
                e.ingested_at,
                e.evaluation_verdict,
                e.no_verdict_reason
            FROM fsma.traceability_events e
            LEFT JOIN fsma.rule_evaluations re
                ON re.event_id = e.event_id AND re.tenant_id = :tid
            LEFT JOIN fsma.rule_definitions rd ON rd.rule_id = re.rule_id
            WHERE e.tenant_id = :tid AND {where_clause}
            GROUP BY
                e.event_id, e.event_type, e.traceability_lot_code,
                e.product_reference, e.quantity, e.unit_of_measure,
                e.event_timestamp, e.from_facility_reference,
                e.to_facility_reference, e.source_system, e.sha256_hash,
                e.chain_hash, e.kdes, e.provenance_metadata,
                e.ingested_at, e.evaluation_verdict, e.no_verdict_reason
            ORDER BY e.event_timestamp ASC
            LIMIT 10001
        """),
        params,
    ).fetchall()
    return rows


def v2_rows_to_event_dicts(rows) -> list[dict]:
    """Convert v2 canonical-model rows to event dicts with rule results."""
    import json

    events: list[dict] = []
    for row in rows:
        r = tuple(row)
        kdes = r[12] if r[12] else {}
        provenance = r[13] if r[13] else {}
        rule_results_raw = r[14] if r[14] else []
        ingested = r[15]
        # v121 event-level verdict columns; absent on pre-migration fixtures.
        evaluation_verdict = r[16] if len(r) > 16 else None
        no_verdict_reason = r[17] if len(r) > 17 else None
        ts = r[6]
        if hasattr(ts, "isoformat"):
            ts = ts.isoformat()

        # Normalize rule_results: parse from JSON string if needed
        if isinstance(rule_results_raw, str):
            try:
                rule_results_raw = json.loads(rule_results_raw)
            except (json.JSONDecodeError, TypeError):
                rule_results_raw = []

        events.append(
            {
                "id": str(r[0]),
                "event_type": r[1],
                "traceability_lot_code": r[2],
                "product_description": r[3],
                "quantity": r[4],
                "unit_of_measure": r[5],
                "event_timestamp": str(ts) if ts else "",
                "location_gln": r[7],
                "location_name": r[8],
                "source": r[9],
                "sha256_hash": r[10],
                "chain_hash": r[11] or "",
                "kdes": kdes,
                "provenance": provenance,
                "rule_results": rule_results_raw,
                "evaluation_verdict": evaluation_verdict,
                "no_verdict_reason": no_verdict_reason,
                "ingested_at": ingested.isoformat() if hasattr(ingested, "isoformat") else str(ingested or ""),
            }
        )
    return events


def log_v2_export(
    db_session,
    tenant_id: str,
    events: list[dict],
    export_hash: str,
    format: str,
    tlc: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    *,
    user_id: Optional[str] = None,
    user_email: Optional[str] = None,
    request_id: Optional[str] = None,
    user_agent: Optional[str] = None,
    source_ip: Optional[str] = None,
    include_pii: bool = False,
    event_type: Optional[str] = None,
    generated_at: Optional[datetime] = None,
) -> None:
    """Write the v2 export audit log entry.

    Raises :class:`AuditLogWriteError` on DB failure, for the same
    reason as :func:`log_recall_export` (issues #1205, #1215).
    """
    try:
        db_session.execute(
            text("""
                INSERT INTO fsma.fda_export_log
                (tenant_id, export_type, record_count, export_hash, generated_by,
                 query_tlc, query_start_date, query_end_date,
                 include_pii, query_event_type, generated_at,
                 cell_rendering_version)
                VALUES (:tid, :etype, :cnt, :hash, :generated_by, :tlc, :sd, :ed,
                        :pii, :qetype, COALESCE(CAST(:generated_at AS timestamptz), now()),
                        :cell_rendering_version)
            """),
            {
                "tid": tenant_id,
                "cnt": len(events),
                "hash": export_hash,
                "etype": "v2_package" if format == "package" else "v2_spreadsheet",
                "generated_by": user_id or ("api_v2_package" if format == "package" else "api_v2"),
                "tlc": tlc,
                "sd": start_date,
                "ed": end_date,
                "pii": bool(include_pii),
                "qetype": event_type,
                "generated_at": generated_at,
                "cell_rendering_version": CELL_RENDERING_VERSION,
            },
        )
        db_session.commit()
    except Exception as exc:
        logger.error(
            "fda_v2_export_audit_log_failed",
            extra={
                "tenant_id": tenant_id,
                "user_id": user_id,
                "request_id": request_id,
                "export_hash": export_hash[:16] if export_hash else None,
                "record_count": len(events),
                "error": str(exc),
            },
            exc_info=True,
        )
        try:
            db_session.rollback()
        except Exception:
            pass
        raise AuditLogWriteError(
            "FDA v2 export audit log write failed; export aborted to preserve FSMA 204 chain-of-custody."
        ) from exc

    logger.info(
        "fda_v2_export_audit",
        extra={
            "tenant_id": tenant_id,
            "user_id": user_id,
            "user_email": user_email,
            "request_id": request_id,
            "user_agent": user_agent,
            "source_ip": source_ip,
            "export_type": "v2_package" if format == "package" else "v2_spreadsheet",
            "export_hash": export_hash,
            "record_count": len(events),
            "filters_applied": {
                "tlc": tlc,
                "start_date": start_date,
                "end_date": end_date,
                "event_type": event_type,
            },
            "pii_included": bool(include_pii),
            "initiated_at_utc": datetime.now(timezone.utc).isoformat(),
        },
    )


def fetch_trace_graph_data(
    db_session,
    persistence,
    tenant_id: str,
    tlc: str,
    depth: int,
    direction: str = "both",
) -> dict:
    """Fetch the transformation trace graph for a TLC.

    ``direction`` is ``forward`` (downstream outputs), ``backward``
    (upstream inputs) or ``both`` (the union of the two directed walks).
    Returns a dict with nodes, edges, summary stats, the ``direction``
    walked and ``depth_exhausted``: True when a lot was reached at
    ``depth`` and not expanded, so the graph may continue past what is
    returned.
    """
    expansion = persistence._expand_tlcs_detailed(tenant_id=tenant_id, seed_tlc=tlc, depth=depth, direction=direction)
    linked_tlcs = expansion.tlcs
    reached_via = expansion.reached_via

    # Fetch event counts per TLC in one query
    if linked_tlcs:
        placeholders = ", ".join(f":tlc_{i}" for i in range(len(linked_tlcs)))
        params: dict = {"tid": tenant_id, **superseded_params(tenant_id)}
        for i, t in enumerate(linked_tlcs):
            params[f"tlc_{i}"] = t
        count_rows = db_session.execute(
            text(f"""
                SELECT e.traceability_lot_code, COUNT(*) as event_count,
                       MIN(e.event_timestamp) as first_event,
                       MAX(e.event_timestamp) as last_event
                FROM   fsma.cte_events e
                WHERE  e.tenant_id = :tid
                  AND  e.traceability_lot_code IN ({placeholders})
                  AND  e.validation_status != 'rejected'
                  -- A completed EDI line's replaced event is not a record of its own (ADR-007).
                  AND  {_NOT_SUPERSEDED}
                GROUP BY e.traceability_lot_code
            """),
            params,
        ).fetchall()
        tlc_stats = {
            row[0]: {
                "event_count": row[1],
                "first_event": row[2].isoformat() if row[2] else None,
                "last_event": row[3].isoformat() if row[3] else None,
            }
            for row in count_rows
        }
    else:
        tlc_stats = {}

    # Edges for the graph visualization: only links whose BOTH ends are
    # lots the directed walk returned, so ``nodes`` and ``edges`` describe
    # the same graph. A link touching one returned lot and one excluded
    # lot (a sibling branch, an opposite-direction neighbour, or a lot
    # past the depth limit) used to leak in through an OR predicate and
    # name lots absent from ``nodes``.
    node_set = set(linked_tlcs)
    link_rows = db_session.execute(
        text("""
            SELECT input_tlc, output_tlc, process_type, confidence_score
            FROM   fsma.transformation_links
            WHERE  tenant_id = :tid
              AND  input_tlc = ANY(:tlcs)
              AND  output_tlc = ANY(:tlcs)
        """),
        {"tid": tenant_id, "tlcs": linked_tlcs},
    ).fetchall()
    edges = [
        {
            "input_tlc": row[0],
            "output_tlc": row[1],
            "process_type": row[2],
            "confidence_score": float(row[3]) if row[3] is not None else None,
        }
        for row in link_rows
        # Defence in depth for persistence stubs and older catalogs: the
        # SQL already restricts both ends.
        if row[0] in node_set and row[1] in node_set
    ]

    def _role(t: str) -> str:
        # The role comes from the walk that reached the lot, not from a
        # direct edge to the seed: a lot two hops downstream used to be
        # labelled "upstream" because only seed-adjacent edges were checked.
        if t == tlc:
            return "seed"
        via = reached_via.get(t)
        if via is None:
            # Persistence without reach data (older stubs): fall back to
            # the seed-adjacent heuristic.
            return "downstream" if any(e["input_tlc"] == tlc and e["output_tlc"] == t for e in edges) else "upstream"
        if via.get("downstream") and via.get("upstream"):
            return "both"
        return "downstream" if via.get("downstream") else "upstream"

    nodes = [
        {
            "tlc": t,
            "is_seed": t == tlc,
            "role": _role(t),
            "depth": reached_via.get(t, {}).get("depth"),
            **tlc_stats.get(t, {"event_count": 0, "first_event": None, "last_event": None}),
        }
        for t in linked_tlcs
    ]

    return {
        "seed_tlc": tlc,
        "tenant_id": tenant_id,
        "traversal_depth": depth,
        "direction": expansion.direction,
        # True when a lot sat at the depth limit unexpanded: the trace may
        # continue past these nodes. Never silently complete (#3701 S2).
        "depth_exhausted": expansion.depth_exhausted,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "nodes": nodes,
        "edges": edges,
        "total_events": sum(n["event_count"] for n in nodes),
    }
