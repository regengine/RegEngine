"""Compatibility helpers for webhook auth and ingestion.

This module is the stable import surface for non-router ingestion modules.
API-key callers delegate to ``shared.auth.require_api_key``. The EPCIS app
path also accepts the existing verified workspace session.

Legacy ``webhook_router.py`` has been retired; ``webhook_router_v2.py``
remains the mounted HTTP router.

Note: ``ingest_events()`` here does NOT call the v2 router endpoint
directly because that function depends on FastAPI DI params
(``principal``, ``_auth``, ``db_session``) that are unavailable
outside HTTP context.  Instead it performs the core ingestion logic
using the same internal helpers and persistence layer.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Union

from fastapi import Depends, Header, HTTPException, Request
from shared.api_key_store import APIKeyResponse
from shared.auth import APIKey, require_api_key
from shared.data_gap_tracking import (
    ValidationOutcome,
    gap_from_rule_reason,
    gaps_from_kde_errors,
    open_gaps_for_stored_record,
    record_outcomes,
)
from shared.database import get_db_session as _get_db_session
from shared.event_identity import EventIdentityConflict, record_identity_rejection
from shared.permissions import has_permission
from shared.tenant_context import TenantContext, resolve_tenant_context
from sqlalchemy.exc import SQLAlchemyError

from .authz import IngestionPrincipal, get_ingestion_principal
from .edi_interchange import EDIInterchange
from .edi_line_identity import EDILineRegistry, StoredLine, changed_line_error, completes_stored_line, identify_lines
from .webhook_models import EventResult, IngestEvent, IngestResponse, WebhookCTEType, WebhookPayload
from .webhook_router_v2 import (
    _check_rate_limit,
    _generate_alerts,
    _publish_graph_sync,
    _validate_event_kdes,
    _verify_api_key as _verify_api_key_sync,
)

logger = logging.getLogger("webhook-compat")


def _batch_dedup_key(event: IngestEvent) -> str:
    key = (
        f"{event.cte_type.value}|{event.traceability_lot_code}"
        f"|{event.timestamp}|{event.location_gln or event.location_name or ''}"
    )
    # Repeated item lines can share a TLC, time, and location. Their
    # interchange position distinguishes 856 SN1, 861 RCD, and 944/945
    # warehouse lines without changing the batch key for any other event.
    line_index = event.kdes.get("edi_line_index")
    if (
        event.kdes.get("edi_transaction_set") in ("856", "861", "944", "945")
        and isinstance(line_index, int)
        and line_index > 0
    ):
        return f"{key}|{event.kdes.get('edi_isa13') or ''}|{event.kdes.get('edi_control_number') or ''}|{line_index}"
    return key


# Path prefixes where a verified workspace session may stand in for an API key.
_SESSION_CAPABLE_PREFIXES = ("/api/v1/epcis/", "/api/v1/onboarding/")


async def _verify_api_key(
    request: Request,
    x_regengine_api_key: Optional[str] = Header(default=None, alias="X-RegEngine-API-Key"),
) -> Union[APIKey, APIKeyResponse, IngestionPrincipal]:
    """Auth gate for API keys and EPCIS/onboarding workspace sessions.

    This is the stable import surface for ingestion sub-routers.
    API-key logic lives in ``shared/auth.py``. The accepted key or session
    principal is stored on ``request.state`` and resolved through the shared
    tenant context so legacy routers cannot use caller tenant claims to pivot.
    """
    # EPCIS is an app import surface as well as a key-backed integration, and
    # onboarding progress/steps are driven from the signed-in app (SEL-620).
    # Keep other webhook callers on their established API-key path.
    epcis_request = getattr(request, "scope", {}).get("path", "").startswith("/api/v1/epcis/")
    required_permission = "fda.read" if getattr(request, "method", "POST") in {"GET", "HEAD"} else "webhooks.ingest"
    if (
        getattr(request, "scope", {}).get("path", "").startswith(_SESSION_CAPABLE_PREFIXES)
        and not x_regengine_api_key
        and (
            request.cookies.get("__Host-regengine_session")
            or request.headers.get("authorization", "").lower().startswith("bearer ")
        )
    ):
        principal = await get_ingestion_principal(request=request, x_regengine_api_key=None)
        permission = required_permission if epcis_request else "webhooks.ingest"
        if not has_permission(principal.scopes, permission):
            raise HTTPException(status_code=403, detail="Permission denied")
        # The session principal must win over any stale key state on this request.
        request.state.api_key = None
        request.state.principal = principal
        request.state.tenant_context = await resolve_tenant_context(request)
        return principal

    api_key = await require_api_key(
        request=request,
        x_regengine_api_key=x_regengine_api_key,
    )
    if epcis_request and not has_permission(api_key.scopes, required_permission):
        raise HTTPException(status_code=403, detail="Permission denied")
    request.state.tenant_context = await resolve_tenant_context(request)
    return api_key


async def require_tenant_context(
    request: Request,
    _api_key: Union[APIKey, APIKeyResponse, IngestionPrincipal] = Depends(_verify_api_key),
) -> TenantContext:
    """Return the authenticated tenant context for legacy route handlers."""
    ctx = getattr(request.state, "tenant_context", None)
    if ctx is None:
        ctx = await resolve_tenant_context(request)
        request.state.tenant_context = ctx
    return ctx


@dataclass
class SourceFileReceipt:
    """The uploaded file an ingestion run retains verbatim (fsma.manifest_blobs).

    ``record_count`` counts the file's data rows including ones the parser
    rejected; ``parse_errors`` are those rejections, recorded on the run so
    the receipt accounts for every row, not only the ones that became events.
    """

    filename: str
    raw_bytes: bytes
    content_type: Optional[str] = None
    initiated_by: Optional[str] = None
    record_count: int = 0
    parse_errors: List[str] = field(default_factory=list)
    # An IngestionSource value, for callers whose ``source`` label is free-form.
    source_system: Optional[str] = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw_bytes).hexdigest()


def _run_source_system(source: str):
    from shared.canonical_event import IngestionSource

    try:
        return IngestionSource(source)
    except ValueError:
        return IngestionSource.CSV_UPLOAD


def _open_ingestion_run(db_session, tenant_id: str, source: str, receipt: SourceFileReceipt) -> str:
    """Record the upload before any row is processed.

    Writes the fsma.ingestion_runs row (file name, SHA-256, size, row count)
    and the verbatim bytes to fsma.manifest_blobs, the same retention the
    supplier-remediation path uses. Runs in the caller's transaction: if the
    receipt cannot be written the upload fails, because events without a
    retained source are exactly what the receipt exists to prevent.
    """
    from shared.canonical_event import IngestionRun
    from shared.canonical_persistence import CanonicalEventStore
    from sqlalchemy import text

    store = CanonicalEventStore(db_session, dual_write=False)
    run = IngestionRun(
        tenant_id=tenant_id,
        source_system=_run_source_system(receipt.source_system or source),
        source_file_name=receipt.filename,
        source_file_hash=receipt.sha256,
        source_file_size=len(receipt.raw_bytes),
        record_count=receipt.record_count,
        initiated_by=receipt.initiated_by,
    )
    run_id = store.create_ingestion_run(run)
    db_session.execute(
        # nosemgrep: avoid-sqlalchemy-text — parameterized with :param
        text(
            """
            INSERT INTO fsma.manifest_blobs
                (ingestion_run_id, tenant_id, raw_bytes, sha256,
                 original_filename, content_type, uploaded_by)
            VALUES
                (CAST(:run_id AS uuid), CAST(:tenant_id AS uuid), :raw_bytes,
                 :sha256, :filename, :content_type, :uploaded_by)
            """
        ),
        {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "raw_bytes": receipt.raw_bytes,
            "sha256": receipt.sha256,
            "filename": receipt.filename,
            "content_type": receipt.content_type,
            "uploaded_by": receipt.initiated_by,
        },
    )
    return run_id


def _close_ingestion_run(
    db_session,
    run_id: str,
    tenant_id: str,
    *,
    accepted: int,
    rejected: int,
    results: List[EventResult],
    receipt: SourceFileReceipt,
) -> None:
    """Close the run with counts that cover every row of the file."""
    from shared.canonical_persistence import CanonicalEventStore

    errors: List[Dict[str, Any]] = [{"stage": "parse", "error": err} for err in receipt.parse_errors]
    for result in results:
        if result.status == "rejected":
            errors.append(
                {
                    "stage": "persist",
                    "traceability_lot_code": result.traceability_lot_code,
                    "errors": list(result.errors or []),
                }
            )
    CanonicalEventStore(db_session, dual_write=False).complete_ingestion_run(
        run_id,
        tenant_id,
        accepted=accepted,
        rejected=rejected + len(receipt.parse_errors),
        errors=errors,
    )


# Callers that authenticate by something other than an X-RegEngine-API-Key
# header and hand ``ingest_events`` an explicit principal for the tenant they
# verified. They skip the key-presence gate (there is no key to present) but
# must still carry ``webhooks.ingest`` and pass the tenant cross-checks below.
#   session      - workspace session cookie (routes_ingest / csv upload)
#   portal_link  - supplier portal: the link token is the credential and the
#                  link row binds it to exactly one tenant
# Any other mode, and any call with no principal, still needs the header.
_PREAUTHORIZED_AUTH_MODES = frozenset({"session", "portal_link"})


def _is_refused_replay(error: Exception, store_result: Any) -> bool:
    """True when a resend met a stored record whose chain row cannot take a canonical copy.

    The legacy store already holds the record, and its chain row was hashed
    from other content: the legacy digest of a record stored without a
    canonical copy, or an earlier projection. Nothing can be stored for it, so
    the resend is a replay. A new record, or any other failure, is not.
    """
    if getattr(store_result, "idempotent", False) is not True:
        return False
    try:
        from shared.canonical_persistence import LedgerHashMismatchError
    except ImportError:
        return False
    return isinstance(error, LedgerHashMismatchError)


def _undone_result(result: EventResult) -> EventResult:
    """Report an accepted event whose batch was rolled back as not stored."""
    if result.status != "accepted":
        return result
    return EventResult(
        traceability_lot_code=result.traceability_lot_code,
        cte_type=result.cte_type,
        status="rejected",
        errors=["Not stored: another event in this batch was rejected"],
    )


async def ingest_events(
    payload: WebhookPayload,
    *,
    principal_tenant_id: str,
    x_regengine_api_key: Optional[str] = None,
    principal: Optional[IngestionPrincipal] = None,
    source_file: Optional[SourceFileReceipt] = None,
    deferred_kdes: Optional[Mapping[WebhookCTEType, frozenset[str]]] = None,
    all_or_nothing: bool = False,
    edi_interchange: Optional[EDIInterchange] = None,
    edi_lines: Optional[EDILineRegistry] = None,
) -> IngestResponse:
    """Internal ingestion helper — not an HTTP route.

    Callers must derive ``principal_tenant_id`` from an authenticated
    principal (typically ``resolve_principal_tenant_id`` in a router
    that has already resolved a verified ``APIKey`` / ``APIKeyResponse``).
    Without a principal-derived tenant this helper has no request
    context to fall back on and would otherwise trust whatever
    ``tenant_id`` the payload carries — see the "internal helper
    requires tenant-bearing payload" limitation in the project README.

    The helper rejects calls where the payload-supplied tenant is
    absent or disagrees with the authenticated principal, so a caller
    cannot forge cross-tenant writes even by accident.

    ``source_file`` (file uploads) opens an ingestion run before the first
    row is processed, retains the file verbatim, stamps ``ingestion_run_id``
    on every canonical event, and closes the run with counts covering every
    row of the file. The run id is returned on the response.

    ``deferred_kdes`` names, per CTE, required KDEs the source format cannot
    carry. An event missing only those is stored, with an open data gap and
    ``open_gaps`` on its result, instead of being rejected. Only server-side
    callers set this. Never derive it from the payload, which the sender
    controls: that would let a caller switch off the KDE gate.

    ``all_or_nothing`` stores every event or none. Any rejected event undoes
    the batch in both stores, and the response reports every event as rejected.
    The ingestion run and its retained file are kept as the record of the
    attempt. Graph sync waits for the commit, because a publish cannot be
    recalled. Off by default: other callers keep per-event acceptance.

    ``edi_interchange`` serializes EDI retries in PostgreSQL. Its replay
    receipt commits with the events, surviving Redis loss and response errors.

    ``edi_lines`` names each EDI line by a stable identity (ADR-007), because
    the event keys change with the envelope and the line's position. A line
    already stored with the same content writes nothing and is reported with
    its stored event. One stored with different content stops the request
    with 409 before anything is written. Requires ``all_or_nothing``.
    """
    if not principal_tenant_id:
        raise PermissionError("ingest_events requires principal_tenant_id from authenticated context")
    if edi_lines is not None and not all_or_nothing:
        # Without it an earlier event could reach graph sync before a refusal.
        raise ValueError("edi_lines requires all_or_nothing")

    if principal is not None and principal.tenant_id != principal_tenant_id:
        raise PermissionError("principal tenant does not match authenticated context")
    if principal is not None and principal.auth_mode in _PREAUTHORIZED_AUTH_MODES:
        if not has_permission(principal.scopes, "webhooks.ingest"):
            raise PermissionError(f"{principal.auth_mode} principal lacks webhooks.ingest")
    else:
        _verify_api_key_sync(x_regengine_api_key=x_regengine_api_key)

    payload_tenant_id = payload.tenant_id
    if not payload_tenant_id:
        raise ValueError("payload.tenant_id is required for symmetric verification with principal_tenant_id")
    if payload_tenant_id != principal_tenant_id:
        raise PermissionError("payload.tenant_id does not match authenticated principal")

    tenant_id = principal_tenant_id

    # Relative: in the consolidated server, top-level ``app`` resolves to
    # another service's package (compliance/graph/...), not ingestion.
    from .tenant_validation import validate_tenant_id

    validate_tenant_id(tenant_id)

    _check_rate_limit(tenant_id)

    # Obtain a DB session from the generator dependency manually
    db_gen = _get_db_session()
    db_session = next(db_gen)

    if db_session is None:
        raise RuntimeError("Database unavailable — cannot accept events.")

    run_id: Optional[str] = None
    try:
        from shared.cte_persistence import CTEPersistence

        persistence = CTEPersistence(db_session)
    except (ImportError, RuntimeError, ConnectionError) as exc:
        # Exhaust the generator so cleanup runs
        next(db_gen, None)
        raise RuntimeError(f"Database unavailable: {exc}") from exc

    results: list[EventResult] = []
    accepted = 0
    rejected = 0
    seen_in_batch: set[str] = set()
    # Data gap time to fix: written after the ingest commit, fail-open.
    gap_outcomes: list[ValidationOutcome] = []
    closes_queued: set[tuple[str, str]] = set()
    pending_graph_sync: list[tuple[str, IngestEvent]] = []
    stored_orders: set[int] = set()
    # EDI only: one identity per event, None where the document cannot name the line.
    lines = identify_lines(payload.events) if edi_lines is not None else None
    known_lines: dict[str, StoredLine] = {}
    # Event index -> the stored line it completes with a deferred KDE.
    completions: dict[int, StoredLine] = {}

    try:
        if edi_interchange is not None:
            edi_interchange.reserve(db_session, tenant_id)
        if edi_lines is not None and lines is not None:
            known_lines = edi_lines.lookup(db_session, tenant_id, lines)
            changed = []
            for index, (event, line) in enumerate(zip(payload.events, lines)):
                stored = known_lines.get(line.identity_key) if line is not None else None
                if stored is None or stored.content_digest == line.content_digest:
                    continue
                deferrable = (deferred_kdes or {}).get(event.cte_type, frozenset())
                if completes_stored_line(event, stored, deferrable):
                    # Owner decision (ADR-007 amendment): a resend that only
                    # supplies a deferred KDE completes the stored line.
                    completions[index] = stored
                    continue
                changed.append(
                    {
                        "line": event.kdes.get("edi_line_index") or index + 1,
                        "traceability_lot_code": event.traceability_lot_code,
                        "stored_event_id": stored.event_id,
                    }
                )
            if changed:
                # A resend never changes a stored record. Refuse before any write.
                raise changed_line_error(changed)
        if source_file is not None:
            # The receipt is written first so a run exists even if every row
            # is rejected; the same transaction carries run, blob and events.
            run_id = _open_ingestion_run(db_session, tenant_id, payload.source, source_file)
        # Opened after the receipt, so undoing the batch keeps the receipt.
        batch_savepoint = db_session.begin_nested() if all_or_nothing else None
        for event_index, event in enumerate(payload.events):
            dedup_key = _batch_dedup_key(event)
            if dedup_key in seen_in_batch:
                results.append(
                    EventResult(
                        traceability_lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        status="rejected",
                        errors=["Duplicate event in batch"],
                    )
                )
                rejected += 1
                continue
            seen_in_batch.add(dedup_key)

            errors = _validate_event_kdes(event)
            open_gaps = gaps_from_kde_errors(errors)
            deferrable = deferred_kdes.get(event.cte_type, frozenset()) if errors and deferred_kdes else frozenset()
            if errors and not (open_gaps and all(gap.gap_key in deferrable for gap in open_gaps)):
                results.append(
                    EventResult(
                        traceability_lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        status="rejected",
                        errors=errors,
                    )
                )
                rejected += 1
                gap_outcomes.append(
                    ValidationOutcome(
                        order=event_index,
                        lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        gaps=open_gaps,
                    )
                )
                continue

            line = lines[event_index] if lines is not None else None
            stored_line = known_lines.get(line.identity_key) if line is not None else None
            completed_line = completions.get(event_index)
            if stored_line is not None and completed_line is None:
                # The same line with the same content, whatever envelope or
                # position it arrived in. Report the stored event and write
                # nothing. Graph sync is left alone: this copy carries other
                # envelope values than the stored record.
                results.append(
                    EventResult(
                        traceability_lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        status="accepted",
                        event_id=stored_line.event_id,
                        sha256_hash=stored_line.sha256_hash,
                        chain_hash=stored_line.chain_hash,
                        open_gaps=[gap.gap_key for gap in open_gaps],
                    )
                )
                accepted += 1
                stored_orders.add(event_index)
                # A stored incomplete line keeps its gap: its own receipt
                # must not close it, and a later close must not be undone.
                if not open_gaps:
                    # Recorded so a later incomplete line in this batch requeues its gap.
                    closes_queued.add((event.traceability_lot_code.strip(), event.cte_type.value))
                    gap_outcomes.append(
                        ValidationOutcome(
                            order=event_index,
                            lot_code=event.traceability_lot_code,
                            cte_type=event.cte_type.value,
                            closing_record_id=stored_line.event_id,
                            closing_record_hash=stored_line.sha256_hash,
                        )
                    )
                continue

            alerts = _generate_alerts(event)

            # Each event gets its own savepoint so a failure on one
            # event (storage, canonical write, or rule evaluation)
            # never poisons the DB transaction for subsequent events.
            savepoint = db_session.begin_nested()
            try:
                # One fsma.hash_chain row serves both stored copies of the
                # event, as on the webhook route. The legacy write hashes this
                # canonical projection into that row, and the canonical write
                # below takes the legacy id and appends no row of its own. A
                # second row under a separate id is an orphan to the chain
                # verifier that joins on fsma.cte_events.
                canonical = None
                canonical_error: Optional[Exception] = None
                try:
                    from shared.canonical_event import normalize_webhook_event

                    canonical = normalize_webhook_event(event, tenant_id, ingestion_run_id=run_id)
                except (ImportError, ValueError, TypeError, RuntimeError) as canon_err:
                    # Raised below, after the legacy write, where it was raised
                    # before: an event the legacy store refuses is still
                    # rejected on its own.
                    canonical_error = canon_err

                store_result = persistence.store_event(
                    tenant_id=tenant_id,
                    event_type=event.cte_type.value,
                    traceability_lot_code=event.traceability_lot_code,
                    product_description=event.product_description,
                    quantity=event.quantity,
                    unit_of_measure=event.unit_of_measure,
                    event_timestamp=event.timestamp,
                    source=payload.source,
                    location_gln=event.location_gln,
                    location_name=event.location_name,
                    kdes=event.kdes,
                    alerts=alerts,
                    canonical_event=canonical,
                )

                # Canonical write + rule evaluation (best-effort).
                # Runs BEFORE the primary savepoint commits so a rule
                # rejection (under RULES_ENGINE_ENFORCE=cte_only|all) can
                # roll back the primary CTE write along with it.
                # Canonical/rules internal errors are swallowed: the
                # primary write still commits, preserving the prior
                # best-effort behavior for tenants without seeded rules.
                summary = None
                canonical_event_id = None
                refused_replay = False
                canon_sp = db_session.begin_nested()
                try:
                    from shared.canonical_persistence import CanonicalEventStore

                    if canonical_error is not None:
                        raise canonical_error
                    canonical.event_id = uuid.UUID(str(store_result.event_id))
                    canonical.prepare_for_persistence()
                    if completed_line is not None:
                        if not edi_lines.lock_active_canonical(
                            db_session, tenant_id, completed_line.canonical_event_id
                        ):
                            # Already superseded or gone: the writer would supersede
                            # nothing and the new row would sit beside another one.
                            raise RuntimeError("stored canonical row is no longer active")
                        # Moves the stored line's canonical row to superseded.
                        canonical.supersedes_event_id = uuid.UUID(completed_line.canonical_event_id)
                    # skip_chain_write reuses the legacy write's chain row and
                    # refuses one whose hash is not this content's, so a record
                    # is never linked to a chain row that does not attest it.
                    canonical_store = CanonicalEventStore(db_session, dual_write=False, skip_chain_write=True)
                    persist_result = canonical_store.persist_event(canonical)
                    canonical_event_id = getattr(persist_result, "event_id", None)
                    if completed_line is not None and getattr(persist_result, "idempotent", False):
                        # The writer returns an existing row before superseding
                        # the old one, so this completion superseded nothing.
                        canonical_event_id = None
                    canonical_exists = getattr(persist_result, "idempotent", False) is True
                    # A stored event replayed under the same keys stored
                    # nothing new. Re-running rules would add evidence and
                    # exception cases, and the stored copy would count as a
                    # sibling of itself in lot-level rules. The keys leave out
                    # quantity and unit, so a resend changing only those is
                    # skipped here too, as it is dropped by both stores.
                    if not (canonical_exists and store_result.idempotent is True):
                        from shared.rules_engine import RulesEngine

                        engine = RulesEngine(db_session)
                        event_data = {
                            # The id of the record just stored, never the
                            # existing canonical row's: these values can differ
                            # from what that row stores, and evaluation writes
                            # its verdict onto the event id.
                            "event_id": str(canonical.event_id),
                            "event_type": canonical.event_type.value,
                            "traceability_lot_code": canonical.traceability_lot_code,
                            "product_reference": canonical.product_reference,
                            "quantity": canonical.quantity,
                            "unit_of_measure": canonical.unit_of_measure,
                            "from_facility_reference": canonical.from_facility_reference,
                            "to_facility_reference": canonical.to_facility_reference,
                            "from_entity_reference": canonical.from_entity_reference,
                            "to_entity_reference": canonical.to_entity_reference,
                            "kdes": canonical.kdes,
                        }
                        summary = engine.evaluate_event(event_data, persist=True, tenant_id=tenant_id)
                    canon_sp.commit()
                except (ImportError, ValueError, TypeError, RuntimeError) as canon_err:
                    canon_sp.rollback()
                    summary = None
                    canonical_event_id = None
                    if isinstance(canon_err, EventIdentityConflict):
                        raise
                    if _is_refused_replay(canon_err, store_result):
                        # A resend of a stored record whose chain row cannot
                        # take this content. Nothing is accepted that was not
                        # already stored, so this is a replay in every
                        # enforcement mode: no canonical write, no rule
                        # evaluation, and the stored record is reported as
                        # before. The record keeps the canonical copy it had,
                        # which may be none, and a resend cannot add one.
                        refused_replay = True
                        logger.warning("compat_replay_chain_row_refused event_id=%s", store_result.event_id)
                    else:
                        # Finding A — under enforcement modes (cte_only/all)
                        # a canonical/rules crash must not silently accept.
                        # ``handle_preeval_exception`` raises HTTPException(500)
                        # in those modes; under OFF it warns and returns
                        # so the legacy best-effort accept path remains.
                        from shared.rules.enforcement import handle_preeval_exception  # noqa: PLC0415

                        handle_preeval_exception(canon_err, where="webhook_compat")
                        logger.warning("compat_canonical_write_skipped: %s", str(canon_err))

                # Enforcement: if RULES_ENGINE_ENFORCE is set and the
                # summary meets the reject policy, roll back the outer
                # savepoint (undoes primary CTE + committed canonical +
                # persisted eval rows) and emit a rejected result.
                # Summary=None (canonical/rules skipped) never rejects —
                # preserves prior behavior for every tenant when the
                # flag is off or the rules path fails best-effort.
                reject_reason: Optional[str] = None
                if summary is not None:
                    from shared.rules.enforcement import current_mode, should_reject

                    if open_gaps:
                        should, reject_reason = should_reject(
                            summary,
                            deferred_kdes=frozenset(gap.gap_key for gap in open_gaps),
                        )
                    else:
                        should, reject_reason = should_reject(summary)
                    if should:
                        # Finding B — durable rejection audit row,
                        # written via its own session BEFORE the
                        # outer savepoint rollback wipes the in-flight
                        # rule_evaluations rows. Without this the
                        # rejection trace lived in stdout only.
                        try:
                            from shared.rules.rejection_audit import (
                                reasons_from_summary,
                                record_rejection,
                            )

                            _first_crit = (summary.critical_failures or [None])[0]
                            # ``summary is not None`` implies the try block
                            # above committed, so ``canonical`` is bound.
                            _canon_event_id = None
                            try:
                                _canon_event_id = str(canonical.event_id)
                            except (NameError, AttributeError):
                                _canon_event_id = None
                            record_rejection(
                                tenant_id=tenant_id,
                                rule_id=getattr(_first_crit, "rule_id", None),
                                rule_version=getattr(_first_crit, "rule_version", None),
                                event_id=_canon_event_id,
                                reasons=reasons_from_summary(summary),
                                source="webhook_compat",
                                enforcement_mode=current_mode(),
                            )
                        except Exception:  # noqa: BLE001
                            logger.error("compat_rejection_audit_inline_error")
                            raise HTTPException(
                                status_code=503, detail="Rejection audit storage is unavailable"
                            ) from None

                        savepoint.rollback()
                        results.append(
                            EventResult(
                                traceability_lot_code=event.traceability_lot_code,
                                cte_type=event.cte_type.value,
                                status="rejected",
                                errors=[f"rule_violation: {reject_reason}"],
                            )
                        )
                        rejected += 1
                        gap_outcomes.append(
                            ValidationOutcome(
                                order=event_index,
                                lot_code=event.traceability_lot_code,
                                cte_type=event.cte_type.value,
                                gaps=(gap_from_rule_reason(reject_reason),),
                            )
                        )
                        continue

                # An incomplete record and its gap commit together: if the
                # gap can't be written, the event is not accepted.
                if open_gaps:
                    try:
                        open_gaps_for_stored_record(
                            db_session,
                            tenant_id,
                            lot_code=event.traceability_lot_code,
                            cte_type=event.cte_type.value,
                            gaps=open_gaps,
                        )
                    except SQLAlchemyError as gap_err:
                        raise RuntimeError("deferred gap write failed") from gap_err
                if completed_line is not None:
                    # Without the canonical write the old canonical row would
                    # stay active beside the superseded legacy row: refuse.
                    if canonical_event_id is None or getattr(store_result, "idempotent", False):
                        raise RuntimeError("EDI line completion was not stored in both stores")
                    edi_lines.supersede(
                        db_session, tenant_id, line, completed_line, store_result.event_id, canonical_event_id
                    )
                elif (
                    edi_lines is not None
                    and line is not None
                    and getattr(store_result, "success", True)
                    and not getattr(store_result, "idempotent", False)
                ):
                    # A newly stored line. One the store already held under its
                    # old key stays unregistered: its stored content is unknown.
                    edi_lines.record(db_session, tenant_id, line, store_result.event_id, canonical_event_id)

                # Accepted path. Savepoint commits the primary CTE write.
                savepoint.commit()
                results.append(
                    EventResult(
                        traceability_lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        status="accepted",
                        event_id=store_result.event_id,
                        sha256_hash=store_result.sha256_hash,
                        chain_hash=store_result.chain_hash,
                        open_gaps=[gap.gap_key for gap in open_gaps],
                    )
                )
                accepted += 1
                stored_orders.add(event_index)
                # A record with deferred KDEs is stored but incomplete, so it
                # must not close the lot's existing gaps. Its gaps are already
                # written; requeue them only to follow a close queued earlier
                # in this batch, as a replay could reopen another request's.
                gap_scope = (event.traceability_lot_code.strip(), event.cte_type.value)
                if not open_gaps:
                    closes_queued.add(gap_scope)
                    gap_outcomes.append(
                        ValidationOutcome(
                            order=event_index,
                            lot_code=event.traceability_lot_code,
                            cte_type=event.cte_type.value,
                            closing_record_id=store_result.event_id,
                            closing_record_hash=store_result.sha256_hash,
                        )
                    )
                elif gap_scope in closes_queued:
                    gap_outcomes.append(
                        ValidationOutcome(
                            order=event_index,
                            lot_code=event.traceability_lot_code,
                            cte_type=event.cte_type.value,
                            gaps=open_gaps,
                        )
                    )
                # A refused replay stored nothing, and what was resent can
                # differ from the stored record, which was published when it
                # was stored. Nothing is published for it.
                if refused_replay:
                    pass
                elif all_or_nothing:
                    pending_graph_sync.append((store_result.event_id, event))
                else:
                    _publish_graph_sync(store_result.event_id, event, tenant_id)

                # Non-blocking failures → exception queue. Separate
                # savepoint so an exception-queue write failure doesn't
                # unwind the accepted CTE persist.
                if summary is not None and not summary.compliant:
                    exc_sp = db_session.begin_nested()
                    try:
                        from shared.exception_queue import ExceptionQueueService

                        exc_svc = ExceptionQueueService(db_session)
                        exc_svc.create_exceptions_from_evaluation(tenant_id, summary)
                        exc_sp.commit()
                    except (ImportError, ValueError, TypeError, RuntimeError) as exc_err:
                        exc_sp.rollback()
                        logger.warning("compat_exception_queue_skipped: %s", str(exc_err))
            except (ValueError, TypeError, RuntimeError) as exc:
                savepoint.rollback()
                if isinstance(exc, EventIdentityConflict):
                    record_identity_rejection(tenant_id=tenant_id, conflict=exc, source="webhook_compat")
                # F-3: SQLAlchemyError-class exceptions stringify with SQL + bound
                # params. Log the detail server-side under a correlation_id and
                # return only that opaque token to the caller.
                correlation_id = str(uuid.uuid4())
                logger.warning(
                    "compat_persistence_failed correlation_id=%s error_type=%s error=%s",
                    correlation_id,
                    type(exc).__name__,
                    str(exc),
                )
                results.append(
                    EventResult(
                        traceability_lot_code=event.traceability_lot_code,
                        cte_type=event.cte_type.value,
                        status="rejected",
                        errors=[str(exc) if isinstance(exc, EventIdentityConflict) else
                                f"Internal storage error (correlation: {correlation_id})"],
                    )
                )
                rejected += 1

        if batch_savepoint is not None:
            if rejected:
                batch_savepoint.rollback()
                pending_graph_sync.clear()
                # Keep only the rejected events' gaps: the stored events are
                # undone, so neither their closes nor their gaps still apply.
                gap_outcomes = [outcome for outcome in gap_outcomes if outcome.order not in stored_orders]
                results = [_undone_result(result) for result in results]
                accepted = 0
                rejected = len(results)
            else:
                batch_savepoint.commit()

        if run_id is not None and source_file is not None:
            _close_ingestion_run(
                db_session,
                run_id,
                tenant_id,
                accepted=accepted,
                rejected=rejected,
                results=results,
                receipt=source_file,
            )
        if edi_interchange is not None and accepted > 0:
            edi_interchange.record_stored(db_session, tenant_id)
        if db_session:
            db_session.commit()
        # After the commit so closes reference durable records; never raises.
        record_outcomes(db_session, tenant_id, gap_outcomes)
        # The events are durable now. A graph outage must not fail the request,
        # or the caller would release a claim on stored events.
        for event_id, event in pending_graph_sync:
            try:
                _publish_graph_sync(event_id, event, tenant_id)
            except Exception as exc:  # noqa: BLE001 -- graph failure must not undo a committed interchange
                logger.warning("compat_graph_sync_failed event_id=%s error_type=%s", event_id, type(exc).__name__)
    except BaseException:
        if db_session:
            db_session.rollback()
        raise
    finally:
        # Exhaust the generator to trigger its finally block (close session)
        next(db_gen, None)

    return IngestResponse(
        accepted=accepted,
        rejected=rejected,
        total=len(payload.events),
        events=results,
        ingestion_run_id=run_id,
    )
