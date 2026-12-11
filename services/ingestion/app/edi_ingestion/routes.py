# ============================================================
# UNSAFE ZONE: This file (1043 lines) mixes EDI X12 segment
# parsing (856/850/810/861/944/945), field mapping, CTE normalization,
# and validation in a single module. Fragile string parsing of
# EDI segments — changes to segment mapping risk silent data
# corruption in ingested events.
# Refactoring target — see PHASE 3.5 in REGENGINE_CODEBASE_REMEDIATION_PRD.md
# ============================================================
"""EDI inbound ingestion router.

Accepts partner-authenticated X12 documents and normalizes them into FSMA CTE
events through the existing webhook ingestion pipeline. Supports:
  - 856 (ASN / Ship Notice)
  - 850 (Purchase Order)
  - 810 (Invoice)
  - 861 (Receiving Advice)
  - 944 (Warehouse Stock Transfer Receipt Advice)
  - 945 (Warehouse Shipping Advice)

Extracts shipment details, product identifiers, quantities, and locations
relevant to FSMA Critical Tracking Events.
"""

from __future__ import annotations

import contextvars
import functools
import importlib
import logging
import math
import os
import uuid
from collections.abc import Callable, Iterable
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from pydantic import ValidationError
from shared.canonical_event import IngestionSource
from shared.edi_rejection_audit import EdiRejectionAuditUnavailable

from ..authz import IngestionPrincipal, require_permission
from ..edi_interchange import EDIInterchange
from ..edi_line_identity import LINE_CONFLICT_ERROR, EDILineRegistry
from ..format_extractors import is_edi_content
from ..shared.tenant_resolution import resolve_principal_tenant_id, resolve_tenant_id
from ..shared.upload_limits import MAX_EDI_FILE_SIZE_BYTES, read_upload_with_limit
from ..webhook_compat import SourceFileReceipt, ingest_events
from ..webhook_models import (
    REQUIRED_KDES_BY_CTE,
    IngestEvent,
    IngestResponse,
    WebhookCTEType,
    WebhookPayload,
)
from .constants import (
    _CTE_TYPE_BY_SET,
    _QUANTITY_ELEMENT_INDEX_BY_SET,
    _QUANTITY_SEGMENT_BY_SET,
    _REQUIRED_856_SEGMENTS,
    _REQUIRED_SEGMENTS_BY_SET,
    _SUPPORTED_TRANSACTION_SETS,
)
from .dedup import (
    _IN_PROGRESS_RETRY_AFTER_SECONDS,
    check_and_record_interchange,
    interchange_in_progress,
    interchange_stored,
    mark_interchange_stored,
    release_interchange,
    verify_trading_partner_allowed,
)
from .extractors import _extract_856_fields, _extract_fields_for_set
from .models import EDIIngestResponse, ingest_status
from .parser import (
    _count_segments,
    _declared_transaction_set_count,
    _detect_transaction_set,
    _first_segment,
    _parse_x12_segments,
    _segment_id_set,
    _split_transaction_sets,
)
from .utils import (
    _log_repr,
    _normalize_unit,
    _resolve_unit_code,
    _safe_float,
    _ship_timestamp_and_date,
    _valid_gln_or_none,
    _verify_partner_id,
)
from .validation import _validate_edi_as_fsma_event, _warehouse_line_tlc

logger = logging.getLogger("edi-ingestion")

# X12 has no element for the TLC source reference (21 CFR 1.1340(a)(7)), so a
# shipment arrives without it unless the uploader sends the form field. Store
# the shipment with an open data gap rather than lose the rest of the record.
# Receiving keeps the strict gate, as its rule for this KDE is critical.
_EDI_DEFERRED_KDES = {WebhookCTEType.SHIPPING: frozenset({"tlc_source_reference"})}


def _kde_is_deferred(transaction_set: str, kde: str) -> bool:
    """True when ``ingest_events`` stores this set's events without the KDE.

    The preflights ask here, so they refuse only what the gate would refuse.
    """
    cte_type = _CTE_TYPE_BY_SET.get(transaction_set, WebhookCTEType.SHIPPING)
    return kde in _EDI_DEFERRED_KDES.get(cte_type, frozenset())


def _record_edi_rejection(**kwargs):
    """Resolve the live rejection-log module before writing.

    Tests swap ``app.edi_ingestion`` modules in and out of ``sys.modules``.
    Looking up the recorder lazily keeps the route and the test helpers
    pointed at the same in-memory rejection store.

    Resolved relative to this package: in the consolidated server the
    top-level ``app`` is another service's package (services/graph/app),
    so ``app.edi_ingestion`` does not exist there.
    """
    rejection_log = importlib.import_module(".rejection_log", __package__)
    try:
        return rejection_log.record_edi_rejection(**kwargs)
    except EdiRejectionAuditUnavailable:
        raise HTTPException(
            status_code=503,
            detail="EDI rejection could not be recorded; no events were persisted. Retry the document.",
        ) from None


def _reject_shared_tlc_source_for_distinct_lots(
    *,
    tlc_source_reference: str | None,
    transaction_sets: Iterable[tuple[str, dict[str, Any]]],
    traceability_lot_code: str,
    sender_tenant_id: str,
    partner_id: str | None,
    source: str,
) -> None:
    """Refuse one TLC source reference across several shipped lots.

    The form field is a single value copied to every event. On a document with
    several lots it could link a lot to a source that never assigned its code,
    which is worse than the open gap the lot gets without the field. Receiving
    has no open gap to fall back on, as the field is required there, so
    refusing it would leave a multi-lot receipt no way in.
    """
    if not (tlc_source_reference and tlc_source_reference.strip()):
        return
    shipping_sets = [
        (transaction_set, extracted)
        for transaction_set, extracted in transaction_sets
        if _CTE_TYPE_BY_SET.get(transaction_set, WebhookCTEType.SHIPPING) == WebhookCTEType.SHIPPING
    ]
    lots: set[str] = set()
    for transaction_set, extracted in shipping_sets:
        for line in extracted.get("line_items") or [{}]:
            lot = line.get("lot_number")
            lot = lot.strip() if isinstance(lot, str) else ""
            if not lot:
                lots.add(traceability_lot_code)
            elif transaction_set == "945":
                lots.add(_warehouse_line_tlc(lot, line))
            else:
                lots.add(lot)
    if len(lots) <= 1:
        return
    error = "edi_tlc_source_reference_with_multiple_lots"
    message = (
        "tlc_source_reference applies to one lot, but this document has several. "
        "Send each lot separately, or resubmit without the field."
    )
    first_set, first_extracted = shipping_sets[0]
    record = _record_edi_rejection(
        tenant_id=sender_tenant_id,
        transaction_set=first_set,
        traceability_lot_code=traceability_lot_code,
        errors=[{"loc": ["tlc_source_reference"], "type": error, "msg": message}],
        extracted=first_extracted,
        partner_id=partner_id,
        source=source,
        reason=error,
    )
    raise HTTPException(
        status_code=422,
        detail={
            "error": error,
            "message": message,
            "lot_count": len(lots),
            "rejection_id": record["rejection_id"],
        },
    )


# ISA13 claims taken by ``_enforce_envelope_integrity`` during the current
# request, as ``release_interchange`` arguments. ``_release_isa13_unless_stored``
# installs the list.
_reserved_interchanges: contextvars.ContextVar[list[tuple[str, Any, Any, Any, str]] | None] = contextvars.ContextVar(
    "edi_reserved_interchanges", default=None
)


def _release_isa13_unless_stored(endpoint):
    """Settle the request's ISA13 claim once the outcome is known.

    The claim is taken before content validation and ingest. It becomes a
    stored marker when at least one event was accepted. A later rejection,
    a server error, or a result with no accepted events stores nothing, and
    keeping the claim would hold up the partner's corrected resend.

    EDI ingest is all-or-nothing: a rejected batch stores no events or
    database receipt and can be corrected. Any accepted events retain the
    claim defensively; a changed-content resend must not modify stored lines.

    An exception after commit can release the Redis claim. The PostgreSQL
    interchange receipt commits with the events, so it still rejects resends
    (including changed content) if cleanup fails or the cache is unavailable.
    """

    @functools.wraps(endpoint)
    async def wrapper(*args, **kwargs):
        reserved: list[tuple[str, Any, Any, Any, str]] = []
        token = _reserved_interchanges.set(reserved)
        try:
            response = await endpoint(*args, **kwargs)
        except BaseException:
            for claim in reserved:
                release_interchange(*claim)
            raise
        finally:
            _reserved_interchanges.reset(token)
        ingestion_result = getattr(response, "ingestion_result", None)
        stored = ingestion_result is not None and ingestion_result.accepted > 0
        settle = mark_interchange_stored if stored else release_interchange
        for claim in reserved:
            settle(*claim)
        return response

    return wrapper


def _edi_source_receipt(
    file: UploadFile,
    raw_bytes: bytes,
    principal: IngestionPrincipal,
    record_count: int,
) -> SourceFileReceipt:
    """Retain the X12 document verbatim, so stored events trace to their bytes."""
    return SourceFileReceipt(
        filename=file.filename or "upload.edi",
        raw_bytes=raw_bytes,
        content_type=file.content_type,
        initiated_by=getattr(principal, "key_id", None),
        record_count=record_count,
        source_system=IngestionSource.EDI.value,
    )


def _decode_edi_bytes(raw_bytes: bytes) -> str:
    """Decode an EDI upload without silent data loss.

    #1170: the original implementation used ``errors="ignore"`` which
    silently dropped non-ASCII characters — "Distribuidora Española"
    became "Distribuidora Espaola" with no signal, breaking partner-
    name matching. An interim fix used ``errors="replace"`` which
    preserves byte count but still corrupts the data with U+FFFD
    (same bug class, just with a visible marker).

    The spec-honoring fix:

      1. Try ``utf-8`` strict. Modern partners send UTF-8 and
         non-ASCII names (ñ, é, ü) round-trip exactly.
      2. On ``UnicodeDecodeError`` fall back to ``latin-1`` strict
         (ISO-8859-1). X12.5/X12.6 explicitly name ISO-8859-1 as the
         Basic/Extended character set, so a partner sending latin-1
         is spec-compliant, not broken. ``latin-1`` is a total
         encoding (all 256 byte values map to code points) so strict
         decoding of arbitrary bytes never fails — we don't need a
         third fallback and we never silently drop bytes.
      3. If even latin-1 raises (only possible via future codec
         bugs), ``raise`` the underlying ``UnicodeDecodeError``. The
         upload endpoint catches it and returns HTTP 422 instead of
         persisting corrupted data.

    A WARN log fires whenever latin-1 fallback is used so an operator
    can spot encoding drift from a partner and update their config.
    """
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as utf8_err:
        # Spec fallback: X12 Basic/Extended character set is ISO-8859-1.
        # latin-1 is total — every byte maps — so this is strict-safe.
        try:
            text = raw_bytes.decode("latin-1")
        except UnicodeDecodeError:
            # Should be unreachable for latin-1. Re-raise the original
            # UTF-8 error so the handler can reject the row loudly.
            raise utf8_err
        logger.warning(
            "edi_decode_fallback_latin1 bytes=%d utf8_err_pos=%d — "
            "partner is sending ISO-8859-1 (X12 Basic set); data is "
            "preserved verbatim but partner config should declare "
            "encoding explicitly",
            len(raw_bytes),
            utf8_err.start,
        )
        return text


