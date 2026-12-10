"""
Sandbox validation — KDE validation, duplicate lot detection, entity
name normalization and mismatch detection.

Moved from sandbox_router.py.
"""

from __future__ import annotations

import math
import re
import string
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..webhook_models import (
    REQUIRED_KDES_BY_CTE,
    WebhookCTEType,
)
from .limits import ECHO_TEXT_CAP, clip, text_of

# ---------------------------------------------------------------------------
# KDE Validation
# ---------------------------------------------------------------------------


def _validate_kdes(event: Dict[str, Any]) -> List[str]:
    """Validate required KDEs for a raw event dict."""
    errors: List[str] = []
    cte_type_str = event.get("cte_type", "")

    try:
        cte_type = WebhookCTEType(cte_type_str)
    except ValueError:
        valid_types = [t.value for t in WebhookCTEType]
        return [f"Invalid CTE type '{clip(cte_type_str)}'. Valid types: {', '.join(valid_types)}"]

    required = REQUIRED_KDES_BY_CTE.get(cte_type, [])
    kdes = event.get("kdes", {})

    available = {
        "traceability_lot_code": event.get("traceability_lot_code"),
        "product_description": event.get("product_description"),
        "quantity": event.get("quantity"),
        "unit_of_measure": event.get("unit_of_measure"),
        "location_name": event.get("location_name"),
        "location_gln": event.get("location_gln"),
        **kdes,
    }

    for kde_name in required:
        val = available.get(kde_name)
        if val is None or (isinstance(val, str) and val.strip() == ""):
            errors.append(f"Missing required KDE '{kde_name}' for {cte_type_str} CTE")

    # A present-but-garbage quantity would otherwise be skipped silently by
    # mass balance and score a false pass. Flag it so the event cannot
    # come back compliant.
    qty = available.get("quantity")
    if qty is not None and not (isinstance(qty, str) and qty.strip() == ""):
        if isinstance(qty, bool):
            errors.append(f"Quantity '{qty}' is not a number, mass balance cannot be evaluated")
        else:
            try:
                qty_num = float(qty)
            except (TypeError, ValueError, OverflowError):
                # #3903: OverflowError is an integer too large for a float.
                # A JSON event can carry one under ``kdes``, and it used to
                # escape as a 500.
                qty_num = None
            if qty_num is None or not math.isfinite(qty_num):
                errors.append(f"Quantity '{clip(text_of(qty))}' is not a number, mass balance cannot be evaluated")

    # Same for timestamps: an unparseable value would be skipped silently
    # by the chronology check. Flag it instead of guessing an order.
    ts = event.get("timestamp")
    if isinstance(ts, str) and ts.strip():
        try:
            datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            errors.append(f"Invalid ISO 8601 timestamp '{clip(ts)}', chronology cannot be evaluated")

    return errors


# ---------------------------------------------------------------------------
# Duplicate Lot Detection
# ---------------------------------------------------------------------------


def _detect_duplicate_lots(events: List[Dict[str, Any]]) -> Dict[int, List[str]]:
    """
    Detect duplicate traceability lot codes within the same CTE type.

    Uses (TLC, CTE type, reference_document) as the uniqueness key so that
    split shipments with different BOL/invoice numbers are NOT flagged as
    duplicates. Only flags when both TLC + CTE + ref_doc match exactly.

    Returns a mapping of event_index -> list of warning strings for the second
    and subsequent occurrences.
    """
    seen: Dict[tuple, int] = {}
    warnings: Dict[int, List[str]] = {}

    for i, event in enumerate(events):
        tlc = (event.get("traceability_lot_code") or "").strip().lower()
        cte = (event.get("cte_type") or "").strip().lower()
        if not tlc or not cte:
            continue

        # Include reference_document in key to allow split shipments
        kdes = event.get("kdes", {})
        # #3903: JSON events type ``kdes`` values as Any, so a document number
        # sent as a number (or any non-string) used to raise AttributeError
        # here and turn the whole evaluation into a 500. Its text form is the
        # uniqueness key either way.
        ref_doc = text_of(kdes.get("reference_document") or event.get("reference_document") or "").strip().lower()

        key = (tlc, cte, ref_doc)
        if key in seen:
            first_index = seen[key]
            original_tlc = (event.get("traceability_lot_code") or "").strip()
            original_cte = (event.get("cte_type") or "").strip()
            msg = f"Duplicate lot code '{clip(original_tlc)}' for CTE type '{clip(original_cte)}'"
            if ref_doc:
                msg += f" with same reference document"
            msg += f" \u2014 row may be redundant (see event {first_index})"
            warnings.setdefault(i, []).append(msg)
        else:
            seen[key] = i

    return warnings


