"""
Sandbox Evaluation Router.

Two endpoints that accept raw CTE events (JSON or CSV), run normalization and
FSMA 204 rule evaluation or in-memory lot tracing, and return the result:

    POST /api/v1/sandbox/evaluate
    POST /api/v1/sandbox/trace

This backs the Inflow Lab CSV evaluator (frontend
``app/tools/inflow-lab/components/InflowLabClient.tsx``).

No auth required. The handlers write nothing to the database: input is
evaluated in memory and dropped with the request. State is kept in two places
outside this module. The sandbox rate limiter keeps a short-lived counter per
client address in Redis (``rate_limiting.py``; behind a proxy that is not
configured as trusted, every caller shares the proxy's counter, see
``client_ip.py``). The application's idempotency middleware caches a
successful response for 24 hours when the caller sends a valid API key
together with an ``Idempotency-Key`` header.

#3825: this owner is NOT production-enabled; it is in ``EXPERIMENTAL_ROUTERS``.
The persisted share endpoints that used to live here are in ``share_router.py``
under the separate ``sandbox_share`` owner. Do not add a database write to
this module: ``services/ingestion/tests/test_sandbox_router_boundary_3825.py``
asserts that boundary. #3903 bounds the work and the response size by the
size of the request (``limits.py``).
"""

from __future__ import annotations

from typing import Any, Dict, List

import structlog
from fastapi import APIRouter, HTTPException, Request

from .client_ip import resolve_client_ip
from .csv_parser import (
    _collect_value_normalizations,
    _normalize_for_rules,
    _parse_csv_to_events,
)
from .evaluators import (
    _evaluate_event_stateless,
    _evaluate_relational_in_memory,
)
from .limits import MAX_CSV_CHARS, MAX_CSV_COLUMNS, MAX_CSV_HEADER_CHARS, MAX_EVALUATE_EVENTS, clip
from .models import (
    EventEvaluationResponse,
    NormalizationAction,
    RuleResultResponse,
    SandboxRequest,
    SandboxResponse,
    SandboxTraceRequest,
    TraceGraphResponse,
)
from .rate_limiting import _check_sandbox_rate_limit
from .tracer import _trace_in_memory, sandbox_trace as _sandbox_trace_impl
from .validation import (
    _detect_duplicate_lots,
    _detect_entity_mismatches,
    _validate_kdes,
)

logger = structlog.get_logger("sandbox")

