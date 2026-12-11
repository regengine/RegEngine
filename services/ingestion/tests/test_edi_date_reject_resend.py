"""A date-rejected EDI interchange must not burn its ISA13.

Uses the repo's synthetic fixture ``tests/fixtures/edi_corpus/asn_856.edi``.
The rejected variant only moves the BSN ship date to 5 days after now; the
corrected resend is the unmodified fixture.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

pytest.importorskip("fastapi")

import app.edi_ingestion.routes as edi_routes  # noqa: E402
from app.authz import IngestionPrincipal, get_ingestion_principal  # noqa: E402
from app.edi_ingestion import (
    dedup as dedup_mod,  # noqa: E402
    rejection_log,  # noqa: E402
    router as edi_router,  # noqa: E402
)
from app.webhook_models import EventResult, IngestResponse  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from shared import edi_rejection_audit  # noqa: E402
from shared.error_handling import install_exception_handlers  # noqa: E402
from tests.edi_documents import ship_notice  # noqa: E402

FIXTURE = service_dir / "tests" / "fixtures" / "edi_corpus" / "asn_856.edi"
FIXTURE_BSN = "BSN*00*ASN-12345*20260310*1200~"
TENANT = "00000000-0000-0000-0000-000000000123"
OTHER_TENANT = "00000000-0000-0000-0000-000000000456"
# GTIN-14 + lot suffix, the FSMA 204 TLC format strict validation accepts
# (same value test_edi_wire_format_2974_2976_2978 uses).
VALID_TLC = "00012345678901-LOT001"
ALLOWLIST_ENV = "EDI_PARTNER_ALLOWLIST_" + TENANT.upper().replace("-", "_")


class _NxStore:
    """Minimal SET NX semantics, matching how dedup uses Redis."""

    def __init__(self) -> None:
        self.keys: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        self.ttls[key] = ex
        return True

    def get(self, key):
        return self.keys.get(key)

    def eval(self, script, numkeys, key, *args):
        if self.keys.get(key) != args[0]:
            return 0
        if script == dedup_mod._RELEASE_IF_OWNER_LUA:
            del self.keys[key]
            return 1
        assert script == dedup_mod._MARK_STORED_IF_OWNER_LUA
        self.keys[key] = args[1]
        self.ttls[key] = int(args[2])
        return 1


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> _NxStore:
    fake = _NxStore()
    monkeypatch.setattr(dedup_mod, "_redis_client", lambda: fake)
    return fake


@pytest.fixture()
def ingested(monkeypatch: pytest.MonkeyPatch) -> list:
    """Stub the canonical write; capture each accepted payload."""
    calls: list = []

    async def _fake_ingest_events(payload, *, principal_tenant_id=None, x_regengine_api_key=None, **_):
        calls.append(payload)
        return IngestResponse(
            accepted=len(payload.events),
            rejected=0,
            total=len(payload.events),
            events=[
                EventResult(
                    traceability_lot_code=event.traceability_lot_code,
                    cte_type=event.cte_type.value,
                    status="accepted",
                    event_id=f"evt-{idx}",
                    sha256_hash="hash",
                    chain_hash="chain",
                )
                for idx, event in enumerate(payload.events)
            ],
        )

    monkeypatch.setattr(edi_routes, "ingest_events", _fake_ingest_events)
    return calls


def _edi_app() -> FastAPI:
    app = FastAPI()
    app.include_router(edi_router)
    app.dependency_overrides[get_ingestion_principal] = lambda: IngestionPrincipal(
        key_id="test-key", scopes=["*"], auth_mode="test"
    )
    return app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, ingested: list) -> TestClient:
    monkeypatch.delenv("EDI_REQUIRE_PARTNER_ID", raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    monkeypatch.delenv("EDI_PARTNER_ALLOWLIST", raising=False)
    rejection_log.reset_edi_rejections()
    with TestClient(_edi_app()) as test_client:
        yield test_client


@pytest.fixture()
def production_client(client: TestClient) -> TestClient:
    """The same router behind the handlers both production apps install."""
    app = _edi_app()
    install_exception_handlers(app)
    with TestClient(app) as test_client:
        yield test_client


def _future_variant() -> bytes:
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")
    return raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{future}*1200~").encode()


def _post(client: TestClient, raw: bytes, route: str, tenant: str = TENANT):
    return client.post(
        f"/api/v1/ingest/edi{route}",
        data={
            "traceability_lot_code": VALID_TLC,
            "tenant_id": tenant,
            "tlc_source_reference": "0061414100001",
        },
        files={"file": ("asn_856.edi", raw, "application/edi-x12")},
    )


@pytest.mark.parametrize("route", ["", "/document"])
def test_reject_then_corrected_resend_is_accepted(client, store, ingested, route):
    rejected = _post(client, _future_variant(), route)
    assert rejected.status_code == 400
    detail = rejected.json()["detail"]
    assert detail["error"] == "edi_date_in_future"
    assert detail["needs_review"] is True
    assert store.keys == {}, "ISA13 must not be reserved by a date rejection"

    assert ingested == []
    records = rejection_log.list_edi_rejections(TENANT)
    assert [r["rejection_id"] for r in records] == [detail["rejection_id"]]
    assert records[0]["needs_review"] is True
    assert records[0]["reason"] == "edi_date_in_future"

    resend = _post(client, FIXTURE.read_bytes(), route)
    assert resend.status_code == 201, resend.json()
    assert resend.json()["ingestion_result"]["accepted"] == 1
    assert len(ingested) == 1
    event = ingested[0].events[0]
    assert event.traceability_lot_code == VALID_TLC
    assert event.timestamp.startswith("2026-03-10")
    assert len(store.keys) == 1, "corrected resend reserves the ISA13"

    replay = _post(client, FIXTURE.read_bytes(), route)
    assert replay.status_code == 409
    assert replay.json()["detail"]["error"] == "duplicate_interchange"
    assert len(ingested) == 1


def test_missing_date_rejection_is_logged_for_review(client, store):
    raw = FIXTURE.read_text(encoding="utf-8").replace(FIXTURE_BSN, "BSN*00*ASN-12345**1200~")
    response = _post(client, raw.encode(), "/document")
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["error"] == "missing_edi_date"
    assert detail["needs_review"] is True
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["rejection_id"] == detail["rejection_id"]
    assert record["needs_review"] is True
    assert store.keys == {}


def _rejection_lines(caplog) -> list[str]:
    return [rec.getMessage() for rec in caplog.records if "edi_fsma_rejection_recorded" in rec.getMessage()]


def _rejected_field(line: str) -> str:
    """The value logged for rejected_date. Digit checks look only here: the
    random rejection id earlier on the line can contain any digits."""
    return line.split(" rejected_date=", 1)[1]


@pytest.mark.parametrize("route", ["", "/document"])
def test_date_rejection_log_names_reason_and_rejected_date(client, store, caplog, route):
    """#3623: the warning names what was refused, without the document: the
    parser's reading of the future date, not the raw element."""
    raw = _future_variant()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, raw, route)
    assert response.status_code == 400, response.json()
    timestamp = response.json()["detail"]["timestamp"]
    assert timestamp.endswith("T12:00:00+00:00")
    record = rejection_log.list_edi_rejections(TENANT)[0]
    rejected_date = record["extracted"]["ship_date_raw"]
    assert rejected_date == record["errors"][0]["input"]

    lines = _rejection_lines(caplog)
    assert len(lines) == 1
    assert "reason=edi_date_in_future" in lines[0]
    assert _rejected_field(lines[0]) == repr(timestamp)
    assert rejected_date not in _rejected_field(lines[0])
    # No party name, ASN number or raw segment from the document.
    for leaked in ("ASN-12345", "BSN*", "ISA*", str(record["extracted"].get("ship_from_name"))):
        assert leaked not in lines[0]


