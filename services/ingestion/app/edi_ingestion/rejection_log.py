"""EDI FSMA-rejection audit log (#1174).

When an inbound EDI document fails FSMAEvent schema validation it MUST
NOT flow into the canonical ingest stream — even in advisory mode.
Previously ``?strict=false`` persisted the failed event alongside valid
ones with ``fsma_validation_status=failed``, which polluted the FSMA
204 traceability graph and forced downstream consumers (FDA export,
recall simulator) to carry an exclusion filter on every read.

This module provides a dedicated rejection channel. The rejection is:

* written to ``fsma.edi_rejections`` before a rejection id is issued, so
  the evidence survives a restart. If that write fails the request fails
  with it;
* kept in an in-memory tenant-scoped ring buffer for this worker's recent
  rejections, capped per-tenant to bound memory under abuse;
* logged as a structured warning (`edi_fsma_rejection_recorded`) that names
  the reason and, for a date rejection, the rejected date value when it is
  4, 6 or 8 digits. Any other refused value is masked. The log line never carries
  the document or the extracted snapshot.
"""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from shared import edi_rejection_audit

logger = logging.getLogger("edi-ingestion")


_EDI_REJECTION_CAP_PER_TENANT = int(os.getenv("EDI_REJECTION_CAP_PER_TENANT", "1000"))

# Tenant-scoped in-memory rejection store. Outer dict is keyed by
# ``tenant_id``; inner OrderedDict is FIFO-evicted once full.
_edi_rejection_store: dict[str, "OrderedDict[str, dict]"] = {}

# An X12 date is 6 or 8 digits and an X12 time is 4, 6 or 8. The refused
# value is partner input and can be anything (a name, an email address, a
# phone number), so only an all-digit value of one of those lengths is logged.
# Anything else is masked; the stored rejection record keeps the original.
_LOGGED_DATE_DIGIT_COUNTS = frozenset({4, 6, 8})


def _loggable_rejected_date(value: Any) -> str | None:
    """Return the refused date/time for the log line, or a mask."""
    if value is None:
        return None
    text = str(value)
    if text.isascii() and text.isdigit() and len(text) in _LOGGED_DATE_DIGIT_COUNTS:
        return text
    return f"<masked len={len(text)}>"


def _rejection_store_for(tenant_id: str) -> "OrderedDict[str, dict]":
    return _edi_rejection_store.setdefault(tenant_id, OrderedDict())


def record_edi_rejection(
    *,
    tenant_id: str,
    transaction_set: str,
    traceability_lot_code: str | None,
    errors: list[dict[str, Any]],
    extracted: dict[str, Any] | None = None,
    partner_id: str | None = None,
    source: str | None = None,
    reason: str = "fsma_validation_failed",
    needs_review: bool = False,
    rejected_date: str | None = None,
) -> dict[str, Any]:
    """Record an EDI FSMA validation rejection.

    Returns the rejection record (dict) so the caller can surface a
    rejection_id to the client without leaking internal storage
    details. Raises ``EdiRejectionAuditUnavailable`` when the durable
    write fails, so no caller holds an id without a stored record.

    ``traceability_lot_code`` is None for a rejection that belongs to the
    whole document and not to one lot. ``rejected_date`` is the raw date a
    date rejection refused; it goes to the warning log only (masked unless
    it is 4, 6 or 8 digits), as the stored record already holds it in ``errors``
    and ``extracted``.
    """
    rejection_id = f"edi-rej-{uuid4().hex[:16]}"
    recorded_at = datetime.now(timezone.utc).isoformat()

    record = {
        "rejection_id": rejection_id,
        "tenant_id": tenant_id,
        "transaction_set": transaction_set,
        "traceability_lot_code": traceability_lot_code,
        "partner_id": partner_id,
        "source": source,
        "recorded_at": recorded_at,
        "errors": errors,
        # Snapshot of the extracted fields for forensic review. Drops
        # any non-serializable values defensively.
        "extracted": _scrub(extracted or {}),
        "reason": reason,
        "needs_review": needs_review,
    }

    edi_rejection_audit.persist_edi_rejection(record)

    store = _rejection_store_for(tenant_id)
    store[rejection_id] = record
    while len(store) > _EDI_REJECTION_CAP_PER_TENANT:
        store.popitem(last=False)

    logger.warning(
        "edi_fsma_rejection_recorded rejection_id=%s tenant=%s set=%s tlc=%s partner=%s errors=%d "
        "reason=%s rejected_date=%r",
        rejection_id,
        tenant_id,
        transaction_set,
        traceability_lot_code,
        partner_id,
        len(errors),
        reason,
        _loggable_rejected_date(rejected_date),
    )

    return record


def list_edi_rejections(tenant_id: str) -> list[dict[str, Any]]:
    """Return recorded rejections for a tenant (most recent last)."""
    return list(_rejection_store_for(tenant_id).values())


def reset_edi_rejections() -> None:
    """Test helper: clear the rejection store across tenants."""
    _edi_rejection_store.clear()


def _scrub(value: Any) -> Any:
    """Best-effort JSON-safe scrub so the rejection record survives
    serialization. Drops non-serializable leaves instead of failing.
    """
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