# ---------------------------------------------------------------------------
# Entity Resolution Warnings
# ---------------------------------------------------------------------------

# Suffixes to strip during normalization (longer/more specific first)
_ENTITY_SUFFIXES = [
    "incorporated",
    "corporation",
    "limited",
    "company",
    "l.l.c.",
    "l.l.p.",
    "l.p.",
    "corp.",
    "inc.",
    "ltd.",
    "co.",
    "llc",
    "llp",
    "corp",
    "inc",
    "ltd",
    "co",
    "lp",
]

# #3903: the suffix used to be removed with one pattern,
# ``[,\s]+(?:suffixes)\s*$``. On a long run of commas or whitespace that is
# NOT followed by a suffix, the engine retried the run from every start
# position, so one field cost time quadratic in its length. The three pieces
# below match the same text without any unbounded repetition: the suffix is
# tested at a fixed offset from the end, and the separator run before it is
# walked once. Each piece is still a regular expression so that "whitespace",
# "separator" and case-insensitive equality mean exactly what they meant to
# the old pattern.
_SUFFIX_ONLY = re.compile(
    r"(?:" + "|".join(re.escape(s) for s in _ENTITY_SUFFIXES) + r")",
    re.IGNORECASE,
)
_SUFFIX_LENGTHS = tuple(sorted({len(s) for s in _ENTITY_SUFFIXES}, reverse=True))
_SEPARATOR_CHAR = re.compile(r"[,\s]")
_WHITESPACE_CHAR = re.compile(r"\s")

# Fields to inspect explicitly
_ENTITY_FIELDS_EXPLICIT = {
    "location_name",
    "ship_from_location",
    "ship_to_location",
    "receiving_location",
    "from_entity_reference",
    "immediate_previous_source",
}

# Substrings that mark a field as entity-like
_ENTITY_FIELD_MARKERS = {"location", "entity", "source", "facility"}

# Maximum pairwise mismatch warnings per evaluation. Pair counts grow
# quadratically with near-identical names, so the remainder is reported
# as a single overflow note.
_ENTITY_WARNING_CAP = 100


def _is_entity_field(field_name: str, answers: Optional[Dict[str, bool]] = None) -> bool:
    """Return True if *field_name* is an entity-like field.

    #3903: every event repeats its field names, so a caller scanning many
    events passes one ``answers`` dict and each distinct name is classified
    once. The dict belongs to that one evaluation: field names come from the
    caller (a CSV header or a JSON key can hold a supplier or facility name),
    so nothing here is kept after the request ends.
    """
    if answers is not None:
        cached = answers.get(field_name)
        if cached is not None:
            return cached
    lower = field_name.lower()
    result = lower in _ENTITY_FIELDS_EXPLICIT or any(marker in lower for marker in _ENTITY_FIELD_MARKERS)
    if answers is not None:
        answers[field_name] = result
    return result


def _strip_entity_suffix(norm: str) -> str:
    """Remove one trailing business-entity suffix and the separators before it.

    Returns exactly what ``re.sub(r"[,\\s]+(?:suffixes)\\s*$", "", norm,
    flags=re.IGNORECASE)`` returned, in time linear in ``len(norm)``.

    A suffix alternative contains only letters and dots, never a separator,
    so at most one suffix can both end the text and follow a separator; the
    order the lengths are tried in cannot change the answer.
    """
    end = len(norm)
    # ``\s*$``: trailing whitespace belongs to the match, not to the suffix.
    while end > 0 and _WHITESPACE_CHAR.fullmatch(norm[end - 1]) is not None:
        end -= 1

    for length in _SUFFIX_LENGTHS:
        start = end - length
        if start < 1:
            continue  # ``[,\s]+`` needs at least one separator before the suffix
        if _SEPARATOR_CHAR.fullmatch(norm[start - 1]) is None:
            continue
        if _SUFFIX_ONLY.fullmatch(norm, start, end) is None:
            continue
        # ``[,\s]+`` is leftmost: take the whole separator run.
        cut = start - 1
        while cut > 0 and _SEPARATOR_CHAR.fullmatch(norm[cut - 1]) is not None:
            cut -= 1
        return norm[:cut]
    return norm


