"""C3: ingestion FDA CSV aligned with compliance sortable KDE columns.

Synthetic fixtures only. Uses harvest CSV lot strings and asn_856 GLNs.
"""

from __future__ import annotations

import csv
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

_ingestion_dir = Path(__file__).resolve().parent.parent
if str(_ingestion_dir) not in sys.path:
    sys.path.insert(0, str(_ingestion_dir))
_services_dir = _ingestion_dir.parent
if str(_services_dir) not in sys.path:
    sys.path.insert(0, str(_services_dir))

pytest.importorskip("fastapi")

import app.epcis_export as epcis_export
from app.epcis_export import FDA_CSV_HEADER, router as epcis_export_router
from app.webhook_compat import _verify_api_key, require_tenant_context
from shared.tenant_context import TenantContext

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HARVEST_CSV = FIXTURES / "01_harvesting.csv"
ASN_EXPECTED = FIXTURES / "edi_corpus" / "asn_856.expected.json"

REQUIRED_NEW = (
    "Reference_Document",
    "TLC_Source_Reference",
    "Immediate_Previous_Source",
    "Additional_KDEs_JSON",
)


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(epcis_export_router)

    async def _tenant_ctx(request: Request) -> TenantContext:
        tenant_id = None
        if request.method in {"POST", "PUT", "PATCH"}:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if isinstance(body, dict):
                tenant_id = body.get("tenant_id")
        return TenantContext(
            tenant_id=tenant_id or str(uuid4()),
            principal_kind="test",
            principal_id=uuid4().hex,
        )

    app.dependency_overrides[_verify_api_key] = lambda: None
    app.dependency_overrides[require_tenant_context] = _tenant_ctx
    return TestClient(app)


def test_fda_header_includes_compliance_kde_columns() -> None:
    cols = FDA_CSV_HEADER.split(",")
    for name in REQUIRED_NEW:
        assert name in cols
    # SHA256 still present; new cols sit before it or adjacent
    assert "SHA256_Hash" in cols
    assert cols.index("Reference_Document") < cols.index("SHA256_Hash")


def test_fda_export_row_fills_reference_and_tlc_source(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with HARVEST_CSV.open(newline="") as fh:
        harvest = next(csv.DictReader(fh))
    asn = json.loads(ASN_EXPECTED.read_text())
    lot = harvest["traceability_lot_code"]

    def _rows(*_a, **_k):
        return [
            {
                "event_type": "shipping",
                "traceability_lot_code": lot,
                "product_description": asn["line_items"][0]["product_description"],
                "quantity": asn["line_items"][0]["quantity"],
                "unit_of_measure": asn["line_items"][0]["unit_of_measure"],
                "event_timestamp": datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc),
                "location_gln": None,
                "location_name": None,
                "ship_from": asn["ship_from_name"],
                "ship_from_gln": asn["ship_from_gln"],
                "ship_to": asn["ship_to_name"],
                "ship_to_gln": asn["ship_to_gln"],
                "carrier": "CarrierCo",
                "temperature_c": None,
                "reference_document": f"BM:{asn['reference_document_number']}",
                "tlc_source_reference": "https://id.gs1.org/414/6141410000014",
                "immediate_previous_source": "",
                "field_id": harvest.get("field_id"),
                "harvester_name": harvest.get("harvester_name"),
                "sha256_hash": "abc",
            }
        ]

    monkeypatch.setattr(epcis_export, "_load_export_rows", _rows)
    response = client.post("/api/v1/export/fda", json={"tenant_id": str(uuid4())})
    assert response.status_code == 200
    lines = [ln for ln in response.text.splitlines() if ln]
    assert lines[0] == FDA_CSV_HEADER
    reader = csv.DictReader(lines)
    row = next(reader)
    assert row["Traceability_Lot_Code"] == lot
    assert row["Reference_Document"] == "BM:BOL-9001"
    assert "414/6141410000014" in row["TLC_Source_Reference"]
    assert "FIELD-SVF-7" in row["Additional_KDEs_JSON"]
    assert row["Ship_From_GLN"] == "6141410000014"


def test_fda_empty_export_header_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(epcis_export, "_load_export_rows", lambda *_a, **_k: [])
    response = client.post("/api/v1/export/fda", json={"tenant_id": str(uuid4())})
    assert response.status_code == 200
    assert [ln for ln in response.text.splitlines() if ln] == [FDA_CSV_HEADER]

