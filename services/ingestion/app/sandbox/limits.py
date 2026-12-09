"""
Bounds the sandbox enforces on what a request may cost and what a response
may echo back (#3903).

The evaluator and the tracer accept unauthenticated input. Before these
bounds, the work done and the size of the answer followed the *shape* of the
input rather than its size: a lot code repeated in one cell, a run of commas
in a name, or many rows sharing one lot each multiplied the cost. Everything
here is a ceiling chosen well above honest use, so a normal upload sees no
difference.
"""

from __future__ import annotations

from typing import Any, Dict

# Largest CSV text either endpoint will parse, in characters. One constant so
# /evaluate and /trace cannot drift apart again: /trace had no size check at
# all and parsed whatever fit under the 10 MB request-body limit.
MAX_CSV_CHARS = 2_000_000

# Events one request may carry. The parser stops reading one row past the cap,
# so a file of a million short rows costs the same as a file of 501.
MAX_EVALUATE_EVENTS = 500
MAX_TRACE_EVENTS = 50

# Columns a CSV may declare. The parser visits every declared column for
# every row, so without a cap a wide header and many short rows cost
# rows x columns while the text stays small. Every column alias the parser
# knows fits several times over.
MAX_CSV_COLUMNS = 500

# Characters in one header name. Every row repeats its header names as keys, so
# a few thousand characters per name multiplied cost and memory by rows x
# columns (#3903). Real headers, aliases included, are far shorter.
MAX_CSV_HEADER_CHARS = 200

# Conflicting events, or differing products, listed in one rule result. The
# rest are counted in a single closing entry (see ``omitted``).
EVIDENCE_CAP = 5

# Distinct units of measure listed in one rule result.
UNITS_CAP = 10

# Characters of caller-supplied text echoed per value in a message or an
# evidence entry.
ECHO_TEXT_CAP = 160


def clip(value: Any) -> Any:
    """Shorten caller-supplied text before it is echoed in a result.

    Non-strings and text within the cap are returned unchanged, so honest
    values read exactly as they did before.
    """
    if isinstance(value, str) and len(value) > ECHO_TEXT_CAP:
        return f"{value[:ECHO_TEXT_CAP]}… ({len(value)} characters)"
    return value


def omitted(count: int, what: str) -> Dict[str, Any]:
    """The evidence entry that stands in for entries left out of a result."""
    return {"omitted_count": count, "note": f"{count} more {what} not listed"}


def text_of(value: Any) -> str:
    """``str(value)`` that cannot raise on a huge integer.

    #3903: from Python 3.11 ``str()`` raises ValueError for an integer over
    4300 digits, and a JSON event can carry one. Such a value is described
    by its size instead of being rendered.
    """
    try:
        return str(value)
    except ValueError:
        return f"<integer of about {value.bit_length()} bits>"

