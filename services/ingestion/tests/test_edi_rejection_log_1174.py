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
from datetime import datetime, timedelta, timezone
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


def _rejected_field(line: str) -> str:
    """The value logged for rejected_date. Digit checks look only here: the
    random rejection id earlier on the line can contain any digits."""
    return line.split(" rejected_date=", 1)[1]


def _days_ahead(days: int) -> datetime:
    """A UTC time on a whole minute, as the date parser produces."""
    return datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=days)


def _log_future_date_rejection(caplog, *, raw, timestamp, raw_time=None, reason="edi_date_in_future") -> str:
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code="tlc-y",
            errors=[{"msg": "e", "input": raw}],
            reason=reason,
            rejected_date=raw,
            rejected_time=raw_time,
            rejected_timestamp=timestamp,
        )
    (line,) = _rejection_log_lines(caplog)
    return line


def test_warning_carries_reason_and_rejected_date_only(caplog: pytest.LogCaptureFixture) -> None:
    """#3623: the reason and the parser's reading of a future date are logged;
    the raw value and payload values are not."""
    import logging as _logging

    refused_at = _days_ahead(5)
    raw = refused_at.strftime("%Y%m%d")
    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record = record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code="tlc-y",
            errors=[{"loc": ["ship_date_raw"], "msg": "date is in the future", "input": raw}],
            extracted={"ship_date_raw": raw, "ship_from_name": "Secret Farm LLC"},
            reason="edi_date_in_future",
            rejected_date=raw,
            rejected_timestamp=refused_at.isoformat(),
        )
    (line,) = _rejection_log_lines(caplog)
    assert "reason=edi_date_in_future" in line
    assert _rejected_field(line) == repr(refused_at.isoformat())
    assert "Secret Farm LLC" not in line
    assert "date is in the future" not in line
    assert record["errors"][0]["input"] == raw


@pytest.mark.parametrize("days,shown", [(365, True), (367, False), (800, False)])
def test_warning_shows_a_future_date_only_up_to_366_days_ahead(caplog, days: int, shown: bool) -> None:
    """A "date" further out is more likely a misplaced number, such as an
    8-digit phone number that happens to read as CCYYMMDD."""
    refused_at = _days_ahead(days)
    raw = refused_at.strftime("%Y%m%d")
    line = _log_future_date_rejection(caplog, raw=raw, timestamp=refused_at.isoformat())
    if shown:
        assert _rejected_field(line) == repr(refused_at.isoformat())
    else:
        assert _rejected_field(line) == "'<masked len=8>'"
        assert str(refused_at.year) not in _rejected_field(line)


def _x12(days: int = 5) -> str:
    return _days_ahead(days).strftime("%Y%m%d")


@pytest.mark.parametrize(
    "raw,raw_time",
    [
        (_x12(), None),
        (_x12(), ""),
        (_days_ahead(5).strftime("%y%m%d"), None),
        (_x12(), "1415"),
        (_x12(), "141500"),
        (_x12(), "1415001"),
        (_x12(), "14150012"),
    ],
)
def test_warning_shows_a_future_date_sent_in_x12_digits(caplog, raw: str, raw_time: str | None) -> None:
    """A 6- or 8-digit date with no time, or with a 4-, 6-, 7- or 8-digit time,
    is X12 and is logged as the parser read it."""
    refused_at = _days_ahead(5)
    line = _log_future_date_rejection(caplog, raw=raw, timestamp=refused_at.isoformat(), raw_time=raw_time)
    assert _rejected_field(line) == repr(refused_at.isoformat())


@pytest.mark.parametrize(
    "raw,raw_time",
    [
        # The parser drops non-digits, so each of these reads as a future date.
        (f"jane{_x12()}@example.com", None),
        (f"{_x12()[:4]} {_x12()[4:]}", None),
        (f"{_x12()[:4]}-{_x12()[4:6]}-{_x12()[6:]}", None),
        ("".join(chr(0x0660 + int(d)) for d in _x12()), None),
        (f" {_x12()}", None),
        # The parser takes the first four digits of any time as HHMM.
        (_x12(), "+1 (415) 555-0123"),
        (_x12(), "bob1234@example.com"),
        (_x12(), "14:15"),
        (_x12(), "12"),
        # An X12 time is HHMM, HHMMSS, HHMMSSD or HHMMSSDD, never 5 digits.
        (_x12(), "12345"),
    ],
)
def test_warning_masks_a_future_date_not_sent_in_x12_digits(caplog, raw: str, raw_time: str | None) -> None:
    """Digits pulled out of other text are partner input, not a date."""
    refused_at = _days_ahead(5)
    line = _log_future_date_rejection(caplog, raw=raw, timestamp=refused_at.isoformat(), raw_time=raw_time)
    assert _rejected_field(line) == repr(f"<masked len={len(raw)}>")
    assert refused_at.strftime("%Y-%m-%d") not in line