router = APIRouter(prefix="/api/v1/sandbox", tags=["Sandbox"])


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.post(
    "/evaluate",
    response_model=SandboxResponse,
    summary="Evaluate traceability events (stateless sandbox)",
    description=(
        "Accept CTE events as JSON or CSV, run FSMA 204 KDE validation and "
        "rules evaluation, and return results. No data is persisted. "
        "No authentication required. Rate-limited to 30 requests/minute."
    ),
)
async def sandbox_evaluate(payload: SandboxRequest, request: Request) -> SandboxResponse:
    """Stateless evaluation of traceability events against FSMA 204 rules."""
    # Rate limit by IP. resolve_client_ip honors X-Forwarded-For only when the
    # peer is a configured trusted proxy (SANDBOX_TRUSTED_PROXY_CIDRS /
    # TRUSTED_PROXY_CIDRS); otherwise it falls back to the socket peer so every
    # public caller isn't lumped into one bucket behind the Vercel BFF, and a
    # spoofed header can't mint fresh buckets.
    client_ip = resolve_client_ip(request)
    _check_sandbox_rate_limit(client_ip)

    # Parse events from JSON or CSV
    raw_events: List[Dict[str, Any]] = []
    all_normalizations: List[Dict[str, str]] = []

    if payload.csv:
        # Enforce sandbox-specific payload size limit (2MB)
        if len(payload.csv) > MAX_CSV_CHARS:
            raise HTTPException(
                status_code=413,
                detail="CSV text too large for sandbox (max 2MB). Contact us for unlimited evaluation.",
            )
        try:
            # #3903: the parser stops one event past the cap and refuses a
            # header wider than the cap, so its work is bounded before the
            # event-count check below ever runs.
            raw_events = _parse_csv_to_events(
                payload.csv,
                erp_preset=payload.erp_preset,
                track_normalizations=True,
                max_events=MAX_EVALUATE_EVENTS,
                max_columns=MAX_CSV_COLUMNS,
                max_header_chars=MAX_CSV_HEADER_CHARS,
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"CSV parsing error: {str(e)}")
        if not raw_events:
            raise HTTPException(
                status_code=400, detail="No valid events found in CSV. Ensure 'cte_type' column exists."
            )

        # Extract header-level normalizations tracked during parsing
        all_normalizations = raw_events[0].pop("__normalizations__", [])

    elif payload.events:
        for ev in payload.events:
            raw_events.append(ev.model_dump())
    else:
        raise HTTPException(status_code=400, detail="Provide either 'events' (JSON) or 'csv' (raw CSV text)")

    # Cap at 500 events per request. The CSV parser stops reading one event
    # past the cap, so the true count of a larger file is not known here.
    if len(raw_events) > MAX_EVALUATE_EVENTS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Your file has more than {MAX_EVALUATE_EVENTS} events. Sandbox evaluates up to "
                f"{MAX_EVALUATE_EVENTS}. Contact us for unlimited evaluation."
            ),
        )

    # Detect duplicate lot codes within same CTE type
    dup_warnings_by_index = _detect_duplicate_lots(raw_events)
    all_duplicate_warnings: List[str] = []
    for idx in sorted(dup_warnings_by_index):
        all_duplicate_warnings.extend(dup_warnings_by_index[idx])

    # Normalize all events first (needed for relational checks)
    all_canonical: List[Dict[str, Any]] = []
    for raw_event in raw_events:
        all_canonical.append(_normalize_for_rules(raw_event))

    # Collect value-level normalizations (UOM, CTE type) by diffing raw vs canonical
    all_normalizations.extend(_collect_value_normalizations(raw_events, all_canonical))

    # Run cross-event relational validation (temporal order, identity, mass balance)
    relational_results = _evaluate_relational_in_memory(all_canonical)

    # Evaluate each event
    event_results: List[EventEvaluationResponse] = []
    total_kde_errors = 0
    total_rule_failures = 0
    compliant_count = 0
    all_blocking_reasons: List[str] = []

    for i, raw_event in enumerate(raw_events):
        canonical = all_canonical[i]

        # Step 1: KDE validation
        kde_errors = _validate_kdes(raw_event)
        total_kde_errors += len(kde_errors)
        for error in kde_errors:
            all_blocking_reasons.append(f"Event {i + 1} ({clip(raw_event.get('cte_type', '?'))}): {error}")

        # Step 2: Stateless per-event rules evaluation
        summary = _evaluate_event_stateless(
            canonical,
            include_custom=payload.include_custom_rules,
        )

        # Step 3: Merge relational results for this event
        event_id = canonical.get("event_id", "")
        rel_results = relational_results.get(event_id, [])
        for rr in rel_results:
            summary.results.append(rr)
            summary.total_rules += 1
            if rr.result == "pass":
                summary.passed += 1
            elif rr.result == "fail":
                summary.failed += 1
                if rr.severity == "critical":
                    summary.critical_failures.append(rr)
            elif rr.result == "warn":
                summary.warned += 1
            else:
                summary.skipped += 1

        total_rule_failures += summary.failed

        # Build blocking defects list
        blocking = []
        for r in summary.results:
            if r.result == "fail" and r.severity == "critical":
                reason = r.why_failed or r.rule_title
                blocking.append(
                    RuleResultResponse(
                        rule_title=r.rule_title,
                        severity=r.severity,
                        result=r.result,
                        why_failed=r.why_failed,
                        citation=r.citation_reference,
                        remediation=r.remediation_suggestion,
                        category=r.category,
                        evidence=r.evidence_fields_inspected or None,
                    )
                )
                all_blocking_reasons.append(f"Event {i + 1} ({clip(raw_event.get('cte_type', '?'))}): {reason}")

        # Inject duplicate lot warnings into kde_errors
        if i in dup_warnings_by_index:
            kde_errors.extend(dup_warnings_by_index[i])
            total_kde_errors += len(dup_warnings_by_index[i])

        is_compliant = len(kde_errors) == 0 and summary.compliant is True
        if is_compliant:
            compliant_count += 1

        event_results.append(
            EventEvaluationResponse(
                event_index=i,
                cte_type=raw_event.get("cte_type", "unknown"),
                traceability_lot_code=raw_event.get("traceability_lot_code", ""),
                product_description=raw_event.get("product_description", ""),
                kde_errors=kde_errors,
                rules_evaluated=summary.total_rules,
                rules_passed=summary.passed,
                rules_failed=summary.failed,
                rules_warned=summary.warned,
                compliant=is_compliant,
                blocking_defects=blocking,
                all_results=[
                    RuleResultResponse(
                        rule_title=r.rule_title,
                        severity=r.severity,
                        result=r.result,
                        why_failed=r.why_failed,
                        citation=r.citation_reference,
                        remediation=r.remediation_suggestion,
                        category=r.category,
                        evidence=r.evidence_fields_inspected or None,
                    )
                    for r in summary.results
                ],
            )
        )

    # Deduplicate blocking reasons
    unique_blocking = list(dict.fromkeys(all_blocking_reasons))

    # Detect entity name mismatches across all events
    entity_warnings = _detect_entity_mismatches(raw_events)

    return SandboxResponse(
        total_events=len(raw_events),
        compliant_events=compliant_count,
        non_compliant_events=len(raw_events) - compliant_count,
        total_kde_errors=total_kde_errors,
        total_rule_failures=total_rule_failures,
        submission_blocked=len(unique_blocking) > 0,
        blocking_reasons=unique_blocking,
        duplicate_warnings=all_duplicate_warnings,
        entity_warnings=entity_warnings,
        normalizations=[NormalizationAction(**n) for n in all_normalizations],
        events=event_results,
    )


@router.post(
    "/trace",
    response_model=TraceGraphResponse,
    summary="In-memory lot trace-back / trace-forward (stateless)",
    description=(
        "Accepts CSV + a seed TLC, traces upstream and/or downstream through "
        "the supply chain using BFS on lot code linkages. No data persisted. "
        "Returns a graph of nodes (events) and edges (linkages)."
    ),
)
async def sandbox_trace(payload: SandboxTraceRequest, request: Request) -> TraceGraphResponse:
    """Stateless in-memory lot tracing for the sandbox."""
    return await _sandbox_trace_impl(payload, request)
