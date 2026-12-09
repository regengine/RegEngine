"""
Hash verification and export reproducibility proof.

Extracted from fda_export_router.py — pure structural refactor.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Query

from ..authz import require_permission
from ..export_models import ExportVerifyResponse
from ..fda_export_service import (
    CELL_RENDERING_VERSION,
    _generate_csv,
    _generate_csv_before_open_gaps,
    _generate_csv_earlier_numeric_cells,
    _generate_csv_v2,
)
from ..subscription_gate import require_active_subscription
from .queries import (
    FULL_EXPORT_TYPES,
    ExportOverflowError,
    attach_open_gaps,
    build_v2_where_clause,
    fetch_v2_events,
    reconstruct_full_export_events,
    v2_rows_to_event_dicts,
)

logger = logging.getLogger("fda-export")

# ``fda_export_log.export_type`` values produced by ``GET /export/v2``.
# V2 bytes carry four appended compliance columns, so regenerating them
# with the v1 CSV builder can never reproduce the stored hash — the v2
# canonical query plus ``_generate_csv_v2`` must be used instead (#2898
# follow-up: without this branch every v2 export verified as
# MISMATCH_DETECTED on untampered data).
V2_EXPORT_TYPES = frozenset({"v2_spreadsheet", "v2_package"})

# ``fda_export_log.export_type`` values produced by ``GET /export/recall``.
# A recall export matches the TLC as a substring and may also filter by
# product, location and event type, and none of those filters except the
# TLC are stored on the log row. Rebuilding one from ``query_tlc`` with the
# exact-match single-TLC lookup can therefore return different events and
# report an untampered export as MISMATCH_DETECTED, so these rows are never
# rebuilt, with or without a TLC.
RECALL_EXPORT_TYPES = frozenset({"recall", "recall_package"})


async def verify_export_handler(
    export_id: str,
    tenant_id: str,
):
    """Verify that an export can be reproduced with the same hash.

    This is the core logic for the /export/verify endpoint.
    """
    db_session = None
    try:
        from shared.cte_persistence import CTEPersistence
        from shared.database import SessionLocal
        from sqlalchemy import text as sql_text

        db_session = SessionLocal()
        persistence = CTEPersistence(db_session)

        # Look up the original export
        row = db_session.execute(
            sql_text("""
                SELECT export_type, query_tlc, query_start_date, query_end_date,
                       record_count, export_hash, generated_at, include_pii,
                       query_event_type, cell_rendering_version
                FROM fsma.fda_export_log
                WHERE id = :eid AND tenant_id = :tid
            """),
            {"eid": export_id, "tid": tenant_id},
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail=f"Export '{export_id}' not found")

        (
            export_type,
            original_tlc,
            start_date,
            end_date,
            original_count,
            original_hash,
            generated_at,
            include_pii,
            query_event_type,
            cell_rendering_version,
        ) = row

        start = str(start_date) if start_date else None
        end = str(end_date) if end_date else None

        # Decide reproducibility BEFORE touching the event tables.
        if export_type in V2_EXPORT_TYPES:
            reconstruction = "v2"
        elif export_type not in RECALL_EXPORT_TYPES and original_tlc:
            reconstruction = "single_tlc"
        elif export_type in FULL_EXPORT_TYPES:
            reconstruction = "full"
        else:
            # Recall exports can include product/location wildcard filters that are
            # not fully persisted in fda_export_log today (see RECALL_EXPORT_TYPES).
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Export type '{export_type}' is not fully reproducible from stored "
                    "audit filters. Verify via package manifest and chain artifact."
                ),
            )

        # #2898: ``include_pii`` decides whether five columns and the
        # Additional-KDEs blob carry real values or ``[REDACTED]``, so an
        # audit row that never recorded it cannot determine the exported
        # bytes. Fail closed with the same 409 shape rather than emit a
        # tamper verdict against an export we simply cannot regenerate.
        if include_pii is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Export '{export_id}' predates PII-disclosure capture in the "
                    "audit log, so its bytes cannot be regenerated deterministically. "
                    "This is not a tamper finding. Verify via package manifest and "
                    "chain artifact."
                ),
            )
        include_pii = bool(include_pii)

        # The row names the cell rendering that wrote its bytes. One this code
        # does not know cannot be regenerated, so fail closed the same way.
        if cell_rendering_version is not None and cell_rendering_version != CELL_RENDERING_VERSION:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Export '{export_id}' was written with cell rendering version "
                    f"{cell_rendering_version}, which this server cannot regenerate. "
                    "This is not a tamper finding. Verify via package manifest and "
                    "chain artifact."
                ),
            )

        # Re-query and re-generate deterministically based on stored query scope.
        if reconstruction == "v2":
            # Same query + row mapping + CSV builder the v2 exporter uses:
            # canonical store, stored CTE-type filter, compliance columns.
            where_clause, params = build_v2_where_clause(
                tenant_id=tenant_id,
                tlc=original_tlc,
                event_type=query_event_type,
                start_date=start,
                end_date=end,
            )
            v2_rows = fetch_v2_events(db_session, where_clause, params)
            if len(v2_rows) > 10000:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        "The stored export's scope no longer fits the synchronous "
                        "limit, so the bytes cannot be re-verified synchronously; "
                        "this is a scope limit, not an integrity failure."
                    ),
                )
            events = v2_rows_to_event_dicts(v2_rows)
        elif reconstruction == "single_tlc":
            events = persistence.query_events_by_tlc(
                tenant_id=tenant_id,
                tlc=original_tlc,
                start_date=start,
                end_date=end,
            )
        else:
            # Same helper the exporter uses — one algorithm, one row order.
            try:
                events, _total = reconstruct_full_export_events(
                    persistence,
                    tenant_id=tenant_id,
                    start_date=start,
                    end_date=end,
                    event_type=query_event_type,
                )
            except ExportOverflowError as exc:
                # #2860: the stored export's scope no longer fits the synchronous
                # limit, so the bytes cannot be regenerated. Say that plainly —
                # reporting MISMATCH_DETECTED here would accuse an untampered
                # export of corruption, the same false alarm #2898 fixed.
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"{exc} The export cannot be re-verified synchronously; "
                        "this is a scope limit, not an integrity failure."
                    ),
                ) from exc

        # Gaps as of the export, not now: one that has closed since must not
        # read as tampering.
        attach_open_gaps(db_session, tenant_id, events, as_of=generated_at)
        generate_csv = _generate_csv_v2 if reconstruction == "v2" else _generate_csv
        csv_content = generate_csv(events, include_pii=include_pii)
        regenerated_hash = hashlib.sha256(csv_content.encode("utf-8")).hexdigest()

        # An export logged before the Open Data Gaps column existed has the
        # older layout. Without this, every such export would read as tampered.
        #
        # An export logged before numeric cells kept plain numbers as they are
        # wrote ``'-18`` for a negative quantity or temperature and an empty
        # cell for a numeric-zero KDE. Those bytes are reproduced too, in both
        # layouts, so a rendering change does not read as tampering.
        #
        # Only a row without ``cell_rendering_version`` predates either change.
        # A row that has it was written by the current rendering, so no earlier
        # one is tried: otherwise an event whose blank KDE later became ``0``
        # would regenerate the original bytes and verify despite the change.
        if regenerated_hash != original_hash and cell_rendering_version is None:
            is_v2 = reconstruction == "v2"
            earlier_renderings = (
                lambda: _generate_csv_before_open_gaps(events, include_pii=include_pii, v2=is_v2),
                lambda: _generate_csv_earlier_numeric_cells(events, include_pii=include_pii, v2=is_v2),
                lambda: _generate_csv_before_open_gaps(
                    events, include_pii=include_pii, v2=is_v2, earlier_numeric_cells=True
                ),
            )
            for render in earlier_renderings:
                earlier_hash = hashlib.sha256(render().encode("utf-8")).hexdigest()
                if earlier_hash == original_hash:
                    regenerated_hash = earlier_hash
                    break

        match = regenerated_hash == original_hash

        return {
            "export_id": export_id,
            "original_hash": original_hash,
            "regenerated_hash": regenerated_hash,
            "hashes_match": match,
            "original_record_count": original_count,
            "current_record_count": len(events),
            # Current event rows, export-time gaps and a compatible CSV layout
            # are reconstructed, not today's export bytes or an immutable
            # event/version snapshot. A difference alone is not tampering.
            "data_integrity": "VERIFIED" if match else "MISMATCH_DETECTED",
            "reproduction_status": "MATCH" if match else "REPRODUCTION_MISMATCH",
            "verification_scope": "current_events_with_export_time_gaps_and_compatible_layout",
            "artifact_integrity": "NOT_ASSESSED",
            "original_generated_at": generated_at.isoformat() if generated_at else None,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }

    except HTTPException:
        raise
    except (ImportError, ValueError, RuntimeError, OSError) as e:
        logger.error("export_verify_failed", extra={"error": str(e)})
        raise HTTPException(status_code=500, detail="Verification failed. Check server logs for details.")
    finally:
        if db_session:
            db_session.close()
