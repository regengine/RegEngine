"""Trace responses carry the facility phone (PR #3771, 21 CFR 1.1310).

``Facility.node_properties`` writes ``phone`` and the SDK's
``Facility.from_api`` reads it, but the tracer's two facility projections
copied only GLN, name, address and facility type, so the phone was dropped
between the graph and the client.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from regengine.models import Facility as SdkFacility
from services.graph.app.fsma.tracer import (
    _take_follow_up_facility,
    _take_path_node,
    trace_forward,
)
from services.graph.app.models.fsma_nodes import Facility

TENANT = "11111111-1111-1111-1111-111111111111"
PHONE = "+1-202-555-0147"


def _facility_props() -> dict:
    return Facility(
        gln="0614141000005",
        name="Valley Fresh Farms",
        address="100 Farm Rd",
        phone=PHONE,
        tenant_id=TENANT,
    ).node_properties


def test_path_node_projection_keeps_phone():
    facilities: list = []
    _take_path_node(
        {"labels": ["Facility"], "props": _facility_props(), "hop_count": 1},
        tenant_id=TENANT,
        tlc="LOT-A",
        direction="forward",
        include_risk_flag=False,
        facilities=facilities,
        events=[],
        lots=[],
        seen_facilities=set(),
        seen_events=set(),
        seen_lots=set(),
        running={"max_hops": 0, "total_quantity": 0.0},
    )
    assert len(facilities) == 1
    assert facilities[0]["phone"] == PHONE
    assert SdkFacility.from_api(facilities[0]).phone == PHONE


def test_follow_up_facility_projection_keeps_phone():
    facilities: list = []
    _take_follow_up_facility(
        {"facility": _facility_props()},
        tenant_id=TENANT,
        tlc="LOT-A",
        direction="forward",
        facilities=facilities,
        seen_facilities=set(),
    )
    assert len(facilities) == 1
    assert facilities[0]["phone"] == PHONE
    assert SdkFacility.from_api(facilities[0]).phone == PHONE


def test_facility_without_phone_projects_none():
    facilities: list = []
    props = _facility_props()
    del props["phone"]
    _take_follow_up_facility(
        {"facility": props},
        tenant_id=TENANT,
        tlc="LOT-A",
        direction="forward",
        facilities=facilities,
        seen_facilities=set(),
    )
    assert facilities[0]["phone"] is None
    assert SdkFacility.from_api(facilities[0]).phone is None


@pytest.mark.asyncio
async def test_trace_forward_returns_facility_phone():
    """End to end through ``trace_forward`` with a mocked Neo4j session."""
    record = {"labels": ["Facility"], "props": _facility_props(), "hop_count": 1}

    async def _aiter(self):
        yield record

    result = MagicMock()
    result.__aiter__ = _aiter
    session = AsyncMock()
    session.run = AsyncMock(return_value=result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.session = MagicMock(return_value=session)

    trace = await trace_forward(client, "LOT-A", max_depth=5, tenant_id=TENANT)

    phones = [SdkFacility.from_api(f).phone for f in trace.facilities]
    assert PHONE in phones
