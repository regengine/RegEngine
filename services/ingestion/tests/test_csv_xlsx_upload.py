"""POST /api/v1/ingest/csv accepts Excel .xlsx workbooks.

The workbook is converted to CSV text and then goes through the same
parse_csv_rows / ingest_events path as a CSV upload, so the same rows must
produce the same events either way.
"""

from __future__ import annotations

import csv
import io
import sys
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

_ingestion_dir = Path(__file__).resolve().parent.parent
if str(_ingestion_dir) not in sys.path:
    sys.path.insert(0, str(_ingestion_dir))
_services_dir = _ingestion_dir.parent
if str(_services_dir) not in sys.path:
    sys.path.insert(0, str(_services_dir))

import pytest
from app import csv_templates as ct
from app.authz import IngestionPrincipal, get_ingestion_principal
from app.csv_templates import MAX_CSV_ROWS, router
from app.shared import xlsx_rows
from app.shared.csv_safety import sanitize_cell
from app.shared.xlsx_rows import XLSX_CONTENT_TYPE, cell_to_text
from app.webhook_compat import _verify_api_key
from app.webhook_models import EventResult, IngestResponse
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook

HEADER = [
    "cte_type",
    "traceability_lot_code",
    "product_description",
    "quantity",
    "unit_of_measure",
    "harvest_date",
    "location_name",
    "reference_document",
]
CSV_ROWS = [
    ["harvesting", "TLC-1", "Kale", "10", "lbs", "2026-04-17", "Farm A", "REF-1"],
    ["harvesting", "TLC-2", "Romaine", "12.5", "kg", "2026-04-18", "Farm B", "REF-2"],
    ["harvesting", "", "Kale", "10", "lbs", "2026-04-17", "Farm A", "REF-3"],  # no lot code: rejected
]
# The same rows with native Excel types: numbers and real date cells.
XLSX_ROWS = [
    ["harvesting", "TLC-1", "Kale", 10, "lbs", datetime(2026, 4, 17), "Farm A", "REF-1"],
    ["harvesting", "TLC-2", "Romaine", 12.5, "kg", date(2026, 4, 18), "Farm B", "REF-2"],
    ["harvesting", None, "Kale", 10.0, "lbs", datetime(2026, 4, 17), "Farm A", "REF-3"],
]
XLSX_NAME = "log.xlsx"
TENANT = "11111111-1111-1111-1111-111111111111"


def _csv_bytes(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return buf.getvalue().encode()


def _xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def captured(monkeypatch) -> dict:
    seen: dict = {}

    async def _fake(payload, **kwargs):
        seen["payload"] = payload
        seen["kwargs"] = kwargs
        return IngestResponse(
            accepted=len(payload.events),
            rejected=0,
            total=len(payload.events),
            events=[
                EventResult(traceability_lot_code=e.traceability_lot_code, cte_type=e.cte_type.value, status="accepted")
                for e in payload.events
            ],
            ingestion_run_id="run-1",
        )

    monkeypatch.setattr(ct, "ingest_events", _fake)
    return seen


@pytest.fixture
def rejection_audit(monkeypatch):
    from shared.rules import rejection_audit as audit

    recorded = MagicMock()
    monkeypatch.setattr(audit, "record_rejection", recorded)
    return recorded


@pytest.fixture
def client(rejection_audit) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_verify_api_key] = lambda: None
    app.dependency_overrides[get_ingestion_principal] = lambda: IngestionPrincipal(
        key_id="key-1", scopes=["*"], tenant_id=TENANT
    )
    return TestClient(app)


def _post(client: TestClient, name: str, body: bytes, content_type: str, **data: str):
    return client.post("/api/v1/ingest/csv", files={"file": (name, body, content_type)}, data=data)


def _events(captured: dict) -> list[dict]:
    return [e.model_dump() for e in captured["payload"].events]