def test_fda_additional_kdes_json_csv_round_trip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Additional_KDEs_JSON with 2+ keys must stay valid JSON through CSV quoting."""
    lot = "LOT-ROM-2026-0312A"
    expected_kdes = {
        "field_id": "FIELD-SVF-7",
        "harvester_business_name": "Salinas Valley Farms LLC",
        "harvester_business_phone": "+1-831-555-0100",
        "harvester_name": "Salinas Valley Farms LLC",
    }

    def _rows(*_a, **_k):
        return [
            {
                "event_type": "harvesting",
                "traceability_lot_code": lot,
                "product_description": "Organic Romaine Hearts",
                "quantity": 5000,
                "unit_of_measure": "lbs",
                "event_timestamp": datetime(2026, 3, 12, 8, 0, tzinfo=timezone.utc),
                "location_gln": "0061414100014",
                "location_name": "Salinas Valley Farms",
                "ship_from": "Salinas Valley Farms",
                "ship_from_gln": "0061414100014",
                "ship_to": "",
                "ship_to_gln": "",
                "carrier": "",
                "temperature_c": None,
                "reference_document": "HARV-SVF-2026-0312-001",
                "tlc_source_reference": "",
                "immediate_previous_source": "",
                "field_id": expected_kdes["field_id"],
                "harvester_name": expected_kdes["harvester_name"],
                "harvester_business_name": expected_kdes["harvester_business_name"],
                "harvester_business_phone": expected_kdes["harvester_business_phone"],
                "sha256_hash": "abc",
            }
        ]

    monkeypatch.setattr(epcis_export, "_load_export_rows", _rows)
    response = client.post("/api/v1/export/fda", json={"tenant_id": str(uuid4())})
    assert response.status_code == 200

    # Write CSV body, read back with the csv module (not naive split).
    reader = csv.DictReader(response.text.splitlines())
    row = next(reader)
    cell = row["Additional_KDEs_JSON"]
    assert cell.count(",") >= 1  # multi-key JSON keeps commas
    parsed = json.loads(cell)
    assert len(parsed) >= 2
    assert parsed == expected_kdes


# Row keys that carry caller-supplied text, and the column each one is written to.
# Most are free-text key data elements, so none of them may reach a spreadsheet
# as a live formula.
_TEXT_CELLS = {
    "event_type": "CTE_Type",
    "traceability_lot_code": "Traceability_Lot_Code",
    "product_description": "Product_Description",
    "quantity": "Quantity",
    "unit_of_measure": "Unit_of_Measure",
    "ship_from": "Ship_From_Location",
    "ship_from_gln": "Ship_From_GLN",
    "ship_to": "Ship_To_Location",
    "ship_to_gln": "Ship_To_GLN",
    "carrier": "Carrier",
    "temperature_c": "Temperature_C",
    "reference_document": "Reference_Document",
    "tlc_source_reference": "TLC_Source_Reference",
    "immediate_previous_source": "Immediate_Previous_Source",
    "sha256_hash": "SHA256_Hash",
}


def _fda_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "event_type": "shipping",
        "traceability_lot_code": "LOT-1",
        "product_description": "Romaine Hearts",
        "quantity": 10,
        "unit_of_measure": "cases",
        "event_timestamp": datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc),
        "ship_from": "Packhouse",
        "ship_from_gln": "6141410000014",
        "ship_to": "Cold store",
        "ship_to_gln": "6141410000021",
        "carrier": "CarrierCo",
        "temperature_c": "4",
        "reference_document": "BOL-9001",
        "tlc_source_reference": "",
        "immediate_previous_source": "",
        "sha256_hash": "abc",
    }
    row.update(overrides)
    return row


def _render_one(row: dict[str, object]) -> dict[str, str]:
    csv_text = epcis_export._render_fda_csv([row])
    return next(csv.DictReader(io.StringIO(csv_text, newline="")))


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t"])
@pytest.mark.parametrize(("key", "column"), list(_TEXT_CELLS.items()))
def test_render_fda_csv_neutralizes_formula_prefixes_in_every_text_cell(
    key: str, column: str, prefix: str
) -> None:
    """A value that starts with a formula character is quoted with a leading
    apostrophe, in every column that carries caller-supplied text."""
    payload = f'{prefix}HYPERLINK("http://evil/","x")'
    parsed = _render_one(_fda_row(**{key: payload}))

    expected = payload.upper() if key == "event_type" else payload
    assert parsed[column] == "'" + expected


@pytest.mark.parametrize("value", ["-18", "-0.5", "+3", "1e3", ".5", "4"])
@pytest.mark.parametrize("key", ["quantity", "temperature_c"])
def test_render_fda_csv_leaves_plain_numbers_as_numbers(key: str, value: str) -> None:
    """A negative temperature is data, not a formula: it must not gain a quote."""
    parsed = _render_one(_fda_row(**{key: value}))

    assert parsed[_TEXT_CELLS[key]] == value


def test_render_fda_csv_keeps_safe_values_unchanged() -> None:
    parsed = _render_one(_fda_row())

    assert parsed["Traceability_Lot_Code"] == "LOT-1"
    assert parsed["Ship_From_GLN"] == "6141410000014"
    assert parsed["Quantity"] == "10"
    assert parsed["Event_Date"] == "2026-03-10"
