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
  the reason. A refused date or time is never logged as received, only its
  length; for a date refused for being in the future that the partner sent
  in X12 digits, the parser's reading of it is logged as an ISO timestamp
  when it is at most 366 days ahead. The log line never carries the
  document or the extracted snapshot.
"""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from shared import edi_rejection_audit

from .utils import _log_repr

logger = logging.getLogger("edi-ingestion")


_EDI_REJECTION_CAP_PER_TENANT = int(os.getenv("EDI_REJECTION_CAP_PER_TENANT", "1000"))

# Tenant-scoped in-memory rejection store. Outer dict is keyed by
# ``tenant_id``; inner OrderedDict is FIFO-evicted once full.
_edi_rejection_store: dict[str, "OrderedDict[str, dict]"] = {}

# A refused date or time is partner input and can be anything, including a
# name, an email address or a phone number: an 8-digit phone number has the
# shape of a CCYYMMDD date. So the log never shows the value as received,
# only its length. The stored rejection record keeps every value as received.
#
# The one exception is a date refused for being in the future that the
# partner sent in X12 form: the date element is 6 or 8 ASCII digits and the
# time element, if any, 4, 6, 7 or 8. The log then shows the parser's
# reading of it, which carries the time that may have moved it past the
# window. The shape check matters because the parser drops every non-digit
# before reading a date and takes the first four digits of any time, so an
# email address or a phone number written with separators can also read as
# a future date and time. A reading more than _LOGGED_FUTURE_WINDOW ahead is
# masked too: such a "date" is more likely a misplaced number.
_LOGGED_FUTURE_WINDOW = timedelta(days=366)
_X12_DATE_LENGTHS = frozenset({6, 8})
_X12_TIME_LENGTHS = frozenset({4, 6, 7, 8})


def _is_x12_digits(value: Any, lengths: frozenset[int]) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit() and len(value) in lengths


def _loggable_rejected_date(raw: Any, timestamp: Any = None, raw_time: Any = None) -> str | None:
    """Return what the warning shows for the value a date rejection refused.

    ``timestamp`` is the parser's ISO reading of a date it refused for being
    in the future, and ``raw_time`` the raw time element the document carried
    (856 BSN04), whether or not the parser applied it. The timestamp is shown
    only when all of these hold: ``raw`` is an X12 date (6 or 8 ASCII
    digits); ``raw_time`` is None, empty or an X12 time (4, 6, 7 or 8 ASCII
    digits); and the timestamp is a UTC datetime on a whole minute, after now
    and at most ``_LOGGED_FUTURE_WINDOW`` ahead. Otherwise ``raw`` is shown
    only as its length, or as None when there was no value.
    """
    if (
        timestamp is not None
        and _is_x12_digits(raw, _X12_DATE_LENGTHS)
        and (raw_time is None or raw_time == "" or _is_x12_digits(raw_time, _X12_TIME_LENGTHS))
    ):
        try:
            parsed = datetime.fromisoformat(str(timestamp))
        except ValueError:
            parsed = None
        now = datetime.now(timezone.utc)
        if (
            parsed is not None
            and parsed.utcoffset() == timedelta(0)
            and parsed.second == 0
            and parsed.microsecond == 0
            and now < parsed <= now + _LOGGED_FUTURE_WINDOW
        ):
            return parsed.isoformat()
    if raw is None:
        return None
    return f"<masked len={len(str(raw))}>"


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
    rejected_time: str | None = None,
    rejected_timestamp: str | None = None,
) -> dict[str, Any]:
    """Record an EDI FSMA validation rejection.

    Returns the rejection record (dict) so the caller can surface a
    rejection_id to the client without leaking internal storage
    details. Raises ``EdiRejectionAuditUnavailable`` when the durable
    write fails, so no caller holds an id without a stored record.

    ``traceability_lot_code`` is what the caller passes. The date preflight
    passes None for a 944/945, whose one date covers every lot line; other
    rejections carry the lot code the caller used.

    ``rejected_date`` is the raw value a date rejection refused (the date, or
    the time for ``invalid_edi_time``). For ``reason="edi_date_in_future"``,
    ``rejected_timestamp`` is the parser's ISO reading of the date and
    ``rejected_time`` the raw time element the document carried (856 BSN04),
    applied or not. All three go to the warning log only, through
    ``_loggable_rejected_date``; the stored record already holds the raw
    values in ``errors`` and ``extracted``.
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

    # tlc (the form lot code or the refused line's lot) and partner (a
    # header) come from the request. _log_repr escapes them, so a control
    # character in them cannot start a forged log line, and bounds their
    # length; the stored record keeps them whole.
    logger.warning(
        "edi_fsma_rejection_recorded rejection_id=%s tenant=%s set=%s tlc=%s partner=%s errors=%d "
        "reason=%s rejected_date=%r",
        rejection_id,
        tenant_id,
        transaction_set,
        _log_repr(traceability_lot_code),
        _log_repr(partner_id),
        len(errors),
        reason,
        _loggable_rejected_date(
            rejected_date,
            rejected_timestamp if reason == "edi_date_in_future" else None,
            rejected_time,
        ),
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