@pytest.mark.parametrize("route", ["", "/document"])
def test_future_date_log_shows_the_time_that_was_applied(client, store, caplog, route):
    """BSN04 is part of the refused timestamp, so the log carries it: a time
    can be what moves a date past the 24-hour window."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")
    document = raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{future}*2359~").encode()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, document, route)
    assert response.status_code == 400, response.json()
    detail = response.json()["detail"]
    assert detail["error"] == "edi_date_in_future"
    assert detail["timestamp"] == f"{future[:4]}-{future[4:6]}-{future[6:]}T23:59:00+00:00"
    (line,) = _rejection_lines(caplog)
    assert _rejected_field(line) == repr(detail["timestamp"])


@pytest.mark.parametrize("route", ["", "/document"])
def test_time_rejection_is_stored_under_the_time_and_masked_in_the_log(client, store, caplog, route):
    """A bad ship time is the refused value. The stored error names the time
    element, and the log shows neither the time nor the accepted date."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    document = raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{today}*9999~").encode()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, document, route)
    assert response.status_code == 400, response.json()
    assert response.json()["detail"]["error"] == "invalid_edi_time"
    record = rejection_log.list_edi_rejections(TENANT)[0]
    (error,) = record["errors"]
    assert (error["loc"], error["input"]) == (["ship_time_raw"], "9999")

    lines = _rejection_lines(caplog)
    assert len(lines) == 1
    assert "reason=invalid_edi_time" in lines[0]
    assert _rejected_field(lines[0]) == "'<masked len=4>'"
    assert today not in lines[0]


