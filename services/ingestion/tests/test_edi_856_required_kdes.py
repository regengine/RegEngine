"""EDI 856 and 861 events must carry the KDEs that validation requires.

Both EDI routes built 856 events with ``reference_document_number`` only and
never set ``tlc_source_reference``, while ``REQUIRED_KDES_BY_CTE[SHIPPING]``
requires ``reference_document`` and ``tlc_source_reference``. Every 856 was
therefore rejected in ``ingest_events``. These checks post the recorded ASN
fixture through each route and run the captured events through the real
KDE validator.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

pytest.importorskip("fastapi")

import app.edi_ingestion.rejection_log as rejection_log  # noqa: E402
import app.edi_ingestion.routes as edi_ingestion_routes  # noqa: E402
from app.authz import IngestionPrincipal, get_ingestion_principal  # noqa: E402
from app.edi_ingestion import router as edi_router  # noqa: E402
from app.edi_ingestion.extractors import _extract_861_fields  # noqa: E402
from app.edi_ingestion.parser import _parse_x12_segments  # noqa: E402
from app.webhook_models import IngestResponse, WebhookCTEType, WebhookPayload  # noqa: E402
from app.webhook_router_v2 import _validate_event_kdes  # noqa: E402

_ASN_856 = Path(__file__).parent / "fixtures" / "edi_corpus" / "asn_856.edi"
_TENANT = "11111111-1111-1111-1111-111111111111"


@pytest.fixture()
def captured(monkeypatch: pytest.MonkeyPatch) -> list[WebhookPayload]:
    payloads: list[WebhookPayload] = []

    async def _capture(payload: WebhookPayload, **_kwargs) -> IngestResponse:
        payloads.append(payload)
        return IngestResponse(accepted=0, rejected=0, total=len(payload.events), events=[])

    monkeypatch.setattr(edi_ingestion_routes, "ingest_events", _capture)
    monkeypatch.setattr(edi_ingestion_routes, "_resolve_principal_tenant_id", lambda *args: _TENANT)
    monkeypatch.setattr(edi_ingestion_routes, "check_and_record_interchange", lambda *args, **kwargs: (False, None))
    monkeypatch.delenv("EDI_REQUIRE_PARTNER_ID", raising=False)
    monkeypatch.delenv("EDI_PARTNER_ALLOWLIST", raising=False)
    return payloads


def _post(route: str, data: dict[str, str], body: bytes | None = None):
    app = FastAPI()
    app.include_router(edi_router)
    app.dependency_overrides[get_ingestion_principal] = lambda: IngestionPrincipal(
        key_id="test", scopes=["edi.ingest"], tenant_id=_TENANT
    )
    with TestClient(app) as client:
        return client.post(
            f"/api/v1/ingest/edi{route}",
            data=data,
            files={"file": ("document.edi", body or _ASN_856.read_bytes(), "application/edi-x12")},
        )


@pytest.mark.parametrize("route", ["", "/document"])
def test_856_with_tlc_source_reference_passes_kde_validation(route: str, captured) -> None:
    response = _post(route, {"traceability_lot_code": "LOT-856-KDE", "tlc_source_reference": " PACK-0310 "})

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert events
    for event in events:
        assert event.kdes["reference_document"] == "BOL-9001"
        assert event.kdes["tlc_source_reference"] == "PACK-0310"
        assert _validate_event_kdes(event) == []


@pytest.mark.parametrize("route", ["", "/document"])
def test_856_without_tlc_source_reference_only_misses_that_kde(route: str, captured) -> None:
    response = _post(route, {"traceability_lot_code": "LOT-856-KDE"})

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert events
    for event in events:
        assert _validate_event_kdes(event) == ["Missing required KDE 'tlc_source_reference' for shipping CTE"]


_SHIP_TO = ("N1*ST*Metro Distribution Center*92*6141410000069",)


def _receiving_advice_861(*ship_from: str, ship_to: tuple[str, ...] = _SHIP_TO) -> bytes:
    body = [
        "ST*861*0001",
        "BRA*RA-861-1*20260311*00",
        *ship_from,
        *ship_to,
        "LIN**SK*ROMAINE-12CT",
        "RCD**200*CA",
        "REF*LT*00012345678901-LOT861",
    ]
    body.append(f"SE*{len(body) + 1}*0001")
    segments = [
        "ISA*00*          *00*          *ZZ*SENDERID       *ZZ*RECEIVERID     *260311*1200*U*00401*000000861*0*P*>",
        "GS*RE*SENDERID*RECEIVERID*20260311*1200*1*X*004010",
        *body,
        "GE*1*1",
        "IEA*1*000000861",
    ]
    return ("~".join(segments) + "~").encode()


@pytest.mark.parametrize(
    ("ship_from", "expected"),
    [
        ("N1*SF*Valley Fresh Farms*92*6141410000014", "Valley Fresh Farms"),
        ("N1*SF**92*6141410000014", "6141410000014"),
    ],
)
def test_861_takes_immediate_previous_source_from_ship_from(ship_from: str, expected: str, captured) -> None:
    response = _post(
        "/document",
        {"traceability_lot_code": "LOT-861-KDE", "tlc_source_reference": "PACK-0311"},
        _receiving_advice_861(ship_from),
    )

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert events
    for event in events:
        assert event.kdes["immediate_previous_source"] == expected
        assert _validate_event_kdes(event) == []


def test_861_without_ship_from_only_misses_immediate_previous_source(captured) -> None:
    response = _post(
        "/document",
        {"traceability_lot_code": "LOT-861-KDE", "tlc_source_reference": "PACK-0311"},
        _receiving_advice_861(),
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["missing_kdes"] == ["immediate_previous_source"]
    assert captured == []


_SUPPLIER = "N1*SU*Fresh Supply Co*92*0614141000005"
_SHIP_FROM = "N1*SF*Valley Fresh Farms*92*6141410000014"


@pytest.mark.parametrize(
    ("parties", "expected_source", "expected_gln"),
    [
        ((_SUPPLIER, _SHIP_FROM), "Valley Fresh Farms", "6141410000014"),
        ((_SHIP_FROM, _SUPPLIER), "Valley Fresh Farms", "6141410000014"),
        ((_SUPPLIER,), "Fresh Supply Co", "0614141000005"),
        ((_SUPPLIER, "N1*SF"), "Fresh Supply Co", "0614141000005"),
    ],
)
def test_861_prefers_the_ship_from_party_over_a_supplier(
    parties: tuple[str, ...], expected_source: str, expected_gln: str, captured
) -> None:
    response = _post(
        "/document",
        {"traceability_lot_code": "LOT-861-KDE", "tlc_source_reference": "PACK-0311"},
        _receiving_advice_861(*parties),
    )

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert events
    for event in events:
        assert event.kdes["immediate_previous_source"] == expected_source
        assert event.kdes["ship_from_location"] == expected_source
        assert _validate_event_kdes(event) == []
    assert _extract_861_fields(_parse_x12_segments(_receiving_advice_861(*parties).decode()))["ship_from_gln"] == (
        expected_gln
    )


@pytest.mark.parametrize(
    "parties",
    [
        ("N1*SF**92*6141410000014", _SHIP_FROM),
        (_SHIP_FROM, "N1*SF**92*6141410000014"),
    ],
)
def test_861_named_ship_from_wins_over_identifier_only(parties, captured):
    """Do not discard an available SF name because its identifier came first."""
    response = _post(
        "/document",
        {"traceability_lot_code": "LOT-861-KDE", "tlc_source_reference": "PACK-0311"},
        _receiving_advice_861(*parties),
    )
    assert response.status_code == 201, response.text
    event = captured[0].events[0]
    assert event.kdes["immediate_previous_source"] == "Valley Fresh Farms"
    assert _validate_event_kdes(event) == []


@pytest.mark.parametrize("identifier", ["WAREHOUSE-1", "6141410000015", "X6141410000014"])
@pytest.mark.parametrize("with_supplier", [False, True])
def test_861_invalid_identifier_is_not_a_gln(identifier, with_supplier):
    """Invalid identifier-only SF must neither become a GLN nor erase a name."""
    parties = ((_SUPPLIER,) if with_supplier else ()) + (f"N1*SF**92*{identifier}",)
    extracted = _extract_861_fields(_parse_x12_segments(_receiving_advice_861(*parties).decode()))
    assert extracted["ship_from_name"] == ("Fresh Supply Co" if with_supplier else None)
    assert extracted["ship_from_gln"] == ("0614141000005" if with_supplier else None)


@pytest.mark.parametrize("route", ["", "/document"])
def test_both_routes_defer_only_shipping_tlc_source_reference(
    route: str, monkeypatch: pytest.MonkeyPatch, captured
) -> None:
    seen: list[dict] = []

    async def _capture_kwargs(payload: WebhookPayload, **kwargs) -> IngestResponse:
        seen.append(kwargs)
        return IngestResponse(accepted=0, rejected=0, total=len(payload.events), events=[])

    monkeypatch.setattr(edi_ingestion_routes, "ingest_events", _capture_kwargs)

    assert _post(route, {"traceability_lot_code": "LOT-856-KDE"}).status_code == 201
    assert seen
    for kwargs in seen:
        assert kwargs["deferred_kdes"] == {WebhookCTEType.SHIPPING: frozenset({"tlc_source_reference"})}


def _two_lot_asn() -> bytes:
    raw = _ASN_856.read_text(encoding="utf-8")
    line = "LIN**SK*ROMAINE-12CT~SN1**200*CA~"
    assert line in raw
    two_lots = raw.replace(
        line,
        "LIN**SK*ROMAINE-12CT~SN1**100*CA~REF*LT*LOT-A~LIN**SK*ROMAINE-12CT~SN1**100*CA~REF*LT*LOT-B~",
    )
    return two_lots.replace("SE*10*0001", "SE*14*0001").encode()


def _post_two_lots(route: str, data: dict[str, str]):
    app = FastAPI()
    app.include_router(edi_router)
    app.dependency_overrides[get_ingestion_principal] = lambda: IngestionPrincipal(
        key_id="test", scopes=["edi.ingest"], tenant_id=_TENANT
    )
    with TestClient(app) as client:
        return client.post(
            f"/api/v1/ingest/edi{route}",
            data=data,
            files={"file": ("asn_856.edi", _two_lot_asn(), "application/edi-x12")},
        )


@pytest.mark.parametrize("route", ["", "/document"])
def test_one_reference_cannot_cover_distinct_lots(route: str, monkeypatch: pytest.MonkeyPatch, captured) -> None:
    rejection_log.reset_edi_rejections()
    claims: list[tuple] = []

    def _claim(*args, **kwargs):
        claims.append(args)
        return False, None

    monkeypatch.setattr(edi_ingestion_routes, "check_and_record_interchange", _claim)

    response = _post_two_lots(route, {"traceability_lot_code": "LOT-856-KDE", "tlc_source_reference": "PACK-0310"})

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error"] == "edi_tlc_source_reference_with_multiple_lots"
    assert captured == []
    assert claims == [], "a refused document must not reserve its ISA13"
    recorded = rejection_log.list_edi_rejections(_TENANT)
    assert [record["reason"] for record in recorded] == ["edi_tlc_source_reference_with_multiple_lots"]
    assert response.json()["detail"]["rejection_id"] == recorded[0]["rejection_id"]


@pytest.mark.parametrize("route", ["", "/document"])
def test_distinct_lots_without_a_reference_are_ingested(route: str, captured) -> None:
    response = _post_two_lots(route, {"traceability_lot_code": "LOT-856-KDE"})

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert {event.traceability_lot_code for event in events} == {"LOT-A", "LOT-B"}
    assert all(event.kdes.get("tlc_source_reference") is None for event in events)


@pytest.mark.parametrize("transaction_set", ["861", "944"])
def test_multi_lot_receipt_may_share_a_reference(transaction_set: str) -> None:
    """Receiving requires the KDE, so refusing it would leave no way in."""
    edi_ingestion_routes._reject_shared_tlc_source_for_distinct_lots(
        tlc_source_reference="PACK-0310",
        transaction_sets=[(transaction_set, {"line_items": [{"lot_number": "LOT-A"}, {"lot_number": "LOT-B"}]})],
        traceability_lot_code="LOT-FORM",
        sender_tenant_id=_TENANT,
        partner_id=None,
        source="edi_inbound",
    )


def _check_945_lines(*lines: dict) -> None:
    edi_ingestion_routes._reject_shared_tlc_source_for_distinct_lots(
        tlc_source_reference="PACK-0310",
        transaction_sets=[("945", {"line_items": list(lines)})],
        traceability_lot_code="LOT-FORM",
        sender_tenant_id=_TENANT,
        partner_id=None,
        source="edi_inbound",
    )


def test_one_short_lot_on_two_gtins_is_two_tlcs() -> None:
    with pytest.raises(HTTPException) as refused:
        _check_945_lines(
            {"lot_number": "A1", "gtin": "00012345678901"},
            {"lot_number": "A1", "gtin": "00012345678902"},
        )

    assert refused.value.detail["error"] == "edi_tlc_source_reference_with_multiple_lots"


def test_one_short_lot_on_one_gtin_is_one_tlc() -> None:
    _check_945_lines(
        {"lot_number": "A1", "gtin": "00012345678901"},
        {"lot_number": "A1", "gtin": "00012345678901"},
    )


@pytest.mark.parametrize(
    ("parties", "expected_name", "expected_gln"),
    [
        # An invalid supplier identifier must not let a later shipper's GLN
        # attach to the supplier's name.
        (("N1*SU*Fresh Supply Co*92*WAREHOUSE-1", "N1*SH*Other Shipper*92*0614141000005"), "Fresh Supply Co", None),
        (("N1*SU**92*0614141000005", "N1*SH*Other Shipper*92*6141410000014"), "Other Shipper", "6141410000014"),
    ],
)
def test_861_fallback_party_keeps_name_and_gln_together(parties, expected_name, expected_gln):
    extracted = _extract_861_fields(_parse_x12_segments(_receiving_advice_861(*parties).decode()))
    assert (extracted["ship_from_name"], extracted["ship_from_gln"]) == (expected_name, expected_gln)


def test_861_receiving_location_keeps_name_and_gln_together():
    body = _receiving_advice_861(
        _SHIP_FROM,
        ship_to=("N1*ST*Metro Distribution Center*92*DOCK-7", "N1*BT*Billing Office*92*0614141000005"),
    ).decode()
    extracted = _extract_861_fields(_parse_x12_segments(body))
    assert (extracted["receiving_location_name"], extracted["receiving_location_gln"]) == (
        "Metro Distribution Center",
        None,
    )


@pytest.mark.parametrize("identifier", ["WAREHOUSE-1", "6141410000015"])
def test_861_non_gln_ship_from_identifier_is_kept_as_source_text(identifier: str, captured) -> None:
    """A partner's own ship-from ID still names the source; it is just not a GLN."""
    response = _post(
        "/document",
        {"traceability_lot_code": "LOT-861-KDE", "tlc_source_reference": "PACK-0311"},
        _receiving_advice_861(f"N1*SF**92*{identifier}"),
    )

    assert response.status_code == 201, response.text
    events = [event for payload in captured for event in payload.events]
    assert events
    for event in events:
        assert event.kdes["immediate_previous_source"] == identifier
        assert event.kdes.get("ship_from_gln") is None
        assert _validate_event_kdes(event) == []


def test_861_identifier_only_party_never_outranks_a_named_one() -> None:
    parties = ("N1*SF**92*WAREHOUSE-1", _SUPPLIER)
    extracted = _extract_861_fields(_parse_x12_segments(_receiving_advice_861(*parties).decode()))
    assert (extracted["ship_from_name"], extracted["ship_from_gln"], extracted["ship_from_identifier"]) == (
        "Fresh Supply Co",
        "0614141000005",
        "0614141000005",
    )
    assert not any(key.startswith("_") for key in extracted)


@pytest.mark.parametrize(
    ("qualifier", "expected_gln"),
    [("92", "6141410000014"), ("UL", "6141410000014"), ("1", None), ("ZZ", None), ("", None)],
)
def test_861_gln_needs_a_gln_qualifier(qualifier: str, expected_gln: str | None) -> None:
    """A check-digit-valid number is a GLN only under N103 UL or 92."""
    extracted = _extract_861_fields(
        _parse_x12_segments(_receiving_advice_861(f"N1*SF*Valley Fresh Farms*{qualifier}*6141410000014").decode())
    )
    assert extracted["ship_from_gln"] == expected_gln
    assert extracted["ship_from_identifier"] == "6141410000014"
