"""FDA export-log support for the CTE persistence layer.

Mechanically extracted from ``core.py`` (file split — no logic changes).
``core.CTEPersistence`` composes this mixin.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional
from uuid import uuid4

from sqlalchemy import text


class ExportLogMixin:
    """Export audit-log methods — mixed into :class:`core.CTEPersistence`."""

    # ------------------------------------------------------------------
    # Export Support
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_export_fingerprint(
        *,
        tenant_id: str,
        export_type: str,
        query_tlc: Optional[str],
        query_start_date: Optional[str],
        query_end_date: Optional[str],
        record_count: int,
        export_hash: str,
        cell_rendering_version: Optional[int] = None,
    ) -> str:
        """Return a stable fingerprint for an FDA export.

        EPIC-L (#1655): the fingerprint feeds the partial UNIQUE index on
        ``fsma.fda_export_log (tenant_id, export_fingerprint)`` so that a
        retried export — same tenant, same window, same filters, same
        content hash — resolves to a single audit row. The content hash
        dominates the fingerprint: if the underlying CSV changes (a
        corrected event, a new record), the fingerprint changes and the
        second attempt lands a fresh row rather than masking the change.

        ``cell_rendering_version`` is part of the identity when it is set.
        Otherwise an export written by the current rendering, with the same
        bytes as a row logged before the version was captured, would resolve
        to that older row. Its version is NULL, so ``/export/verify`` would
        accept the earlier cell rendering for the new export. Omitted, the
        fingerprint is the one rows logged before v148 already carry.
        """
        fields = [
            str(tenant_id or ""),
            export_type or "",
            query_tlc or "",
            query_start_date or "",
            query_end_date or "",
            str(record_count),
            export_hash or "",
        ]
        if cell_rendering_version is not None:
            fields.append(f"cell_rendering_version={cell_rendering_version}")
        parts = "\x1f".join(fields)
        return hashlib.sha256(parts.encode("utf-8")).hexdigest()

    def log_export(
        self,
        tenant_id: str,
        export_hash: str,
        record_count: int,
        query_tlc: Optional[str] = None,
        query_start_date: Optional[str] = None,
        query_end_date: Optional[str] = None,
        generated_by: Optional[str] = None,
        export_type: str = "fda_spreadsheet",
        include_pii: bool = False,
        query_event_type: Optional[str] = None,
        generated_at: Optional[datetime] = None,
        cell_rendering_version: Optional[int] = None,
    ) -> str:
        """Log an FDA export event and return the export log ID.

        The insert is idempotent on ``(tenant_id, export_fingerprint)``:
        a second call for the same (tenant, window, filters, content
        hash) returns the pre-existing row's id rather than writing a
        duplicate audit entry (EPIC-L / #1655). Schemas that haven't
        migrated to add the ``export_fingerprint`` column still work —
        the ``INSERT ... ON CONFLICT`` clause degrades to a plain
        insert and the idempotency is simply not enforced.

        ``include_pii`` and ``query_event_type`` are the remaining inputs
        that change the exported bytes (#2898): ``include_pii`` swaps
        ``[REDACTED]`` into five columns, ``query_event_type`` narrows the
        seed set of a full-tenant export. ``/export/verify`` cannot
        regenerate a byte-identical CSV without them, and an export it
        cannot regenerate must fail closed rather than be reported as
        tampered — so both are recorded on the audit row. A schema that
        predates the v113 migration falls back to the legacy insert below,
        leaving them NULL, which the verifier reads as "not reproducible".

        ``generated_at`` is the moment the export's Open Data Gaps column
        describes, so ``/export/verify`` can read gaps as of the same moment.
        Omitted, the column default applies.

        ``cell_rendering_version`` names the cell rendering that wrote the
        exported bytes. ``/export/verify`` reproduces an earlier rendering
        only for a row that has none, so a caller that renders with the
        current code must pass it. A schema that predates the v148 migration
        falls back to the legacy insert below.
        """
        export_id = str(uuid4())
        fingerprint = self._compute_export_fingerprint(
            tenant_id=tenant_id,
            export_type=export_type,
            query_tlc=query_tlc,
            query_start_date=query_start_date,
            query_end_date=query_end_date,
            record_count=record_count,
            export_hash=export_hash,
            cell_rendering_version=cell_rendering_version,
        )
        try:
            row = self.session.execute(
                text(
                    """
                    INSERT INTO fsma.fda_export_log (
                        id, tenant_id, export_type, query_tlc,
                        query_start_date, query_end_date, record_count,
                        export_hash, generated_by, export_fingerprint,
                        include_pii, query_event_type, generated_at,
                        cell_rendering_version
                    ) VALUES (
                        :id, :tid, :etype, :tlc, :start, :end, :count,
                        :hash, :by, :fp, :pii, :qetype,
                        COALESCE(CAST(:generated_at AS timestamptz), now()),
                        :cell_rendering_version
                    )
                    ON CONFLICT (tenant_id, export_fingerprint)
                        WHERE export_fingerprint IS NOT NULL
                        DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": export_id,
                    "tid": tenant_id,
                    "etype": export_type,
                    "tlc": query_tlc,
                    "start": query_start_date,
                    "end": query_end_date,
                    "count": record_count,
                    "hash": export_hash,
                    "by": generated_by,
                    "fp": fingerprint,
                    "pii": bool(include_pii),
                    "qetype": query_event_type,
                    "generated_at": generated_at,
                    "cell_rendering_version": cell_rendering_version,
                },
            ).fetchone()
        except Exception:
            # Legacy schema fallback: the ``export_fingerprint`` column
            # isn't in ``fsma.fda_export_log`` yet, so the ON CONFLICT
            # clause has nowhere to land. Fall back to the pre-EPIC-L
            # insert shape — idempotency is lost until the v071
            # migration lands, but the audit row still gets written.
            self.session.execute(
                text(
                    """
                    INSERT INTO fsma.fda_export_log (
                        id, tenant_id, export_type, query_tlc,
                        query_start_date, query_end_date, record_count,
                        export_hash, generated_by
                    ) VALUES (
                        :id, :tid, :etype, :tlc, :start, :end, :count,
                        :hash, :by
                    )
                    """
                ),
                {
                    "id": export_id,
                    "tid": tenant_id,
                    "etype": export_type,
                    "tlc": query_tlc,
                    "start": query_start_date,
                    "end": query_end_date,
                    "count": record_count,
                    "hash": export_hash,
                    "by": generated_by,
                },
            )
            return export_id

        if row is not None:
            # Fresh insert — returned the newly minted id.
            return str(row[0])

        # ON CONFLICT DO NOTHING fired; look up the winning row's id so
        # callers always get a real export log id back rather than the
        # locally generated UUID that never landed.
        existing = self.session.execute(
            text(
                """
                SELECT id FROM fsma.fda_export_log
                WHERE tenant_id = :tid AND export_fingerprint = :fp
                LIMIT 1
                """
            ),
            {"tid": tenant_id, "fp": fingerprint},
        ).fetchone()
        if existing is None:
            # Extremely unlikely: conflict fired but the winning row
            # disappeared between statements. Fall through to a second
            # attempt rather than lying about success.
            raise RuntimeError(
                "log_export: ON CONFLICT fired but no matching row found "
                "for (tenant_id, export_fingerprint)"
            )
        return str(existing[0])