def _edi_strict_mode() -> bool:
    """Return True when EDI FSMA validation failure MUST block persistence.

    #1174: default strict. EDI documents that fail FSMAEvent schema
    validation are refused with HTTP 422 rather than persisted with a
    ``failed`` flag that still pollutes the traceability graph. Set
    ``EDI_STRICT_MODE=false`` only during migrations. The per-request
    ``?strict=false`` query param follows the same convention.
    """
    explicit = os.getenv("EDI_STRICT_MODE")
    if explicit is None:
        return True
    return explicit.strip().lower() in {"1", "true", "yes", "on", "strict"}


def _has_text(value: Any) -> bool:
    """True when a value would pass the gate's presence check, which strips strings."""
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _first_text(*values: Any) -> Any:
    """Return the first value the gate would count as present, or None."""
    return next((value for value in values if _has_text(value)), None)


def _positive_float_or_none(value: Any) -> float | None:
    """Return the value as a finite positive float, else None.

    ``1e309`` parses to infinity, which the extractor refuses, so it is
    invalid here too.
    """
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _valid_unit_or_none(value: Any) -> str | None:
    # #2978: share one lookup with ``_normalize_unit`` so the fail-closed
    # gate and the coercing path can never disagree on which X12
    # element-355 codes they recognize.
    return _resolve_unit_code(value)


def _legacy_856_placeholder_errors(
    *,
    extracted: dict[str, Any],
    product_description_override: str | None,
    quantity_override: float | None,
    unit_override: str | None,
    ship_from_override: str | None,
    ship_to_override: str | None,
) -> list[dict[str, Any]]:
    """Find missing 856 KDEs that the legacy route used to synthesize."""
    errors: list[dict[str, Any]] = []

    def _add(field: str, placeholder: str, message: str) -> None:
        errors.append(
            {
                "loc": [field],
                "msg": message,
                "type": "missing_required_kde",
                "placeholder_blocked": placeholder,
            }
        )

    # Each SN1 is its own CTE. A zero or non-numeric line must fail here
    # even when a sibling line is valid, or the route would synthesize 1.0
    # for that line alone.
    lines = extracted.get("line_items") or [{}]
    for line in lines:
        raw_quantity = line.get("quantity")
        if quantity_override is None and _positive_float_or_none(raw_quantity) is None:
            _add(
                "quantity",
                "1.0",
                "EDI 856 is missing a positive SN1 quantity; refusing to synthesize quantity=1.0.",
            )

        raw_unit = line.get("unit_of_measure")
        unit_candidate = unit_override if unit_override is not None else raw_unit
        if _valid_unit_or_none(unit_candidate) is None:
            unit_message = (
                "EDI 856 is missing SN1 unit of measure; refusing to synthesize unit_of_measure='units'."
                if not (unit_candidate and str(unit_candidate).strip())
                else ("EDI 856 has an invalid unit of measure; refusing to synthesize unit_of_measure='units'.")
            )
            _add(
                "unit_of_measure",
                "units",
                unit_message,
            )

        if not (_has_text(product_description_override) or _has_text(line.get("product_description"))):
            _add(
                "product_description",
                "EDI 856 Shipment",
                "EDI 856 is missing product identification/description; refusing to synthesize a generic product.",
            )

    if not (_has_text(ship_from_override) or _has_text(extracted.get("ship_from_name"))):
        _add(
            "ship_from_location",
            "Unknown ship-from",
            "EDI 856 is missing ship-from location; refusing to synthesize an unknown location.",
        )

    if not (_has_text(ship_to_override) or _has_text(extracted.get("ship_to_name"))):
        _add(
            "ship_to_location",
            "Unknown ship-to",
            "EDI 856 is missing ship-to location; refusing to synthesize an unknown location.",
        )

    if not extracted.get("ship_date_raw"):
        _add(
            "ship_date",
            "current date",
            "EDI 856 is missing BSN ship date; refusing to synthesize the current date.",
        )

    return errors


def _reject_missing_required_kdes(
    *,
    errors: list[dict[str, Any]],
    sender_tenant_id: str,
    traceability_lot_code: str,
    extracted: dict[str, Any],
    partner_id: str | None,
    source: str,
    transaction_set: str = "856",
) -> None:
    rejection_record = _record_edi_rejection(
        tenant_id=sender_tenant_id,
        transaction_set=transaction_set,
        traceability_lot_code=traceability_lot_code,
        errors=errors,
        extracted=extracted,
        partner_id=partner_id,
        source=source,
    )
    raise HTTPException(
        status_code=422,
        detail={
            "error": f"edi_{transaction_set}_missing_required_kdes",
            "message": (
                f"EDI {transaction_set} is missing required FSMA KDEs. No events "
                "were persisted; each entry in errors says what the KDE needs."
            ),
            "missing_kdes": [err["loc"][0] for err in errors],
            "rejection_id": rejection_record["rejection_id"],
            "errors": errors,
        },
    )


def _reject_invalid_event(
    exc: ValidationError,
    *,
    transaction_set: str,
    sender_tenant_id: str,
    traceability_lot_code: str,
    extracted: dict[str, Any],
    partner_id: str | None,
    source: str,
) -> None:
    """Refuse a line the event model will not accept, such as a too-short lot.

    The ISA13 claim is already held here. Raising releases it, so the corrected
    resend is not a 409 replay.
    """
    errors = exc.errors(include_context=False, include_url=False)
    rejection_record = _record_edi_rejection(
        tenant_id=sender_tenant_id,
        transaction_set=transaction_set,
        traceability_lot_code=traceability_lot_code,
        errors=errors,
        extracted=extracted,
        partner_id=partner_id,
        source=source,
        reason="edi_invalid_event",
    )
    raise HTTPException(
        status_code=422,
        detail={
            "error": "edi_invalid_event",
            "message": (
                f"EDI {transaction_set} has a line that cannot become an FSMA event. "
                "No events were persisted; each entry in errors says what to correct."
            ),
            "rejection_id": rejection_record["rejection_id"],
            "errors": errors,
        },
    ) from exc


def _preflight_856_required_kdes(
    *,
    extracted: dict[str, Any],
    segments: list[list[str]] | None,
    tlc_source_reference: str | None,
    sender_tenant_id: str,
    traceability_lot_code: str,
    partner_id: str | None,
    source: str,
    placeholder_errors: list[dict[str, Any]] | None = None,
) -> None:
    """Reject an 856 the required-KDE gate would refuse, before ISA13 is reserved.

    Without this the gate drops every event inside ``ingest_events`` and the
    route answers 201 with nothing stored. X12 856 has no element naming who
    assigned the lot, so the TLC source reference can only come from the
    caller. It is never derived from the ship-from party: a pass-through
    distributor ships lots it did not assign. While ``_EDI_DEFERRED_KDES``
    defers it, a shipment without it is stored with an open data gap and is
    not refused here.

    ``placeholder_errors`` carries KDEs the caller's route would otherwise
    synthesize, which the gate cannot catch because the invented value passes.
    """
    errors: list[dict[str, Any]] = list(placeholder_errors or [])
    if not tlc_source_reference and not _kde_is_deferred("856", "tlc_source_reference"):
        errors.append(
            {
                "loc": ["tlc_source_reference"],
                "msg": "Provide the tlc_source_reference form field; EDI 856 does not carry it.",
                "type": "missing_required_kde",
            }
        )
    if not _has_text(extracted.get("reference_document_number")):
        errors.append(
            {
                "loc": ["reference_document"],
                "msg": "EDI 856 has no REF segment with a BM, SI, CN, PO or PK reference document number.",
                "type": "missing_required_kde",
            }
        )
    if errors:
        quantity_errors = [error for error in errors if error["loc"][0] == "quantity"]
        if (
            quantity_errors
            and len(quantity_errors) == len(errors)
            and segments is not None
            and _nonblank_quantity_value_present("856", segments)
        ):
            line_lot = _lot_of_invalid_quantity_line("856", segments, extracted.get("line_items") or [])
            detail = {
                "error": "edi_non_positive_quantity",
                "message": (
                    "EDI 856 carries a line-item quantity that is zero or non-numeric; "
                    "refusing to synthesize quantity=1.0."
                ),
                "transaction_set": "856",
                "needs_review": True,
            }
            record = _record_edi_rejection(
                tenant_id=sender_tenant_id,
                transaction_set="856",
                traceability_lot_code=line_lot or traceability_lot_code,
                errors=[
                    {
                        "loc": ["quantity"],
                        "type": detail["error"],
                        "msg": detail["message"],
                        "input": None,
                    }
                ],
                extracted=extracted,
                partner_id=partner_id,
                source=source,
                reason=detail["error"],
                needs_review=True,
            )
            detail["rejection_id"] = record["rejection_id"]
            raise HTTPException(status_code=422, detail=detail)
        _reject_missing_required_kdes(
            errors=errors,
            sender_tenant_id=sender_tenant_id,
            traceability_lot_code=traceability_lot_code,
            extracted=extracted,
            partner_id=partner_id,
            source=source,
        )


# Extracted fields that can honestly supply a required KDE, by transaction set.
# The route copies these fields into the KDEs in ``_build_ingest_event_for_set``.
_REFERENCE_DOCUMENT_SOURCE = ("reference_document_number",)
_SHIPMENT_KDE_SOURCES: dict[str, tuple[str, ...]] = {
    "ship_from_location": ("ship_from_name",),
    "ship_to_location": ("ship_to_name",),
    "reference_document": _REFERENCE_DOCUMENT_SOURCE,
}
_RECEIPT_KDE_SOURCES: dict[str, tuple[str, ...]] = {
    "receiving_location": ("receiving_location_name",),
    # 861 keeps a ship-from identifier that is not a valid GLN as source text.
    "immediate_previous_source": ("ship_from_name", "ship_from_gln", "ship_from_identifier"),
    "reference_document": _REFERENCE_DOCUMENT_SOURCE,
}
_KDE_SOURCES_BY_SET: dict[str, dict[str, tuple[str, ...]]] = {
    "945": _SHIPMENT_KDE_SOURCES,
    "861": _RECEIPT_KDE_SOURCES,
    "944": _RECEIPT_KDE_SOURCES,
    "850": {"reference_document": _REFERENCE_DOCUMENT_SOURCE},
    "810": {"reference_document": _REFERENCE_DOCUMENT_SOURCE},
}