class TestXlsxMatchesCsv:
    def test_same_rows_same_events_and_counts(self, client, captured):
        csv_resp = _post(client, "log.csv", _csv_bytes(CSV_ROWS), "text/csv")
        assert csv_resp.status_code == 200, csv_resp.text
        csv_events = _events(captured)
        csv_receipt = captured["kwargs"]["source_file"]

        body = _xlsx_bytes({"Log": [HEADER, *XLSX_ROWS]})
        xlsx_resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert xlsx_resp.status_code == 200, xlsx_resp.text
        xlsx_receipt = captured["kwargs"]["source_file"]

        assert _events(captured) == csv_events
        for key in ("accepted", "rejected", "total"):
            assert xlsx_resp.json()[key] == csv_resp.json()[key]
        assert xlsx_resp.json()["accepted"] == 2 and xlsx_resp.json()["rejected"] == 1
        assert xlsx_receipt.record_count == csv_receipt.record_count == 3
        assert len(xlsx_receipt.parse_errors) == 1
        # The receipt keeps the original workbook bytes, and the run records the format.
        assert xlsx_receipt.raw_bytes == body
        assert xlsx_receipt.filename == XLSX_NAME
        assert captured["payload"].source == "xlsx_upload"

    def test_detected_by_content_type_without_xlsx_name(self, client, captured):
        body = _xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]})
        resp = _post(client, "upload", body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text
        assert resp.json()["accepted"] == 1

    def test_explicit_source_is_kept(self, client, captured):
        body = _xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE, source="erp_export")
        assert resp.status_code == 200, resp.text
        assert captured["payload"].source == "erp_export"

    def test_empty_rows_skipped_and_header_is_first_non_empty_row(self, client, captured):
        body = _xlsx_bytes({"Log": [[], [None, None], HEADER, [], XLSX_ROWS[0], [None] * 8, XLSX_ROWS[1]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text
        assert resp.json()["accepted"] == 2 and resp.json()["rejected"] == 0


class TestCellConversion:
    @pytest.mark.parametrize("value", [datetime(2026, 4, 17, 1), datetime(2026, 4, 17, 1, 2, 3), time(1)])
    def test_native_fractional_date_time_serials_are_not_numeric_identifiers(self, value):
        body = _xlsx_bytes({"Log": [["timestamp"], [value]]})
        text, warnings = xlsx_rows.xlsx_to_csv_text(body, max_data_rows=1)
        assert list(csv.reader(io.StringIO(text))) == [["timestamp"], [value.isoformat()]]
        assert warnings == []

    def test_dates_iso_and_whole_numbers_plain(self, client, captured):
        body = _xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text
        (event,) = captured["payload"].events
        assert event.kdes["harvest_date"] == "2026-04-17"
        assert event.quantity == 10

    def test_cell_to_text(self):
        assert cell_to_text(datetime(2026, 4, 17)) == "2026-04-17"
        assert cell_to_text(datetime(2026, 4, 17, 8, 30)) == "2026-04-17T08:30:00"
        assert cell_to_text(date(2026, 4, 17)) == "2026-04-17"
        assert cell_to_text(10) == "10"
        assert cell_to_text(10.0) == "10"
        assert cell_to_text(12.5) == "12.5"
        assert cell_to_text(None) == ""
        assert cell_to_text(True) == "TRUE"


class TestSheetSelection:
    def test_multiple_sheets_require_explicit_selection(self, client, captured):
        body = _xlsx_bytes({"First": [HEADER, XLSX_ROWS[0]], "Second": [HEADER, XLSX_ROWS[1]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "multiple worksheets" in resp.json()["detail"]
        assert "payload" not in captured

    def test_sheet_name_selects_second_sheet(self, client, captured):
        body = _xlsx_bytes({"Notes": [["just", "notes"]], "Log": [HEADER, XLSX_ROWS[0], XLSX_ROWS[1]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE, sheet_name="Log")
        assert resp.status_code == 200, resp.text
        assert [e.traceability_lot_code for e in captured["payload"].events] == ["TLC-1", "TLC-2"]

    def test_unknown_sheet_name_returns_400(self, client, captured):
        body = _xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE, sheet_name="Missing")
        assert resp.status_code == 400
        assert "Missing" in resp.json()["detail"] and "Log" in resp.json()["detail"]
        assert "payload" not in captured


class TestRejectedFiles:
    @pytest.mark.parametrize(
        ("name", "content_type"),
        [
            ("log.xls", "application/vnd.ms-excel"),
            ("log.xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12"),
            ("upload", "application/vnd.ms-excel.sheet.macroEnabled.12"),
        ],
    )
    def test_legacy_and_macro_excel_return_415(self, client, captured, name, content_type):
        resp = _post(client, name, b"\xd0\xcf\x11\xe0 not really excel", content_type)
        assert resp.status_code == 415
        assert ".xlsx" in resp.json()["detail"] and "CSV" in resp.json()["detail"]
        assert "payload" not in captured

    def test_xlsx_name_but_not_zip_returns_400(self, client, captured):
        resp = _post(client, XLSX_NAME, _csv_bytes(CSV_ROWS), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "not a valid .xlsx workbook" in resp.json()["detail"]
        assert "payload" not in captured

    def test_zip_that_is_not_a_workbook_returns_400(self, client, captured):
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("hello.txt", "hi")
        resp = _post(client, XLSX_NAME, buf.getvalue(), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "not a valid .xlsx workbook" in resp.json()["detail"]

    def test_macro_workbook_renamed_to_xlsx_returns_415(self, client, captured):
        import zipfile

        src = zipfile.ZipFile(io.BytesIO(_xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]})))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for info in src.infolist():
                zf.writestr(info, src.read(info))
            zf.writestr("xl/vbaProject.bin", b"macro")
        resp = _post(client, XLSX_NAME, buf.getvalue(), XLSX_CONTENT_TYPE)
        assert resp.status_code == 415

    @pytest.mark.parametrize("count,status", [(MAX_CSV_ROWS, 200), (MAX_CSV_ROWS + 1, 413), (MAX_CSV_ROWS + 100, 413)])
    def test_row_cap_applies(self, client, captured, count, status):
        rows = [[*XLSX_ROWS[0][:1], f"TLC-{i}", *XLSX_ROWS[0][2:]] for i in range(count)]
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, *rows]}), XLSX_CONTENT_TYPE)
        assert resp.status_code == status, resp.text
        if status == 200:
            assert len(captured["payload"].events) == count
            assert resp.json()["total"] == count
        else:
            assert f"maximum row limit of {MAX_CSV_ROWS}" in resp.json()["detail"]
            assert "payload" not in captured


class TestFormulaSafety:
    PAYLOAD = '=HYPERLINK("http://evil.example","click")'

    def test_standalone_conversion_never_attributes_ambient_tenant(self, rejection_audit):
        from fastapi import HTTPException
        from shared.tenant_context import tenant_scope

        with tenant_scope("22222222-2222-2222-2222-222222222222"):
            with pytest.raises(HTTPException) as error:
                xlsx_rows.xlsx_to_csv_text(_xlsx_bytes({"Log": [["=1+1"]]}), max_data_rows=1)
        assert error.value.status_code == 400
        rejection_audit.assert_not_called()

    def test_explicit_formula_context_does_not_use_another_ambient_tenant(self, rejection_audit):
        from fastapi import HTTPException
        from shared.tenant_context import get_rls_tenant_id, tenant_scope

        def record(**kwargs):
            assert kwargs["tenant_id"] == get_rls_tenant_id() == TENANT

        rejection_audit.side_effect = record
        other_tenant = "22222222-2222-2222-2222-222222222222"
        with tenant_scope(other_tenant):
            with pytest.raises(HTTPException) as error:
                xlsx_rows.xlsx_to_csv_text(
                    _xlsx_bytes({"Log": [["=1+1"]]}), max_data_rows=1,
                    rejection_context=xlsx_rows.XlsxRejectionContext(tenant_id=TENANT, source="xlsx_upload"),
                )
            assert get_rls_tenant_id() == other_tenant
        assert error.value.status_code == 400
        rejection_audit.assert_called_once()

    @pytest.mark.parametrize("tenant,source", [("", "xlsx_upload"), (TENANT, "untrusted_source")])
    def test_unattributable_explicit_context_fails_closed(self, rejection_audit, tenant, source):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            xlsx_rows.xlsx_to_csv_text(
                _xlsx_bytes({"Log": [["=1+1"]]}), max_data_rows=1,
                rejection_context=xlsx_rows.XlsxRejectionContext(tenant_id=tenant, source=source),
            )
        assert error.value.status_code == 503
        rejection_audit.assert_not_called()

    def test_uncached_formula_audit_is_bound_to_principal_and_static_source(
        self, client, captured, rejection_audit,
    ):
        import hashlib

        row = list(XLSX_ROWS[0])
        row[7] = self.PAYLOAD
        body = _xlsx_bytes({"PrivateSheet": [HEADER, row]})
        response = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE, source="untrusted_source")
        assert response.status_code == 400
        assert "payload" not in captured
        rejection_audit.assert_called_once()
        kwargs = rejection_audit.call_args.kwargs
        assert kwargs["tenant_id"] == TENANT
        assert kwargs["source"] == "xlsx_upload"
        assert kwargs["reasons"] == {
            "code": "E_XLSX_UNCACHED_FORMULA", "source_file_sha256": hashlib.sha256(body).hexdigest(),
            "sheet_index": 1, "row_index": 2, "column_index": 8,
        }
        assert all(value not in str(kwargs) for value in [self.PAYLOAD, "PrivateSheet", XLSX_NAME, "untrusted_source"])

    def test_uncached_formula_audit_failure_is_503_without_ingestion(self, client, captured, rejection_audit):
        from shared.rules.rejection_audit import RejectionAuditUnavailable

        rejection_audit.side_effect = RejectionAuditUnavailable("synthetic outage")
        row = list(XLSX_ROWS[0])
        row[7] = "=1+1"
        response = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)
        assert response.status_code == 503
        assert "payload" not in captured
        rejection_audit.assert_called_once()

    def test_unauthorized_tenant_cannot_create_formula_rejection_evidence(self, client, captured, rejection_audit):
        response = _post(
            client, XLSX_NAME, _xlsx_bytes({"Log": [["=1+1"]]}), XLSX_CONTENT_TYPE,
            tenant_id="22222222-2222-2222-2222-222222222222",
        )
        assert response.status_code == 403
        rejection_audit.assert_not_called()
        assert "payload" not in captured

    def test_formula_without_cached_value_rejects_before_persistence(self, client, captured):
        row = list(XLSX_ROWS[0])
        row[7] = "=1+1"
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)

        assert resp.status_code == 400, resp.text
        assert "Log!H2" in resp.json()["detail"] and "no cached value" in resp.json()["detail"]
        assert "payload" not in captured

    def test_plain_values_have_no_formula_warning(self, client, captured):
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, XLSX_ROWS[0]]}), XLSX_CONTENT_TYPE)

        assert resp.status_code == 200, resp.text
        assert not any("formula" in warning.lower() for warning in resp.json()["kde_warnings"])

    def test_formula_with_cached_value_has_no_formula_warning(self, client, captured):
        row = list(XLSX_ROWS[0])
        row[7] = "=1+1"
        body = _xlsx_bytes({"Log": [HEADER, row]})
        cached = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(body)) as source, zipfile.ZipFile(cached, "w") as output:
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    formula_cell = b'<c r="H2"><f>1+1</f><v></v></c>'
                    assert data.count(formula_cell) == 1
                    data = data.replace(formula_cell, b'<c r="H2"><f>1+1</f><v>2</v></c>')
                output.writestr(item, data)

        resp = _post(client, XLSX_NAME, cached.getvalue(), XLSX_CONTENT_TYPE)

        assert resp.status_code == 200, resp.text
        assert not any("formula" in warning.lower() for warning in resp.json()["kde_warnings"])
        assert captured["payload"].events[0].kdes["reference_document"] == "2"

    def test_required_formula_without_cache_is_reported_on_invalid_rows(self, client, captured):
        row = list(XLSX_ROWS[0])
        row[3] = "=5*2"
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "Log!D2" in detail and "no cached value" in detail
        assert "payload" not in captured

    def test_formula_only_sheet_reports_warning_without_data_rows(self, client, captured):
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [["=1+1"]]}), XLSX_CONTENT_TYPE)

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "Log!A1" in detail and "no cached value" in detail
        assert "payload" not in captured

    def test_many_uncached_formulas_reject_without_listing_cell_values(self, client, captured):
        header = [*HEADER, *(f"extra_{index}" for index in range(22))]
        row = [*XLSX_ROWS[0], *(["=1+1"] * 22)]
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [header, row]}), XLSX_CONTENT_TYPE)

        assert resp.status_code == 400, resp.text
        assert "Log!I2" in resp.json()["detail"]
        assert "=1+1" not in resp.text
        assert "payload" not in captured

    def test_formula_on_unselected_sheet_does_not_warn(self, client, captured):
        other_row = list(XLSX_ROWS[0])
        other_row[7] = "=1+1"
        body = _xlsx_bytes({"Other": [HEADER, other_row], "Log": [HEADER, XLSX_ROWS[0]]})
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE, sheet_name="Log")

        assert resp.status_code == 200, resp.text
        assert not any("formula" in warning.lower() for warning in resp.json()["kde_warnings"])

    def test_formula_text_matches_csv_and_is_neutralized(self, client, captured):
        csv_row = ["harvesting", "TLC-1", self.PAYLOAD, "10", "lbs", "2026-04-17", "Farm A", "REF-1"]
        assert _post(client, "log.csv", _csv_bytes([csv_row]), "text/csv").status_code == 200
        csv_events = _events(captured)

        wb = Workbook()
        ws = wb.active
        ws.append(HEADER)
        ws.append(XLSX_ROWS[0])
        cell = ws.cell(row=2, column=3)
        cell.value = self.PAYLOAD
        cell.data_type = "s"  # text that looks like a formula, as Excel stores '=...
        buf = io.BytesIO()
        wb.save(buf)
        resp = _post(client, XLSX_NAME, buf.getvalue(), XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text

        assert _events(captured) == csv_events
        assert not any("formula" in warning.lower() for warning in resp.json()["kde_warnings"])
        value = captured["payload"].events[0].product_description
        assert value == self.PAYLOAD
        assert sanitize_cell(value).startswith("'=")

    def test_live_formula_is_never_carried_as_text(self, client, captured):
        row = list(XLSX_ROWS[0])
        # A real formula cell. openpyxl saves no computed value, so data_only
        # reads it as empty; Excel would supply its last computed result.
        row[7] = self.PAYLOAD
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400, resp.text
        assert "HYPERLINK" not in resp.text
        assert "payload" not in captured


class TestFailClosedWorkbook:
    def test_sparse_data_beyond_scan_limit_rejects_even_with_understated_dimensions(self, client, captured, monkeypatch):
        monkeypatch.setattr(xlsx_rows, "_MAX_XLSX_SCAN_ROWS", 6)
        wb = Workbook()
        ws = wb.active
        ws.append(HEADER)
        ws.append(XLSX_ROWS[0])
        for column, value in enumerate(XLSX_ROWS[1], start=1):
            ws.cell(row=8, column=column, value=value)
        out = io.BytesIO()
        wb.save(out)
        body = _replace_sheet_xml(out.getvalue(), lambda text: text.replace(b'A1:H8', b'A1:H2'))
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 413
        assert "scan limit" in resp.json()["detail"]
        assert "payload" not in captured

    def test_understated_dimensions_within_limits_do_not_drop_rows(self, client, captured):
        body = _xlsx_bytes({"Log": [HEADER, *XLSX_ROWS[:2]]})
        body = _replace_sheet_xml(body, lambda text: text.replace(b'A1:H3', b'A1:H2'))
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text
        assert resp.json()["accepted"] == 2

    def test_column_after_blank_overflow_column_is_not_silently_dropped(self, client, captured):
        wb = Workbook()
        ws = wb.active
        ws.append(HEADER)
        ws.append(XLSX_ROWS[0])
        ws.cell(row=1, column=202, value="reference_document")
        ws.cell(row=2, column=202, value="OTHER-REF")
        out = io.BytesIO()
        wb.save(out)
        body = _replace_sheet_xml(out.getvalue(), lambda text: text.replace(b'A1:GT2', b'A1:H2'))
        resp = _post(client, XLSX_NAME, body, XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "200 columns" in resp.json()["detail"]
        assert "payload" not in captured

    @pytest.mark.parametrize("value,number_format", [(123, "00000"), (123, "0.00E+00"), (123, '"LOT-"0')])
    def test_formatted_numeric_identifiers_reject_instead_of_changing_lot_code(
        self, client, captured, value, number_format
    ):
        wb = Workbook()
        ws = wb.active
        ws.append(HEADER)
        ws.append(XLSX_ROWS[0])
        ws["B2"] = value
        ws["B2"].number_format = number_format
        out = io.BytesIO()
        wb.save(out)
        resp = _post(client, XLSX_NAME, out.getvalue(), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "cannot be preserved exactly" in resp.json()["detail"]
        assert "payload" not in captured

    @pytest.mark.parametrize("value", [1234567890123456, 0.1234567890123456])
    def test_ambiguous_numeric_precision_rejects(self, client, captured, value):
        row = list(XLSX_ROWS[0])
        row[1] = value
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "precision" in resp.json()["detail"]
        assert "payload" not in captured

    def test_excel_error_cell_rejects_before_persistence(self, client, captured):
        row = list(XLSX_ROWS[0])
        row[7] = "#REF!"
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)
        assert resp.status_code == 400
        assert "error cell" in resp.json()["detail"]
        assert "payload" not in captured

    def test_text_identifier_preserves_leading_zeros(self, client, captured):
        row = list(XLSX_ROWS[0])
        row[1] = "00123"
        resp = _post(client, XLSX_NAME, _xlsx_bytes({"Log": [HEADER, row]}), XLSX_CONTENT_TYPE)
        assert resp.status_code == 200, resp.text
        assert captured["payload"].events[0].traceability_lot_code == "00123"


def _replace_sheet_xml(content, transform):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(out, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = transform(data)
            target.writestr(item, data)
    return out.getvalue()


def test_csv_sent_as_ms_excel_content_type_still_reads_as_csv(client, captured):
    # Windows browsers label .csv uploads application/vnd.ms-excel.
    resp = _post(client, "log.csv", _csv_bytes(CSV_ROWS), "application/vnd.ms-excel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted"] == 2
    assert captured["payload"].source == "csv_upload"