@pytest.mark.parametrize("route", ["", "/document"])
@pytest.mark.parametrize(
    "refused,error",
    [
        # An 8-digit phone number in BSN03 is not a calendar date.
        ("91234567", "invalid_edi_date"),
        # This one reads as a calendar date, but more than a year ahead.
        ("40011205", "edi_date_in_future"),
    ],
)
def test_date_rejection_log_masks_digits_that_are_not_a_plausible_date(client, store, caplog, route, refused, error):
    """Digit strings with a date's shape are masked unless the parser read them
    as a date at most a year ahead; the stored record keeps them."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    document = raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{refused}*1200~").encode()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, document, route)
    assert response.status_code == 400, response.json()
    assert response.json()["detail"]["error"] == error
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["errors"][0]["input"] == refused

    (line,) = _rejection_lines(caplog)
    assert f"reason={error}" in line
    assert _rejected_field(line) == "'<masked len=8>'"


def _future_bsn_values() -> list[tuple[str, str]]:
    future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")
    return [
        # The parser drops non-digits, so each date reads as a future date.
        (f"{future[:4]}-{future[4:6]}-{future[6:]}", "1200"),
        (f"jane{future}@example.com", "1200"),
        (f"{future[:4]} {future[4:]}", "1200"),
        # The parser takes the first four digits of any time as HHMM (14:15).
        (future, "+1 (415) 555-0123"),
    ]


@pytest.mark.parametrize("route", ["", "/document"])
@pytest.mark.parametrize("bsn03,bsn04", _future_bsn_values())
def test_future_date_log_masks_digits_pulled_out_of_other_text(client, store, caplog, route, bsn03, bsn04):
    """A future date or time the partner did not send as X12 digits is masked:
    its digits may come from an email address or a phone number."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    document = raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{bsn03}*{bsn04}~").encode()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, document, route)
    assert response.status_code == 400, response.json()
    detail = response.json()["detail"]
    assert detail["error"] == "edi_date_in_future"
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["errors"][0]["input"] == bsn03
    assert record["extracted"]["ship_time_raw"] == bsn04

    (line,) = _rejection_lines(caplog)
    assert _rejected_field(line) == repr(f"<masked len={len(bsn03)}>")
    assert detail["timestamp"] not in line