# 850 and 810 map to the shipping CTE but do not record a shipment. BEG05 is the
# PO date and BIG01 the invoice date, and N1 BY/SE/RI name commercial parties,
# not shipping locations. None of these may stand in for a shipping KDE.
_SHIPPING_KDES_WITH_NO_SOURCE = frozenset({"ship_date", "ship_from_location", "ship_to_location"})
_KDES_WITH_NO_SOURCE_BY_SET: dict[str, frozenset[str]] = {
    "850": _SHIPPING_KDES_WITH_NO_SOURCE,
    "810": _SHIPPING_KDES_WITH_NO_SOURCE,
}


def _preflight_document_required_kdes(
    *,
    transaction_set: str,
    extracted: dict[str, Any],
    tlc_source_reference: str | None,
    product_description_override: str | None,
    quantity_override: float | None,
    unit_override: str | None,
    sender_tenant_id: str,
    traceability_lot_code: str,
    partner_id: str | None,
    source: str,
) -> None:
    """Reject a document the required-KDE gate would refuse, before ISA13 is reserved.

    Without this the gate drops the events inside ``ingest_events`` and
    ``/document`` answers 201 with nothing stored. Event dates have their own
    check. X12 has no element naming who assigned a lot, so the TLC source
    reference comes from the caller on every set. A receipt without it is
    refused here; a shipment without it is stored with an open data gap, as
    ``_EDI_DEFERRED_KDES`` says. Each line needs a product, a positive quantity
    and a valid unit here, because the route would otherwise synthesize
    ``EDI <set> Item``, ``1.0`` or ``units`` and the gate cannot catch an
    invented value. An 856 uses ``_legacy_856_placeholder_errors`` instead.
    """
    sources = _KDE_SOURCES_BY_SET[transaction_set]
    no_source = _KDES_WITH_NO_SOURCE_BY_SET.get(transaction_set, frozenset())
    errors: list[dict[str, Any]] = []
    # Lines replace header values, as in the route's line expansion.
    lines = [{**extracted, **line} for line in extracted.get("line_items") or [{}]]

    for kde in REQUIRED_KDES_BY_CTE[_CTE_TYPE_BY_SET[transaction_set]]:
        if kde in no_source:
            present = False
            message = f"EDI {transaction_set} does not record a shipment, so it has no source for {kde}."
        elif kde == "tlc_source_reference":
            present = bool(tlc_source_reference) or _kde_is_deferred(transaction_set, kde)
            message = f"Provide the tlc_source_reference form field; EDI {transaction_set} does not carry it."
        elif kde == "product_description":
            present = _has_text(product_description_override) or all(
                _has_text(line.get("product_description")) for line in lines
            )
            message = f"EDI {transaction_set} line has no product identification or description."
        elif kde == "quantity" and not no_source:
            present = quantity_override is not None or all(
                _positive_float_or_none(line.get("quantity")) is not None for line in lines
            )
            message = f"EDI {transaction_set} line has no positive quantity."
        elif kde == "unit_of_measure" and not no_source:
            present = all(
                _valid_unit_or_none(unit_override if unit_override is not None else line.get("unit_of_measure"))
                is not None
                for line in lines
            )
            message = f"EDI {transaction_set} line has no recognized X12 unit of measure."
        elif kde in sources:
            present = any(_has_text(extracted.get(field)) for field in sources[kde])
            message = f"EDI {transaction_set} has no value for {kde}."
        else:
            continue
        if not present:
            errors.append({"loc": [kde], "msg": message, "type": "missing_required_kde"})

    if errors:
        _reject_missing_required_kdes(
            errors=errors,
            sender_tenant_id=sender_tenant_id,
            traceability_lot_code=traceability_lot_code,
            extracted=extracted,
            partner_id=partner_id,
            source=source,
            transaction_set=transaction_set,
        )


# Event-date field (and optional time field) per transaction set.
_EVENT_DATE_FIELDS: dict[str, tuple[str | None, str | None]] = {
    "856": ("ship_date_raw", "ship_time_raw"),
    "850": ("po_date_raw", None),
    "810": ("invoice_date_raw", None),
    "861": ("receive_date_raw", None),
    "944": ("receive_date_raw", None),
    "945": ("ship_date_raw", None),
}


def _preflight_event_date(
    *,
    transaction_set: str,
    extracted: dict[str, Any],
    sender_tenant_id: str,
    traceability_lot_code: str,
    partner_id: str | None,
    source: str,
) -> None:
    """Reject a bad EDI event date BEFORE the ISA13 is reserved.

    ``_enforce_envelope_integrity`` records the interchange control number,
    so a date rejection raised after it would make the corrected resend a
    409 replay. Run this first. Every rejection is written to the EDI
    rejection log with ``needs_review=True`` and its id is returned to the
    caller.

    A 944/945 carries one date for every lot line, so its rejection is
    recorded with no top-level TLC; the lots stay in ``extracted``.
    """
    date_field, time_field = _EVENT_DATE_FIELDS.get(transaction_set, (None, None))
    if transaction_set in ("944", "945"):
        time_field = None
    try:
        _ship_timestamp_and_date(
            extracted.get(date_field) if date_field else None,
            extracted.get(time_field) if time_field else None,
        )
    except HTTPException as exc:
        if exc.status_code != 400 or not isinstance(exc.detail, dict):
            raise
        detail = dict(exc.detail)
        # ``raw`` is the value the parser refused: the date, or the time for
        # ``invalid_edi_time``, so the stored error names that element.
        refused_field = time_field if detail.get("error") == "invalid_edi_time" and time_field else date_field
        record = _record_edi_rejection(
            tenant_id=sender_tenant_id,
            transaction_set=transaction_set,
            traceability_lot_code=None if transaction_set in ("944", "945") else traceability_lot_code,
            errors=[
                {
                    "loc": [refused_field or "event_date"],
                    "type": detail.get("error"),
                    "msg": detail.get("message"),
                    "input": detail.get("raw"),
                }
            ],
            extracted=extracted,
            partner_id=partner_id,
            source=source,
            reason=str(detail.get("error") or "invalid_edi_date"),
            needs_review=True,
            # Logged only as the rejection log allows: see
            # ``rejection_log._loggable_rejected_date``.
            rejected_date=detail.get("raw"),
            rejected_time=extracted.get(time_field) if time_field else None,
            rejected_timestamp=detail.get("timestamp"),
        )
        detail["needs_review"] = True
        detail["rejection_id"] = record["rejection_id"]
        raise HTTPException(status_code=400, detail=detail) from exc


async def _store_edi_events(
    payload: WebhookPayload,
    *,
    extracted: dict[str, Any],
    transaction_set: str,
    sender_tenant_id: str,
    partner_id: str | None,
    source: str,
    x_regengine_api_key: str | None,
    source_file: SourceFileReceipt,
) -> IngestResponse:
    """Store an interchange whole, naming each line by its stable identity.

    ``source_file`` is the X12 document, retained verbatim in the same
    transaction as the events. A refused document leaves no run or blob.

    A line already stored with other content is refused by ``ingest_events``
    with 409. The refusal is written to the EDI rejection log here with what
    each refused line said, so the correction is neither applied nor dropped
    without notice. The record is only as durable as that log, which
    ``rejection_log`` describes, and its id is returned only if the log took
    the record: an error from the recorder replaces the 409. ``extracted`` is
    only the first transaction set, so the line itself is recorded: it may
    sit in a later set. The 409 body is unchanged. The exception also frees
    the ISA13 claim: nothing was stored.
    """
    try:
        return await ingest_events(
            payload,
            principal_tenant_id=sender_tenant_id,
            x_regengine_api_key=x_regengine_api_key,
            source_file=source_file,
            deferred_kdes=_EDI_DEFERRED_KDES,
            all_or_nothing=True,
            edi_interchange=EDIInterchange.from_envelope(extracted),
            edi_lines=EDILineRegistry(),
        )
    except HTTPException as exc:
        if not isinstance(exc.detail, dict) or exc.detail.get("error") != LINE_CONFLICT_ERROR:
            raise
        detail = dict(exc.detail)
        conflicts = detail.get("conflicts") or []
        # Keyed as ``ingest_events`` numbers a conflict's line.
        incoming = {
            event.kdes.get("edi_line_index") or index + 1: event.model_dump(mode="json")
            for index, event in enumerate(payload.events)
        }
        # Not caught: no ``rejection_id`` is sent for a record the log did not take.
        record = _record_edi_rejection(
            tenant_id=sender_tenant_id,
            transaction_set=transaction_set,
            traceability_lot_code=conflicts[0]["traceability_lot_code"] if conflicts else "",
            errors=[
                {
                    "loc": ["line", conflict["line"]],
                    "type": LINE_CONFLICT_ERROR,
                    "msg": (
                        f"Lot {conflict['traceability_lot_code']} is already stored as event "
                        f"{conflict['stored_event_id']} with different content."
                    ),
                    "input": incoming.get(conflict["line"]),
                }
                for conflict in conflicts
            ],
            extracted=extracted,
            partner_id=partner_id,
            source=source,
            reason=LINE_CONFLICT_ERROR,
            needs_review=True,
        )
        detail["rejection_id"] = record["rejection_id"]
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc


router = APIRouter(prefix="/api/v1/ingest/edi", tags=["EDI Import"])

_resolve_tenant_id = resolve_tenant_id
_resolve_principal_tenant_id = resolve_principal_tenant_id


def _duplicate_interchange_detail(extracted: dict[str, Any]) -> dict[str, Any]:
    return {
        "error": "duplicate_interchange",
        "message": (
            "Interchange control number (ISA13) already processed. "
            "This is an idempotent replay — no events were ingested."
        ),
        "isa13": extracted.get("isa13"),
        "idempotent_replay": True,
    }


