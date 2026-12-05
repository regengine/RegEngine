"""
Sandbox in-memory lot trace-back / trace-forward (BFS).

Moved from sandbox_router.py.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from .client_ip import resolve_client_ip
from .csv_parser import _parse_csv_to_events, input_lot_codes
from .limits import MAX_CSV_CHARS, MAX_CSV_COLUMNS, MAX_CSV_HEADER_CHARS, MAX_TRACE_EVENTS, clip
from .models import (
    SandboxTraceRequest,
    TraceEdge,
    TraceGraphResponse,
    TraceNode,
)
from .rate_limiting import _check_sandbox_rate_limit


def _trace_in_memory(
    raw_events: List[Dict[str, Any]],
    seed_tlc: str,
    direction: str = "both",
    max_depth: int = 10,
) -> TraceGraphResponse:
    """BFS trace through CSV events following lot code linkages.

    Links are formed by:
    1. Same TLC across events (harvest -> ship -> receive chain)
    2. input_lot_codes on transformation events (LOT-A,LOT-B -> LOT-MEGA)
    3. Facility handoffs: shipping.ship_to == receiving.location within same TLC

    Returns a graph of nodes (events) and edges (linkages).
    """
    max_depth = min(max_depth, 20)

    # Index events by TLC for fast lookup
    by_tlc: Dict[str, List[int]] = defaultdict(list)
    # Index: transformation events that consume a given input TLC
    consumes_tlc: Dict[str, List[int]] = defaultdict(list)
    # Index: transformation events that produce a given output TLC
    produces_tlc: Dict[str, List[int]] = defaultdict(list)

    for i, ev in enumerate(raw_events):
        tlc = (ev.get("traceability_lot_code") or "").strip()
        if tlc:
            by_tlc[tlc].append(i)

        cte = (ev.get("cte_type") or "").strip().lower()
        if cte == "transformation":
            # This event produces its own TLC
            if tlc:
                produces_tlc[tlc].append(i)
            # It consumes input TLCs
            for input_tlc in input_lot_codes(ev.get("kdes")):
                consumes_tlc[input_tlc].append(i)

    # BFS
    visited: set[int] = set()
    nodes: List[TraceNode] = []
    edges: List[TraceEdge] = []
    lots_touched: set[str] = set()
    facilities: set[str] = set()
    max_depth_reached = 0

    # Queue entries: (event_index, depth, came_from_index_or_None, link_type)
    queue: deque[tuple[int, int, Optional[int], str]] = deque()

    # #3903: queue each (came_from, event) link once. A node is only marked
    # visited when it is popped, so the same link used to be queued again by
    # every node that could reach it, and each stale copy then scanned the
    # whole edge list. Only the first copy of a link can ever add a node or
    # an edge, so dropping the rest changes nothing in the result, while the
    # queue is now bounded by the number of distinct event pairs.
    queued_links: set[tuple[Optional[int], int]] = set()
    edge_pairs: set[tuple[int, int]] = set()

    def _enqueue(evt_index: int, at_depth: int, came_from: Optional[int], link: str) -> None:
        key = (came_from, evt_index)
        if key in queued_links:
            return
        queued_links.add(key)
        queue.append((evt_index, at_depth, came_from, link))

    # Seed: all events with the target TLC
    seed_indices = by_tlc.get(seed_tlc.strip(), [])
    if not seed_indices:
        return TraceGraphResponse(
            seed_tlc=seed_tlc,
            direction=direction,
            nodes=[],
            edges=[],
            lots_touched=[],
            facilities=[],
            max_depth=0,
        )

    for idx in seed_indices:
        _enqueue(idx, 0, None, "seed")

    while queue:
        evt_idx, depth, parent_idx, link_type = queue.popleft()

        if evt_idx in visited:
            # Still add edge if parent exists
            if parent_idx is not None and parent_idx != evt_idx:
                ev = raw_events[evt_idx]
                tlc = (ev.get("traceability_lot_code") or "").strip()
                if (parent_idx, evt_idx) not in edge_pairs:
                    edge_pairs.add((parent_idx, evt_idx))
                    edges.append(
                        TraceEdge(
                            from_event_index=parent_idx,
                            to_event_index=evt_idx,
                            link_type=link_type,
                            lot_code=clip(tlc),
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

        node = TraceNode(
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
        nodes.append(node)
        lots_touched.add(tlc)
        if loc:
            facilities.add(loc)
        if fac_from:
            facilities.add(fac_from)
        if fac_to:
            facilities.add(fac_to)
        max_depth_reached = max(max_depth_reached, depth)

        # Add edge from parent. #3903: an edge repeats the lot code of the
        # event it points at, and there can be one edge per ordered pair of
        # events, so a long code was echoed up to n * n times: 50 rows under
        # the 2 MB limit returned 100 MB. The node keeps the full code (once
        # per event); the edge carries a clipped label and is joined to its
        # node by index.
        if parent_idx is not None and parent_idx != evt_idx:
            edge_pairs.add((parent_idx, evt_idx))
            edges.append(
                TraceEdge(
                    from_event_index=parent_idx,
                    to_event_index=evt_idx,
                    link_type=link_type,
                    lot_code=clip(tlc),
                )
            )

        if depth >= max_depth:
            continue

        # ---- Expand neighbors ----

        # A. Same TLC — other events in the same lot group
        if direction in ("both", "downstream", "upstream"):
            for neighbor_idx in by_tlc.get(tlc, []):
                if neighbor_idx not in visited:
                    _enqueue(neighbor_idx, depth + 1, evt_idx, "same_lot")

        # B. Downstream: if this event's TLC is consumed by a transformation
        if direction in ("both", "downstream"):
            for trans_idx in consumes_tlc.get(tlc, []):
                if trans_idx not in visited:
                    _enqueue(trans_idx, depth + 1, evt_idx, "transformation_input")
                # Also follow the output TLC of that transformation
                trans_ev = raw_events[trans_idx]
                output_tlc = (trans_ev.get("traceability_lot_code") or "").strip()
                if output_tlc and output_tlc != tlc:
                    for out_idx in by_tlc.get(output_tlc, []):
                        if out_idx not in visited:
                            _enqueue(out_idx, depth + 2, trans_idx, "transformation_output")

        # C. Upstream: if this is a transformation, follow input TLCs backward
        if direction in ("both", "upstream"):
            if cte == "transformation":
                for input_tlc in input_lot_codes(kdes):
                    for inp_idx in by_tlc.get(input_tlc, []):
                        if inp_idx not in visited:
                            _enqueue(inp_idx, depth + 1, evt_idx, "transformation_input")

            # Also: if this TLC is produced by a transformation, go to its inputs
            for prod_idx in produces_tlc.get(tlc, []):
                if prod_idx != evt_idx and prod_idx not in visited:
                    _enqueue(prod_idx, depth + 1, evt_idx, "transformation_output")

    total_qty = 0.0
    for n in nodes:
        if n.quantity:
            total_qty += n.quantity

    return TraceGraphResponse(
        seed_tlc=seed_tlc,
        direction=direction,
        nodes=nodes,
        edges=edges,
        lots_touched=sorted(lots_touched),
        facilities=sorted(facilities),
        max_depth=max_depth_reached,
        total_quantity=total_qty,
    )


async def sandbox_trace(payload: SandboxTraceRequest, request: Request) -> TraceGraphResponse:
    """Stateless in-memory lot tracing for the sandbox."""
    client_ip = resolve_client_ip(request)
    _check_sandbox_rate_limit(client_ip)

    if not payload.csv.strip():
        raise HTTPException(status_code=400, detail="CSV text is required")
    if not payload.tlc.strip():
        raise HTTPException(status_code=400, detail="TLC (traceability lot code) is required")

    # #3903: refuse oversize text before parsing, as /evaluate does. The
    # 50-event cap below is only known after the whole CSV has been parsed,
    # so on its own it bounded the answer and not the work.
    if len(payload.csv) > MAX_CSV_CHARS:
        raise HTTPException(
            status_code=413,
            detail="CSV text too large for sandbox (max 2MB). Contact us for unlimited evaluation.",
        )

    try:
        raw_events = _parse_csv_to_events(
            payload.csv,
            max_events=MAX_TRACE_EVENTS,
            max_columns=MAX_CSV_COLUMNS,
            max_header_chars=MAX_CSV_HEADER_CHARS,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"CSV parsing error: {str(e)}")

    if not raw_events:
        raise HTTPException(status_code=400, detail="No valid events found in CSV")

    if len(raw_events) > MAX_TRACE_EVENTS:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_TRACE_EVENTS} events per sandbox request")

    direction = payload.direction.lower()
    if direction not in ("upstream", "downstream", "both"):
        direction = "both"

    return _trace_in_memory(
        raw_events=raw_events,
        seed_tlc=payload.tlc.strip(),
        direction=direction,
        max_depth=payload.max_depth,
    )