@pytest.mark.parametrize("route", ["", "/document"])
def test_date_rejection_log_masks_a_refused_value_that_is_not_digits(client, store, caplog, route):
    """A ship date element holding an email is refused and stored, but not logged."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert FIXTURE_BSN in raw
    refused = "alice@example.com"
    document = raw.replace(FIXTURE_BSN, f"BSN*00*ASN-12345*{refused}*1200~").encode()
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = _post(client, document, route)
    assert response.status_code == 400, response.json()
    assert response.json()["detail"]["error"] == "invalid_edi_date"
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["errors"][0]["input"] == refused

    lines = _rejection_lines(caplog)
    assert len(lines) == 1
    assert "reason=invalid_edi_date" in lines[0]
    assert refused not in lines[0]
    assert f"rejected_date='<masked len={len(refused)}>'" in lines[0]


def test_strict_validation_log_lines_escape_the_form_lot_code(client, store, caplog):
    """A strict FSMA validation rejection on /document logs the form lot code
    twice (edi_fsma_validation_rejected, then the rejection line). A line
    break in it must not start a forged line in either."""
    forged = f"{VALID_TLC}\nedi_fsma_rejection_recorded rejection_id=edi-rej-forged tenant=victim"
    # A 2-character line lot fails FSMAEvent validation.
    document = ship_notice([("ROMAINE-12CT", "200", "AB")])
    with caplog.at_level(logging.WARNING, logger="edi-ingestion"):
        response = client.post(
            "/api/v1/ingest/edi/document",
            data={"traceability_lot_code": forged, "tenant_id": TENANT, "tlc_source_reference": "0061414100001"},
            files={"file": ("asn_856.edi", document, "application/edi-x12")},
        )
    assert response.status_code == 422, response.json()
    assert response.json()["detail"]["error"] == "fsma_validation_failed"
    rendered = [logging.Formatter("%(message)s").format(rec) for rec in caplog.records if rec.name == "edi-ingestion"]
    assert any(text.startswith("edi_fsma_validation_rejected") for text in rendered)
    assert any(text.startswith("edi_fsma_rejection_recorded") for text in rendered)
    for text in rendered:
        assert "\n" not in text, text


_WAREHOUSE_SETS = [
    ("944", "W17*F*{date}*RECEIPT", "W07*5*CA**VN*ITEM***{lot}"),
    ("945", "W06*F*SHIPMENT*{date}", "W12*CC*5*5*0*CA**VN*ITEM*{lot}"),
]


def _post_future_dated_warehouse(client: TestClient, transaction_set: str, header: str, line: str):
    """A 944/945 with two lot lines and a header date 5 days after now."""
    future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")
    raw = FIXTURE.read_text(encoding="utf-8")
    start, end = raw.index("ST*856"), raw.index("GE*")
    body = [
        f"ST*{transaction_set}*0001",
        header.format(date=future),
        line.format(lot="LOT-A"),
        line.format(lot="LOT-B"),
        "SE*5*0001",
    ]
    document = raw[:start] + "~".join(body) + "~" + raw[end:]
    response = client.post(
        "/api/v1/ingest/edi/document",
        data={
            "traceability_lot_code": VALID_TLC,
            "tenant_id": TENANT,
            "tlc_source_reference": "  warehouse-reference  ",
        },
        files={"file": ("warehouse.edi", document.encode(), "application/edi-x12")},
    )
    assert response.status_code == 400, response.json()
    assert response.json()["detail"]["error"] == "edi_date_in_future"
    return response


@pytest.mark.parametrize("transaction_set,header,line", _WAREHOUSE_SETS)
def test_warehouse_date_rejection_is_document_scoped(
    client, store, ingested, monkeypatch, transaction_set, header, line
):
    """#3623: one 944/945 date covers every lot line, so the form TLC is not
    recorded as the lot of the rejection."""
    written: list[dict] = []
    monkeypatch.setattr(edi_rejection_audit, "persist_edi_rejection", written.append)
    _post_future_dated_warehouse(client, transaction_set, header, line)
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["transaction_set"] == transaction_set
    assert record["traceability_lot_code"] is None
    assert [item["lot_number"] for item in record["extracted"]["line_items"]] == ["LOT-A", "LOT-B"]
    # The durable writer receives the same record, NULL TLC included.
    assert written == [record]
    assert ingested == []
    assert store.keys == {}


@pytest.mark.parametrize("transaction_set,header,line", _WAREHOUSE_SETS)
def test_warehouse_date_rejection_records_tlc_source_reference(client, store, transaction_set, header, line):
    """#3623: the form's TLC source reference is in the rejected snapshot."""
    _post_future_dated_warehouse(client, transaction_set, header, line)
    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["extracted"]["tlc_source_reference"] == "warehouse-reference"


@pytest.mark.parametrize("route", ["", "/document"])
def test_856_date_rejection_keeps_the_form_tlc(client, store, route):
    """Only 944/945 are document-scoped; an 856 rejection keeps its TLC."""
    response = _post(client, _future_variant(), route)
    assert response.status_code == 400, response.json()
    assert rejection_log.list_edi_rejections(TENANT)[0]["traceability_lot_code"] == VALID_TLC


@pytest.mark.parametrize("route", ["", "/document"])
def test_disallowed_sender_with_bad_date_gets_403_and_no_rejection(client, store, ingested, monkeypatch, route):
    monkeypatch.setenv(ALLOWLIST_ENV, "SOMEONEELSE")
    response = _post(client, _future_variant(), route)
    assert response.status_code == 403, response.json()
    assert response.json()["detail"]["error"] == "trading_partner_not_allowed"
    assert rejection_log.list_edi_rejections(TENANT) == []
    assert store.keys == {}
    assert ingested == []


