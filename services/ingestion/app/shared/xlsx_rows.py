"""Turn an uploaded Excel (.xlsx) workbook into CSV text.

``POST /api/v1/ingest/csv`` accepts .xlsx as well as CSV. The workbook is
converted here into the same CSV text a user would get from "Save as CSV",
and that text then goes through ``parse_csv_rows`` and the rest of the CSV
route unchanged, so validation, hashing and persistence stay on one path.

Cell values are kept verbatim, as they are for CSV: a value such as
``=HYPERLINK(...)`` stays plain text and is neutralized by ``sanitize_cell``
wherever the data is exported back to a spreadsheet. Formula cells are read
with ``data_only=True``, so only the value Excel last computed is used and
the formula itself is never carried over. Formula cells without a saved
computed value and other ambiguous conversions are rejected before persistence.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID

from fastapi import HTTPException

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_MACRO_CONTENT_TYPE = "application/vnd.ms-excel.sheet.macroenabled.12"
_UNSUPPORTED_EXCEL_SUFFIXES = {".xls", ".xlsm", ".xlsb", ".xltm"}
_ZIP_MAGIC = b"PK\x03\x04"

# Zip bomb guards. Rows and columns read are capped (the caller passes the
# CSV row cap), and the declared uncompressed size of the archive is capped
# before openpyxl opens it.
MAX_XLSX_COLUMNS = 200
MAX_XLSX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
# Empty rows are skipped but still cost a loop turn; a sheet whose rows sit
# far apart must not make us walk a million blank rows.
_MAX_XLSX_SCAN_ROWS = 20_000

_UNSUPPORTED_DETAIL = (
    "Legacy .xls and macro-enabled Excel files (.xlsm, .xlsb) are not supported. "
    "Save the workbook as .xlsx (Excel Workbook) or CSV UTF-8 and upload it again."
)
_INVALID_DETAIL = (
    "File is not a valid .xlsx workbook. Password-protected or renamed files cannot be read; "
    "save it as .xlsx (Excel Workbook) or CSV UTF-8 and upload it again."
)


@dataclass(frozen=True)
class XlsxRejectionContext:
    """Explicit caller-authenticated tenant and static operation, never workbook metadata."""

    tenant_id: str
    source: Literal["xlsx_upload", "xlsx_diagnostic"]


def _record_uncached_formula_rejection(
    content: bytes, context: XlsxRejectionContext, *, sheet_index: int, row_index: int, column_index: int,
) -> None:
    from shared.rules.rejection_audit import RejectionAuditUnavailable, record_rejection
    from shared.tenant_context import tenant_scope

    try:
        tenant_id = str(UUID(str(context.tenant_id)))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=503, detail="Rejection audit requires an authenticated tenant") from None
    if context.source not in {"xlsx_upload", "xlsx_diagnostic"}:
        raise HTTPException(status_code=503, detail="Rejection audit requires a recognized operation")
    try:
        with tenant_scope(tenant_id):
            record_rejection(
                tenant_id=tenant_id, rule_id=None, rule_version=None,
                source=context.source, enforcement_mode="xlsx_validation",
                reasons={
                    "code": "E_XLSX_UNCACHED_FORMULA",
                    "source_file_sha256": hashlib.sha256(content).hexdigest(),
                    "sheet_index": sheet_index, "row_index": row_index, "column_index": column_index,
                },
            )
    except RejectionAuditUnavailable:
        raise HTTPException(status_code=503, detail="Rejection audit storage is unavailable") from None


def is_xlsx_upload(filename: Optional[str], content_type: Optional[str], content: bytes = b"") -> bool:
    """True when the upload should be read as an .xlsx workbook.

    An ``.xlsx`` file name always selects the workbook path (bad bytes are
    then rejected by :func:`xlsx_to_csv_text`). The OOXML content type alone
    only does when the bytes are a ZIP, so a CSV sent with a wrong content
    type keeps its existing behavior.
    """
    if Path(filename or "").suffix.lower() == ".xlsx":
        return True
    declared = (content_type or "").split(";")[0].strip().lower()
    return declared == XLSX_CONTENT_TYPE and content.startswith(_ZIP_MAGIC)


def reject_unsupported_excel(filename: Optional[str], content_type: Optional[str]) -> None:
    """Raise 415 for legacy or macro-enabled Excel uploads.

    Detection is by file name and the macro-enabled content type only. The
    generic ``application/vnd.ms-excel`` type is not used, because Windows
    browsers send it for ordinary .csv files.
    """
    declared = (content_type or "").split(";")[0].strip().lower()
    if Path(filename or "").suffix.lower() in _UNSUPPORTED_EXCEL_SUFFIXES or declared == _MACRO_CONTENT_TYPE:
        raise HTTPException(status_code=415, detail=_UNSUPPORTED_DETAIL)


def cell_to_text(value: object) -> str:
    """Render one cell the way the CSV path would see it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if value.time() == time(0) and value.tzinfo is None:
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    return str(value)


