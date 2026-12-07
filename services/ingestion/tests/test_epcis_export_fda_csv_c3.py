"""C3: ingestion FDA CSV aligned with compliance sortable KDE columns.

Synthetic fixtures only. Uses harvest CSV lot strings and asn_856 GLNs.
"""

from __future__ import annotations

import csv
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



def test_render_fda_csv_neutralizes_formula_prefixes_in_free_text() -> None:
    """Free-text cells that start with a formula character are quoted with a
    leading apostrophe; numeric and identifier cells are left as they are."""
    row = {
        "event_type": "shipping",
        "traceability_lot_code": "LOT-1",
        "product_description": '=WEBSERVICE("http://evil/")',
        "quantity": 10,
        "unit_of_measure": "cases",
        "event_timestamp": datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc),
        "ship_from": "@SUM(A1)",
        "ship_to": "+1-555-0100",
        "carrier": "-cmd",
        "temperature_c": -18,
        "sha256_hash": "abc",
    }
    parsed = next(csv.DictReader(epcis_export._render_fda_csv([row]).splitlines()))
    assert parsed["Product_Description"] == '\'=WEBSERVICE("http://evil/")'
    assert parsed["Ship_From_Location"] == "'@SUM(A1)"
    assert parsed["Ship_To_Location"] == "'+1-555-0100"
    assert parsed["Carrier"] == "'-cmd"
    assert parsed["Quantity"] == "10"
    assert parsed["Temperature_C"] == "-18"


def test_render_fda_csv_neutralizes_unit_temperature_and_identifier_cells() -> None:
    """Unit, temperature, TLC, and GLN values are stored as text (unknown
    units are accepted with a warning), so a formula-shaped value in any of
    them is neutralized. Plain numbers, including negative and decimal
    temperatures, stay unchanged."""
    base = {
        "event_type": "shipping",
        "event_timestamp": datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc),
    }
    hostile = {
        **base,
        "traceability_lot_code": "=HYPERLINK(\"http://evil/\")",
        "quantity": "+1",
        "unit_of_measure": "=1+1",
        "ship_from_gln": "@A1",
        "ship_to_gln": "-2+3",
        "temperature_c": "=cmd|' /C calc'!A0",
        "sha256_hash": "=A1",
    }
    benign = {
        **base,
        "traceability_lot_code": "LOT-1",
        "quantity": 12.5,
        "unit_of_measure": "cases",
        "ship_from_gln": "0614141000005",
        "temperature_c": "-1.5",
        "sha256_hash": "abc",
    }
    rendered = epcis_export._render_fda_csv([hostile, benign]).splitlines()
    bad, good = list(csv.DictReader(rendered))

    assert bad["Traceability_Lot_Code"] == "'=HYPERLINK(\"http://evil/\")"
    assert bad["Quantity"] == "'+1"
    assert bad["Unit_of_Measure"] == "'=1+1"
    assert bad["Ship_From_GLN"] == "'@A1"
    assert bad["Ship_To_GLN"] == "'-2+3"
    assert bad["Temperature_C"] == "'=cmd|' /C calc'!A0"
    assert bad["SHA256_Hash"] == "'=A1"

    assert good["Traceability_Lot_Code"] == "LOT-1"
    assert good["Quantity"] == "12.5"
    assert good["Unit_of_Measure"] == "cases"
    assert good["Ship_From_GLN"] == "0614141000005"
    assert good["Temperature_C"] == "-1.5"
    assert good["SHA256_Hash"] == "abc"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("-.5", "-.5"),
        ("-1.", "-1."),
        (".25", ".25"),
        ("-1.5", "-1.5"),
        ("1e3", "1e3"),
        (0, "0"),
        (0.0, "0.0"),
        (None, ""),
        ("-2+3", "'-2+3"),
        ("-", "'-"),
        ("-.", "'-."),
        ("+1", "'+1"),
    ],
)
def test_fda_numeric_cell_keeps_plain_numbers_and_neutralizes_the_rest(
    raw: object, expected: str
) -> None:
    """Plain decimals in any common shape (``-.5``, ``-1.``) and zero stay
    as written; anything that is not wholly a number is neutralized."""
    assert epcis_export._fda_numeric_cell(raw) == expected