@pytest.mark.parametrize("route", ["", "/document"])
def test_non_positive_quantity_is_rejected_before_isa13_reservation(client, store, ingested, route):
    """A zero SN1 quantity is audited and rejected before the ISA13 is reserved."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert "SN1**200*CA~" in raw
    rejected = _post(client, raw.replace("SN1**200*CA~", "SN1**0*CA~").encode(), route)
    assert rejected.status_code == 422, rejected.json()
    detail = rejected.json()["detail"]
    assert detail["error"] == "edi_non_positive_quantity"
    assert detail["needs_review"] is True
    records = rejection_log.list_edi_rejections(TENANT)
    assert records[0]["reason"] == "edi_non_positive_quantity"
    assert records[0]["needs_review"] is True
    assert store.keys == {}, "a preflight rejection must not reserve its ISA13"
    assert ingested == []

    resend = _post(client, FIXTURE.read_bytes(), route)
    assert resend.status_code == 201, resend.json()
    assert len(ingested) == 1


@pytest.mark.parametrize("route", ["", "/document"])
@pytest.mark.parametrize(
    ("bad_line_lot", "recorded_lot"),
    [("LOT-BAD", "LOT-BAD"), ("", VALID_TLC)],
    ids=["its-own-lot", "no-lot-uses-the-request-lot"],
)
def test_non_positive_quantity_rejection_names_the_offending_line(
    client, store, ingested, route, bad_line_lot, recorded_lot
):
    """The rejection is filed under the lot of the line whose quantity is wrong.

    The first line is valid and has a lot. Filing the rejection under that lot
    would send a reviewer to a line with nothing wrong with it.
    """
    raw = ship_notice([("ROMAINE-12CT", "200", "LOT-GOOD"), ("SPINACH-10OZ", "0", bad_line_lot)])
    rejected = _post(client, raw, route)
    assert rejected.status_code == 422, rejected.json()
    assert rejected.json()["detail"]["error"] == "edi_non_positive_quantity"
    (record,) = rejection_log.list_edi_rejections(TENANT)
    assert record["traceability_lot_code"] == recorded_lot
    assert ingested == []


@pytest.mark.parametrize("route", ["", "/document"])
def test_ingest_failure_frees_isa13_for_retry(client, store, ingested, monkeypatch, route):
    """A server error during ingest must not turn the partner's retry into a 409."""
    working = edi_routes.ingest_events

    async def _broken(*args, **kwargs):
        raise RuntimeError("ingest blew up")

    monkeypatch.setattr(edi_routes, "ingest_events", _broken)
    with pytest.raises(RuntimeError, match="ingest blew up"):
        _post(client, FIXTURE.read_bytes(), route)
    assert store.keys == {}

    monkeypatch.setattr(edi_routes, "ingest_events", working)
    retry = _post(client, FIXTURE.read_bytes(), route)
    assert retry.status_code == 201, retry.json()
    assert len(ingested) == 1
    assert len(store.keys) == 1

    replay = _post(client, FIXTURE.read_bytes(), route)
    assert replay.status_code == 409


@pytest.mark.parametrize("route", ["", "/document"])
def test_all_events_rejected_frees_isa13(client, store, monkeypatch, route):
    """201 with accepted=0 stored nothing, so the corrected resend must not 409."""

    async def _rejecting(payload, *, principal_tenant_id=None, x_regengine_api_key=None, **_):
        return IngestResponse(
            accepted=0,
            rejected=len(payload.events),
            total=len(payload.events),
            events=[
                EventResult(
                    traceability_lot_code=event.traceability_lot_code,
                    cte_type=event.cte_type.value,
                    status="rejected",
                    errors=["Missing required KDE 'tlc_source_reference' for shipping CTE"],
                )
                for event in payload.events
            ],
        )

    monkeypatch.setattr(edi_routes, "ingest_events", _rejecting)
    first = _post(client, FIXTURE.read_bytes(), route)
    assert first.status_code == 201, first.json()
    assert first.json()["ingestion_result"]["accepted"] == 0
    assert store.keys == {}, "an all-rejected interchange must not burn its ISA13"


def _zero_quantity_variant() -> bytes:
    """Rejected when the present quantity cannot be parsed as positive."""
    raw = FIXTURE.read_text(encoding="utf-8")
    assert "SN1**200*CA~" in raw
    return raw.replace("SN1**200*CA~", "SN1**0*CA~").encode()


