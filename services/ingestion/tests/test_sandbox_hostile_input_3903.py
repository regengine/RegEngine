"""The sandbox bounds its work and its output for hostile input — #3903.

The evaluator and the tracer accept unauthenticated input. Before #3903 the
cost of a request and the size of its answer followed the *shape* of the input
rather than its size. Four defects, each pinned here:

1. Trace traversal: work grew with repeated references between events.
2. Entity-name normalisation: a suffix pattern was quadratic in one field.
3. Relational evidence: each event listed every event it conflicted with.
4. A non-string KDE value raised and the caller got a 500.

A review of that fix found four more shapes it had missed, pinned in the last
four classes: the parser did rows x columns work, a long lot code was repeated
on every trace edge, an integer too large for a float raised, and a long value
was echoed many times in error text.

Every assertion is on a count of operations or on a size, so a slow or busy
runner cannot make it flake. The one exception is the normalisation budget in
``TestEntityNameNormalisation``: a regular-expression engine's steps cannot be
counted from outside, so that test uses process CPU time with a budget three
orders of magnitude above what the fixed code needs.

Two of the fixes replace an algorithm rather than add a limit, so each is also
checked against the implementation it replaced, kept below as a reference, on
generated input: same answer, bounded work.
"""

from __future__ import annotations

import csv
import json
import random
import re
import string
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

service_dir = Path(__file__).parent.parent
if str(service_dir) not in sys.path:
    sys.path.insert(0, str(service_dir))

from app.sandbox import csv_parser, evaluators, limits, tracer, validation  # noqa: E402
from app.sandbox.models import TraceEdge, TraceGraphResponse, TraceNode  # noqa: E402
from app.sandbox.router import router as sandbox_router  # noqa: E402

sandbox_router_mod = sys.modules["app.sandbox.router"]

EVALUATE = "/api/v1/sandbox/evaluate"
TRACE = "/api/v1/sandbox/trace"
CSV_HEADER = "cte_type,traceability_lot_code,product_description,quantity,unit_of_measure,location_name,timestamp"


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """The limiter has its own tests; here it would only hide the cost being measured."""
    monkeypatch.setattr(sandbox_router_mod, "_check_sandbox_rate_limit", lambda ip: None)
    monkeypatch.setattr(tracer, "_check_sandbox_rate_limit", lambda ip: None)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(sandbox_router)
    # A 500 must come back as a status to assert on, not as a raised exception.
    return TestClient(app, raise_server_exceptions=False)


def _evaluate_csv(client: TestClient, rows: List[str]):
    body = {"csv": "\n".join([CSV_HEADER, *rows])}
    return len(json.dumps(body)), client.post(EVALUATE, json=body)


# ---------------------------------------------------------------------------
# 1. Trace traversal
# ---------------------------------------------------------------------------


def _reference_trace(
    raw_events: List[Dict[str, Any]],
    seed_tlc: str,
    direction: str = "both",
    max_depth: int = 10,
) -> TraceGraphResponse:
    """The traversal as it was before #3903, kept verbatim as the oracle.

    It reads input lots through ``_split_lot_codes`` (repeats included), queues
    a link every time one is found, and scans the edge list for duplicates:
    the three things the fix changed. Only use it on small input.
    """

    def input_lots(kdes: Optional[dict]) -> List[str]:
        if not kdes:
            return []
        for key in (csv_parser.INPUT_LOT_CODES_KDE, csv_parser._LEGACY_INPUT_LOT_CODES_KDE):
            if kdes.get(key) not in (None, "", []):
                return csv_parser._split_lot_codes(kdes[key])
        return []

    max_depth = min(max_depth, 20)
    by_tlc: Dict[str, List[int]] = defaultdict(list)
    consumes_tlc: Dict[str, List[int]] = defaultdict(list)
    produces_tlc: Dict[str, List[int]] = defaultdict(list)

    for i, ev in enumerate(raw_events):
        tlc = (ev.get("traceability_lot_code") or "").strip()
        if tlc:
            by_tlc[tlc].append(i)
        cte = (ev.get("cte_type") or "").strip().lower()
        if cte == "transformation":
            if tlc:
                produces_tlc[tlc].append(i)
            for input_tlc in input_lots(ev.get("kdes")):
                consumes_tlc[input_tlc].append(i)

    visited: set = set()
    nodes: List[TraceNode] = []
    edges: List[TraceEdge] = []
    lots_touched: set = set()
    facilities: set = set()
    max_depth_reached = 0
    queue: deque = deque()

    seed_indices = by_tlc.get(seed_tlc.strip(), [])
    if not seed_indices:
        return TraceGraphResponse(
            seed_tlc=seed_tlc, direction=direction, nodes=[], edges=[], lots_touched=[], facilities=[], max_depth=0
        )
    for idx in seed_indices:
        queue.append((idx, 0, None, "seed"))

    while queue:
        evt_idx, depth, parent_idx, link_type = queue.popleft()

        if evt_idx in visited:
            if parent_idx is not None and parent_idx != evt_idx:
                ev = raw_events[evt_idx]
                tlc = (ev.get("traceability_lot_code") or "").strip()
                if not any(e.from_event_index == parent_idx and e.to_event_index == evt_idx for e in edges):
                    edges.append(
                        TraceEdge(
                            from_event_index=parent_idx, to_event_index=evt_idx, link_type=link_type, lot_code=tlc
                        )
                    )
            continue

        visited.add(evt_idx)
        ev = raw_events[evt_idx]
        tlc = (ev.get("traceability_lot_code") or "").strip()
        cte = (ev.get("cte_type") or "").strip().lower()
        kdes = ev.get("kdes", {})
        loc = ev.get("location_name") or ""
        fac_from = kdes.get("ship_from_location") or loc
        fac_to = kdes.get("ship_to_location") or kdes.get("receiving_location") or ""
        qty = ev.get("quantity")
        if isinstance(qty, str):
            try:
                qty = float(qty)
            except ValueError:
                qty = None

        nodes.append(
            TraceNode(
                event_index=evt_idx,
                cte_type=cte,
                traceability_lot_code=tlc,
                product_description=ev.get("product_description", ""),
                quantity=qty,
                unit_of_measure=ev.get("unit_of_measure", ""),
                timestamp=ev.get("timestamp", ""),
                location_name=loc,
                facility_from=fac_from,
                facility_to=fac_to,
                depth=depth,
            )
        )
        lots_touched.add(tlc)
        for facility in (loc, fac_from, fac_to):
            if facility:
                facilities.add(facility)
        max_depth_reached = max(max_depth_reached, depth)

        if parent_idx is not None and parent_idx != evt_idx:
            edges.append(
                TraceEdge(from_event_index=parent_idx, to_event_index=evt_idx, link_type=link_type, lot_code=tlc)
            )

        if depth >= max_depth:
            continue

        if direction in ("both", "downstream", "upstream"):
            for neighbor_idx in by_tlc.get(tlc, []):
                if neighbor_idx not in visited:
                    queue.append((neighbor_idx, depth + 1, evt_idx, "same_lot"))

        if direction in ("both", "downstream"):
            for trans_idx in consumes_tlc.get(tlc, []):
                if trans_idx not in visited:
                    queue.append((trans_idx, depth + 1, evt_idx, "transformation_input"))
                output_tlc = (raw_events[trans_idx].get("traceability_lot_code") or "").strip()
                if output_tlc and output_tlc != tlc:
                    for out_idx in by_tlc.get(output_tlc, []):
                        if out_idx not in visited:
                            queue.append((out_idx, depth + 2, trans_idx, "transformation_output"))

        if direction in ("both", "upstream"):
            if cte == "transformation":
                for input_tlc in input_lots(kdes):
                    for inp_idx in by_tlc.get(input_tlc, []):
                        if inp_idx not in visited:
                            queue.append((inp_idx, depth + 1, evt_idx, "transformation_input"))
            for prod_idx in produces_tlc.get(tlc, []):
                if prod_idx != evt_idx and prod_idx not in visited:
                    queue.append((prod_idx, depth + 1, evt_idx, "transformation_output"))

    return TraceGraphResponse(
        seed_tlc=seed_tlc,
        direction=direction,
        nodes=nodes,
        edges=edges,
        lots_touched=sorted(lots_touched),
        facilities=sorted(facilities),
        max_depth=max_depth_reached,
        total_quantity=sum(n.quantity for n in nodes if n.quantity),
    )


