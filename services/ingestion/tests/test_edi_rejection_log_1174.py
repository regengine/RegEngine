"""Unit tests for the EDI rejection log (#1174).

Covers the mechanism that keeps FSMA-invalid EDI documents out of the
canonical ingestion stream. The route-level assertion that
``ingest_events`` is not invoked lives in
``test_edi_ingestion_api.py::test_document_ingest_strict_false_query_advisory``;
this file focuses on the storage API so route regressions can be
diagnosed against a known-good primitive.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

from app.edi_ingestion.rejection_log import (
    list_edi_rejections,
    record_edi_rejection,
    reset_edi_rejections,
)

TENANT = "00000000-0000-0000-0000-0000000000aa"
OTHER_TENANT = "00000000-0000-0000-0000-0000000000bb"


@pytest.fixture(autouse=True)
def _clean_store() -> None:
    reset_edi_rejections()
    yield
    reset_edi_rejections()


def test_record_returns_rejection_id_and_metadata() -> None:
    record = record_edi_rejection(
        tenant_id=TENANT,
        transaction_set="856",
        traceability_lot_code="not-a-gtin-tlc",
        errors=[{"loc": ["tlc"], "msg": "bad format", "type": "value_error"}],
        extracted={"sender_id": "WALMART"},
        partner_id="WALMART",
        source="edi_inbound",
    )
    assert record["rejection_id"].startswith("edi-rej-")
    assert record["tenant_id"] == TENANT
    assert record["transaction_set"] == "856"
    assert record["traceability_lot_code"] == "not-a-gtin-tlc"
    assert record["partner_id"] == "WALMART"
    assert record["reason"] == "fsma_validation_failed"
    assert len(record["errors"]) == 1


def test_rejections_are_tenant_scoped() -> None:
    record_edi_rejection(
        tenant_id=TENANT,
        transaction_set="856",
        traceability_lot_code="tlc-a",
        errors=[{"msg": "e"}],
    )
    record_edi_rejection(
        tenant_id=OTHER_TENANT,
        transaction_set="850",
        traceability_lot_code="tlc-b",
        errors=[{"msg": "e"}],
    )
    assert len(list_edi_rejections(TENANT)) == 1
    assert list_edi_rejections(TENANT)[0]["traceability_lot_code"] == "tlc-a"
    assert len(list_edi_rejections(OTHER_TENANT)) == 1
    assert list_edi_rejections(OTHER_TENANT)[0]["traceability_lot_code"] == "tlc-b"


def test_extracted_is_scrubbed_to_json_safe_values() -> None:
    """Non-serializable objects in ``extracted`` must not crash the
    rejection write — we degrade to ``str()`` so the audit record
    survives. Regression guard for forensic-snapshot reliability.
    """

    class _Weird:
        def __str__(self) -> str:
            return "weird-value"

    record = record_edi_rejection(
        tenant_id=TENANT,
        transaction_set="810",
        traceability_lot_code="tlc-x",
        errors=[{"msg": "e"}],
        extracted={"nested": {"weird": _Weird(), "ok": "str"}},
    )
    assert record["extracted"]["nested"]["weird"] == "weird-value"
    assert record["extracted"]["nested"]["ok"] == "str"


def test_structured_warning_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="861",
            traceability_lot_code="tlc-y",
            errors=[{"msg": "e"}],
        )
    assert any("edi_fsma_rejection_recorded" in rec.message for rec in caplog.records), (
        "rejection must always emit a structured warning for ops"
    )


def _rejection_log_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [rec.getMessage() for rec in caplog.records if "edi_fsma_rejection_recorded" in rec.getMessage()]


def test_warning_carries_reason_and_rejected_date_only(caplog: pytest.LogCaptureFixture) -> None:
    """#3623: the reason and the refused date are logged; payload values are not."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code="tlc-y",
            errors=[{"loc": ["ship_date_raw"], "msg": "date is in the future", "input": "20991231"}],
            extracted={"ship_date_raw": "20991231", "ship_from_name": "Secret Farm LLC"},
            reason="edi_date_in_future",
            rejected_date="20991231",
        )
    (line,) = _rejection_log_lines(caplog)
    assert "reason=edi_date_in_future" in line
    assert "rejected_date='20991231'" in line
    assert "Secret Farm LLC" not in line
    assert "date is in the future" not in line


def test_warning_bounds_and_escapes_the_rejected_date(caplog: pytest.LogCaptureFixture) -> None:
    """The date is partner input: no newline reaches the log, and it is cut short."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code="tlc-y",
            errors=[{"msg": "e"}],
            reason="invalid_edi_date",
            rejected_date="2026\nforged_line=1" + "9" * 500,
        )
    (line,) = _rejection_log_lines(caplog)
    assert "\n" not in line
    assert "9" * 40 not in line


@pytest.mark.parametrize(
    "refused",
    ["alice@example.com", "Jane Doe", "2026-12-31", "٢٠٢٦١٢٣١", "123456789", "5551212", "12345"],
)
def test_warning_masks_a_refused_value_that_is_not_a_short_digit_string(
    caplog: pytest.LogCaptureFixture, refused: str
) -> None:
    """The refused value is partner input and may be PII: only digits are logged."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record = record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code="tlc-y",
            errors=[{"loc": ["ship_date_raw"], "msg": "bad date", "input": refused}],
            extracted={"ship_date_raw": refused},
            reason="invalid_edi_date",
            rejected_date=refused,
        )
    (line,) = _rejection_log_lines(caplog)
    assert refused not in line
    assert f"rejected_date='<masked len={len(refused)}>'" in line
    # The stored record keeps the original for review.
    assert record["errors"][0]["input"] == refused
    assert record["extracted"]["ship_date_raw"] == refused


def test_document_scoped_rejection_has_null_tlc(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """#3623: a rejection with no single lot is stored with a NULL TLC."""
    import logging as _logging

    from shared import edi_rejection_audit

    written: list[dict] = []
    monkeypatch.setattr(edi_rejection_audit, "persist_edi_rejection", written.append)
    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record = record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="944",
            traceability_lot_code=None,
            errors=[{"msg": "e"}],
            reason="edi_date_in_future",
        )
    assert record["traceability_lot_code"] is None
    assert written == [record]
    assert list_edi_rejections(TENANT)[-1] is record
    (line,) = _rejection_log_lines(caplog)
    assert "tlc=None" in line
    assert "rejected_date=None" in line