@pytest.mark.parametrize("route", ["", "/document"])
def test_failed_open_ingest_keeps_concurrent_claim(client, store, ingested, monkeypatch, route):
    """A failed-open Redis claim must not delete a concurrent request's claim."""

    def _claimed_elsewhere_then_timeout(key, value, nx=False, ex=None):
        store.keys[key] = "concurrent-retry"
        raise TimeoutError("redis timed out")

    async def _broken(*args, **kwargs):
        raise RuntimeError("ingest blew up")

    monkeypatch.setattr(store, "set", _claimed_elsewhere_then_timeout)
    monkeypatch.setattr(edi_routes, "ingest_events", _broken)
    with pytest.raises(RuntimeError, match="ingest blew up"):
        _post(client, FIXTURE.read_bytes(), route)
    assert list(store.keys.values()) == ["concurrent-retry"]


@pytest.mark.parametrize("route", ["", "/document"])
def test_rejection_frees_claim_when_set_landed_but_reply_was_lost(client, store, ingested, monkeypatch, route):
    """A claim landed despite a timeout and is released after ingest fails."""

    def _landed_then_timeout(key, value, nx=False, ex=None):
        store.keys[key] = value
        raise TimeoutError("redis timed out")

    async def _broken(*args, **kwargs):
        raise RuntimeError("ingest blew up")

    monkeypatch.setattr(store, "set", _landed_then_timeout)
    monkeypatch.setattr(edi_routes, "ingest_events", _broken)
    with pytest.raises(RuntimeError, match="ingest blew up"):
        _post(client, FIXTURE.read_bytes(), route)
    assert store.keys == {}


def test_release_is_a_noop_without_a_matching_token(store):
    dedup_mod.check_and_record_interchange("tenant", "sender", "receiver", "isa-13-1", "claim-a")
    dedup_mod.release_interchange("tenant", "sender", "receiver", "isa-13-1", "claim-b")
    assert list(store.keys.values()) == ["pending:claim-a"]
    dedup_mod.release_interchange("tenant", "sender", "receiver", "isa-13-1", "claim-a")
    assert store.keys == {}


def test_mark_stored_is_a_noop_without_a_matching_token(store):
    dedup_mod.check_and_record_interchange("tenant", "sender", "receiver", "isa-13-1", "claim-a")
    dedup_mod.mark_interchange_stored("tenant", "sender", "receiver", "isa-13-1", "claim-b")
    assert list(store.keys.values()) == ["pending:claim-a"]


@pytest.mark.parametrize("route", ["", "/document"])
def test_two_tenants_with_identical_envelope_ids_do_not_collide(client, store, ingested, route):
    """Same sender, receiver and ISA13 under another tenant is a new interchange."""
    first = _post(client, FIXTURE.read_bytes(), route, tenant=TENANT)
    assert first.status_code == 201, first.json()

    second = _post(client, FIXTURE.read_bytes(), route, tenant=OTHER_TENANT)
    assert second.status_code == 201, second.json()

    assert len(ingested) == 2
    assert len(store.keys) == 2


@pytest.mark.parametrize("route", ["", "/document"])
def test_true_replay_within_a_tenant_still_gets_409(client, store, ingested, route):
    first = _post(client, FIXTURE.read_bytes(), route)
    assert first.status_code == 201, first.json()

    replay = _post(client, FIXTURE.read_bytes(), route)
    assert replay.status_code == 409, replay.json()
    assert replay.json()["detail"]["error"] == "duplicate_interchange"
    assert len(ingested) == 1
    assert len(store.keys) == 1


@pytest.mark.parametrize("route", ["", "/document"])
def test_one_tenants_failure_leaves_the_other_tenants_claim(client, store, ingested, monkeypatch, route):
    """Releasing one tenant's failed claim leaves the other tenant's claim."""
    stored = _post(client, FIXTURE.read_bytes(), route, tenant=TENANT)
    assert stored.status_code == 201, stored.json()

    async def _broken(*args, **kwargs):
        raise RuntimeError("ingest blew up")

    working = edi_routes.ingest_events
    monkeypatch.setattr(edi_routes, "ingest_events", _broken)
    with pytest.raises(RuntimeError, match="ingest blew up"):
        _post(client, FIXTURE.read_bytes(), route, tenant=OTHER_TENANT)
    monkeypatch.setattr(edi_routes, "ingest_events", working)
    replay = _post(client, FIXTURE.read_bytes(), route, tenant=TENANT)
    assert replay.status_code == 409, replay.json()


