"""
Sandbox evaluation logic — stateless per-event and in-memory relational
(cross-event) evaluators.

Moved from sandbox_router.py. Both evaluator types share in-memory context
so they live in the same module.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from shared.rules.uom import is_mass_uom, normalize_to_mass
from shared.rules_engine import (
    _CTE_LIFECYCLE_ORDER,
    _EVALUATORS,
    EvaluationSummary,
    RuleDefinition,
    RuleEvaluationResult,
)

from .csv_parser import input_lot_codes
from .limits import EVIDENCE_CAP, UNITS_CAP, clip, omitted
from .rule_loader import _SANDBOX_RULES, _get_applicable_rules

# Relational evaluation types handled by _evaluate_relational_in_memory
_RELATIONAL_EVAL_TYPES = {"temporal_order", "identity_consistency", "mass_balance"}

# KDE keys a transformation lists its input lots under, in the order
# input_lot_codes reads them: the first one holding a value is the only one used.
_INPUT_LOT_FIELDS = ("input_lot_codes", "input_traceability_lot_codes")
# Closing characters echoed for a clipped input lot code no event supplied a
# quantity for: two codes whose clipped labels read the same usually differ
# at the end (a suffix or sequence number).
_LOT_ENDING_CHARS = 32

# #3903: each event of a lot used to carry one evidence entry for every other
# event it conflicted with, and every unit seen anywhere in the lot, so a
# 500-row upload of one lot returned evidence that grew with the square of the
# row count (and with the length of whatever text the rows carried). The
# verdict, the first conflict and the counts are unchanged; only the tail of
# each list is summarised. The ceilings live in ``limits``.


def _units_evidence(units: set) -> tuple[List[str], str, int]:
    """Units for a result: the listed ones, their text form, and how many more."""
    ordered = sorted(units)
    shown = [clip(u) for u in ordered[:UNITS_CAP]]
    more = len(ordered) - len(shown)
    text = ", ".join(shown) + (f", and {more} more" if more else "")
    return shown, text, more


def _input_lot_items(kdes: Any, wanted: set) -> tuple[str, Dict[str, int]]:
    """Where input_lot_codes read each wanted code from.

    Returns the KDE key it read (the first alias holding a value, as in
    input_lot_codes) and, for each wanted code, the one-based ordinal of the
    first comma token or list item holding it. Blank and repeated items are
    counted, so the ordinal matches what the caller typed. One pass over the
    field; only wanted codes are kept.
    """
    if not isinstance(kdes, dict):
        return "", {}
    for key in _INPUT_LOT_FIELDS:
        value = kdes.get(key)
        if value in (None, "", []):
            continue
        if isinstance(value, str):
            items: Any = value.split(",")
        elif isinstance(value, (list, tuple, set)):
            items = value
        else:
            items = ()
        ordinals: Dict[str, int] = {}
        for ordinal, item in enumerate(items, start=1):
            token = (item if isinstance(item, str) else str(item)).strip()
            if token in wanted and token not in ordinals:
                ordinals[token] = ordinal
        return key, ordinals
    return "", {}


def _evaluate_event_stateless(
    event_data: Dict[str, Any],
    *,
    include_custom: bool = False,
) -> EvaluationSummary:
    """Evaluate an event against all applicable stateless rules (no DB).

    Relational rules (temporal_order, identity_consistency, mass_balance) are
    excluded here — they are evaluated separately by _evaluate_relational_in_memory
    which has access to the full event batch.
    """
    event_type = event_data.get("event_type", "")
    event_id = event_data.get("event_id", str(uuid4()))

    applicable = _get_applicable_rules(event_type, include_custom=include_custom)
    # Filter out relational rules — they're handled by the batch evaluator
    stateless_rules = [r for r in applicable if r.evaluation_logic.get("type") not in _RELATIONAL_EVAL_TYPES]

    summary = EvaluationSummary(
        event_id=event_id,
        total_rules=len(stateless_rules),
    )

    for rule in stateless_rules:
        logic = rule.evaluation_logic
        eval_type = logic.get("type", "field_presence")
        evaluator = _EVALUATORS.get(eval_type)

        if not evaluator:
            # #1354 — unknown eval_type must fail, not silently skip.
            result = RuleEvaluationResult(
                rule_id=rule.rule_id,
                rule_version=rule.rule_version,
                rule_title=rule.title,
                severity=rule.severity,
                result="error",
                why_failed=f"Unknown evaluation type: {eval_type}",
                category=rule.category,
            )
        else:
            try:
                result = evaluator(event_data, logic, rule)
                if (
                    result.result == "fail"
                    and result.severity == "warning"
                    and result.category == "operational_quality"
                ):
                    result.result = "warn"
            except Exception as e:
                # #1354 — evaluator crashes must not fail-open as "skip".
                result = RuleEvaluationResult(
                    rule_id=rule.rule_id,
                    rule_version=rule.rule_version,
                    rule_title=rule.title,
                    severity=rule.severity,
                    result="error",
                    why_failed=f"Evaluator crashed ({type(e).__name__}): {str(e)}",
                    category=rule.category,
                )

        summary.results.append(result)
        if result.result == "pass":
            summary.passed += 1
        elif result.result == "fail":
            summary.failed += 1
            if result.severity == "critical":
                summary.critical_failures.append(result)
        elif result.result == "warn":
            summary.warned += 1
        elif result.result == "error":
            summary.errored += 1
            if result.severity == "critical":
                summary.critical_failures.append(result)
        elif result.result == "not_ftl_scoped":
            summary.not_ftl_scoped += 1
        else:
            summary.skipped += 1

    return summary


# ---------------------------------------------------------------------------
# In-Memory Relational Evaluation (cross-event, no DB)
# ---------------------------------------------------------------------------


def _safe_float(value: Any) -> Optional[float]:
    """Coerce a quantity to float, returning None when it is not a number.

    CSV quantities arrive as raw strings, so values like "abc", "inf" or
    True must not reach the mass-balance arithmetic: float() would raise
    (whole-batch 500) or silently poison the totals. Non-finite values
    are treated as missing too. The KDE layer flags the bad value so the
    event cannot score a false pass.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _safe_parse_ts(value: Any) -> Optional[datetime]:
    """Parse an event timestamp, returning None when it is unusable.

    Unparseable strings are skipped by the chronology check (the KDE
    layer flags them) instead of raising. Naive datetimes are read as
    UTC so mixed naive/aware batches compare instead of raising
    TypeError on offset-naive vs offset-aware comparison.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _get_relational_rules() -> Dict[str, RuleDefinition]:
    """Get the 3 relational rules from sandbox rules by evaluation type."""
    relational = {}
    for rule in _SANDBOX_RULES:
        eval_type = rule.evaluation_logic.get("type", "")
        if eval_type in ("temporal_order", "identity_consistency", "mass_balance"):
            relational[eval_type] = rule
    return relational


def _evaluate_relational_in_memory(
    all_canonical: List[Dict[str, Any]],
) -> Dict[str, List[RuleEvaluationResult]]:
    """Run relational validation across events in memory (no DB needed).

    Groups events by TLC, then for each event checks:
    - Temporal order: lifecycle-earlier events should have earlier timestamps
    - Identity consistency: product_reference must match across same TLC
    - Mass balance: output quantity can't exceed input quantity

    Returns: {event_id: [RuleEvaluationResult, ...]}
    """
    relational_rules = _get_relational_rules()
    if not relational_rules:
        return {}

    # Zero-based position of each event in the whole batch, taken before the
    # events are grouped by lot. It matches the public ``event_index`` of the
    # evaluate response (internal event_id UUIDs are not shown to callers), so
    # an evidence entry can point at the exact record even when two long
    # product labels clip to the same text. Keyed by object identity because
    # event_id is not guaranteed unique for caller-built batches.
    positions: Dict[int, int] = {id(evt): index for index, evt in enumerate(all_canonical)}

    # Group by TLC
    tlc_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for evt in all_canonical:
        tlc = evt.get("traceability_lot_code", "")
        if tlc:
            tlc_groups[tlc].append(evt)

    results: Dict[str, List[RuleEvaluationResult]] = defaultdict(list)

    for tlc, events in tlc_groups.items():
        if len(events) < 2:
            continue  # Single event — no cross-event checks possible

        # --- Temporal Order ---
        temporal_rule = relational_rules.get("temporal_order")
        if temporal_rule:
            # #3903: stage and timestamp of every event in the lot, worked out
            # once. The pairwise loop below used to re-parse the other event's
            # timestamp for every pair.
            staged = [
                (
                    other.get("event_id"),
                    other.get("event_type", ""),
                    _CTE_LIFECYCLE_ORDER.get(other.get("event_type", "")),
                    _safe_parse_ts(other.get("event_timestamp", "")),
                )
                for other in events
            ]

            for evt in events:
                event_type = evt.get("event_type", "")
                cte_types = temporal_rule.applicability_conditions.get("cte_types", [])
                if cte_types and event_type not in cte_types and "all" not in cte_types:
                    continue

                current_stage = _CTE_LIFECYCLE_ORDER.get(event_type)
                if current_stage is None:
                    continue

                # Unparseable timestamps cannot be ordered; the KDE layer
                # flags the bad value, so skip the check instead of
                # raising and failing the whole batch.
                current_ts = _safe_parse_ts(evt.get("event_timestamp", ""))
                if current_ts is None:
                    continue

                # Every conflict is counted; only the first few are listed.
                violations = []
                violation_count = 0
                for other_id, other_type, other_stage, other_ts in staged:
                    if other_id == evt.get("event_id"):
                        continue
                    if other_stage is None:
                        continue
                    if other_ts is None:
                        continue

                    if other_stage < current_stage and other_ts > current_ts:
                        violation_count += 1
                        if len(violations) < EVIDENCE_CAP:
                            violations.append(
                                {
                                    "earlier_stage": other_type,
                                    "earlier_timestamp": str(other_ts),
                                    "later_stage": event_type,
                                    "later_timestamp": str(current_ts),
                                }
                            )
                    elif other_stage > current_stage and other_ts < current_ts:
                        violation_count += 1
                        if len(violations) < EVIDENCE_CAP:
                            violations.append(
                                {
                                    "earlier_stage": event_type,
                                    "earlier_timestamp": str(current_ts),
                                    "later_stage": other_type,
                                    "later_timestamp": str(other_ts),
                                }
                            )

                if violations:
                    v = violations[0]
                    if violation_count > len(violations):
                        violations.append(omitted(violation_count - len(violations), "conflicting events"))
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=temporal_rule.rule_id,
                            rule_version=temporal_rule.rule_version,
                            rule_title=temporal_rule.title,
                            severity=temporal_rule.severity,
                            result="fail",
                            why_failed=(
                                f"Chronology paradox for TLC '{clip(tlc)}': {v['later_stage']} "
                                f"(at {v['later_timestamp']}) occurs before {v['earlier_stage']} "
                                f"(at {v['earlier_timestamp']}). "
                                f"CTE events must follow the supply chain lifecycle order "
                                f"({temporal_rule.citation_reference})."
                            ),
                            evidence_fields_inspected=violations,
                            citation_reference=temporal_rule.citation_reference,
                            remediation_suggestion=temporal_rule.remediation_suggestion,
                            category=temporal_rule.category,
                        )
                    )
                else:
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=temporal_rule.rule_id,
                            rule_version=temporal_rule.rule_version,
                            rule_title=temporal_rule.title,
                            severity=temporal_rule.severity,
                            result="pass",
                            category=temporal_rule.category,
                        )
                    )

        # --- Identity Consistency ---
        identity_rule = relational_rules.get("identity_consistency")
        if identity_rule:
            # Collect all products for this TLC: normalized -> (original, the
            # batch position of the event that label was taken from). As before,
            # the last event carrying a normalized product supplies its label.
            products: Dict[str, tuple[str, int]] = {}
            for evt in events:
                pr = evt.get("product_reference", "")
                if pr:
                    products[" ".join(pr.strip().lower().split())] = (pr, positions[id(evt)])

            for evt in events:
                event_type = evt.get("event_type", "")
                cte_types = identity_rule.applicability_conditions.get("cte_types", [])
                if cte_types and event_type not in cte_types and "all" not in cte_types:
                    continue

                current_product = evt.get("product_reference", "")
                if not current_product:
                    continue

                normalized_current = " ".join(current_product.strip().lower().split())
                current_index = positions[id(evt)]
                # Every differing product is counted; only the first few are listed.
                # Each entry carries the zero-based event_index of both records,
                # because clipped labels of distinct long products can read the same.
                mismatch_count = len(products) - (1 if normalized_current in products else 0)
                mismatches = []
                for norm, (orig, product_index) in products.items():
                    if len(mismatches) >= EVIDENCE_CAP:
                        break
                    if norm != normalized_current:
                        mismatches.append(
                            {
                                "product": clip(orig),
                                "current": clip(current_product),
                                "product_event_index": product_index,
                                "current_event_index": current_index,
                            }
                        )

                if mismatches:
                    m = mismatches[0]
                    if mismatch_count > len(mismatches):
                        mismatches.append(omitted(mismatch_count - len(mismatches), "differing products"))
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=identity_rule.rule_id,
                            rule_version=identity_rule.rule_version,
                            rule_title=identity_rule.title,
                            severity=identity_rule.severity,
                            result="fail",
                            why_failed=(
                                f"Product identity changed for TLC '{clip(tlc)}': "
                                # Event numbers are one-based, as in the "Event N"
                                # prefix of blocking reasons (event_index + 1).
                                f"'{m['product']}' (event {m['product_event_index'] + 1}) vs "
                                f"'{clip(current_product)}' (event {current_index + 1}). "
                                f"The same TLC must refer to the same product "
                                f"({identity_rule.citation_reference})."
                            ),
                            evidence_fields_inspected=mismatches,
                            citation_reference=identity_rule.citation_reference,
                            remediation_suggestion=identity_rule.remediation_suggestion,
                            category=identity_rule.category,
                        )
                    )
                else:
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=identity_rule.rule_id,
                            rule_version=identity_rule.rule_version,
                            rule_title=identity_rule.title,
                            severity=identity_rule.severity,
                            result="pass",
                            category=identity_rule.category,
                        )
                    )

        # --- Mass Balance ---
        mass_rule = relational_rules.get("mass_balance")
        if mass_rule:
            input_types = {"harvesting", "receiving", "first_land_based_receiving"}
            output_types = {"shipping"}
            mass_params = mass_rule.evaluation_logic.get("params", {})
            tolerance = mass_params.get("tolerance_percent", 1.0)
            # Optional authoritative container-weight mapping (lowercased UOM ->
            # lbs). Only when supplied may a container/count UOM (case/box/bin/...)
            # be converted to mass; otherwise mixed mass/container units are
            # reported as not comparable rather than reconciled via a
            # commodity-independent guess (#2520).
            container_weights = mass_params.get("container_weights") or {}

            total_input = 0.0
            total_output = 0.0
            units_seen: set = set()
            use_converted = False

            # Collect all entries (non-numeric quantities are skipped
            # like missing ones; the KDE layer flags them).
            all_entries = []
            for evt in events:
                qty = _safe_float(evt.get("quantity"))
                uom = evt.get("unit_of_measure", "")
                if qty is None:
                    continue
                if uom:
                    units_seen.add(uom.lower().strip())
                all_entries.append((qty, uom, evt.get("event_type", "")))

            # Mixed UOMs: only render a verdict if every quantity converts to a
            # true mass. Container/count units convert only with an authoritative
            # weight mapping; without one a "24 lb case" of lettuce vs shrimp vs
            # berries produces false pass/fail verdicts (#2520).
            if len(units_seen) > 1:
                converted = []
                all_ok = True
                for qty, uom, etype in all_entries:
                    mass = normalize_to_mass(qty, uom, weights=container_weights) if uom else None
                    if mass is None:
                        all_ok = False
                        break
                    converted.append((mass, etype))
                if all_ok:
                    use_converted = True
                    for mass, etype in converted:
                        if etype in input_types:
                            total_input += mass
                        elif etype in output_types:
                            total_output += mass

            if not use_converted:
                for qty, uom, etype in all_entries:
                    if etype in input_types:
                        total_input += qty
                    elif etype in output_types:
                        total_output += qty

            # #3903: the lot's totals and units are the same for every one of
            # its events, so work them out once. Each event used to carry its
            # own copy of every unit seen in the lot, in the evidence and
            # again in the message.
            units_shown, units_text, units_more = _units_evidence(units_seen)
            mixes_non_mass_units = any(not is_mass_uom(u) for u in units_seen)
            lot_evidence: Dict[str, Any] = {
                "tlc": clip(tlc),
                "total_input": total_input,
                "total_output": total_output,
                "tolerance_percent": tolerance,
                "units_seen": units_shown,
                "uom_converted": use_converted,
            }
            if units_more:
                lot_evidence["units_seen_omitted"] = units_more

            for evt in events:
                event_type = evt.get("event_type", "")
                cte_types = mass_rule.applicability_conditions.get("cte_types", [])
                if cte_types and event_type not in cte_types and "all" not in cte_types:
                    continue

                evidence = [dict(lot_evidence)]

                if len(units_seen) > 1 and not use_converted:
                    if mixes_non_mass_units:
                        reason = (
                            f"Mass balance check not comparable for TLC '{clip(tlc)}': "
                            f"events mix mass and container/count units "
                            f"({units_text}). Container UOMs "
                            f"(e.g. case/box/bin) are not convertible to mass without "
                            f"a tenant/product container-weight mapping, so no "
                            f"pass/fail verdict is rendered."
                        )
                    else:
                        reason = (
                            f"Mass balance check inconclusive for TLC '{clip(tlc)}': "
                            f"mixed units of measure detected "
                            f"({units_text}) and not all could be "
                            f"converted. Cannot reliably compare input "
                            f"({total_input}) vs output ({total_output})."
                        )
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=mass_rule.rule_id,
                            rule_version=mass_rule.rule_version,
                            rule_title=mass_rule.title,
                            severity=mass_rule.severity,
                            result="warn",
                            why_failed=reason,
                            evidence_fields_inspected=evidence,
                            citation_reference=mass_rule.citation_reference,
                            category=mass_rule.category,
                        )
                    )
                elif total_input > 0 and total_output > total_input * (1 + tolerance / 100):
                    max_allowed = total_input * (1 + tolerance / 100)
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=mass_rule.rule_id,
                            rule_version=mass_rule.rule_version,
                            rule_title=mass_rule.title,
                            severity=mass_rule.severity,
                            result="fail",
                            why_failed=(
                                f"Mass balance violation for TLC '{clip(tlc)}': "
                                f"total output ({total_output}) exceeds total input ({total_input}) "
                                f"by more than {tolerance}% (max: {max_allowed:.2f}) "
                                f"({mass_rule.citation_reference})."
                            ),
                            evidence_fields_inspected=evidence,
                            citation_reference=mass_rule.citation_reference,
                            remediation_suggestion=mass_rule.remediation_suggestion,
                            category=mass_rule.category,
                        )
                    )
                else:
                    results[evt["event_id"]].append(
                        RuleEvaluationResult(
                            rule_id=mass_rule.rule_id,
                            rule_version=mass_rule.rule_version,
                            rule_title=mass_rule.title,
                            severity=mass_rule.severity,
                            result="pass",
                            evidence_fields_inspected=evidence,
                            category=mass_rule.category,
                        )
                    )

    # -----------------------------------------------------------------------
    # Cross-TLC Mass Balance for Transformations
    # A transformation event consumes input TLCs and produces an output TLC.
    # Sum input TLC quantities, compare against transformation output quantity.
    # -----------------------------------------------------------------------
    mass_rule = relational_rules.get("mass_balance")
    if mass_rule:
        mass_params = mass_rule.evaluation_logic.get("params", {})
        tolerance = mass_params.get("tolerance_percent", 1.0)
        # See per-TLC block: container/count UOMs convert only with an
        # authoritative weight mapping; otherwise the comparison is declined (#2520).
        container_weights = mass_params.get("container_weights") or {}

        for evt in all_canonical:
            if evt.get("event_type") != "transformation":
                continue

            input_tlcs = input_lot_codes(evt.get("kdes"))
            if not input_tlcs:
                continue

            output_qty = _safe_float(evt.get("quantity"))
            output_uom = evt.get("unit_of_measure", "")
            if output_qty is None:
                continue

            # Sum input quantities from events matching input TLCs. For each
            # input lot, also note the batch position of its first event that
            # supplied a quantity and how many did (two ints per input lot), so
            # a clipped label can be traced to a record without listing events.
            total_input = 0.0
            input_units: set = set()
            contributors: List[tuple[Optional[int], int]] = []
            for input_tlc in input_tlcs:
                first_index: Optional[int] = None
                contributing = 0
                for other in tlc_groups.get(input_tlc, []):
                    oq = _safe_float(other.get("quantity"))
                    ou = other.get("unit_of_measure", "")
                    if oq is not None:
                        total_input += oq
                        contributing += 1
                        if first_index is None:
                            first_index = positions[id(other)]
                        if ou:
                            input_units.add(ou.lower().strip())
                contributors.append((first_index, contributing))

            if total_input == 0:
                continue  # No input quantities found — skip

            # Check UOM compatibility
            all_units = set(input_units)
            if output_uom:
                all_units.add(output_uom.lower().strip())

            use_converted = False
            not_comparable = False
            if len(all_units) > 1:
                # Mixed UOMs: convert every input + the output to a true mass.
                # Container/count units convert only with an authoritative weight
                # mapping; otherwise the comparison is not meaningful (#2520).
                converted_input = 0.0
                all_ok = True
                for input_tlc in input_tlcs:
                    for other in tlc_groups.get(input_tlc, []):
                        oq = _safe_float(other.get("quantity"))
                        ou = other.get("unit_of_measure", "")
                        if oq is not None and ou:
                            mass = normalize_to_mass(oq, ou, weights=container_weights)
                            if mass is None:
                                all_ok = False
                                break
                            converted_input += mass
                    if not all_ok:
                        break

                converted_output = (
                    normalize_to_mass(output_qty, output_uom, weights=container_weights) if output_uom else None
                )
                if all_ok and converted_output is not None:
                    use_converted = True
                    total_input = converted_input
                    output_qty = converted_output
                else:
                    # A quantity could not be converted to mass. If any unit is a
                    # container/count UOM, decline to render a verdict rather than
                    # compare raw mixed units (an approximate pass/fail).
                    not_comparable = any(not is_mass_uom(u) for u in all_units)

            # #3903: units are capped as in the per-lot block above; the echoed
            # lot code is clipped. The input lot list is already one entry per
            # distinct lot (input_lot_codes), so it is bounded by the request.
            output_tlc_text = clip(evt.get("traceability_lot_code", ""))
            # Display copies only; lookups and the mass balance use input_tlcs.
            input_tlcs_shown = [clip(tlc) for tlc in input_tlcs]
            units_shown, units_text, units_more = _units_evidence(all_units)
            cross_evidence: Dict[str, Any] = {
                "tlc": output_tlc_text,
                "input_tlcs": input_tlcs_shown,
                "total_input": total_input,
                "total_output": output_qty,
                "tolerance_percent": tolerance,
                "units_seen": units_shown,
                "uom_converted": use_converted,
                "check_type": "cross_tlc_transformation",
            }
            if units_more:
                cross_evidence["units_seen_omitted"] = units_more

            # Codex on #3826: distinct long input lot codes can clip to the same
            # label. Each clipped label gets one reference (never a list of
            # events): the first event that supplied a quantity for that lot,
            # or, when none did, the KDE field it was read from and the first
            # item of that field holding it, plus the closing characters of the
            # code. Short codes are shown exactly and are left as they were.
            unmatched = {
                code
                for code, shown, (first_index, _) in zip(input_tlcs, input_tlcs_shown, contributors)
                if shown != code and first_index is None
            }
            source_key, source_items = _input_lot_items(evt.get("kdes"), unmatched) if unmatched else ("", {})
            input_lot_refs: List[Dict[str, Any]] = []
            input_tlcs_text: List[str] = []
            for position, (code, shown) in enumerate(zip(input_tlcs, input_tlcs_shown)):
                if shown == code:
                    input_tlcs_text.append(shown)
                    continue
                first_index, contributing = contributors[position]
                ref: Dict[str, Any] = {"input_tlcs_position": position, "tlc": shown}
                if first_index is not None:
                    ref["event_index"] = first_index
                    ref["contributing_events"] = contributing
                    # Event numbers are one-based, as in the identity message.
                    input_tlcs_text.append(f"{shown} (event {first_index + 1})")
                else:
                    ending = code[-_LOT_ENDING_CHARS:]
                    field = f"kdes.{source_key}"
                    item = source_items.get(code)
                    ref["event_index"] = None
                    ref["contributing_events"] = 0
                    ref["transformation_event_index"] = positions[id(evt)]
                    ref["field"] = field
                    # One-based: the first comma token / list item of the field
                    # holding this code, blanks and repeats counted.
                    ref["field_item_ordinal"] = item
                    ref["tlc_ending"] = ending
                    input_tlcs_text.append(
                        f"{shown} ({field} item {item}, no event with a quantity, ends '…{ending}')"
                    )
                input_lot_refs.append(ref)
            if input_lot_refs:
                cross_evidence["input_lot_refs"] = input_lot_refs
            evidence = [cross_evidence]

            if not_comparable:
                results[evt["event_id"]].append(
                    RuleEvaluationResult(
                        rule_id=mass_rule.rule_id,
                        rule_version=mass_rule.rule_version,
                        rule_title=mass_rule.title,
                        severity=mass_rule.severity,
                        result="warn",
                        why_failed=(
                            f"Mass balance check not comparable for transformation "
                            f"'{output_tlc_text}': inputs/output mix "
                            f"mass and container/count units "
                            f"({units_text}). Container UOMs "
                            f"(e.g. case/box/bin) are not convertible to mass without a "
                            f"tenant/product container-weight mapping, so no pass/fail "
                            f"verdict is rendered."
                        ),
                        evidence_fields_inspected=evidence,
                        citation_reference=mass_rule.citation_reference,
                        category=mass_rule.category,
                    )
                )
            elif output_qty > total_input * (1 + tolerance / 100):
                max_allowed = total_input * (1 + tolerance / 100)
                results[evt["event_id"]].append(
                    RuleEvaluationResult(
                        rule_id=mass_rule.rule_id,
                        rule_version=mass_rule.rule_version,
                        rule_title=mass_rule.title,
                        severity=mass_rule.severity,
                        result="fail",
                        why_failed=(
                            f"Mass balance violation for transformation "
                            f"'{output_tlc_text}': "
                            f"output ({output_qty}) exceeds combined input from "
                            f"{', '.join(input_tlcs_text)} ({total_input}) "
                            f"by more than {tolerance}% (max: {max_allowed:.2f}) "
                            f"({mass_rule.citation_reference})."
                        ),
                        evidence_fields_inspected=evidence,
                        citation_reference=mass_rule.citation_reference,
                        remediation_suggestion=mass_rule.remediation_suggestion,
                        category=mass_rule.category,
                    )
                )
            else:
                results[evt["event_id"]].append(
                    RuleEvaluationResult(
                        rule_id=mass_rule.rule_id,
                        rule_version=mass_rule.rule_version,
                        rule_title=mass_rule.title,
                        severity=mass_rule.severity,
                        result="pass",
                        evidence_fields_inspected=evidence,
                        category=mass_rule.category,
                    )
                )

    return dict(results)