def _validate_worksheet_bounds(
    content: bytes, worksheet_path: str, *, date_style_ids: frozenset[int] = frozenset(),
) -> None:
    """Inspect actual stored cells, not potentially understated dimensions.

    The bounded row iterator cannot detect data beyond its last column.
    Streaming the selected worksheet XML first prevents that silent loss.
    """
    from defusedxml.ElementTree import iterparse
    from openpyxl.utils.cell import column_index_from_string, coordinate_from_string

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        with archive.open(worksheet_path.lstrip("/")) as source:
            row_number = 0
            column_number = 0
            for event, element in iterparse(source, events=("start", "end")):
                tag = element.tag.rsplit("}", 1)[-1]
                if event == "start" and tag == "row":
                    row_number = int(element.attrib.get("r", row_number + 1))
                    column_number = 0
                    if row_number > _MAX_XLSX_SCAN_ROWS:
                        raise HTTPException(status_code=413, detail="Excel worksheet exceeds the safe row scan limit")
                elif event == "end" and tag == "c":
                    coordinate = element.attrib.get("r")
                    if coordinate:
                        column, stored_row = coordinate_from_string(coordinate)
                        column_number = column_index_from_string(column)
                        if stored_row > _MAX_XLSX_SCAN_ROWS:
                            raise HTTPException(status_code=413, detail="Excel worksheet exceeds the safe row scan limit")
                    else:
                        column_number += 1
                    if column_number > MAX_XLSX_COLUMNS:
                        raise HTTPException(
                            status_code=400, detail=f"Excel sheet has more than {MAX_XLSX_COLUMNS} columns"
                        )
                    # Excel guarantees only 15 significant identifier digits.
                    # Recognized date/time styles decode serial fractions to
                    # datetime/time values, not numeric identifiers.
                    if element.attrib.get("t", "n") == "n":
                        raw_value = next(
                            (child.text for child in element if child.tag.rsplit("}", 1)[-1] == "v"), None
                        )
                        if raw_value:
                            number = Decimal(raw_value)
                            is_date_serial = int(element.attrib.get("s", "0")) in date_style_ids
                            if (
                                not number.is_finite()
                                or (not is_date_serial and (
                                    len(number.as_tuple().digits) > 15 or abs(number) >= 10**15
                                ))
                            ):
                                raise HTTPException(
                                    status_code=400,
                                    detail="Excel numeric precision is ambiguous. Store identifiers as text and upload again.",
                                )
                    element.clear()
                elif event == "end" and tag == "row":
                    element.clear()