def _partial_ingest(payload, *, principal_tenant_id=None, x_regengine_api_key=None, **_):
    """One event stored, one rejected: the shape a multi-event interchange can return."""

    async def _result():
        return IngestResponse(accepted=1, rejected=1, total=2, events=[])

    return _result()


@pytest.mark.parametrize("route", ["", "/document"])
def test_partly_accepted_interchange_keeps_its_claim(client, store, ingested, monkeypatch, route):
    """Not released: event keys include line position, so a resend can double-store."""
    monkeypatch.setattr(edi_routes, "ingest_events", _partial_ingest)
    first = _post(client, FIXTURE.read_bytes(), route)
    assert first.status_code == 201, first.json()
    assert [value.split(":")[0] for value in store.keys.values()] == ["stored"]

    resend = _post(client, FIXTURE.read_bytes(), route)
    assert resend.status_code == 409, resend.json()


@pytest.mark.parametrize("route", ["", "/document"])
def test_claim_is_short_lived_until_events_are_stored(client, store, ingested, monkeypatch, route):
    """A worker killed mid-ingest must not leave a 7-day false 409 behind."""
    working = edi_routes.ingest_events
    during: list[tuple[str, int | None]] = []

    async def _observing(payload, **kwargs):
        key = next(iter(store.keys))
        during.append((store.keys[key], store.ttls[key]))
        return await working(payload, **kwargs)

    monkeypatch.setattr(edi_routes, "ingest_events", _observing)
    response = _post(client, FIXTURE.read_bytes(), route)
    assert response.status_code == 201, response.json()

    assert len(during) == 1
    value, ttl = during[0]
    assert value.startswith("pending:")
    assert ttl == dedup_mod._PENDING_TTL_SECONDS
    assert ttl < dedup_mod._DEDUP_TTL_SECONDS

    key = next(iter(store.keys))
    assert store.keys[key].startswith("stored:")
    assert store.ttls[key] == dedup_mod._DEDUP_TTL_SECONDS


def _seed_key(client, store, route: str, value: str) -> str:
    """Learn the key from a real post, then give it ``value``."""
    assert _post(client, FIXTURE.read_bytes(), route).status_code == 201
    key = next(iter(store.keys))
    store.keys[key] = value
    return key


@pytest.mark.parametrize("route", ["", "/document"])
def test_retransmit_during_in_flight_claim_is_told_to_retry(production_client, store, ingested, route):
    """An unfinished claim must not be reported as already processed."""
    key = _seed_key(production_client, store, route, "pending:other-request")

    retransmit = _post(production_client, FIXTURE.read_bytes(), route)
    assert retransmit.status_code == 503, retransmit.json()
    assert retransmit.headers["Retry-After"] == str(dedup_mod._IN_PROGRESS_RETRY_AFTER_SECONDS)
    error = retransmit.json()["error"]
    assert error["type"] == "http_503"
    assert "still being processed" in error["message"]
    assert "Retry-After" in error["message"]
    assert len(ingested) == 1
    assert store.keys[key] == "pending:other-request", "the retransmit must not touch the owner's claim"

    # The owner then fails and releases, and the partner's retry goes through.
    del store.keys[key]
    retry = _post(production_client, FIXTURE.read_bytes(), route)
    assert retry.status_code == 201, retry.json()
    assert len(ingested) == 2


@pytest.mark.parametrize("route", ["", "/document"])
def test_key_gone_between_set_and_get_is_retryable(production_client, store, ingested, monkeypatch, route):
    """SET NX lost to a claim that was released before the GET: nothing is known stored."""
    _seed_key(production_client, store, route, "pending:other-request")
    monkeypatch.setattr(store, "get", lambda key: None)

    response = _post(production_client, FIXTURE.read_bytes(), route)
    assert response.status_code == 503, response.json()
    assert "still being processed" in response.json()["error"]["message"]


@pytest.mark.parametrize("route", ["", "/document"])
def test_key_written_by_the_previous_format_counts_as_stored(client, store, ingested, route):
    """Keys live for up to 7 days across a deploy, and hold a bare token."""
    _seed_key(client, store, route, "f" * 32)

    replay = _post(client, FIXTURE.read_bytes(), route)
    assert replay.status_code == 409, replay.json()
    assert replay.json()["detail"]["idempotent_replay"] is True
    assert len(ingested) == 1