def _normalize_entity_name(name: str) -> str:
    """Normalize an entity name for comparison."""
    norm = name.lower().strip()
    # Strip common business-entity suffixes
    norm = _strip_entity_suffix(norm)
    # Strip punctuation
    norm = norm.translate(str.maketrans("", "", string.punctuation))
    # Collapse internal whitespace
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def _detect_entity_mismatches(events: List[Dict[str, Any]]) -> List[str]:
    """
    Scan all events for entity-like field values that normalize to the same
    string but differ in their original form.  Returns a list of warning
    strings, one per mismatched pair.
    """
    # normalized_form -> set of original values
    groups: Dict[str, set] = defaultdict(set)
    field_answers: Dict[str, bool] = {}
    # Codex on #3826: two long names that differ only after the echo cap
    # clip to the same text. For a name too long to show in full, keep where
    # it first appeared (zero-based event position, field path) so the
    # warning can point at the record. One entry per long name, dropped with
    # the evaluation; short names are shown exactly and get no location, so
    # their warnings do not depend on event order.
    #
    # The readable path is the clipped key ("kdes." prefixed when nested). Two
    # long keys can clip alike, and a top-level key spelled "kdes.x" reads
    # like a nested one, so in those cases the locator also names the
    # container and the field's one-based ordinal in it (its position in the
    # event's or the KDEs' key order, as sent). Ordinary keys read as before.
    locations: Dict[str, str] = {}

    def note(value: str, index: int, nested: bool, ordinal: int, field: Any) -> None:
        original = value.strip()
        groups[_normalize_entity_name(value)].add(original)
        if len(original) > ECHO_TEXT_CAP and original not in locations:
            key = clip(field)
            path = f"kdes.{key}" if nested else f"{key}"
            # Event numbers are one-based, as in relational rule messages.
            where = f"event {index + 1}, field '{path}'"
            if key != field or (isinstance(field, str) and "." in field):
                where += f", {'KDE' if nested else 'top-level'} field #{ordinal}"
            locations[original] = where

    for index, event in enumerate(events):
        # Top-level fields
        for ordinal, (field, value) in enumerate(event.items(), start=1):
            if _is_entity_field(field, field_answers) and isinstance(value, str) and value.strip():
                note(value, index, False, ordinal, field)

        # Nested kdes dict
        kdes = event.get("kdes", {})
        if isinstance(kdes, dict):
            for ordinal, (field, value) in enumerate(kdes.items(), start=1):
                if _is_entity_field(field, field_answers) and isinstance(value, str) and value.strip():
                    note(value, index, True, ordinal, field)

    def shown(original: str) -> str:
        text = f"'{clip(original)}'"
        where = locations.get(original)
        if where is not None:
            text += f" ({where})"
        return text

    # Cap the output: near-identical names across hundreds of events would
    # otherwise produce a quadratic number of warnings and a megabyte-scale
    # response from a public endpoint. Report the first batch, then an
    # overflow note with the omitted count.
    match_groups = [(norm, sorted(originals)) for norm, originals in sorted(groups.items()) if len(originals) >= 2]
    total_pairs = sum(len(originals) * (len(originals) - 1) // 2 for _, originals in match_groups)

    warnings: List[str] = []
    for _norm, sorted_originals in match_groups:
        for i in range(len(sorted_originals)):
            for j in range(i + 1, len(sorted_originals)):
                if len(warnings) >= _ENTITY_WARNING_CAP:
                    break
                # #3903: the two names are echoed clipped. The pair count is
                # capped above, but each name can be as long as a CSV cell.
                # Long names also carry the record they came from (see above).
                warnings.append(
                    f"Possible entity mismatch: {shown(sorted_originals[i])} and "
                    f"{shown(sorted_originals[j])} may refer to the same entity "
                    f"\u2014 consider standardizing"
                )
            if len(warnings) >= _ENTITY_WARNING_CAP:
                break
        if len(warnings) >= _ENTITY_WARNING_CAP:
            break
    if total_pairs > len(warnings):
        warnings.append(
            f"{total_pairs - len(warnings)} more possible entity matches omitted, "
            f"standardize entity names to review them all"
        )
    return warnings