def _interchange_already_stored(extracted: dict[str, Any], tenant_id: str) -> bool:
    """Read-only replay check, from the cache and then the database receipt.

    Fails open: an unreachable store answers False, and the claim step and the
    receipt check inside ingest stay authoritative.
    """
    if interchange_stored(
        tenant_id=tenant_id,
        sender_id=extracted.get("sender_id"),
        receiver_id=extracted.get("receiver_id"),
        isa13=extracted.get("isa13"),
    ):
        return True
    envelope = EDIInterchange.from_envelope(extracted)
    if envelope is None:
        return False
    session = None
    try:
        from shared.database import SessionLocal  # noqa: PLC0415 -- read at call time so tests can swap the session factory

        session = SessionLocal()
        return envelope.is_stored(session, tenant_id)
    except Exception as exc:  # noqa: BLE001 -- a failed peek must not block ingest; the receipt check in ingest decides
        logger.warning("edi_receipt_peek_failed tenant=%s error_type=%s", tenant_id, type(exc).__name__)
        return False
    finally:
        if session is not None:
            # A dropped connection fails the cleanup too. The peek already has
            # its answer, and an error raised here would replace it.
            for cleanup in (session.rollback, session.close):
                try:
                    cleanup()
                except Exception as exc:  # noqa: BLE001 -- cleanup of a read-only peek must not fail the request
                    logger.warning(
                        "edi_receipt_peek_cleanup_failed tenant=%s step=%s error_type=%s",
                        tenant_id,
                        cleanup.__name__,
                        type(exc).__name__,
                    )


def _enforce_envelope_integrity(
    extracted: dict[str, Any],
    sender_tenant_id: str,
    transaction_set: str,
    before_reserve: Callable[[], None] | None = None,
) -> None:
    """Apply #1160 + #1165 envelope validation.

    ``before_reserve`` runs after the envelope and allowlist checks and
    before the ISA13 is recorded. Content rejections (event dates) go
    there so a disallowed sender still gets 403 and a rejected document
    does not burn its interchange number.

    - Reject on ISA/GS sender/receiver mismatch (X12 tenant-smuggling).
    - Reject on GS sender not in tenant's allowed trading-partner list.
    - Check ISA13 against the interchange dedup cache. A retransmission gets
      409 idempotent-replay once stored, or 503 with Retry-After while pending.
    """
    # #1160: envelope mismatch between ISA and GS — caller tried to
    # smuggle a different trading-partner identity.
    if extracted.get("envelope_mismatch"):
        logger.warning(
            "edi_envelope_mismatch tenant=%s isa_sender=%s gs_sender=%s isa_receiver=%s gs_receiver=%s",
            sender_tenant_id,
            extracted.get("isa_sender_id"),
            extracted.get("gs_sender_id"),
            extracted.get("isa_receiver_id"),
            extracted.get("gs_receiver_id"),
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "edi_envelope_mismatch",
                "message": (
                    "ISA and GS envelope sender/receiver IDs disagree. "
                    "This interchange is rejected to prevent tenant smuggling."
                ),
                "isa_sender_id": extracted.get("isa_sender_id"),
                "gs_sender_id": extracted.get("gs_sender_id"),
            },
        )

    # #1160: enforce trading-partner allowlist per tenant (permissive
    # if the env var is unset — no-op until explicitly configured).
    if not verify_trading_partner_allowed(
        tenant_id=sender_tenant_id,
        gs_sender_id=extracted.get("gs_sender_id"),
    ):
        logger.warning(
            "edi_trading_partner_denied tenant=%s gs_sender=%s",
            sender_tenant_id,
            extracted.get("gs_sender_id"),
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": "trading_partner_not_allowed",
                "message": ("GS sender id is not in the tenant's allowed trading partner list."),
                "gs_sender_id": extracted.get("gs_sender_id"),
            },
        )

    # A stored interchange is a replay whatever its content. Answer that before
    # the content checks, or a partner is told to correct a document that landed.
    if _interchange_already_stored(extracted, sender_tenant_id):
        logger.info(
            "edi_retransmission_detected tenant=%s sender=%s isa13=%s set=%s stage=before_content_checks",
            sender_tenant_id,
            extracted.get("sender_id"),
            extracted.get("isa13"),
            transaction_set,
        )
        raise HTTPException(status_code=409, detail=_duplicate_interchange_detail(extracted))

    if before_reserve is not None:
        before_reserve()

    # #1165: retransmission dedup on ISA13.
    claim_token = uuid.uuid4().hex
    is_duplicate, previous = check_and_record_interchange(
        tenant_id=sender_tenant_id,
        sender_id=extracted.get("sender_id"),
        receiver_id=extracted.get("receiver_id"),
        isa13=extracted.get("isa13"),
        claim_token=claim_token,
    )
    if is_duplicate and interchange_in_progress(previous):
        logger.info(
            "edi_retransmission_in_flight tenant=%s sender=%s isa13=%s set=%s",
            sender_tenant_id,
            extracted.get("sender_id"),
            extracted.get("isa13"),
            transaction_set,
        )
        # Not a 409: the first attempt can still fail, and a partner that
        # hears "duplicate" has no reason to send the document again.
        raise HTTPException(
            status_code=503,
            # The error handler reduces a 5xx to its message, and only if the
            # detail is marked safe for clients.
            detail={
                "message": (
                    f"Interchange {extracted.get('isa13')} is still being processed and nothing is "
                    "confirmed stored yet. Send it again after the Retry-After delay."
                ),
                "client_safe": True,
            },
            headers={"Retry-After": str(_IN_PROGRESS_RETRY_AFTER_SECONDS)},
        )
    if is_duplicate:
        logger.info(
            "edi_retransmission_detected tenant=%s sender=%s isa13=%s set=%s",
            sender_tenant_id,
            extracted.get("sender_id"),
            extracted.get("isa13"),
            transaction_set,
        )
        raise HTTPException(status_code=409, detail=_duplicate_interchange_detail(extracted))

    reserved = _reserved_interchanges.get()
    if reserved is not None:
        reserved.append(
            (
                sender_tenant_id,
                extracted.get("sender_id"),
                extracted.get("receiver_id"),
                extracted.get("isa13"),
                claim_token,
            )
        )


def _enforce_interchange_structure(
    segments: list[list[str]],
    set_slices: list[list[list[str]]],
) -> None:
    """Validate the ST/SE framing of an interchange before extraction.

    #2976: nothing counted ST segments or looked at GE01, so a batched
    interchange whose functional group was truncated or mis-assembled
    parsed exactly as a well-formed single-set one. Two structural
    invariants are checked here:

    - every ST is closed by an SE (an unterminated transaction set would
      otherwise swallow the segments of everything that follows it);
    - GE01, the declared number of transaction sets in the functional
      group, agrees with the ST segments that actually arrived.
    """
    st_count = _count_segments(segments, "ST")
    se_count = _count_segments(segments, "SE")
    if st_count != se_count or len(set_slices) != st_count:
        logger.warning(
            "edi_unbalanced_transaction_sets st=%d se=%d slices=%d",
            st_count,
            se_count,
            len(set_slices),
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "unbalanced_transaction_sets",
                "message": (
                    "Every X12 ST segment must be closed by a matching SE. "
                    "This interchange is rejected rather than parsed with "
                    "transaction-set boundaries guessed."
                ),
                "st_count": st_count,
                "se_count": se_count,
            },
        )

    declared = _declared_transaction_set_count(segments)
    if declared is not None and declared != st_count:
        logger.warning(
            "edi_transaction_set_count_mismatch declared=%d actual=%d",
            declared,
            st_count,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "transaction_set_count_mismatch",
                "message": (
                    "GE01 declares a different number of transaction sets than "
                    "the interchange contains. The batch is truncated or "
                    "mis-assembled; no events were ingested."
                ),
                "declared": declared,
                "actual": st_count,
            },
        )