@pytest.mark.parametrize("route", ["", "/document"])
def test_redis_error_on_mark_stored_keeps_the_response(client, store, ingested, monkeypatch, route):
    """Events are committed. The claim just lapses and event idempotency takes over."""

    def _boom(*args, **kwargs):
        raise TimeoutError("redis timed out")

    monkeypatch.setattr(store, "eval", _boom)
    response = _post(client, FIXTURE.read_bytes(), route)
    assert response.status_code == 201, response.json()
    assert list(store.ttls.values()) == [dedup_mod._PENDING_TTL_SECONDS]


def test_advisory_rejection_frees_isa13(client, store, ingested):
    """``?strict=false`` answers 201 rejected with no ingestion_result: nothing stored."""
    advisory = client.post(
        "/api/v1/ingest/edi/document",
        params={"strict": "false"},
        data={
            "traceability_lot_code": "A" * 2,
            "tenant_id": TENANT,
            "tlc_source_reference": "0061414100001",
        },
        files={"file": ("asn_856.edi", FIXTURE.read_bytes(), "application/edi-x12")},
    )
    assert advisory.status_code == 201, advisory.json()
    assert advisory.json()["status"] == "rejected"
    assert advisory.json()["ingestion_result"] is None
    assert store.keys == {}, "an advisory rejection must not burn its ISA13"
    assert ingested == []

    resend = _post(client, FIXTURE.read_bytes(), "/document")
    assert resend.status_code == 201, resend.json()
    assert len(ingested) == 1


def test_document_route_zero_quantity_writes_a_rejection_record(client, store, ingested):
    """A refused FSMA document needs an audit record, and its claim is freed."""
    rejected = _post(client, _zero_quantity_variant(), "/document")
    assert rejected.status_code == 422, rejected.json()
    detail = rejected.json()["detail"]
    assert detail["error"] == "edi_non_positive_quantity"
    assert detail["needs_review"] is True

    records = rejection_log.list_edi_rejections(TENANT)
    assert [record["rejection_id"] for record in records] == [detail["rejection_id"]]
    assert records[0]["reason"] == "edi_non_positive_quantity"
    assert records[0]["needs_review"] is True
    assert ingested == []


@pytest.mark.parametrize("route", ["", "/document"])
@pytest.mark.parametrize("quantity", ["0", "1e309"])
def test_bad_quantity_rejection_names_the_lines_lot(client, store, ingested, route, quantity):
    """A line's own REF*LT lot is what was refused, not the lot on the form.

    ``1e309`` parses to infinity, which is as invalid as zero.
    """
    line_lot = "06141410000012-OTHER"
    raw = _zero_quantity_variant().replace(b"SN1**0*CA~", f"SN1**{quantity}*CA~REF*LT*{line_lot}~".encode())
    raw = raw.replace(b"SE*10*0001~", b"SE*11*0001~")
    assert line_lot != VALID_TLC

    rejected = _post(client, raw, route)
    assert rejected.status_code == 422, rejected.json()
    detail = rejected.json()["detail"]
    assert detail["error"] == "edi_non_positive_quantity"
    assert detail["needs_review"] is True

    record = rejection_log.list_edi_rejections(TENANT)[0]
    assert record["traceability_lot_code"] == line_lot
    assert record["needs_review"] is True
    assert ingested == []


@pytest.mark.parametrize("route", ["", "/document"])
def test_stored_replay_is_a_409_even_when_its_content_would_be_refused(client, store, ingested, route):
    """A partner resending a stored document hears "already processed", not "correct it"."""
    first = _post(client, FIXTURE.read_bytes(), route)
    assert first.status_code == 201, first.json()

    replay = client.post(
        f"/api/v1/ingest/edi{route}",
        data={"traceability_lot_code": VALID_TLC, "tenant_id": TENANT},
        files={"file": ("asn_856.edi", FIXTURE.read_bytes(), "application/edi-x12")},
    )

    assert replay.status_code == 409, replay.json()
    assert replay.json()["detail"]["idempotent_replay"] is True
    assert rejection_log.list_edi_rejections(TENANT) == []
    assert len(ingested) == 1