def _random_events(rng: random.Random) -> List[Dict[str, Any]]:
    """A small event set with shared lots, transformations and repeated input lots."""
    lots = ["A", "B", "C", "D", "M"]
    events: List[Dict[str, Any]] = []
    for _ in range(rng.randint(1, 12)):
        cte = rng.choice(["harvesting", "cooling", "shipping", "receiving", "transformation", "Transformation "])
        event: Dict[str, Any] = {
            "cte_type": cte,
            "traceability_lot_code": rng.choice([*lots, "", " A "]),
            "product_description": rng.choice(["Romaine", "Spinach", ""]),
            "quantity": rng.choice([10.0, "5", "x", None, 0]),
            "unit_of_measure": rng.choice(["cases", "lbs", ""]),
            "timestamp": "2026-01-01T00:00:00Z",
            "location_name": rng.choice(["Farm", "DC", ""]),
            "kdes": {},
        }
        if rng.random() < 0.4:
            event["kdes"]["ship_to_location"] = rng.choice(["DC", "Store"])
        if cte.strip().lower() == "transformation" or rng.random() < 0.1:
            # Repeats, blanks and stray spaces are the point.
            tokens = [rng.choice([*lots, "", " B", "A"]) for _ in range(rng.randint(0, 6))]
            key = rng.choice(["input_lot_codes", "input_traceability_lot_codes"])
            event["kdes"][key] = rng.choice([",".join(tokens), list(tokens)])
        events.append(event)
    return events


class _CountingDeque(deque):
    """A deque that counts what is queued on it and refuses to pass a ceiling.

    Refusing matters: without the fix the traversal queues tens of millions of
    links for the largest case below, so a regression has to fail on the first
    link over the bound instead of running for hours.
    """

    appended = 0
    ceiling = 0

    def append(self, item):  # noqa: D102 - same contract as deque.append
        cls = type(self)
        cls.appended += 1
        assert cls.appended <= cls.ceiling, f"traversal queued more than {cls.ceiling} links"
        super().append(item)


class TestTraceTraversal:
    """Defect 1: the walk did work in proportion to repeats, not to events."""

    def test_same_graph_as_the_traversal_it_replaced(self):
        """Dropping repeats must not change one node, edge, depth or total."""
        rng = random.Random(3903)
        compared = 0
        for _ in range(400):
            events = _random_events(rng)
            for direction in ("both", "upstream", "downstream"):
                for max_depth in (0, 1, 3, 10):
                    for seed in ("A", "M", "Z"):
                        expected = _reference_trace(events, seed, direction, max_depth).model_dump()
                        actual = tracer._trace_in_memory(events, seed, direction, max_depth).model_dump()
                        assert actual == expected, (events, seed, direction, max_depth)
                        compared += 1
        assert compared == 400 * 3 * 4 * 3

    @staticmethod
    def _fan_in_events(repeats: int) -> List[Dict[str, Any]]:
        """25 events of lot A feeding 25 transformations that each name A ``repeats`` times."""
        shipping = [
            {"cte_type": "shipping", "traceability_lot_code": "A", "kdes": {}, "timestamp": "t"} for _ in range(25)
        ]
        transformations = [
            {
                "cte_type": "transformation",
                "traceability_lot_code": "M",
                "kdes": {"input_lot_codes": ",".join(["A"] * repeats)},
                "timestamp": "t",
            }
            for _ in range(25)
        ]
        return shipping + transformations

    def test_queue_is_bounded_by_event_pairs_whatever_the_repeats(self, monkeypatch):
        """The queue may hold each (from, to) link once: at most n*n links plus n seeds."""
        monkeypatch.setattr(tracer, "deque", _CountingDeque)
        n = 50
        # Before #3903 the count was 925 + 16,250 * repeats: 17,175 for one
        # mention and 66,560,925 for 4096.
        _CountingDeque.ceiling = n * n + n
        counts = {}
        graphs = {}
        for repeats in (1, 64, 4096):
            _CountingDeque.appended = 0
            events = self._fan_in_events(repeats)
            graphs[repeats] = tracer._trace_in_memory(events, "A").model_dump()
            counts[repeats] = _CountingDeque.appended

        assert counts[64] == counts[1]
        assert counts[4096] == counts[1]
        assert graphs[64] == graphs[1]
        assert graphs[4096] == graphs[1]

    def test_trace_refuses_oversize_csv_before_parsing(self, client, monkeypatch):
        """/trace had no size check: the 50-event cap was only known after a full parse."""
        parsed = []

        def recording_parse(csv_text, **kwargs):
            parsed.append(len(csv_text))
            return [{"cte_type": "shipping", "traceability_lot_code": "A", "kdes": {}}]

        monkeypatch.setattr(tracer, "_parse_csv_to_events", recording_parse)

        oversize = "x" * (limits.MAX_CSV_CHARS + 1)
        resp = client.post(TRACE, json={"csv": oversize, "tlc": "A"})
        assert resp.status_code == 413
        assert parsed == [], "oversize CSV reached the parser"

        at_limit = "x" * limits.MAX_CSV_CHARS
        resp = client.post(TRACE, json={"csv": at_limit, "tlc": "A"})
        assert resp.status_code == 200
        assert parsed == [limits.MAX_CSV_CHARS]

    def test_evaluate_and_trace_share_one_size_limit(self, client):
        """The two endpoints must not drift apart again."""
        oversize = "x" * (limits.MAX_CSV_CHARS + 1)
        assert client.post(EVALUATE, json={"csv": oversize}).status_code == 413
        assert client.post(TRACE, json={"csv": oversize, "tlc": "A"}).status_code == 413


# ---------------------------------------------------------------------------
# 2. Entity-name normalisation
# ---------------------------------------------------------------------------

# The pattern #3903 removed, rebuilt from the same suffix list as the oracle.
_OLD_SUFFIX_PATTERN = re.compile(
    r"[,\s]+(?:" + "|".join(re.escape(s) for s in validation._ENTITY_SUFFIXES) + r")\s*$",
    re.IGNORECASE,
)


def _old_normalize_entity_name(name: str) -> str:
    norm = name.lower().strip()
    norm = _OLD_SUFFIX_PATTERN.sub("", norm)
    norm = norm.translate(str.maketrans("", "", string.punctuation))
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


# Separators, every whitespace class the engine knows, the letters the suffixes
# are made of, and the characters case-insensitive matching treats specially
# (dotless i, dotted capital I, long s, the Kelvin sign).
_NAME_ALPHABET = list(" ,.\t\n\r\x0b\x0c\x1c\x1f\x85   　-&aAcCdeilLmnNoOprtyxX09ıİſK")


def _random_names(rng: random.Random, count: int) -> List[str]:
    suffixes = validation._ENTITY_SUFFIXES
    names = []
    for _ in range(count):
        parts = []
        for _ in range(rng.randint(0, 4)):
            roll = rng.random()
            if roll < 0.45:
                suffix = rng.choice(suffixes)
                parts.append(suffix.upper() if rng.random() < 0.3 else suffix)
            else:
                parts.append("".join(rng.choice(_NAME_ALPHABET) for _ in range(rng.randint(0, 6))))
            parts.append("".join(rng.choice(" ,\t\n .") for _ in range(rng.randint(0, 3))))
        names.append("".join(parts))
    return names