@router.post(
    "",
    response_model=EDIIngestResponse,
    status_code=201,
    summary="Ingest X12 856 ASN",
    description=(
        "Partner-authenticated EDI inbound route for X12 856 Ship Notice/Manifest "
        "documents. Validates required segments, extracts shipping KDEs, and "
        "persists as FSMA shipping CTE events."
    ),
)
@_release_isa13_unless_stored
async def ingest_edi_856(
    file: UploadFile = File(..., description="X12 EDI file (856 ASN)"),
    traceability_lot_code: str = Form(..., description="FSMA Traceability Lot Code"),
    tlc_source_reference: Optional[str] = Form(
        None,
        description=(
            "TLC source reference (where the TLC was assigned), copied to each event's KDEs. "
            "X12 cannot carry it: a shipment without it is stored with an open data gap."
        ),
    ),
    tenant_id: Optional[str] = Form(None, description="Optional tenant override"),
    source: str = Form("edi_856_inbound", description="Source system identifier"),
    product_description: Optional[str] = Form(None, description="Optional product description override"),
    quantity_override: Optional[float] = Form(None, gt=0, description="Optional quantity override"),
    unit_of_measure_override: Optional[str] = Form(None, description="Optional unit override"),
    ship_from_location_override: Optional[str] = Form(None, description="Optional ship-from override"),
    ship_to_location_override: Optional[str] = Form(None, description="Optional ship-to override"),
    x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-ID"),
    x_partner_id: Optional[str] = Header(default=None, alias="X-Partner-ID"),
    x_regengine_api_key: Optional[str] = Header(default=None, alias="X-RegEngine-API-Key"),
    principal: IngestionPrincipal = Depends(require_permission("edi.ingest")),
) -> EDIIngestResponse:
    sender_tenant_id = _resolve_principal_tenant_id(tenant_id, x_tenant_id, principal.tenant_id)

    _verify_partner_id(x_partner_id)

    raw_bytes = await read_upload_with_limit(file, max_bytes=MAX_EDI_FILE_SIZE_BYTES, label="EDI file")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty EDI payload")

    if not is_edi_content(raw_bytes):
        raise HTTPException(status_code=400, detail="Unsupported EDI payload format")

    # #1170: fail loud on undecodable bytes rather than corrupt silently.
    try:
        raw_text = _decode_edi_bytes(raw_bytes)
    except UnicodeDecodeError as exc:
        logger.warning(
            "edi_decode_failed_856 tenant=%s bytes=%d pos=%d",
            sender_tenant_id,
            len(raw_bytes),
            exc.start,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "edi_decode_failed",
                "message": (
                    "EDI payload is not valid UTF-8 or ISO-8859-1 (X12 Basic "
                    "set). The document is rejected rather than persisted "
                    "with corrupted names. Re-upload with a spec-compliant "
                    "encoding."
                ),
                "byte_position": exc.start,
            },
        )
    segments = _parse_x12_segments(raw_text)
    if not segments:
        raise HTTPException(status_code=400, detail="Unable to parse EDI segments")

    # A bare ``ST`` segment parses to ``["ST"]`` (truthy) with no ST01;
    # indexing [1] raised IndexError -> HTTP 500. A missing ST01 is an
    # unsupported transaction set, so fail with 400 like any other.
    st_segment = _first_segment(segments, "ST") or []
    transaction_set = st_segment[1] if len(st_segment) > 1 else ""
    if transaction_set != "856":
        raise HTTPException(status_code=400, detail="Only X12 856 is currently supported")

    # #2976: this endpoint's contract is one ASN in, one shipping CTE out,
    # and it extracts from the flat segment list. A batched interchange
    # would silently merge every ST/SE pair into that single event, so it
    # is refused here rather than half-ingested. Use /document, which
    # emits one event per transaction set.
    set_slices = _split_transaction_sets(segments)
    _enforce_interchange_structure(segments, set_slices)
    if len(set_slices) > 1:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "multiple_transaction_sets",
                "message": (
                    "This endpoint accepts a single X12 856 transaction set. "
                    "POST batched interchanges to /api/v1/ingest/edi/document, "
                    "which emits one CTE per ST/SE pair."
                ),
                "transaction_set_count": len(set_slices),
            },
        )

    present_segments = _segment_id_set(segments)
    missing_segments = sorted(_REQUIRED_856_SEGMENTS - present_segments)
    if missing_segments:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "EDI 856 missing required segments",
                "missing_segments": missing_segments,
            },
        )

    extracted = _extract_856_fields(segments)
    tlc_source = tlc_source_reference.strip() if tlc_source_reference else None
    # A blank override must not replace a real document value downstream.
    product_description = (product_description or "").strip() or None
    unit_of_measure_override = (unit_of_measure_override or "").strip() or None
    ship_from_location_override = (ship_from_location_override or "").strip() or None
    ship_to_location_override = (ship_to_location_override or "").strip() or None

    def _preflight_856() -> None:
        _preflight_event_date(
            transaction_set="856",
            extracted=extracted,
            sender_tenant_id=sender_tenant_id,
            traceability_lot_code=traceability_lot_code,
            partner_id=x_partner_id,
            source=source,
        )
        _preflight_856_required_kdes(
            extracted=extracted,
            segments=segments,
            tlc_source_reference=tlc_source,
            sender_tenant_id=sender_tenant_id,
            traceability_lot_code=traceability_lot_code,
            partner_id=x_partner_id,
            source=source,
            placeholder_errors=_legacy_856_placeholder_errors(
                extracted=extracted,
                product_description_override=product_description,
                quantity_override=quantity_override,
                unit_override=unit_of_measure_override,
                ship_from_override=ship_from_location_override,
                ship_to_override=ship_to_location_override,
            ),
        )
        _reject_shared_tlc_source_for_distinct_lots(
            tlc_source_reference=tlc_source,
            transaction_sets=[("856", extracted)],
            traceability_lot_code=traceability_lot_code,
            sender_tenant_id=sender_tenant_id,
            partner_id=x_partner_id,
            source=source,
        )

    # Content rejections run after the allowlist and before the ISA13 is
    # reserved, so a corrected resend is not refused as a 409 replay.
    _enforce_envelope_integrity(extracted, sender_tenant_id, "856", before_reserve=_preflight_856)

    lines = extracted.get("line_items") or []
    if len(lines) > 1:
        supplied_overrides = [
            name
            for name, value in (
                ("product_description", product_description),
                ("quantity_override", quantity_override),
                ("unit_of_measure_override", unit_of_measure_override),
                ("ship_from_location_override", ship_from_location_override),
                ("ship_to_location_override", ship_to_location_override),
            )
            if value is not None
        ]
        if supplied_overrides:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "edi_overrides_with_multiple_line_items",
                    "message": "Field overrides cannot apply to multiple ASN lines. Resubmit without overrides.",
                    "overrides": supplied_overrides,
                    "event_count": len(lines),
                },
            )

    timestamp, ship_date = _ship_timestamp_and_date(
        extracted.get("ship_date_raw"),
        extracted.get("ship_time_raw"),
    )

    ship_from_name = ship_from_location_override or extracted.get("ship_from_name") or "Unknown ship-from"
    ship_to_name = ship_to_location_override or extracted.get("ship_to_name") or "Unknown ship-to"

    ship_from_gln_raw = extracted.get("ship_from_gln")
    ship_to_gln_raw = extracted.get("ship_to_gln")
    ship_from_gln = _valid_gln_or_none(ship_from_gln_raw)
    ship_to_gln = _valid_gln_or_none(ship_to_gln_raw)

    if not lines:
        lines = [{}]
    events: list[IngestEvent] = []
    for line_index, line in enumerate(lines, start=1):
        quantity = quantity_override if quantity_override is not None else line.get("quantity")
        resolved_quantity = _safe_float(str(quantity) if quantity is not None else None, fallback=1.0)
        resolved_unit = _normalize_unit(unit_of_measure_override or line.get("unit_of_measure"))
        product_name = product_description or line.get("product_description") or "EDI 856 Shipment"
        lot = line.get("lot_number")
        line_tlc = lot.strip() if isinstance(lot, str) and lot.strip() else traceability_lot_code
        kdes: dict[str, Any] = {
            "ship_date": ship_date,
            "ship_from_location": ship_from_name,
            "ship_to_location": ship_to_name,
            "ship_from_gln": ship_from_gln or ship_from_gln_raw,
            "ship_to_gln": ship_to_gln or ship_to_gln_raw,
            "reference_document_number": extracted.get("reference_document_number"),
            # Shipping validation requires these exact names (21 CFR 1.1340(a)(7)-(8)).
            "reference_document": extracted.get("reference_document_number"),
            "tlc_source_reference": tlc_source,
            "carrier": extracted.get("carrier"),
            "asn_number": extracted.get("asn_number"),
            "edi_transaction_set": "856",
            "edi_control_number": extracted.get("control_number"),
            "edi_line_index": line_index,
            "lot_number": lot.strip() if isinstance(lot, str) and lot.strip() else None,
            # Canonical trading-partner id (GS first, ISA fallback) per #1160.
            "edi_sender_id": extracted.get("sender_id"),
            "edi_receiver_id": extracted.get("receiver_id"),
            # Raw envelope values for audit traceability.
            "edi_isa_sender_id": extracted.get("isa_sender_id"),
            "edi_gs_sender_id": extracted.get("gs_sender_id"),
            "edi_isa13": extracted.get("isa13"),
            "edi_gs_control_number": extracted.get("gs_control_number"),
            "partner_id": x_partner_id,
            "immediate_previous_source": ship_from_name,
        }
        try:
            events.append(
                IngestEvent(
                    cte_type=WebhookCTEType.SHIPPING,
                    traceability_lot_code=line_tlc,
                    product_description=product_name,
                    quantity=resolved_quantity,
                    unit_of_measure=resolved_unit,
                    location_gln=ship_from_gln,
                    location_name=ship_from_name,
                    timestamp=timestamp,
                    kdes={k: v for k, v in kdes.items() if v is not None and v != ""},
                )
            )
        except ValidationError as exc:
            _reject_invalid_event(
                exc,
                transaction_set="856",
                sender_tenant_id=sender_tenant_id,
                traceability_lot_code=line_tlc,
                extracted=extracted,
                partner_id=x_partner_id,
                source=source,
            )

    payload = WebhookPayload(
        source=source,
        events=events,
        tenant_id=sender_tenant_id,
    )
    ingestion_result = await _store_edi_events(
        payload,
        extracted=extracted,
        transaction_set="856",
        sender_tenant_id=sender_tenant_id,
        partner_id=x_partner_id,
        source=source,
        x_regengine_api_key=x_regengine_api_key,
        source_file=_edi_source_receipt(file, raw_bytes, principal, len(events)),
    )

    return EDIIngestResponse(
        status=ingest_status(ingestion_result),
        sender_tenant_id=sender_tenant_id,
        partner_id=x_partner_id,
        traceability_lot_code=events[0].traceability_lot_code,
        extracted={
            "asn_number": extracted.get("asn_number"),
            "quantity": events[0].quantity,
            "unit_of_measure": events[0].unit_of_measure,
            "ship_from_location": ship_from_name,
            "ship_to_location": ship_to_name,
            "reference_document_number": extracted.get("reference_document_number"),
            "event_count": len(events),
        },
        ingestion_result=ingestion_result,
    )


def _quantity_element_present(transaction_set: str, segments: list[list[str]]) -> bool:
    """True when a line-item segment included the quantity element.

    #2974: a document with no quantity element keeps the historical 1.0
    default. An element that is present but blank, zero, or non-numeric
    must fail closed. Requiring a non-blank value treated ``SN1*1**CA``
    as "no element" and the route then stored quantity 1.0.

    The quantity element is not at index 2 on every set. 944 reads W0701
    (quantity received). 945 reads W1203 (units shipped, not ordered).
    """
    wanted = _QUANTITY_SEGMENT_BY_SET.get(transaction_set)
    if not wanted:
        return False
    index = _QUANTITY_ELEMENT_INDEX_BY_SET.get(transaction_set, 2)
    return any(segment and segment[0].upper() == wanted and len(segment) > index for segment in segments)


def _nonblank_quantity_value_present(transaction_set: str, segments: list[list[str]]) -> bool:
    """True when a supplied quantity element is non-blank but invalid.

    A valid quantity on one line says nothing about a blank one on another,
    so only a value that is present and not a positive number counts.
    """
    wanted = _QUANTITY_SEGMENT_BY_SET.get(transaction_set)
    if not wanted:
        return False
    index = _QUANTITY_ELEMENT_INDEX_BY_SET.get(transaction_set, 2)
    return any(
        segment
        and segment[0].upper() == wanted
        and len(segment) > index
        and bool(str(segment[index]).strip())
        and _positive_float_or_none(segment[index]) is None
        for segment in segments
    )


def _lot_of_invalid_quantity_line(
    transaction_set: str, segments: list[list[str]], line_items: list[dict[str, Any]]
) -> str | None:
    """Lot of the first line whose quantity element is non-blank but invalid.

    Each quantity segment commits one line item, in order, so the two lists
    pair up. None when they do not, or when that line names no lot: the
    caller then files the rejection under the request's lot, never under a
    line with nothing wrong with it.
    """
    wanted = _QUANTITY_SEGMENT_BY_SET.get(transaction_set)
    index = _QUANTITY_ELEMENT_INDEX_BY_SET.get(transaction_set, 2)
    quantity_segments = [segment for segment in segments if segment and segment[0].upper() == wanted]
    if len(quantity_segments) != len(line_items):
        return None
    for line, segment in zip(line_items, quantity_segments):
        if (
            len(segment) > index
            and bool(str(segment[index]).strip())
            and _positive_float_or_none(segment[index]) is None
        ):
            lot = line.get("lot_number")
            return lot.strip() if isinstance(lot, str) and lot.strip() else None
    return None