@pytest.mark.parametrize(
    "timestamp",
    [
        "20261216",
        "2026-12-16T12:00:00",
        "not a timestamp",
        "Jane Doe",
        # On the window's terms but not what the parser produces:
        (_days_ahead(5) + timedelta(seconds=30)).isoformat(),
        _days_ahead(5).astimezone(timezone(timedelta(hours=5))).isoformat(),
        _days_ahead(-5).isoformat(),
    ],
)
def test_warning_shows_only_a_future_utc_timestamp_on_a_whole_minute(caplog, timestamp: str) -> None:
    """Anything passed as the timestamp that the parser could not have produced
    for a future date is treated like raw input: masked."""
    line = _log_future_date_rejection(caplog, raw=_x12(), timestamp=timestamp)
    assert _rejected_field(line) == "'<masked len=8>'"


def test_warning_shows_the_timestamp_only_for_a_future_date_rejection(caplog) -> None:
    refused_at = _days_ahead(5)
    line = _log_future_date_rejection(caplog, raw=_x12(), timestamp=refused_at.isoformat(), reason="invalid_edi_date")
    assert _rejected_field(line) == "'<masked len=8>'"


def test_warning_bounds_and_escapes_the_rejected_date(caplog: pytest.LogCaptureFixture) -> None:
    """The value is partner input: no newline reaches the log, and only its length is shown."""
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
    assert "forged_line" not in line
    assert f"rejected_date='<masked len={len('2026') + 1 + len('forged_line=1') + 500}>'" in line


@pytest.mark.parametrize(
    "refused",
    [
        "alice@example.com",
        "Jane Doe",
        "2026-12-31",
        "٢٠٢٦١٢٣١",
        "123456789",
        "5551212",
        "12345",
        # Digit strings of date and time lengths: an 8-digit phone number and
        # a 4-digit PIN have these shapes, so they are masked too.
        "91234567",
        "20261231",
        "261231",
        "9999",
    ],
)
def test_warning_masks_every_refused_raw_value(caplog: pytest.LogCaptureFixture, refused: str) -> None:
    """The refused value is partner input and may be personal data: the log
    shows only its length."""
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
    assert refused not in _rejected_field(line)
    assert f"rejected_date='<masked len={len(refused)}>'" in line
    # The stored record keeps the original for review.
    assert record["errors"][0]["input"] == refused
    assert record["extracted"]["ship_date_raw"] == refused


def test_warning_escapes_the_lot_code_and_partner(caplog: pytest.LogCaptureFixture) -> None:
    """The lot code is a form field and the partner a header: a line break in
    either cannot start a forged rejection line."""
    import logging as _logging

    forged = "LOT-1\nedi_fsma_rejection_recorded tenant=victim"
    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record = record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code=forged,
            errors=[{"msg": "e"}],
            partner_id="partner\r\nx",
            reason="edi_date_in_future",
        )
    (line,) = _rejection_log_lines(caplog)
    rendered = _logging.Formatter("%(message)s").format(caplog.records[-1])
    assert "\n" not in rendered and "\r" not in rendered
    assert f"tlc={forged!r}" in line
    assert "partner='partner\\r\\nx'" in line
    # The stored record keeps the values as received.
    assert record["traceability_lot_code"] == forged


def test_warning_bounds_a_long_lot_code_and_partner(caplog: pytest.LogCaptureFixture) -> None:
    """repr() writes a control character as up to four characters, so a long
    value is cut to 64 characters, with its length noted; the record keeps it."""
    import logging as _logging

    lot_code = "\x01" * 100_000
    partner = "p" * 1_000
    with caplog.at_level(_logging.WARNING, logger="edi-ingestion"):
        record = record_edi_rejection(
            tenant_id=TENANT,
            transaction_set="856",
            traceability_lot_code=lot_code,
            errors=[{"msg": "e"}],
            partner_id=partner,
            reason="invalid_edi_date",
            rejected_date="x",
        )
    (line,) = _rejection_log_lines(caplog)
    assert len(line) < 600
    assert f"tlc={lot_code[:64]!r}...(len=100000) " in line
    assert f"partner={partner[:64]!r}...(len=1000) " in line
    assert record["traceability_lot_code"] == lot_code
    assert record["partner_id"] == partner


def test_document_scoped_rejection_has_null_tlc(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """#3623: the recorder passes a None TLC through to the durable writer,
    the ring buffer and the log. The route-level tests check which rejections
    pass None; test_edi_refused_correction_pg checks the stored row."""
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