class TestEntityNameNormalisation:
    """Defect 2: one field of separators cost time quadratic in its length."""

    HAND_PICKED = [
        "",
        " ",
        "inc",
        " inc",
        ",inc",
        ", inc",
        "Acme Foods, Inc.",
        "Acme Foods,Inc",
        "Acme Foods , , LLC ",
        "Acme L.L.C.",
        "Acme, L.L.P.\n",
        "Acme Co., Ltd.",
        "Acme Corp Inc",
        "Acme zinc",
        "Acmeinc",
        "Acme Inc x",
        "Acme Inc",
        "Acme ınc",
        "Acme İnc",
        "ACME   CORPORATION\t",
        "Big Farm Produce Company",
        ",,,, ,,,",
        ",,,,x",
        "x,,,,",
    ]

    def test_same_result_as_the_pattern_it_replaced(self):
        rng = random.Random(3903)
        names = self.HAND_PICKED + _random_names(rng, 20_000)
        for name in names:
            assert validation._normalize_entity_name(name) == _old_normalize_entity_name(name), repr(name)

    def test_suffix_stripping_matches_the_pattern_on_unstripped_text(self):
        """The helper's own contract: equal to the old substitution for any text."""
        rng = random.Random(39030)
        for name in self.HAND_PICKED + _random_names(rng, 20_000):
            for text in (name, name.lower(), name + "\n", "  " + name + " \t"):
                assert validation._strip_entity_suffix(text) == _OLD_SUFFIX_PATTERN.sub("", text), repr(text)

    def test_the_quadratic_pattern_is_gone(self):
        assert not hasattr(validation, "_SUFFIX_PATTERN")

    def test_long_separator_runs_cost_linear_time(self):
        """A long run of separators must normalise at once.

        The removed pattern needed about 12 s of CPU for each 12,000-character
        run here (5 s at 8,000, four times that per doubling); the fixed code
        needs about a thousandth of a second. The budget is CPU time, not
        wall-clock time, and sits a thousand times above the fixed cost and
        well below the old one. The size is kept modest on purpose: a
        regression then fails this test in seconds instead of hanging it.
        """
        size = 12_000
        for text, expected in [
            ("," * size + "x", "x"),
            (" " * size + "x", "x"),
            ("x" + "," * size, "x"),
            ("x" + ", " * (size // 2) + "inc", "x"),
            (("," * 50 + "x ") * (size // 52), " ".join(["x"] * (size // 52))),
        ]:
            started = time.process_time()
            result = validation._normalize_entity_name(text)
            spent = time.process_time() - started
            assert result == expected
            assert spent < 2.0, f"normalising a {len(text)}-character name took {spent:.1f}s of CPU"

    def test_hostile_name_does_not_stall_an_evaluation(self, client):
        """End to end: the field reaches the normaliser through an entity-like column."""
        row = 'shipping,L1,Romaine,10,cases,"' + "," * 12_000 + 'x",2026-01-01T00:00:00Z'
        started = time.process_time()
        _, resp = _evaluate_csv(client, [row])
        spent = time.process_time() - started
        assert resp.status_code == 200
        assert spent < 2.0, f"evaluation took {spent:.1f}s of CPU"


# ---------------------------------------------------------------------------
# 3. Relational evidence
# ---------------------------------------------------------------------------


def _result(event: Dict[str, Any], title_part: str) -> Dict[str, Any]:
    matches = [r for r in event["all_results"] if title_part in r["rule_title"]]
    assert matches, f"no result titled *{title_part}* in {[r['rule_title'] for r in event['all_results']]}"
    return matches[0]


def _chronology_rows(count: int) -> List[str]:
    """One lot whose receiving events are all dated before its cooling events."""
    rows = []
    for i in range(count):
        if i % 2 == 0:
            rows.append("receiving,L,Romaine,10,cases,DC,2026-01-01T10:00:00Z")
        else:
            rows.append("cooling,L,Romaine,10,cases,DC,2026-01-02T10:00:00Z")
    return rows


class TestRelationalEvidence:
    """Defect 3: evidence grew with the square of the events sharing a lot."""

    def test_small_conflict_is_reported_exactly_as_before(self, client):
        """Under the cap nothing is summarised and the wording is unchanged."""
        _, resp = _evaluate_csv(client, _chronology_rows(2))
        assert resp.status_code == 200
        receiving = resp.json()["events"][0]
        temporal = _result(receiving, "Temporal")

        assert temporal["result"] == "fail"
        assert temporal["evidence"] == [
            {
                "earlier_stage": "cooling",
                "earlier_timestamp": "2026-01-02 10:00:00+00:00",
                "later_stage": "receiving",
                "later_timestamp": "2026-01-01 10:00:00+00:00",
            }
        ]
        assert temporal["why_failed"].startswith(
            "Chronology paradox for TLC 'L': receiving (at 2026-01-01 10:00:00+00:00) "
            "occurs before cooling (at 2026-01-02 10:00:00+00:00)."
        )

    def test_conflicts_are_counted_in_full_and_listed_up_to_the_cap(self, client):
        rows = _chronology_rows(40)
        _, resp = _evaluate_csv(client, rows)
        assert resp.status_code == 200
        for event in resp.json()["events"]:
            evidence = _result(event, "Temporal")["evidence"]
            # 20 events of the other stage conflict with each event.
            assert len(evidence) == limits.EVIDENCE_CAP + 1
            assert all("earlier_stage" in entry for entry in evidence[: limits.EVIDENCE_CAP])
            assert evidence[-1] == {
                "omitted_count": 20 - limits.EVIDENCE_CAP,
                "note": f"{20 - limits.EVIDENCE_CAP} more conflicting events not listed",
            }

    def test_response_grows_linearly_with_events_in_one_lot(self, client):
        """Doubling the rows must about double the answer, not quadruple it.

        Before #3903: 125 rows -> 4.3 MB, 250 -> 13.2 MB, 500 -> 44.8 MB.
        """
        sizes = {}
        for count in (125, 250, 500):
            _, resp = _evaluate_csv(client, _chronology_rows(count))
            assert resp.status_code == 200
            sizes[count] = len(resp.content)

        assert sizes[250] <= 2.2 * sizes[125], sizes
        assert sizes[500] <= 2.2 * sizes[250], sizes

    def test_conflicting_lot_costs_little_more_than_a_clean_one(self, client):
        """The hostile shape must stay close to an honest upload of the same size."""
        clean = [
            row.replace("2026-01-01", "2026-01-03") if row.startswith("receiving") else row
            for row in _chronology_rows(300)
        ]
        _, clean_resp = _evaluate_csv(client, clean)
        _, hostile_resp = _evaluate_csv(client, _chronology_rows(300))
        assert _result(clean_resp.json()["events"][0], "Temporal")["result"] == "pass"
        assert _result(hostile_resp.json()["events"][0], "Temporal")["result"] == "fail"
        assert len(hostile_resp.content) <= 2 * len(clean_resp.content)

    def test_differing_products_are_capped_and_long_names_clipped(self, client):
        """One lot, a different 1,000-character product on every row."""
        count = 120
        rows = [f"shipping,L,P{i:03d}{'x' * 996},10,cases,DC,2026-01-01T10:00:00Z" for i in range(count)]
        request_bytes, resp = _evaluate_csv(client, rows)
        assert resp.status_code == 200

        identity = _result(resp.json()["events"][3], "Identity")
        assert identity["result"] == "fail"
        evidence = identity["evidence"]
        assert len(evidence) == limits.EVIDENCE_CAP + 1
        assert evidence[-1]["omitted_count"] == (count - 1) - limits.EVIDENCE_CAP
        longest_echo = limits.ECHO_TEXT_CAP + len("… (1000 characters)")
        for entry in evidence[: limits.EVIDENCE_CAP]:
            assert len(entry["product"]) <= longest_echo
            assert len(entry["current"]) <= longest_echo
            assert entry["current"].startswith("P003")
            assert entry["current_event_index"] == 3
        # Each listed product points at its own record, in batch order.
        assert [entry["product_event_index"] for entry in evidence[: limits.EVIDENCE_CAP]] == [0, 1, 2, 4, 5]
        assert len(identity["why_failed"]) < 1000

        # Before #3903 the answer was about a thousand times the request.
        assert len(resp.content) <= 40 * request_bytes

    def test_long_products_sharing_a_display_prefix_point_to_distinct_records(self, client):
        """Two real product records whose clipped labels read the same stay traceable.

        Ordinary catalogue descriptions of equal length that differ only after
        the echo cap clip to identical text; the event references tell them apart.
        """
        shared = (
            "Organic Romaine Lettuce Hearts 3 count sleeve packed in field and hydro-cooled "
            "within two hours of harvest for retail distribution to Pacific Northwest stores "
        )
        first = shared + "pack style A"
        second = shared + "pack style B"
        assert len(first) == len(second) > limits.ECHO_TEXT_CAP
        assert first[: limits.ECHO_TEXT_CAP] == second[: limits.ECHO_TEXT_CAP]
        rows = [
            "receiving,LOT-OTHER,Baby Spinach,10,cases,DC,2026-01-01T08:00:00Z",
            f"receiving,LOT-42,{first},10,cases,DC,2026-01-01T10:00:00Z",
            f"shipping,LOT-42,{second},10,cases,DC,2026-01-02T10:00:00Z",
        ]
        _, resp = _evaluate_csv(client, rows)
        assert resp.status_code == 200
        events = resp.json()["events"]
        assert [event["event_index"] for event in events] == [0, 1, 2]

        received = _result(events[1], "Identity")
        shipped = _result(events[2], "Identity")
        assert received["result"] == shipped["result"] == "fail"

        # The labels themselves cannot tell the records apart...
        assert received["evidence"][0]["product"] == received["evidence"][0]["current"]
        assert shipped["evidence"][0]["product"] == shipped["evidence"][0]["current"]
        # ...but the batch-global event references do, and match event_index.
        assert received["evidence"] == [
            {
                "product": limits.clip(second),
                "current": limits.clip(first),
                "product_event_index": 2,
                "current_event_index": 1,
            }
        ]
        assert shipped["evidence"] == [
            {
                "product": limits.clip(first),
                "current": limits.clip(second),
                "product_event_index": 1,
                "current_event_index": 2,
            }
        ]
        assert received["why_failed"] != shipped["why_failed"]
        assert "(event 3) vs" in received["why_failed"] and "(event 2). " in received["why_failed"]
        assert "(event 2) vs" in shipped["why_failed"] and "(event 3). " in shipped["why_failed"]
        assert len(shipped["why_failed"]) < 1000

    def test_units_are_listed_once_per_result_up_to_the_cap(self, client):
        """One lot, a different long unit of measure on every row."""
        sizes = {}
        for count in (100, 200):
            rows = [f"shipping,L,Romaine,10,u{i:03d}{'y' * 296},DC,2026-01-01T10:00:00Z" for i in range(count)]
            _, resp = _evaluate_csv(client, rows)
            assert resp.status_code == 200
            sizes[count] = len(resp.content)
            inspected = 0
            for result in resp.json()["events"][0]["all_results"]:
                if result["category"] != "quantity_consistency":
                    continue
                for entry in result["evidence"] or []:
                    if "units_seen" in entry:
                        inspected += 1
                        assert len(entry["units_seen"]) == limits.UNITS_CAP
                        assert entry["units_seen_omitted"] == count - limits.UNITS_CAP
                        assert all(len(unit) <= limits.ECHO_TEXT_CAP + 40 for unit in entry["units_seen"])
            # A filter that matches nothing would make every assertion above vacuous.
            assert inspected >= 1, "no units_seen evidence was produced, so the cap was not exercised"
        assert sizes[200] <= 2.2 * sizes[100], sizes

    def test_a_long_lot_code_is_clipped_in_relational_messages(self, client):
        """#3903: the lot code is quoted in identity, chronology and mass-balance text."""
        lot = "7" * 2_000
        rows = [
            f"receiving,{lot},Romaine,10,lb,DC,2026-01-02T10:00:00Z",
            f"cooling,{lot},Spinach,10,lb,DC,2026-01-01T10:00:00Z",
            f"shipping,{lot},Romaine,500,lb,DC,2026-01-03T10:00:00Z",
        ]
        request_bytes, resp = _evaluate_csv(client, rows)
        assert resp.status_code == 200
        # Each event echoes its own lot code once, by design. What must be clipped
        # is the text and evidence built from it: results and blocking reasons.
        quoted = json.dumps(
            [[ev["all_results"], ev.get("blocking_defects")] for ev in resp.json()["events"]]
            + [resp.json().get("blocking_reasons")]
        )
        # The identifier-format rule already shortens its sample value to 200
        # characters; the messages built by the relational rules use clip().
        assert "7" * 201 not in quoted
        assert "characters)" in quoted
        assert len(resp.content) <= 40 * request_bytes

    def test_entity_names_are_clipped_in_mismatch_warnings(self):
        from services.ingestion.app.sandbox.validation import _detect_entity_mismatches

        name = "A" * 2_000
        warnings = _detect_entity_mismatches([{"from_entity_reference": name, "to_entity_reference": name + " Inc"}])
        assert len(warnings) == 1
        assert "A" * (limits.ECHO_TEXT_CAP + 1) not in warnings[0]

    def test_short_entity_warnings_are_unchanged_and_independent_of_event_order(self):
        """Ordinary names, top-level and nested, read as before in either order."""
        events = [
            {"cte_type": "shipping", "location_name": "Acme Foods Inc"},
            {"cte_type": "receiving", "kdes": {"ship_from_location": "ACME FOODS"}},
            {"cte_type": "receiving", "kdes": {"ship_from_location": "Acme Foods, Inc."}},
        ]
        warnings = validation._detect_entity_mismatches(events)
        assert warnings == [
            "Possible entity mismatch: 'ACME FOODS' and 'Acme Foods Inc' may refer to the same entity "
            "\u2014 consider standardizing",
            "Possible entity mismatch: 'ACME FOODS' and 'Acme Foods, Inc.' may refer to the same entity "
            "\u2014 consider standardizing",
            "Possible entity mismatch: 'Acme Foods Inc' and 'Acme Foods, Inc.' may refer to the same entity "
            "\u2014 consider standardizing",
        ]
        assert validation._detect_entity_mismatches(list(reversed(events))) == warnings

    def test_long_entity_variants_sharing_a_display_prefix_point_to_their_records(self):
        """Codex on #3826: two names that clip alike still lead to both records.

        Ordinary facility names of equal length that differ only after the echo
        cap; one is a top-level field, the other a nested KDE.
        """
        shared = (
            "Pacific Coast Fresh Produce Cooperative Salinas Valley Cold Storage and "
            "Cross-Dock Facility Building 7 Loading Bay East serving Northern California "
            "and Southern Oregon "
        )
        first = shared + "Growers Inc"
        second = shared + "GROWERS INC"
        assert len(first) == len(second) > limits.ECHO_TEXT_CAP
        assert limits.clip(first) == limits.clip(second)
        events = [
            {"cte_type": "receiving", "traceability_lot_code": "L1", "location_name": first},
            {"cte_type": "shipping", "traceability_lot_code": "L2", "kdes": {"ship_from_location": second}},
        ]
        warnings = validation._detect_entity_mismatches(events)
        assert len(warnings) == 1
        assert "(event 1, field 'location_name')" in warnings[0]
        assert "(event 2, field 'kdes.ship_from_location')" in warnings[0]
        assert first not in warnings[0] and second not in warnings[0]
        assert len(warnings[0]) < 1000

    def test_long_entity_variants_in_two_fields_of_one_event_name_both_fields(self):
        shared = "Sunrise Valley Organic Farms Packing House and Distribution Center " * 3
        first = shared + "LLC"
        second = shared + "llc"
        assert limits.clip(first) == limits.clip(second)
        events = [
            {"cte_type": "shipping", "traceability_lot_code": "L1", "ship_from_location": first, "kdes": {"ship_to_location": second}},
        ]
        warnings = validation._detect_entity_mismatches(events)
        assert len(warnings) == 1
        assert "(event 1, field 'ship_from_location')" in warnings[0]
        assert "(event 1, field 'kdes.ship_to_location')" in warnings[0]

    def test_long_entity_variants_in_two_long_kde_fields_of_one_event_name_each_field(self):
        """Codex on #3826: the field keys clip alike too, so the KDE ordinal tells them apart."""
        name = "Sunrise Valley Organic Farms Packing House and Distribution Center " * 3
        key = "receiving_facility_name_as_printed_on_the_bill_of_lading_" * 3
        first_key, second_key = key + "site_1", key + "site_2"
        assert limits.clip(first_key) == limits.clip(second_key)
        assert limits.clip(name + "LLC") == limits.clip(name + "llc")
        events = [
            {
                "cte_type": "receiving",
                "traceability_lot_code": "L1",
                "kdes": {"reference_document": "BOL-1", first_key: name + "LLC", second_key: name + "llc"},
            },
        ]
        warnings = validation._detect_entity_mismatches(events)
        assert len(warnings) == 1
        path = f"kdes.{limits.clip(first_key)}"
        assert f"(event 1, field '{path}', KDE field #2)" in warnings[0]
        assert f"(event 1, field '{path}', KDE field #3)" in warnings[0]
        assert first_key not in warnings[0]
        assert len(warnings[0]) < 1500

    def test_a_dotted_top_level_key_is_not_mistaken_for_a_nested_one(self):
        name = "Sunrise Valley Organic Farms Packing House and Distribution Center " * 3
        events = [
            {
                "cte_type": "shipping",
                "kdes.ship_from_location": name + "LLC",
                "kdes": {"ship_from_location": name + "llc"},
            },
        ]
        warnings = validation._detect_entity_mismatches(events)
        assert len(warnings) == 1
        assert "(event 1, field 'kdes.ship_from_location', top-level field #2)" in warnings[0]
        assert "(event 1, field 'kdes.ship_from_location')" in warnings[0]
        # Short warnings stay exactly as they were.
        short = [{"location_name": "Acme Foods Inc"}, {"kdes": {"ship_from_location": "ACME FOODS"}}]
        assert validation._detect_entity_mismatches(short) == [
            "Possible entity mismatch: 'ACME FOODS' and 'Acme Foods Inc' may refer to the same entity "
            "\u2014 consider standardizing"
        ]

    def test_clip_leaves_ordinary_text_alone(self):
        assert limits.clip("Romaine Lettuce") == "Romaine Lettuce"
        assert limits.clip("x" * limits.ECHO_TEXT_CAP) == "x" * limits.ECHO_TEXT_CAP
        clipped = limits.clip("x" * (limits.ECHO_TEXT_CAP + 1))
        assert clipped == "x" * limits.ECHO_TEXT_CAP + f"… ({limits.ECHO_TEXT_CAP + 1} characters)"
        assert limits.clip(12.5) == 12.5
        assert limits.clip(None) is None


# ---------------------------------------------------------------------------
# 4. KDE value types
# ---------------------------------------------------------------------------

_KDE_KEYS = [
    "reference_document",
    "ship_from_location",
    "ship_to_location",
    "receiving_location",
    "immediate_previous_source",
    "tlc_source_reference",
    "harvest_date",
    "cooling_date",
    "packing_date",
    "ship_date",
    "receive_date",
    "input_lot_codes",
    "input_traceability_lot_codes",
    "location_gln",
    "unknown_custom_field",
]
_ODD_VALUES = [123, 1.5, True, False, 0, ["a", 1], {"k": "v"}, [], {}, None, "", "   "]


class TestKdeValueTypes:
    """Defect 4: JSON events type ``kdes`` values as Any; text was assumed."""

    def test_numeric_reference_document_is_evaluated(self, client):
        body = {
            "events": [
                {"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"reference_document": 123}},
                {"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"reference_document": 123}},
            ]
        }
        resp = client.post(EVALUATE, json=body)
        assert resp.status_code == 200
        # Same lot, same CTE, same document number: still recognised as a duplicate.
        assert any("Duplicate lot code 'L1'" in w for w in resp.json()["duplicate_warnings"])

    @pytest.mark.parametrize("cte_type", ["shipping", "receiving", "transformation", "harvesting", "cooling"])
    @pytest.mark.parametrize("key", _KDE_KEYS)
    def test_no_kde_value_type_produces_a_server_error(self, client, cte_type, key):
        for value in _ODD_VALUES:
            events = [
                {"cte_type": cte_type, "traceability_lot_code": "L1", "kdes": {key: value}},
                {"cte_type": cte_type, "traceability_lot_code": "L1", "kdes": {key: value}},
                {"cte_type": "receiving", "traceability_lot_code": "L1", "quantity": 5, "kdes": {}},
            ]
            resp = client.post(EVALUATE, json={"events": events})
            assert resp.status_code < 500, (cte_type, key, value, resp.text[:200])


# ---------------------------------------------------------------------------
# Repeated input lots (the helper behind defects 1 and 3)
# ---------------------------------------------------------------------------


class TestRepeatedInputLots:
    def test_each_input_lot_is_returned_once_in_first_seen_order(self):
        assert csv_parser.input_lot_codes({"input_lot_codes": "B, A,B,,A , C"}) == ["B", "A", "C"]
        assert csv_parser.input_lot_codes({"input_lot_codes": ["B", "A", "B"]}) == ["B", "A"]
        assert csv_parser.input_lot_codes({"input_traceability_lot_codes": "A,A"}) == ["A"]
        assert csv_parser.input_lot_codes({}) == []
        assert csv_parser.input_lot_codes(None) == []

    @staticmethod
    def _transformation_batch(input_list: str) -> List[Dict[str, Any]]:
        return [
            {
                "event_id": "in-1",
                "event_type": "receiving",
                "traceability_lot_code": "A",
                "quantity": 100,
                "unit_of_measure": "lbs",
                "kdes": {},
            },
            {
                "event_id": "out-1",
                "event_type": "transformation",
                "traceability_lot_code": "M",
                "quantity": 150,
                "unit_of_measure": "lbs",
                "kdes": {"input_lot_codes": input_list},
            },
        ]

    def _cross_lot_result(self, input_list: str):
        results = evaluators._evaluate_relational_in_memory(self._transformation_batch(input_list))
        cross = [
            r
            for r in results.get("out-1", [])
            if any(e.get("check_type") == "cross_tlc_transformation" for e in (r.evidence_fields_inspected or []))
        ]
        assert len(cross) == 1
        return cross[0]

    def test_a_repeated_input_lot_is_counted_once_in_mass_balance(self):
        """150 lbs out of a 100 lb lot is over-output however often the lot is named.

        Before #3903 naming the lot twice doubled the input to 200 lbs and the
        violation passed.
        """
        once = self._cross_lot_result("A")
        twice = self._cross_lot_result("A,A")
        many = self._cross_lot_result(",".join(["A"] * 50))

        for result in (once, twice, many):
            assert result.result == "fail"
            assert result.evidence_fields_inspected[0]["total_input"] == 100
            assert result.evidence_fields_inspected[0]["input_tlcs"] == ["A"]
        assert twice.why_failed == once.why_failed

    def test_a_long_input_lot_is_clipped_in_the_displays_not_in_the_balance(self):
        """CodeRabbit on #3826: the input lot list was echoed unclipped.

        The long lot still supplies its 100 lbs (150 out is over-output); only
        the evidence list and the message show a clipped copy.
        """
        long_lot = "L" * 4000
        batch = self._transformation_batch(long_lot)
        batch[0]["traceability_lot_code"] = long_lot

        results = evaluators._evaluate_relational_in_memory(batch)
        cross = [
            r
            for r in results.get("out-1", [])
            if any(e.get("check_type") == "cross_tlc_transformation" for e in (r.evidence_fields_inspected or []))
        ]

        assert len(cross) == 1
        result = cross[0]
        assert result.result == "fail"
        evidence = result.evidence_fields_inspected[0]
        assert evidence["total_input"] == 100
        assert all(len(tlc) < 220 for tlc in evidence["input_tlcs"])
        assert "characters)" in evidence["input_tlcs"][0]
        assert long_lot not in result.why_failed
        assert len(result.why_failed) < 1000

    @staticmethod
    def _long_lot(variant: str) -> str:
        """Ordinary long lot codes sharing a prefix past the echo cap."""
        shared = "SALINAS-VALLEY-ROMAINE-HEARTS-" * 6
        assert len(shared) > limits.ECHO_TEXT_CAP
        return shared + variant

    @staticmethod
    def _cross(results, event_id):
        cross = [
            r
            for r in results.get(event_id, [])
            if any(e.get("check_type") == "cross_tlc_transformation" for e in (r.evidence_fields_inspected or []))
        ]
        assert len(cross) == 1
        return cross[0]

    def test_a_short_input_lot_gets_no_record_annotation(self):
        result = self._cross_lot_result("A")
        assert "input_lot_refs" not in result.evidence_fields_inspected[0]
        assert "combined input from A (100.0)" in result.why_failed

    def test_long_input_lots_sharing_a_display_prefix_point_to_the_contributing_event(self):
        """Codex on #3826: the batch holds both lots; the transformation uses one."""
        used, unused = self._long_lot("BATCH-0002"), self._long_lot("BATCH-0001")
        assert limits.clip(used) == limits.clip(unused)
        batch = [
            {"event_id": "a", "event_type": "receiving", "traceability_lot_code": unused, "quantity": 100, "unit_of_measure": "lbs", "kdes": {}},
            {"event_id": "b", "event_type": "receiving", "traceability_lot_code": used, "unit_of_measure": "lbs", "kdes": {}},
            {"event_id": "c", "event_type": "receiving", "traceability_lot_code": used, "quantity": 100, "unit_of_measure": "lbs", "kdes": {}},
            {"event_id": "m", "event_type": "transformation", "traceability_lot_code": "M", "quantity": 150, "unit_of_measure": "lbs", "kdes": {"input_lot_codes": used}},
        ]
        result = self._cross(evaluators._evaluate_relational_in_memory(batch), "m")
        assert result.result == "fail"
        evidence = result.evidence_fields_inspected[0]
        assert evidence["total_input"] == 100
        assert evidence["input_tlcs"] == [limits.clip(used)]
        # Event 1 carries no quantity, so the representative is event 2.
        assert evidence["input_lot_refs"] == [
            {"input_tlcs_position": 0, "tlc": limits.clip(used), "event_index": 2, "contributing_events": 1}
        ]
        assert f"{limits.clip(used)} (event 3)" in result.why_failed
        assert used not in result.why_failed
        assert len(result.why_failed) < 1000

    def test_unmatched_long_input_lots_sharing_prefix_and_suffix_stay_distinct(self):
        tail = "-HARVEST-2026-WEEK-14-FIELD-BLOCK-C"
        missing_1 = self._long_lot("LOT1" + tail)
        missing_2 = self._long_lot("LOT2" + tail)
        assert limits.clip(missing_1) == limits.clip(missing_2)
        # The closing characters match too, so only the input position tells them apart.
        assert missing_1[-32:] == missing_2[-32:]
        batch = self._transformation_batch(f"A,{missing_1},{missing_2}")
        result = self._cross(evaluators._evaluate_relational_in_memory(batch), "out-1")
        assert result.result == "fail"
        evidence = result.evidence_fields_inspected[0]
        assert evidence["total_input"] == 100
        assert evidence["input_tlcs"] == ["A", limits.clip(missing_1), limits.clip(missing_2)]
        refs = evidence["input_lot_refs"]
        assert [ref["input_tlcs_position"] for ref in refs] == [1, 2]
        for ref in refs:
            assert ref["event_index"] is None
            assert ref["contributing_events"] == 0
            assert ref["transformation_event_index"] == 1
            assert ref["field"] == "kdes.input_lot_codes"
            assert len(ref["tlc_ending"]) <= 32
        assert [ref["field_item_ordinal"] for ref in refs] == [2, 3]
        assert refs[0] != refs[1]
        assert "(kdes.input_lot_codes item 2, no event with a quantity" in result.why_failed
        assert "(kdes.input_lot_codes item 3, no event with a quantity" in result.why_failed
        assert missing_1 not in result.why_failed and missing_2 not in result.why_failed
        assert len(result.why_failed) < 1500

    def test_unmatched_input_lot_points_at_the_field_and_item_actually_read(self):
        """The reference follows input_lot_codes: first alias with a value,
        items counted as typed (blanks and repeats included)."""
        tail = "-HARVEST-2026-WEEK-14-FIELD-BLOCK-C"
        missing_1 = self._long_lot("LOT1" + tail)
        missing_2 = self._long_lot("LOT2" + tail)
        batch = self._transformation_batch(f"A,,A, {missing_1},A,{missing_1},{missing_2}")
        batch[1]["kdes"]["input_traceability_lot_codes"] = f"{missing_2},{missing_1}"
        result = self._cross(evaluators._evaluate_relational_in_memory(batch), "out-1")
        evidence = result.evidence_fields_inspected[0]
        assert evidence["total_input"] == 100
        assert evidence["input_tlcs"] == ["A", limits.clip(missing_1), limits.clip(missing_2)]
        refs = evidence["input_lot_refs"]
        assert [(r["field"], r["field_item_ordinal"], r["input_tlcs_position"]) for r in refs] == [
            ("kdes.input_lot_codes", 4, 1),
            ("kdes.input_lot_codes", 7, 2),
        ]
        assert "(kdes.input_lot_codes item 4, " in result.why_failed
        assert "(kdes.input_lot_codes item 7, " in result.why_failed
        assert "input_traceability_lot_codes" not in result.why_failed

        # With the durable key empty, the legacy key is the one read; list items count too.
        batch[1]["kdes"] = {"input_lot_codes": "", "input_traceability_lot_codes": ["A", "", missing_2, "A", missing_1]}
        result = self._cross(evaluators._evaluate_relational_in_memory(batch), "out-1")
        refs = result.evidence_fields_inspected[0]["input_lot_refs"]
        assert [(r["field"], r["field_item_ordinal"], r["input_tlcs_position"]) for r in refs] == [
            ("kdes.input_traceability_lot_codes", 3, 1),
            ("kdes.input_traceability_lot_codes", 5, 2),
        ]

    def test_mass_balance_work_does_not_grow_with_repeats(self, monkeypatch):
        """Quantities are read once per event of each input lot, not once per mention."""
        calls = []
        real = evaluators._safe_float

        def counting(value):
            calls.append(1)
            return real(value)

        monkeypatch.setattr(evaluators, "_safe_float", counting)

        counts = {}
        for repeats in (1, 500, 20_000):
            calls.clear()
            evaluators._evaluate_relational_in_memory(self._transformation_batch(",".join(["A"] * repeats)))
            counts[repeats] = len(calls)

        assert counts[500] == counts[1]
        assert counts[20_000] == counts[1]


# ---------------------------------------------------------------------------
# 6. Parser work: rows x columns
# ---------------------------------------------------------------------------


class TestParserWorkIsBounded:
    """The parser visits every declared column for every row it reads."""

    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_header_wider_than_the_cap_is_refused(self, client, path):
        header = "cte_type," + ",".join(f"c{i}" for i in range(limits.MAX_CSV_COLUMNS))
        assert header.count(",") + 1 == limits.MAX_CSV_COLUMNS + 1

        resp = client.post(path, json={"csv": header + "\nshipping\n", "tlc": "A"})

        assert resp.status_code == 400
        assert str(limits.MAX_CSV_COLUMNS) in resp.json()["detail"]

    @pytest.mark.parametrize("path", [EVALUATE, TRACE])
    def test_a_long_header_name_is_refused(self, client, path):
        """Every row repeats its header names, so their length multiplies cost."""
        name = "c" * (limits.MAX_CSV_HEADER_CHARS + 1)
        resp = client.post(path, json={"csv": f"cte_type,{name}\nshipping,x\n", "tlc": "A"})

        assert resp.status_code == 400
        assert str(limits.MAX_CSV_HEADER_CHARS) in resp.json()["detail"]

    def test_a_header_name_at_the_cap_is_read(self, client):
        name = "c" * limits.MAX_CSV_HEADER_CHARS
        resp = client.post(EVALUATE, json={"csv": f"cte_type,traceability_lot_code,{name}\nshipping,L1,x\n"})

        assert resp.status_code == 200

    def test_entity_field_names_are_not_retained_after_the_request(self):
        """Codex on #3826: field names are caller data; nothing may keep them.

        A JSON key or CSV header can hold a supplier or facility name, so no
        module-level container may hold one once the evaluation returns.
        """
        import gc

        from services.ingestion.app.sandbox import validation

        caller_field = "facility_ZXQ_SUPPLIER_9f3a1c"
        events = [
            {"cte_type": "shipping", "traceability_lot_code": "L1", caller_field: "Acme Foods Inc", "kdes": {caller_field: "ACME FOODS"}},
            {"cte_type": "shipping", "traceability_lot_code": "L2", caller_field: "Acme Foods, Inc."},
        ]

        warnings = validation._detect_entity_mismatches(events)
        gc.collect()

        assert warnings, "the scan must still find the mismatch"
        for name, value in vars(validation).items():
            if isinstance(value, (dict, set, frozenset, list, tuple)):
                assert caller_field not in value, f"validation.{name} retains a caller field name"

    def test_entity_field_names_are_classified_once_per_evaluation(self):
        """The per-evaluation answer dict keeps repeated names from being re-classified."""
        from services.ingestion.app.sandbox import validation

        class CountingSet(set):
            calls = 0

            def __contains__(self, item):
                CountingSet.calls += 1
                return super().__contains__(item)

        events = [{"cte_type": "shipping", "traceability_lot_code": f"L{i}", "facility_name": "A"} for i in range(300)]
        original = validation._ENTITY_FIELDS_EXPLICIT
        validation._ENTITY_FIELDS_EXPLICIT = CountingSet(original)
        try:
            validation._detect_entity_mismatches(events)
        finally:
            validation._ENTITY_FIELDS_EXPLICIT = original

        # Three distinct names across the batch, however many events repeat them.
        assert CountingSet.calls <= 3

    def test_header_names_are_lowered_once_not_per_row(self, monkeypatch):
        """300 rows must not cost 300 normalisations of the same header."""
        from services.ingestion.app.sandbox import csv_parser

        class CountingStr(str):
            calls = 0

            # str.strip on a subclass returns a plain str, so count it here:
            # it is the first step of normalising a header name.
            def strip(self, *args):
                CountingStr.calls += 1
                return super().strip(*args)

        class Reader(csv.DictReader):
            @property
            def fieldnames(self):
                names = super().fieldnames
                return [CountingStr(n) for n in names] if names else names

        monkeypatch.setattr(csv_parser.csv, "DictReader", Reader)
        rows = "\n".join("shipping,L1,x" for _ in range(300))
        csv_parser._parse_csv_to_events("cte_type,traceability_lot_code,extra\n" + rows)

        # A handful for the header checks, not one per row and column.
        assert CountingStr.calls < 20, CountingStr.calls

    def test_header_at_the_cap_is_read(self, client):
        header = "cte_type,traceability_lot_code," + ",".join(f"c{i}" for i in range(limits.MAX_CSV_COLUMNS - 2))
        assert header.count(",") + 1 == limits.MAX_CSV_COLUMNS

        resp = client.post(EVALUATE, json={"csv": header + "\nshipping,L1\n"})

        assert resp.status_code == 200
        assert resp.json()["total_events"] == 1

    def test_reading_stops_one_event_past_the_cap(self, monkeypatch):
        """20,000 rows are offered; no more than cap + 2 are pulled from the reader."""
        pulled = []

        class CountingReader(csv.DictReader):
            def __next__(self):
                pulled.append(1)
                return super().__next__()

        monkeypatch.setattr(csv_parser.csv, "DictReader", CountingReader)
        text = "cte_type,traceability_lot_code\n" + "shipping,L\n" * 20_000

        events = csv_parser._parse_csv_to_events(text, max_events=limits.MAX_EVALUATE_EVENTS)

        assert len(events) == limits.MAX_EVALUATE_EVENTS + 1
        assert len(pulled) <= limits.MAX_EVALUATE_EVENTS + 2

    @pytest.mark.parametrize(
        ("path", "cap"), [(EVALUATE, limits.MAX_EVALUATE_EVENTS), (TRACE, limits.MAX_TRACE_EVENTS)]
    )
    def test_each_endpoint_stops_reading_at_its_own_cap(self, client, monkeypatch, path, cap):
        """The endpoint must hand its cap to the parser, not only check the count afterwards."""
        pulled = []

        class CountingReader(csv.DictReader):
            def __next__(self):
                pulled.append(1)
                return super().__next__()

        monkeypatch.setattr(csv_parser.csv, "DictReader", CountingReader)
        text = "cte_type,traceability_lot_code\n" + "shipping,L\n" * 20_000

        resp = client.post(path, json={"csv": text, "tlc": "L"})

        assert resp.status_code == 400
        assert len(pulled) <= cap + 2

    def test_the_caps_bound_the_cells_one_request_can_make_the_parser_visit(self):
        """Raising either cap raises this product; keep it small on purpose."""
        assert (limits.MAX_EVALUATE_EVENTS + 1) * limits.MAX_CSV_COLUMNS <= 300_000
        assert limits.MAX_TRACE_EVENTS <= limits.MAX_EVALUATE_EVENTS

    def test_other_callers_keep_reading_everything(self):
        """The limits are opt-in: no argument means the whole file, as before."""
        text = "cte_type,traceability_lot_code\n" + "shipping,L\n" * 700
        wide = "cte_type," + ",".join(f"c{i}" for i in range(limits.MAX_CSV_COLUMNS + 50)) + "\nshipping\n"

        assert len(csv_parser._parse_csv_to_events(text)) == 700
        assert len(csv_parser._parse_csv_to_events(wide)) == 1

    def test_too_many_rows_is_still_a_400_on_both_endpoints(self, client):
        text = "cte_type,traceability_lot_code\n" + "shipping,L\n" * 5_000

        evaluate = client.post(EVALUATE, json={"csv": text})
        trace = client.post(TRACE, json={"csv": text, "tlc": "L"})

        assert evaluate.status_code == 400
        assert f"more than {limits.MAX_EVALUATE_EVENTS}" in evaluate.json()["detail"]
        assert trace.status_code == 400
        assert str(limits.MAX_TRACE_EVENTS) in trace.json()["detail"]


# ---------------------------------------------------------------------------
# 7. Trace output: one lot code per edge
# ---------------------------------------------------------------------------


class TestTraceOutputIsBounded:
    def test_a_long_lot_code_is_not_repeated_on_every_edge(self, client):
        """49 transformations of one long lot give an edge for every ordered pair."""
        lot = "Z" * 4_000
        rows = [
            "cte_type,traceability_lot_code,timestamp,input_traceability_lot_codes",
            "shipping,A,2026-01-01T00:00:00Z,",
        ]
        rows += [f"transformation,{lot},2026-01-01T00:00:00Z,A"] * 49
        body = {"csv": "\n".join(rows), "tlc": "A"}
        request_bytes = len(json.dumps(body))

        resp = client.post(TRACE, json=body)
        doc = resp.json()

        assert resp.status_code == 200
        # The quadratic part is really there: far more edges than events.
        assert len(doc["edges"]) > 1_000
        # A node still carries the whole code, once per event.
        assert {node["traceability_lot_code"] for node in doc["nodes"]} == {"A", lot}
        # An edge carries a clipped label.
        assert all(len(edge["lot_code"]) < limits.ECHO_TEXT_CAP + 40 for edge in doc["edges"])
        # Without the clip this answer is over 9 MB for a 200 KB request.
        assert len(resp.content) < 2 * request_bytes + 400 * len(doc["edges"])

    def test_an_ordinary_lot_code_reads_the_same_on_node_and_edge(self, client):
        rows = ["cte_type,traceability_lot_code,timestamp", "shipping,TLC-0412-RM-7731,2026-01-01T00:00:00Z"] * 1
        rows.append("receiving,TLC-0412-RM-7731,2026-01-02T00:00:00Z")

        doc = client.post(TRACE, json={"csv": "\n".join(rows), "tlc": "TLC-0412-RM-7731"}).json()

        assert doc["edges"]
        assert {edge["lot_code"] for edge in doc["edges"]} == {"TLC-0412-RM-7731"}


# ---------------------------------------------------------------------------
# 8. Numbers no float can hold
# ---------------------------------------------------------------------------


class TestHugeNumbers:
    # #3903: from Python 3.11 str() raises ValueError for an integer over 4300
    # digits. json.loads refuses such a literal first, so over HTTP the request
    # is a 400; the functions are still safe if the limit is raised or the value
    # arrives another way (PYTHONINTMAXSTRDIGITS=0 removes the parse limit).
    def test_integer_over_the_digit_limit_is_a_400_over_http(self, client):
        body = '{"events": [{"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"quantity": 1%s}}]}' % (
            "0" * 5000
        )

        resp = client.post(EVALUATE, content=body, headers={"content-type": "application/json"})

        assert resp.status_code == 400

    @pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
    def test_validate_kdes_reports_an_integer_str_cannot_render(self, sign):
        event = {"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"quantity": sign * 10**5000}}

        errors = validation._validate_kdes(event)

        assert any("not a number" in error for error in errors)
        assert all(len(error) < 400 for error in errors)

    def test_duplicate_detection_keys_an_integer_str_cannot_render(self):
        event = {"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"reference_document": 10**5000}}

        warnings = validation._detect_duplicate_lots([event, dict(event)])

        assert set(warnings) == {1}

    @pytest.mark.parametrize("quantity", [10**400, -(10**400), 10**4000])
    def test_integer_too_large_for_a_float_is_reported_not_raised(self, client, quantity):
        event = {"cte_type": "shipping", "traceability_lot_code": "L1", "kdes": {"quantity": quantity}}

        resp = client.post(EVALUATE, json={"events": [event]})

        assert resp.status_code == 200
        errors = resp.json()["events"][0]["kde_errors"]
        assert any("not a number" in error for error in errors)
        # The digits are not echoed back at full length.
        assert all(len(error) < 400 for error in errors)

    def test_mass_balance_treats_it_as_missing(self):
        assert evaluators._safe_float(10**400) is None


# ---------------------------------------------------------------------------
# 9. Long values echoed in error text
# ---------------------------------------------------------------------------

_ROW_TEMPLATES = {
    "cte_type": "{v},L{i},Romaine,10,cases,DC,2026-01-01T10:00:00Z",
    "traceability_lot_code": "shipping,{v},Romaine,10,cases,DC,2026-01-01T10:00:00Z",
    "product_description": "shipping,L{i},{v},10,cases,DC,2026-01-01T10:00:00Z",
    "quantity": "shipping,L{i},Romaine,{v},cases,DC,2026-01-01T10:00:00Z",
    "unit_of_measure": "shipping,L{i},Romaine,10,{v},DC,2026-01-01T10:00:00Z",
    "location_name": "shipping,L{i},Romaine,10,cases,{v},2026-01-01T10:00:00Z",
    "timestamp": "shipping,L{i},Romaine,10,cases,DC,{v}",
}


class TestEchoedValuesAreClipped:
    @pytest.mark.parametrize("field", sorted(_ROW_TEMPLATES))
    def test_a_long_value_in_every_row_is_not_multiplied(self, client, field):
        """An invalid 2,000-character CTE type used to come back twelve times per row."""
        rows, value = 200, "Q" * 2_000
        request_bytes, resp = _evaluate_csv(client, [_ROW_TEMPLATES[field].format(v=value, i=i) for i in range(rows)])

        assert resp.status_code == 200
        assert resp.json()["total_events"] == rows
        # Measured after the fix: at most 3.6 x the request plus the ordinary
        # per-event rule results. Before it: 12 x for an invalid CTE type.
        assert len(resp.content) < 4 * request_bytes + 16_000 * rows

    @pytest.mark.parametrize(
        ("message", "rows"),
        [
            ("Invalid CTE type", ["{v},L1,Romaine,10,cases,DC,2026-01-01T10:00:00Z"]),
            ("Invalid ISO 8601 timestamp", ["shipping,L1,Romaine,10,cases,DC,{v}"]),
            ("is not a number", ["shipping,L1,Romaine,{v},cases,DC,2026-01-01T10:00:00Z"]),
            ("Duplicate lot code", ["shipping,{v},Romaine,10,cases,DC,2026-01-01T10:00:00Z"] * 2),
            ("Duplicate lot code", ["{v},L1,Romaine,10,cases,DC,2026-01-01T10:00:00Z"] * 2),
            # Blank fields make critical rules fail, so the reason is a rule's
            # text behind the "Event n (cte_type):" prefix.
            ("Event missing", ["{v},L1,,,,,"]),
        ],
        ids=["cte_type", "timestamp", "quantity", "duplicate_lot", "duplicate_cte_type", "rule_failure_prefix"],
    )
    def test_error_text_carries_a_clipped_value(self, client, message, rows):
        # Digits, so the parser's lower-casing of a CTE type cannot hide the echo.
        value = "7" * 2_000
        _, resp = _evaluate_csv(client, [row.format(v=value) for row in rows])
        body = resp.json()

        texts = body["blocking_reasons"] + body["duplicate_warnings"]
        for event in body["events"]:
            texts += event["kde_errors"]
        assert any(message in text for text in texts)
        too_long = "7" * (limits.ECHO_TEXT_CAP + 1)
        assert [text[:120] for text in texts if too_long in text] == []