def _build_ingest_event_for_set(
    transaction_set: str,
    extracted: dict[str, Any],
    traceability_lot_code: str,
    product_description_override: str | None,
    quantity_override: float | None,
    unit_override: str | None,
    location_override: str | None,
    segments: list[list[str]] | None = None,
) -> IngestEvent:
    """Build an IngestEvent from extracted EDI fields for any supported set."""
    cte_type = _CTE_TYPE_BY_SET.get(transaction_set, WebhookCTEType.SHIPPING)

    # Resolve quantity
    quantity = quantity_override if quantity_override is not None else extracted.get("quantity")

    # #2974: the legacy 856 endpoint refuses to synthesize a quantity;
    # this unified route silently re-created the same placeholder via the
    # 1.0 fallback below. Fail closed when the document DID send a
    # quantity element that could not produce a positive value — a
    # document with no quantity element at all keeps the old default.
    if quantity is None and segments is not None and _quantity_element_present(transaction_set, segments):
        logger.warning(
            "edi_non_positive_quantity set=%s — refusing to synthesize quantity=1.0",
            transaction_set,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "edi_non_positive_quantity",
                "message": (
                    f"EDI {transaction_set} carries a line-item quantity that is zero or "
                    "non-numeric; refusing to synthesize quantity=1.0. Correct the "
                    "supplier document or supply an operator-reviewed quantity override."
                ),
                "transaction_set": transaction_set,
            },
        )

    resolved_quantity = _safe_float(str(quantity) if quantity is not None else None, fallback=1.0)

    # #2978: an X12 unit that is PRESENT but unrecognized must not be
    # coerced to "units" — that persists a numerically-correct,
    # semantically-meaningless quantity KDE with nothing in the response
    # to signal it. Matches the legacy 856 endpoint's behaviour.
    raw_unit = unit_override or extracted.get("unit_of_measure")
    if raw_unit is not None and str(raw_unit).strip() and _valid_unit_or_none(raw_unit) is None:
        logger.warning(
            "edi_uom_unmapped set=%s raw=%r — refusing to coerce to units",
            transaction_set,
            str(raw_unit).strip(),
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "edi_unmapped_unit_of_measure",
                "message": (
                    "EDI unit of measure is not a recognized X12 element-355 code; "
                    "refusing to coerce it to unit_of_measure='units'. Correct the "
                    "supplier document or supply an operator-reviewed unit override."
                ),
                "transaction_set": transaction_set,
                "unit_of_measure": str(raw_unit).strip(),
            },
        )

    resolved_unit = _normalize_unit(raw_unit)

    # Resolve product description
    product_name = product_description_override or extracted.get("product_description") or f"EDI {transaction_set} Item"

    # Resolve location (varies by document type)
    location_name = location_override
    location_gln = None
    if transaction_set in ("856", "850", "945"):
        location_name = location_name or extracted.get("ship_from_name") or extracted.get("seller_name") or "Unknown"
        location_gln = _valid_gln_or_none(extracted.get("ship_from_gln") or extracted.get("seller_gln"))
    elif transaction_set == "810":
        location_name = location_name or extracted.get("seller_name") or "Unknown"
        location_gln = _valid_gln_or_none(extracted.get("seller_gln"))
    elif transaction_set in ("861", "944"):
        location_name = location_name or extracted.get("receiving_location_name") or "Unknown"
        location_gln = _valid_gln_or_none(extracted.get("receiving_location_gln"))

    # Resolve timestamp
    date_field, time_field = _EVENT_DATE_FIELDS.get(transaction_set, (None, None))
    if transaction_set in ("944", "945") and extracted.get("_event_timestamp"):
        timestamp, event_date = extracted["_event_timestamp"], extracted["_event_date"]
    else:
        timestamp, event_date = _ship_timestamp_and_date(
            extracted.get(date_field) if date_field else None,
            extracted.get(time_field) if time_field else None,
        )

    # Build KDEs
    kdes: dict[str, Any] = {
        "edi_transaction_set": transaction_set,
        "edi_control_number": extracted.get("control_number"),
        # Canonical trading-partner id (GS first, ISA fallback) per #1160.
        "edi_sender_id": extracted.get("sender_id"),
        "edi_receiver_id": extracted.get("receiver_id"),
        # Raw envelope values for audit / forensic traceability.
        "edi_isa_sender_id": extracted.get("isa_sender_id"),
        "edi_gs_sender_id": extracted.get("gs_sender_id"),
        "edi_isa13": extracted.get("isa13"),
        "edi_gs_control_number": extracted.get("gs_control_number"),
        "reference_document_number": extracted.get("reference_document_number"),
        # Shipping/receiving validation requires these exact names
        # (21 CFR 1.1340(a)(7)-(8), 1.1345(a)(7)-(8)) for every set.
        "reference_document": extracted.get("reference_document_number"),
        "tlc_source_reference": extracted.get("tlc_source_reference"),
        "event_date": event_date,
    }

    if transaction_set == "856":
        kdes.update(
            {
                "ship_from_location": extracted.get("ship_from_name"),
                "ship_to_location": extracted.get("ship_to_name"),
                "ship_from_gln": extracted.get("ship_from_gln"),
                "ship_to_gln": extracted.get("ship_to_gln"),
                "carrier": extracted.get("carrier"),
                "asn_number": extracted.get("asn_number"),
                "lot_number": extracted.get("lot_number"),
                "edi_line_index": extracted.get("edi_line_index"),
            }
        )
    elif transaction_set == "850":
        kdes.update(
            {
                "po_number": extracted.get("po_number"),
                "buyer_name": extracted.get("buyer_name"),
                "seller_name": extracted.get("seller_name"),
                "buyer_gln": extracted.get("buyer_gln"),
                "seller_gln": extracted.get("seller_gln"),
                "unit_price": extracted.get("unit_price"),
            }
        )
    elif transaction_set == "810":
        kdes.update(
            {
                "invoice_number": extracted.get("invoice_number"),
                "po_number": extracted.get("po_number"),
                "buyer_name": extracted.get("buyer_name"),
                "seller_name": extracted.get("seller_name"),
                "total_amount": extracted.get("total_amount"),
            }
        )
    elif transaction_set == "861":
        kdes.update(
            {
                # The name the required-KDE gate checks (§1.1345(a)(4)).
                "immediate_previous_source": _first_text(
                    extracted.get("ship_from_name"),
                    extracted.get("ship_from_gln"),
                    extracted.get("ship_from_identifier"),
                ),
                "receiving_advice_number": extracted.get("receiving_advice_number"),
                "po_number": extracted.get("po_number"),
                "ship_from_location": extracted.get("ship_from_name"),
                "receiving_location": extracted.get("receiving_location_name"),
                "receiving_location_gln": extracted.get("receiving_location_gln"),
                "condition_code": extracted.get("condition_code"),
                "lot_number": extracted.get("lot_number"),
                "edi_line_index": extracted.get("edi_line_index"),
            }
        )
    elif transaction_set == "944":
        kdes.update(
            {
                "receiving_advice_number": extracted.get("warehouse_receipt_number"),
                "po_number": extracted.get("po_number"),
                "ship_from_location": extracted.get("ship_from_name"),
                "receiving_location": extracted.get("receiving_location_name"),
                "receiving_location_gln": extracted.get("receiving_location_gln"),
                "lot_number": extracted.get("lot_number"),
                "warehouse_name": extracted.get("warehouse_name"),
                "warehouse_id": extracted.get("warehouse_id"),
                "depositor_name": extracted.get("depositor_name"),
                "depositor_id": extracted.get("depositor_id"),
                "gtin": extracted.get("gtin"),
                "upc": extracted.get("upc"),
            }
        )
    elif transaction_set == "945":
        kdes.update(
            {
                "ship_from_location": extracted.get("ship_from_name"),
                "ship_to_location": extracted.get("ship_to_name"),
                "ship_from_gln": extracted.get("ship_from_gln"),
                "ship_to_gln": extracted.get("ship_to_gln"),
                "lot_number": extracted.get("lot_number"),
                "warehouse_name": extracted.get("warehouse_name"),
                "depositor_name": extracted.get("depositor_name"),
                "depositor_id": extracted.get("depositor_id"),
                "po_number": extracted.get("po_number"),
                "gtin": extracted.get("gtin"),
                "upc": extracted.get("upc"),
                "shipment_id": extracted.get("shipment_id"),
                "quantity_ordered": extracted.get("quantity_ordered"),
            }
        )

    if transaction_set in ("944", "945"):
        kdes.update(
            {
                "edi_line_index": extracted.get("edi_line_index"),
                "edi_isa_receiver_id": extracted.get("isa_receiver_id"),
                "edi_gs_receiver_id": extracted.get("gs_receiver_id"),
                "reporting_code": extracted.get("reporting_code"),
                "depositor_order_number": extracted.get("depositor_order_number"),
                "shipment_id": extracted.get("shipment_id"),
                "agent_shipment_id": extracted.get("agent_shipment_id"),
                "warehouse_receipt_number": extracted.get("warehouse_receipt_number"),
                "warehouse_name": extracted.get("warehouse_name"),
                "warehouse_id": extracted.get("warehouse_id"),
                "warehouse_id_qualifier": extracted.get("warehouse_id_qualifier"),
                "warehouse_gln": extracted.get("warehouse_gln"),
                "depositor_name": extracted.get("depositor_name"),
                "depositor_id": extracted.get("depositor_id"),
                "depositor_id_qualifier": extracted.get("depositor_id_qualifier"),
                "ship_from_gln": extracted.get("ship_from_gln"),
                "ship_to_location": extracted.get("ship_to_name"),
                "ship_to_gln": extracted.get("ship_to_gln"),
                "bill_of_lading": extracted.get("bill_of_lading"),
                "reference_numbers": dict(extracted.get("reference_numbers") or {}),
                "g62_date_raw": extracted.get("g62_date_raw"),
                "g62_date_qualifier": extracted.get("g62_date_qualifier"),
                "receive_date_raw": extracted.get("receive_date_raw"),
                "ship_date_raw": extracted.get("ship_date_raw"),
            }
        )
        if transaction_set == "944":
            kdes["immediate_previous_source"] = _first_text(
                extracted.get("ship_from_name"), extracted.get("ship_from_gln")
            )
        if extracted.get("depositor_gln"):
            kdes["depositor_gln"] = extracted["depositor_gln"]

    # Every set needs the CTE's date KDE, not only 944/945.
    if cte_type == WebhookCTEType.RECEIVING:
        kdes["receive_date"] = event_date
    else:
        kdes["ship_date"] = event_date

    return IngestEvent(
        cte_type=cte_type,
        traceability_lot_code=traceability_lot_code,
        product_description=product_name,
        quantity=resolved_quantity,
        unit_of_measure=resolved_unit,
        location_gln=location_gln,
        location_name=location_name,
        timestamp=timestamp,
        kdes={k: v for k, v in kdes.items() if v is not None and v != ""},
    )