def xlsx_to_csv_text(
    content: bytes,
    *,
    sheet_name: Optional[str] = None,
    max_data_rows: int,
    reject_on_scan_limit: bool = False,
    rejection_context: Optional[XlsxRejectionContext] = None,
) -> tuple[str, list[str]]:
    """Convert a complete, unambiguous selected worksheet to CSV text.

    Multi-sheet workbooks require ``sheet_name``; without a selection, no
    worksheet may silently disappear from the import. Fully empty rows are
    skipped and the first non-empty row is the header. Data/scan/column limit
    overflow rejects the whole conversion. ``reject_on_scan_limit`` remains
    accepted for caller compatibility; incomplete scans are always rejected.
    Authenticated HTTP callers must supply ``rejection_context`` so an
    uncached-formula rejection is durably audited before returning 400.
    Standalone format conversion without a request has no tenant to attribute.
    """
    if not content.startswith(_ZIP_MAGIC):
        raise HTTPException(status_code=400, detail=_INVALID_DETAIL)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail=_INVALID_DETAIL) from exc
    names = {info.filename for info in infos}
    if "xl/vbaProject.bin" in names:
        raise HTTPException(status_code=415, detail=_UNSUPPORTED_DETAIL)
    if sum(info.file_size for info in infos) > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise HTTPException(status_code=400, detail="Excel workbook expands to too much data to read safely")

    from openpyxl import load_workbook

    workbook = None
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        formula_workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except Exception as exc:  # openpyxl raises many types for malformed packages
        if workbook is not None:
            workbook.close()
        raise HTTPException(status_code=400, detail=_INVALID_DETAIL) from exc
    try:
        if sheet_name is not None:
            if sheet_name not in workbook.sheetnames:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sheet {sheet_name!r} not found. Sheets in this workbook: {', '.join(workbook.sheetnames)}",
                )
            sheet = workbook[sheet_name]
        else:
            if len(workbook.worksheets) != 1:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Excel workbook has multiple worksheets. Select sheet_name explicitly "
                        "or upload a workbook containing only the worksheet to import."
                    ),
                )
            sheet = workbook.worksheets[0]
        formula_sheet = formula_workbook[sheet.title]
        try:
            # ReadOnlyWorksheet owns the package member path resolved from
            # workbook relationships, including custom worksheet filenames.
            _validate_worksheet_bounds(
                content, sheet._worksheet_path,
                date_style_ids=frozenset(workbook._date_formats),
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=_INVALID_DETAIL) from exc
        sheet.reset_dimensions()
        formula_sheet.reset_dimensions()

        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        emitted = 0
        try:
            rows = sheet.iter_rows(max_col=MAX_XLSX_COLUMNS + 1)
            formula_rows = formula_sheet.iter_rows(max_col=MAX_XLSX_COLUMNS + 1)
            for scanned, (row, formula_row) in enumerate(zip(rows, formula_rows), start=1):
                if scanned > _MAX_XLSX_SCAN_ROWS:
                    raise HTTPException(status_code=413, detail="Excel worksheet exceeds the safe row scan limit")
                cells = [cell_to_text(cell.value) for cell in row]
                while cells and not cells[-1].strip():
                    cells.pop()
                for column_index, (cached_cell, formula_cell) in enumerate(zip(row, formula_row), start=1):
                    location = f"{sheet.title}!{getattr(formula_cell, 'coordinate', '')}"
                    if formula_cell.data_type == "e" or cached_cell.data_type == "e":
                        raise HTTPException(
                            status_code=400, detail=f"Excel error cell at {location}. Correct the workbook and upload again."
                        )
                    if cached_cell.value is None and formula_cell.data_type == "f":
                        if rejection_context is not None:
                            _record_uncached_formula_rejection(
                                content, rejection_context,
                                sheet_index=workbook.sheetnames.index(sheet.title) + 1,
                                row_index=scanned, column_index=column_index,
                            )
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Excel formula at {location} has no cached value. "
                                "Recalculate and save the workbook, then upload again."
                            ),
                        )
                    if (
                        isinstance(cached_cell.value, (int, float))
                        and not isinstance(cached_cell.value, bool)
                        and cached_cell.number_format != "General"
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Excel formatted numeric cell at {location} cannot be preserved exactly. "
                                "Store identifiers as text or upload reviewed CSV UTF-8."
                            ),
                        )
                if not cells:
                    continue
                if len(cells) > MAX_XLSX_COLUMNS:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Excel sheet has more than {MAX_XLSX_COLUMNS} columns",
                    )
                if emitted > max_data_rows:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Excel worksheet exceeds the maximum row limit of {max_data_rows}; no rows were imported",
                    )
                writer.writerow(cells)
                emitted += 1
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=_INVALID_DETAIL) from exc
        return out.getvalue(), []
    finally:
        workbook.close()
        formula_workbook.close()