@router.post(
    "/document",
    response_model=EDIIngestResponse,
    status_code=201,
    summary="Ingest X12 EDI document (856/850/810/861/944/945)",
    description=(
        "Unified EDI inbound route that auto-detects the transaction set "
        "(856 ASN, 850 Purchase Order, 810 Invoice, 861 Receiving Advice, "
        "944 Warehouse Stock Transfer Receipt Advice, "
        "945 Warehouse Shipping Advice) "
        "and extracts FSMA-relevant KDEs for CTE creation. "
        "850 and 810 do not record a shipment, so they currently return 422 "
        "listing the shipping KDEs they cannot supply."
    ),
)
@_release_isa13_unless_stored
async def ingest_edi_document(
    file: UploadFile = File(..., description="X12 EDI file"),
    traceability_lot_code: str = Form(
        ...,
        description="FSMA Traceability Lot Code for 856/850/810/861; required but ignored for 944/945 event TLCs, which use each line's lot code",
    ),
    tlc_source_reference: Optional[str] = Form(
        None,
        description=(
            "TLC source reference, copied to every event's KDEs. X12 cannot carry it: "
            "a shipment without it is stored with an open data gap. "
            "A receipt (861, 944) without it returns 422."
        ),
    ),
    tenant_id: Optional[str] = Form(None, description="Optional tenant override"),
    source: str = Form("edi_inbound", description="Source system identifier"),
    product_description: Optional[str] = Form(None, description="Optional product description override"),
    quantity_override: Optional[float] = Form(None, gt=0, description="Optional quantity override"),
    unit_of_measure_override: Optional[str] = Form(None, description="Optional unit override"),
    location_override: Optional[str] = Form(None, description="Optional location name override"),
    strict: bool = Query(
        default=True,
        description=(
            "FSMA validation mode (#1174). ``true`` (default): schema "
            "failures return HTTP 422 and nothing is persisted. "
            "``false``: advisory — the rejection is written to the EDI "
            "rejection log (separate from the canonical FSMA stream) "
            "and the response returns ``status='rejected'`` with a "
            "rejection_id. The invalid event is NEVER inserted into "
            "the canonical ingest pipeline, so the FSMA 204 audit trail "
            "stays clean. Set only for test or migration scenarios. "
            "Global env default ``EDI_STRICT_MODE=false`` also disables "
            "strict mode."
        ),
    ),
    x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-ID"),
    x_partner_id: Optional[str] = Header(default=None, alias="X-Partner-ID"),
    x_regengine_api_key: Optional[str] = Header(default=None, alias="X-RegEngine-API-Key"),
    principal: IngestionPrincipal = Depends(require_permission("edi.ingest")),
) -> EDIIngestResponse:
    """Ingest any supported X12 EDI document type."""
    sender_tenant_id = _resolve_principal_tenant_id(tenant_id, x_tenant_id, principal.tenant_id)

    _verify_partner_id(x_partner_id)

    raw_bytes = await read_upload_with_limit(file, max_bytes=MAX_EDI_FILE_SIZE_BYTES, label="EDI file")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty EDI payload")

    if not is_edi_content(raw_bytes):
        raise HTTPException(status_code=400, detail="Unsupported EDI payload format")

    # #1170: fail loud on undecodable bytes rather than corrupt silently.
    try:
        raw_text = _decode_edi_bytes(raw_bytes)
    except UnicodeDecodeError as exc:
        logger.warning(
            "edi_decode_failed_document tenant=%s bytes=%d pos=%d",
            sender_tenant_id,
            len(raw_bytes),
            exc.start,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "error": "edi_decode_failed",
                "message": (
                    "EDI payload is not valid UTF-8 or ISO-8859-1 (X12 Basic "
                    "set). The document is rejected rather than persisted "
                    "with corrupted names. Re-upload with a spec-compliant "
                    "encoding."
                ),
                "byte_position": exc.start,
            },
        )
    segments = _parse_x12_segments(raw_text)
    if not segments:
        raise HTTPException(status_code=400, detail="Unable to parse EDI segments")

    transaction_set = _detect_transaction_set(segments)
    if not transaction_set:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported or unrecognized transaction set. Supported: {sorted(_SUPPORTED_TRANSACTION_SETS)}",
        )

    # #2976: decompose the interchange into ST/SE transaction sets before
    # anything reads a body segment. Previously every extractor walked
    # the whole flat list and exactly one event was built, so a batched
    # file returned 201 while sets 2..N were dropped and their segments
    # bled into the survivor.
    set_slices = _split_transaction_sets(segments)
    _enforce_interchange_structure(segments, set_slices)

    slice_sets = [_detect_transaction_set(slice_segments) for slice_segments in set_slices]
    if any(slice_set is None for slice_set in slice_sets):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported or unrecognized transaction set. Supported: {sorted(_SUPPORTED_TRANSACTION_SETS)}",
        )
    if len(set(slice_sets)) > 1:
        # A functional group is pinned to one transaction set type by
        # GS01, so a mixed group is malformed — and the response contract
        # carries a single ``document_type``.
        raise HTTPException(
            status_code=422,
            detail={
                "error": "mixed_transaction_sets",
                "message": (
                    "One X12 functional group must carry a single transaction "
                    "set type. Split the interchange by document type."
                ),
                "transaction_sets": sorted(set(slice_sets)),
            },
        )

    extractions: list[dict[str, Any]] = []
    for slice_index, (slice_segments, slice_set) in enumerate(zip(set_slices, slice_sets)):
        required_segments = _REQUIRED_SEGMENTS_BY_SET.get(slice_set, set())
        present_segments = _segment_id_set(slice_segments)
        missing_segments = sorted(required_segments - present_segments)
        if missing_segments:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": f"EDI {slice_set} missing required segments",
                    "missing_segments": missing_segments,
                    "transaction_set_index": slice_index,
                },
            )
        extractions.append(_extract_fields_for_set(slice_set, slice_segments))

    extracted = extractions[0]
    tlc_source = tlc_source_reference.strip() if tlc_source_reference else None
    # X12 has no element for the TLC source reference, so put the form value
    # in the warehouse snapshot now: a preflight rejection records it.
    for slice_set, slice_extracted in zip(slice_sets, extractions):
        if slice_set in ("944", "945"):
            slice_extracted["tlc_source_reference"] = tlc_source
    # A blank override must not replace a real document value downstream.
    product_description = (product_description or "").strip() or None
    unit_of_measure_override = (unit_of_measure_override or "").strip() or None

    # #1160 + #1165: validate and reserve the shared envelope once per
    # document, before validating any transaction set or warehouse line.
    def _preflight_all_sets() -> None:
        for slice_set, slice_extracted, set_segments in zip(slice_sets, extractions, set_slices):
            _preflight_event_date(
                transaction_set=slice_set,
                extracted=slice_extracted,
                sender_tenant_id=sender_tenant_id,
                traceability_lot_code=traceability_lot_code,
                partner_id=x_partner_id,
                source=source,
            )
            if slice_set == "856":
                _preflight_856_required_kdes(
                    extracted=slice_extracted,
                    segments=set_segments,
                    tlc_source_reference=tlc_source,
                    sender_tenant_id=sender_tenant_id,
                    traceability_lot_code=traceability_lot_code,
                    partner_id=x_partner_id,
                    source=source,
                    # location_override sets the event location only, so it
                    # cannot supply the ship-from or ship-to KDE here.
                    placeholder_errors=_legacy_856_placeholder_errors(
                        extracted=slice_extracted,
                        product_description_override=product_description,
                        quantity_override=quantity_override,
                        unit_override=unit_of_measure_override,
                        ship_from_override=None,
                        ship_to_override=None,
                    ),
                )
            else:
                _preflight_document_required_kdes(
                    transaction_set=slice_set,
                    extracted=slice_extracted,
                    tlc_source_reference=tlc_source,
                    product_description_override=product_description,
                    quantity_override=quantity_override,
                    unit_override=unit_of_measure_override,
                    sender_tenant_id=sender_tenant_id,
                    traceability_lot_code=traceability_lot_code,
                    partner_id=x_partner_id,
                    source=source,
                )
        _reject_shared_tlc_source_for_distinct_lots(
            tlc_source_reference=tlc_source,
            transaction_sets=list(zip(slice_sets, extractions)),
            traceability_lot_code=traceability_lot_code,
            sender_tenant_id=sender_tenant_id,
            partner_id=x_partner_id,
            source=source,
        )

    # Content rejections run after the allowlist and before the ISA13 is
    # reserved, so a corrected resend is not refused as a 409 replay.
    _enforce_envelope_integrity(extracted, sender_tenant_id, transaction_set, before_reserve=_preflight_all_sets)

    # 856 SN1, 861 RCD, and warehouse W07/W12 lines are each one CTE.
    # ST/SE extraction and envelope handling stay at document scope, then
    # the shared header is copied onto each line.
    event_inputs: list[tuple[str, dict[str, Any], list[list[str]]]] = []
    first_event_indexes: list[int] = []
    for slice_set, slice_extracted, slice_segments in zip(slice_sets, extractions, set_slices):
        first_event_indexes.append(len(event_inputs))
        if slice_set in ("856", "861", "944", "945"):
            header = {key: value for key, value in slice_extracted.items() if key != "line_items"}
            header["tlc_source_reference"] = tlc_source
            if slice_set in ("944", "945"):
                date_field = "receive_date_raw" if slice_set == "944" else "ship_date_raw"
                header["_event_timestamp"], header["_event_date"] = _ship_timestamp_and_date(
                    header.get(date_field), None
                )
            # A header with no item segment still follows the same FSMA
            # validation/rejection path as a line missing its quantity.
            lines = slice_extracted["line_items"] or [{"quantity": None, "lot_number": None}]
            for line in lines:
                merged = {
                    **header,
                    **line,
                    "edi_line_index": len(event_inputs) + 1,
                }
                if slice_set in ("944", "945"):
                    # LT identifies one lot, so a header LT cannot be
                    # copied as a reference for unrelated lines.
                    merged["reference_numbers"] = {
                        key: value
                        for key, value in header["reference_numbers"].items()
                        if key != "LT" or value == line.get("lot_number")
                    }
                event_inputs.append((slice_set, merged, slice_segments))
        else:
            with_ref = {**slice_extracted, "tlc_source_reference": tlc_source}
            event_inputs.append((slice_set, with_ref, slice_segments))

    # #1174: FSMA validation is fail-closed by default. A schema failure
    # returns HTTP 422 with per-field errors and nothing is persisted.
    # ``?strict=false`` and ``EDI_STRICT_MODE=false`` (env) both down-
    # grade to advisory mode — the event is NOT persisted into the
    # canonical ingest stream (that would pollute the FSMA 204
    # traceability graph). Instead the rejection is recorded via
    # ``record_edi_rejection`` so the audit trail is preserved but kept
    # out of the valid-event surface. The caller receives a response
    # with ``status='rejected'`` and a rejection_id it can use to look
    # up the record.
    #
    # #2976: every transaction set is validated. If ANY set fails, the
    # whole interchange stays out of the canonical stream — a batch must
    # not half-land.
    rejection_record: dict[str, Any] | None = None
    for slice_set, slice_extracted, _ in event_inputs:
        try:
            # Overrides replace these values on the event, so validate them too.
            override_values = {
                "quantity": quantity_override,
                "unit_of_measure": unit_of_measure_override,
                "product_description": product_description,
            }
            validated = _validate_edi_as_fsma_event(
                {**slice_extracted, **{k: v for k, v in override_values.items() if v is not None}},
                slice_set,
                traceability_lot_code,
                sender_tenant_id,
            )
            if slice_set in ("856", "861", "944", "945"):
                slice_extracted["traceability_lot_code"] = validated["tlc"]
            if validated.get("warnings"):
                slice_extracted["fsma_validation_warnings"] = validated["warnings"]
            slice_extracted["fsma_validation_status"] = "passed"
        except ValidationError as ve:
            errors = ve.errors(include_context=False) if slice_set in ("856", "861", "944", "945") else ve.errors()
            strict_effective = strict and _edi_strict_mode()
            if strict_effective:
                # The form lot code is request input: _log_repr escapes it, so
                # a line break in it cannot start a forged log line, and
                # bounds its length.
                logger.warning(
                    "edi_fsma_validation_rejected set=%s tlc=%s errors=%d",
                    slice_set,
                    _log_repr(traceability_lot_code),
                    len(errors),
                )
                # Record on the strict path too — the canonical stream is
                # untouched either way, but auditors still need the trail.
                _record_edi_rejection(
                    tenant_id=sender_tenant_id,
                    transaction_set=slice_set,
                    traceability_lot_code=traceability_lot_code,
                    errors=errors,
                    extracted=slice_extracted,
                    partner_id=x_partner_id,
                    source=source,
                )
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "fsma_validation_failed",
                        "transaction_set": slice_set,
                        "tlc": traceability_lot_code,
                        "message": (
                            "EDI document failed FSMAEvent schema validation. "
                            "No events were persisted. Pass ?strict=false or "
                            "set EDI_STRICT_MODE=false only for migration "
                            "windows — failed rows are written to the EDI "
                            "rejection log, never the canonical FSMA stream."
                        ),
                        "errors": errors,
                    },
                )
            # Advisory mode: record the rejection separately and short-
            # circuit before the canonical write. We do NOT call
            # ``ingest_events`` — that would put the invalid event into the
            # audit trail with ``fsma_validation_status=failed``, which is
            # exactly the pollution #1174 is meant to stop.
            slice_extracted["fsma_validation_status"] = "failed"
            recorded = _record_edi_rejection(
                tenant_id=sender_tenant_id,
                transaction_set=slice_set,
                traceability_lot_code=traceability_lot_code,
                errors=errors,
                extracted=slice_extracted,
                partner_id=x_partner_id,
                source=source,
            )
            rejection_record = rejection_record or recorded
        except ImportError:
            if slice_set in ("944", "945"):
                raise HTTPException(
                    status_code=503,
                    detail="Warehouse line validation is unavailable; no events were persisted.",
                )
            logger.debug("shared.schemas not available — skipping FSMA validation")
            slice_extracted["fsma_validation_status"] = "unknown"

    def _summarize(slice_set: str, slice_extracted: dict[str, Any]) -> dict[str, Any]:
        summary = {
            "transaction_set": slice_set,
            "control_number": slice_extracted.get("control_number"),
            "quantity": slice_extracted.get("quantity"),
            "unit_of_measure": slice_extracted.get("unit_of_measure"),
            "product_description": slice_extracted.get("product_description"),
            "reference_document_number": slice_extracted.get("reference_document_number"),
            "fsma_validation_status": slice_extracted.get("fsma_validation_status"),
            "fsma_validation_warnings": slice_extracted.get("fsma_validation_warnings", []),
        }
        if slice_set in ("856", "861", "944", "945"):
            summary.update(
                line_index=slice_extracted.get("edi_line_index"),
                traceability_lot_code=slice_extracted.get("traceability_lot_code"),
                lot_number=slice_extracted.get("lot_number"),
            )
        if slice_set in ("944", "945"):
            summary.update(
                gtin=slice_extracted.get("gtin"),
                upc=slice_extracted.get("upc"),
            )
            if slice_set == "945":
                summary["quantity_ordered"] = slice_extracted.get("quantity_ordered")
        return summary

    summaries = [_summarize(slice_set, item) for slice_set, item, _ in event_inputs]
    # Keep the first set's fields at the top level for callers written
    # against the single-transaction-set response, and expose the full
    # batch alongside them (#2976).
    extracted_summary: dict[str, Any] = dict(summaries[0])
    extracted_summary["transaction_set_count"] = len(slice_sets)
    extracted_summary["transaction_sets"] = [summaries[index] for index in first_event_indexes]
    if transaction_set in ("856", "861", "944", "945"):
        extracted_summary["event_count"] = len(summaries)
        extracted_summary["events"] = summaries
        extracted_summary["submitted_traceability_lot_code"] = traceability_lot_code

    if rejection_record is not None:
        # Rejected in advisory mode: respond 201 (document was accepted
        # for audit) but signal that nothing reached the canonical
        # stream. ``ingestion_result`` is omitted deliberately so
        # downstream readers don't mistake the rejection for a valid
        # event.
        return EDIIngestResponse(
            status="rejected",
            document_type=f"X12_{transaction_set}",
            sender_tenant_id=sender_tenant_id,
            partner_id=x_partner_id,
            traceability_lot_code=traceability_lot_code,
            extracted=extracted_summary,
            ingestion_result=None,
            rejection={
                "rejection_id": rejection_record["rejection_id"],
                "reason": rejection_record["reason"],
                "recorded_at": rejection_record["recorded_at"],
                "error_count": len(rejection_record["errors"]),
            },
        )

    # Review on #2991: scalar form overrides describe ONE shipment. Applying
    # them across a batch would overwrite each transaction set's distinct
    # extracted values with a single value -- reintroducing, through the
    # override path, exactly the cross-shipment field bleed #2976 fixes.
    # Refuse rather than silently collapse; a caller who means it can post
    # each transaction set separately.
    if len(slice_sets) > 1:
        _supplied_overrides = [
            name
            for name, value in (
                ("product_description", product_description),
                ("quantity_override", quantity_override),
                ("unit_of_measure_override", unit_of_measure_override),
                ("location_override", location_override),
            )
            if value is not None
        ]
        if _supplied_overrides:
            logger.warning(
                "edi_overrides_rejected_for_batch partner=%s sets=%d overrides=%s",
                x_partner_id,
                len(slice_sets),
                ",".join(_supplied_overrides),
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "edi_overrides_with_multiple_transaction_sets",
                    "message": (
                        "Field overrides apply to a single shipment, but this "
                        "interchange carries "
                        f"{len(slice_sets)} transaction sets. Applying one "
                        "override across all of them would overwrite each "
                        "set's own values. Post each transaction set "
                        "separately, or resubmit without overrides."
                    ),
                    "overrides": _supplied_overrides,
                    "transaction_set_count": len(slice_sets),
                },
            )

    if transaction_set in ("856", "861", "944", "945") and len(event_inputs) > len(slice_sets):
        supplied_overrides = [
            name
            for name, value in (
                ("product_description", product_description),
                ("quantity_override", quantity_override),
                ("unit_of_measure_override", unit_of_measure_override),
                ("location_override", location_override),
            )
            if value is not None
        ]
        if supplied_overrides:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "edi_overrides_with_multiple_line_items",
                    "message": "Field overrides cannot apply to multiple warehouse lines. Resubmit without overrides.",
                    "overrides": supplied_overrides,
                    "event_count": len(event_inputs),
                },
            )

    events: list[IngestEvent] = []
    for slice_set, slice_extracted, slice_segments in event_inputs:
        event_tlc = slice_extracted.get("traceability_lot_code", traceability_lot_code)
        try:
            events.append(
                _build_ingest_event_for_set(
                    transaction_set=slice_set,
                    extracted=slice_extracted,
                    traceability_lot_code=event_tlc,
                    product_description_override=product_description,
                    quantity_override=quantity_override,
                    unit_override=unit_of_measure_override,
                    location_override=location_override,
                    segments=slice_segments,
                )
            )
        except HTTPException as exc:
            if not isinstance(exc.detail, dict) or exc.detail.get("error") != "edi_non_positive_quantity":
                raise
            detail = dict(exc.detail)
            record = _record_edi_rejection(
                tenant_id=sender_tenant_id,
                transaction_set=slice_set,
                traceability_lot_code=event_tlc,
                errors=[
                    {
                        "loc": ["quantity"],
                        "type": detail["error"],
                        "msg": detail.get("message"),
                        "input": None,
                    }
                ],
                extracted=slice_extracted,
                partner_id=x_partner_id,
                source=source,
                reason=detail["error"],
                needs_review=True,
            )
            detail["needs_review"] = True
            detail["rejection_id"] = record["rejection_id"]
            raise HTTPException(status_code=exc.status_code, detail=detail) from exc
        except ValidationError as exc:
            _reject_invalid_event(
                exc,
                transaction_set=slice_set,
                sender_tenant_id=sender_tenant_id,
                traceability_lot_code=event_tlc,
                extracted=slice_extracted,
                partner_id=x_partner_id,
                source=source,
            )

    payload = WebhookPayload(
        source=f"{source}_{transaction_set}" if source == "edi_inbound" else source,
        events=events,
        tenant_id=sender_tenant_id,
    )
    ingestion_result = await _store_edi_events(
        payload,
        extracted=extracted,
        transaction_set=transaction_set,
        sender_tenant_id=sender_tenant_id,
        partner_id=x_partner_id,
        source=source,
        x_regengine_api_key=x_regengine_api_key,
        source_file=_edi_source_receipt(file, raw_bytes, principal, len(events)),
    )

    return EDIIngestResponse(
        status=ingest_status(ingestion_result),
        document_type=f"X12_{transaction_set}",
        sender_tenant_id=sender_tenant_id,
        partner_id=x_partner_id,
        traceability_lot_code=(
            events[0].traceability_lot_code
            if transaction_set in ("856", "861", "944", "945")
            else traceability_lot_code
        ),
        extracted=extracted_summary,
        ingestion_result=ingestion_result,
    )
