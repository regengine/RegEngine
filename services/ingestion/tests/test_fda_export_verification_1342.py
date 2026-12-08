"""Coverage for app/fda_export/verification.py — verify_export_handler.

Locks:
- 404 when fda_export_log row is missing for (tenant_id, export_id).
- Single-TLC export path: query_events_by_tlc called with stored tlc;
  returned events feed into _generate_csv(); regenerated_hash computed
  from UTF-8-encoded CSV SHA-256; hashes_match reflects equality.
- Full-export path (fda_export_all / fda_spreadsheet / ...):
  reconstructed through the shared ``reconstruct_full_export_events``
  helper the exporter also calls — query_all_events once, then ONE
  set-based query_events_by_tlcs over every seed lot code; duplicate
  event ids dedup'd. The per-seed query_events_by_tlc fan-out this file
  used to pin was mechanism (b) of #2898: it re-derived the event set
  with a different algorithm than the exporter, so an untampered
  multi-lot export verified as MISMATCH_DETECTED.
- include_pii is read from the audit row and passed to _generate_csv;
  a row that never recorded it (NULL) fails closed with 409 rather than
  being reported as tampered (#2898).
- 409 for unreproducible export types (e.g., "fda_recall"), and for the
  recall types ``recall`` / ``recall_package`` even when a TLC is stored
  (SEL-666).
- HTTPException pass-through (not wrapped as 500).
- (ImportError | ValueError | RuntimeError | OSError) → 500 with
  generic "Verification failed" detail.
- db_session.close() always invoked in finally when SessionLocal
  succeeded; no-op when SessionLocal itself raised.
- generated_at.isoformat() used when row has datetime; None passed
  through when None.
- start_date / end_date coerced to str() when present, else None.

Issue: #1342 (audit-row shape and reconstruction extended by #2898)
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace

import pytest
from app.fda_export import verification as v
from fastapi import HTTPException

# ---------------------------------------------------------------------------
# Fakes / fixtures
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        # The open-gap lookup: these fakes model an export with no gaps.
        return []


class _FakeSession:
    def __init__(self, *, row=None, execute_raises=None):
        self.row = row
        self.execute_raises = execute_raises
        self.execute_calls: list[dict] = []
        self.closed = False

    def execute(self, stmt, params):
        self.execute_calls.append(params)
        if self.execute_raises is not None:
            raise self.execute_raises
        return _FakeResult(self.row)

    def close(self):
        self.closed = True


class _FakePersistence:
    def __init__(self, db_session):
        self.db_session = db_session
        self.tlc_calls: list[dict] = []
        self.all_events_calls: list[dict] = []
        self.tlc_return = []
        self.all_events_return = ([], None)
        self.tlc_side_effect = None  # callable(tlc) -> list
        self.tlcs_calls: list[dict] = []
        self.tlcs_return: list[dict] = []
        self.tlcs_side_effect = None  # callable(tlcs) -> list

    def query_events_by_tlc(self, *, tenant_id, tlc, start_date, end_date):
        self.tlc_calls.append(
            {
                "tenant_id": tenant_id,
                "tlc": tlc,
                "start_date": start_date,
                "end_date": end_date,
            }
        )
        if self.tlc_side_effect is not None:
            return self.tlc_side_effect(tlc)
        return list(self.tlc_return)

    def query_events_by_tlcs(self, *, tenant_id, tlcs, start_date, end_date, limit):
        self.tlcs_calls.append(
            {
                "tenant_id": tenant_id,
                "tlcs": list(tlcs),
                "start_date": start_date,
                "end_date": end_date,
                "limit": limit,
            }
        )
        if self.tlcs_side_effect is not None:
            return self.tlcs_side_effect(list(tlcs))
        return list(self.tlcs_return)

    def query_all_events(self, *, tenant_id, start_date, end_date, event_type, limit):
        self.all_events_calls.append(
            {
                "tenant_id": tenant_id,
                "start_date": start_date,
                "end_date": end_date,
                "event_type": event_type,
                "limit": limit,
            }
        )
        return self.all_events_return


def _install_deps(
    monkeypatch,
    *,
    session: _FakeSession | None = None,
    persistence: _FakePersistence | None = None,
    session_factory_exc: Exception | None = None,
):
    """Install fake shared.database.SessionLocal and shared.cte_persistence.CTEPersistence.

    Returns (session, persistence) for easy assertions.
    """
    sess = session if session is not None else _FakeSession(row=None)
    persist = persistence if persistence is not None else _FakePersistence(sess)

    def _session_factory():
        if session_factory_exc is not None:
            raise session_factory_exc
        return sess

    db_mod = ModuleType("shared.database")
    db_mod.SessionLocal = _session_factory
    monkeypatch.setitem(sys.modules, "shared.database", db_mod)

    def _persistence_cls(db_session):
        # Reuse the provided fake so tests can pre-configure its return values.
        persist.db_session = db_session
        return persist

    cp_mod = ModuleType("shared.cte_persistence")
    cp_mod.CTEPersistence = _persistence_cls
    monkeypatch.setitem(sys.modules, "shared.cte_persistence", cp_mod)

    return sess, persist


def _sha256_hex(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 404 + unreproducible paths
# ---------------------------------------------------------------------------


class TestRowLookup:
    def test_missing_row_raises_404(self, monkeypatch):
        sess, _ = _install_deps(monkeypatch, session=_FakeSession(row=None))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("exp-99", "tenant-1"))
        assert exc_info.value.status_code == 404
        assert "exp-99" in exc_info.value.detail
        # Session still closed on 404
        assert sess.closed is True

    def test_execute_passed_export_id_and_tenant_id(self, monkeypatch):
        sess, _ = _install_deps(monkeypatch, session=_FakeSession(row=None))
        with pytest.raises(HTTPException):
            asyncio.run(v.verify_export_handler("exp-1", "t-1"))
        assert sess.execute_calls == [{"eid": "exp-1", "tid": "t-1"}]

    def test_unreproducible_export_type_raises_409(self, monkeypatch):
        """export_type outside {fda_spreadsheet, fda_package} without TLC → 409."""
        row = (
            "fda_recall",  # export_type
            None,  # query_tlc
            None,  # query_start_date
            None,  # query_end_date
            0,  # record_count
            "hash-0",  # export_hash
            None,  # generated_at
            False,  # include_pii — recorded, so the 409 below is about the type
            None,  # query_event_type
            None,  # cell_rendering_version
        )
        sess, _ = _install_deps(monkeypatch, session=_FakeSession(row=row))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("exp-recall", "t"))
        assert exc_info.value.status_code == 409
        assert "fda_recall" in exc_info.value.detail
        assert "not fully reproducible" in exc_info.value.detail
        assert sess.closed is True


class TestRecallExportsAreNotRebuilt:
    """SEL-666: ``GET /export/recall`` rows are never rebuilt.

    The recall export matches the TLC with ``LIKE '%tlc%'`` and may also
    filter by product, location and event type. Only the TLC is stored on
    the log row, and the single-TLC rebuild uses an exact match, so a
    rebuild could return different events and report an untampered export
    as MISMATCH_DETECTED. Both recall types fail closed with 409, with or
    without a TLC, before any event table is read.
    """

    @pytest.mark.parametrize("export_type", ["recall", "recall_package"])
    @pytest.mark.parametrize("tlc", ["LOT-SYN-1", None])
    def test_recall_row_raises_409_without_querying_events(self, monkeypatch, export_type, tlc):
        row = (export_type, tlc, "2026-01-01", "2026-01-31", 3, "hash-0", None, True, None, 2)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        _install_deps(monkeypatch, session=sess, persistence=persist)

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("exp-recall", "t"))

        assert exc_info.value.status_code == 409
        assert export_type in exc_info.value.detail
        assert "not fully reproducible" in exc_info.value.detail
        assert persist.tlc_calls == []
        assert persist.tlcs_calls == []
        assert persist.all_events_calls == []
        assert sess.closed is True

    @pytest.mark.parametrize("fmt", ["csv", "package"])
    def test_recall_types_are_the_ones_the_recall_logger_writes(self, fmt):
        """Every type ``log_recall_export`` writes must be in the 409 set."""
        from app.fda_export import queries

        class _RecordingSession:
            def __init__(self):
                self.params: list[dict] = []

            def execute(self, stmt, params):
                self.params.append(params)

            def commit(self):
                pass

        sess = _RecordingSession()
        queries.log_recall_export(sess, "t", [], "hash-0", fmt, "LOT-SYN-1", None, None)

        written = {p["etype"] for p in sess.params}
        assert written and written <= v.RECALL_EXPORT_TYPES

    def test_single_tlc_spreadsheet_row_is_still_rebuilt(self, monkeypatch):
        """``GET /export`` by TLC logs ``fda_spreadsheet``; it keeps the rebuild."""
        csv_out = "event1\n"
        row = ("fda_spreadsheet", "LOT-SYN-1", None, None, 1, _sha256_hex(csv_out), None, False, None, 2)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [{"id": "e1"}]
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: csv_out)

        out = asyncio.run(v.verify_export_handler("exp-1", "t"))

        assert out["hashes_match"] is True
        assert [c["tlc"] for c in persist.tlc_calls] == ["LOT-SYN-1"]


# ---------------------------------------------------------------------------
# Single-TLC export verification
# ---------------------------------------------------------------------------


class TestSingleTLCVerification:
    def _make_row(
        self,
        *,
        tlc="TLC-A",
        start="2026-01-01",
        end="2026-01-31",
        count=3,
        original_hash="orig",
        generated_at=None,
        include_pii=False,
    ):
        return (
            "fda_csv",
            tlc,
            start,
            end,
            count,
            original_hash,
            generated_at,
            include_pii,
            None,  # query_event_type (unused on the single-TLC path)
            None,  # cell_rendering_version
        )

    def test_hashes_match_path(self, monkeypatch):
        csv_out = "event1\nevent2\nevent3\n"
        original_hash = _sha256_hex(csv_out)
        row = self._make_row(original_hash=original_hash)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [{"id": "e1"}, {"id": "e2"}, {"id": "e3"}]
        _install_deps(monkeypatch, session=sess, persistence=persist)

        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: csv_out)
        out = asyncio.run(v.verify_export_handler("exp-1", "tenant-1"))

        assert out["export_id"] == "exp-1"
        assert out["original_hash"] == original_hash
        assert out["regenerated_hash"] == original_hash
        assert out["hashes_match"] is True
        assert out["data_integrity"] == "VERIFIED"
        assert out["current_record_count"] == 3
        # Single TLC path: query_events_by_tlc invoked once with stored tlc
        assert persist.tlc_calls == [
            {"tenant_id": "tenant-1", "tlc": "TLC-A", "start_date": "2026-01-01", "end_date": "2026-01-31"}
        ]
        assert persist.all_events_calls == []
        assert sess.closed is True

    def test_hashes_mismatch_path(self, monkeypatch):
        row = self._make_row(original_hash="stored-hash-abc", count=1)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [{"id": "e1"}]
        _install_deps(monkeypatch, session=sess, persistence=persist)

        csv_out = "different content"
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: csv_out)
        out = asyncio.run(v.verify_export_handler("exp-1", "tenant-1"))

        assert out["original_hash"] == "stored-hash-abc"
        assert out["regenerated_hash"] == _sha256_hex(csv_out)
        assert out["hashes_match"] is False
        assert out["data_integrity"] == "MISMATCH_DETECTED"
        assert out["reproduction_status"] == "REPRODUCTION_MISMATCH"
        assert out["verification_scope"] == "current_events_with_export_time_gaps_and_compatible_layout"
        assert out["artifact_integrity"] == "NOT_ASSESSED"
        assert out["original_record_count"] == 1
        assert out["current_record_count"] == 1

    def test_legitimate_new_event_does_not_claim_artifact_tampering(self, monkeypatch):
        original = [{"id": "synthetic-original"}]
        row = self._make_row(original_hash=_sha256_hex(v._generate_csv(original)), count=1)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [*original, {"id": "synthetic-later-record"}]
        _install_deps(monkeypatch, session=sess, persistence=persist)
        out = asyncio.run(v.verify_export_handler("exp-synthetic", "tenant-synthetic"))
        assert not out["hashes_match"]
        assert out["current_record_count"] == 2
        assert out["data_integrity"] == "MISMATCH_DETECTED"
        assert out["artifact_integrity"] == "NOT_ASSESSED"

    def test_start_end_date_none_passed_through(self, monkeypatch):
        row = self._make_row(start=None, end=None)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        asyncio.run(v.verify_export_handler("x", "t"))
        call = persist.tlc_calls[0]
        assert call["start_date"] is None
        assert call["end_date"] is None

    def test_non_string_dates_coerced_to_str(self, monkeypatch):
        """date() objects stored in the audit row are stringified for the re-query."""
        from datetime import date

        row = self._make_row(start=date(2026, 2, 1), end=date(2026, 2, 28))
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        asyncio.run(v.verify_export_handler("x", "t"))
        call = persist.tlc_calls[0]
        assert call["start_date"] == "2026-02-01"
        assert call["end_date"] == "2026-02-28"

    def test_generated_at_isoformat_forwarded(self, monkeypatch):
        gen_at = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
        row = self._make_row(generated_at=gen_at, original_hash="h")
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        out = asyncio.run(v.verify_export_handler("x", "t"))
        assert out["original_generated_at"] == "2026-04-01T12:00:00+00:00"

    def test_generated_at_none_forwarded(self, monkeypatch):
        row = self._make_row(generated_at=None)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        out = asyncio.run(v.verify_export_handler("x", "t"))
        assert out["original_generated_at"] is None

    def test_verified_at_is_isoformat_string(self, monkeypatch):
        row = self._make_row(original_hash="h")
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        out = asyncio.run(v.verify_export_handler("x", "t"))
        # ISO-8601 with timezone
        parsed = datetime.fromisoformat(out["verified_at"])
        assert parsed.tzinfo is not None


# ---------------------------------------------------------------------------
# Full-export (fda_spreadsheet / fda_package) verification
# ---------------------------------------------------------------------------


class TestFullExportVerification:
    @pytest.mark.parametrize(
        "export_type",
        ["fda_spreadsheet", "fda_package", "fda_export_all", "fda_export_all_package"],
    )
    def test_full_export_expands_via_batch_query_and_dedups(self, monkeypatch, export_type):
        row = (
            export_type,
            None,  # no TLC
            "2026-01-01",
            "2026-01-31",
            0,
            "hash",
            None,
            False,  # include_pii
            None,  # query_event_type
            None,  # cell_rendering_version
        )
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        # First query returns 2 events with distinct TLCs
        persist.all_events_return = (
            [
                {"id": "e1", "traceability_lot_code": "TLC-X"},
                {"id": "e2", "traceability_lot_code": "TLC-Y"},
            ],
            None,
        )

        # #2898: the seed TLCs are expanded in ONE set-based call, exactly as
        # the exporter does. The union can still contain a duplicate (a lot
        # reachable from two seeds through transformation_links).
        def _by_tlcs(tlcs):
            assert tlcs == ["TLC-X", "TLC-Y"]
            return [{"id": "e1"}, {"id": "e3"}, {"id": "e1"}, {"id": "e4"}]

        persist.tlcs_side_effect = _by_tlcs
        _install_deps(monkeypatch, session=sess, persistence=persist)

        captured_events: list = []

        def _gen_csv(events, *, include_pii=False):
            captured_events.extend(events)
            return "csv"

        monkeypatch.setattr(v, "_generate_csv", _gen_csv)
        out = asyncio.run(v.verify_export_handler("exp-full", "t"))

        # query_all_events called once with limit=10000
        assert len(persist.all_events_calls) == 1
        assert persist.all_events_calls[0]["limit"] == 10000
        assert persist.all_events_calls[0]["event_type"] is None

        # #2898: exactly one set-based expansion over all seeds, and NO
        # per-seed fan-out — the exporter's algorithm, not a second one.
        assert len(persist.tlcs_calls) == 1
        assert persist.tlcs_calls[0]["tlcs"] == ["TLC-X", "TLC-Y"]
        assert persist.tlc_calls == []

        # Dedup by id: e1 should only appear once
        event_ids = [str(e.get("id")) for e in captured_events]
        assert event_ids.count("e1") == 1
        assert set(event_ids) == {"e1", "e3", "e4"}
        assert out["current_record_count"] == 3

    def test_full_export_empty_page(self, monkeypatch):
        row = ("fda_spreadsheet", None, None, None, 0, "h", None, False, None, None)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.all_events_return = ([], None)
        _install_deps(monkeypatch, session=sess, persistence=persist)
        monkeypatch.setattr(v, "_generate_csv", lambda events, *, include_pii=False: "")
        out = asyncio.run(v.verify_export_handler("x", "t"))
        # No per-TLC calls when query_all_events returns []
        assert persist.tlc_calls == []
        assert out["current_record_count"] == 0

    def test_full_export_events_with_none_id_dedup(self, monkeypatch):
        """Dedup key is the raw event id — two None ids still collapse to one."""
        row = ("fda_package", None, None, None, 0, "h", None, False, None, None)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.all_events_return = (
            [{"id": None, "traceability_lot_code": "TLC-Z"}],
            None,
        )
        persist.tlcs_side_effect = lambda tlcs: [{"id": None}, {"id": None}]
        _install_deps(monkeypatch, session=sess, persistence=persist)
        captured: list = []
        monkeypatch.setattr(
            v, "_generate_csv", lambda events, *, include_pii=False: (captured.extend(events), "x")[1]
        )
        out = asyncio.run(v.verify_export_handler("x", "t"))
        assert len(captured) == 1  # both None-ids collapse to one
        assert out["current_record_count"] == 1


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_http_exception_passes_through(self, monkeypatch):
        """409/404 raised inside the try-block is re-raised as-is."""
        row = ("fda_recall", None, None, None, 0, "h", None, False, None, None)
        sess = _FakeSession(row=row)
        _install_deps(monkeypatch, session=sess)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("x", "t"))
        # It's a 409 from the unreproducible branch — not wrapped as 500
        assert exc_info.value.status_code == 409
        assert sess.closed is True

    @pytest.mark.parametrize(
        "exc",
        [
            ImportError("missing mod"),
            ValueError("bad value"),
            RuntimeError("boom"),
            OSError("disk"),
        ],
    )
    def test_generic_caught_exceptions_become_500(self, monkeypatch, exc):
        sess = _FakeSession(execute_raises=exc)
        _install_deps(monkeypatch, session=sess)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("x", "t"))
        assert exc_info.value.status_code == 500
        assert "Verification failed" in exc_info.value.detail
        # Session still closed in finally
        assert sess.closed is True

    def test_uncaught_exception_does_not_become_500(self, monkeypatch):
        """KeyError is NOT in the handler's catch tuple → propagates."""
        sess = _FakeSession(execute_raises=KeyError("unhandled"))
        _install_deps(monkeypatch, session=sess)
        with pytest.raises(KeyError):
            asyncio.run(v.verify_export_handler("x", "t"))
        # finally still closes the session
        assert sess.closed is True

    def test_sessionlocal_factory_exception_finally_noop(self, monkeypatch):
        """SessionLocal() raising OSError → db_session stays None, finally no-ops.

        The OSError is caught by the except tuple and becomes 500.
        """
        _install_deps(
            monkeypatch,
            session_factory_exc=OSError("cannot connect"),
        )
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("x", "t"))
        assert exc_info.value.status_code == 500

    def test_generate_csv_raises_value_error(self, monkeypatch):
        """Downstream CSV generation raising ValueError is mapped to 500."""
        row = ("fda_csv", "TLC-A", "2026-01-01", "2026-01-31", 1, "h", None, False, None, None)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [{"id": "e1"}]
        _install_deps(monkeypatch, session=sess, persistence=persist)

        def _raise(events, *, include_pii=False):
            raise ValueError("bad csv")

        monkeypatch.setattr(v, "_generate_csv", _raise)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(v.verify_export_handler("x", "t"))
        assert exc_info.value.status_code == 500
        assert sess.closed is True


# ---------------------------------------------------------------------------
# Exports logged with the earlier numeric-cell rendering
# ---------------------------------------------------------------------------


class TestEarlierNumericCellRendering:
    """An export logged before numeric cells kept ``-18`` and ``0`` as they
    are must still verify: its bytes carry ``'-18`` and an empty zero cell."""

    EVENTS = [
        {
            "id": "synthetic-1",
            "traceability_lot_code": "LOT-SYN-1",
            "quantity": -5,
            "kdes": {"temperature": "-18"},
        },
        {
            "id": "synthetic-2",
            "traceability_lot_code": "LOT-SYN-2",
            "quantity": 0,
            "kdes": {"temperature": 0},
        },
    ]

    def _row(self, original_hash, export_type="fda_csv", cell_rendering_version=None):
        return (
            export_type,
            "LOT-SYN-1",
            None,
            None,
            2,
            original_hash,
            None,
            False,
            None,
            cell_rendering_version,
        )

    def _verify(
        self,
        monkeypatch,
        original_csv,
        export_type="fda_csv",
        *,
        cell_rendering_version=None,
        events=None,
    ):
        row = self._row(_sha256_hex(original_csv), export_type, cell_rendering_version)
        sess = _FakeSession(row=row)
        persist = _FakePersistence(sess)
        persist.tlc_return = [dict(e) for e in (self.EVENTS if events is None else events)]
        _install_deps(monkeypatch, session=sess, persistence=persist)
        return asyncio.run(v.verify_export_handler("exp-synthetic", "tenant-synthetic"))

    def test_earlier_rendering_differs_from_current(self):
        from app import fda_export_service as svc

        earlier = svc._generate_csv_earlier_numeric_cells(self.EVENTS, include_pii=False, v2=False)
        current = svc._generate_csv(self.EVENTS, include_pii=False)
        assert earlier != current
        assert "\"'-18\"" in earlier and "\"'-5\"" in earlier
        assert '"-18"' in current and '"-5"' in current

    def test_export_logged_with_earlier_rendering_verifies(self, monkeypatch):
        from app import fda_export_service as svc

        original = svc._generate_csv_earlier_numeric_cells(self.EVENTS, include_pii=False, v2=False)
        out = self._verify(monkeypatch, original)
        assert out["hashes_match"] is True
        assert out["data_integrity"] == "VERIFIED"

    def test_export_logged_with_earlier_rendering_and_older_layout_verifies(self, monkeypatch):
        from app import fda_export_service as svc

        original = svc._generate_csv_before_open_gaps(
            self.EVENTS, include_pii=False, v2=False, earlier_numeric_cells=True
        )
        out = self._verify(monkeypatch, original)
        assert out["hashes_match"] is True

    def test_export_logged_with_current_rendering_verifies(self, monkeypatch):
        from app import fda_export_service as svc

        out = self._verify(monkeypatch, svc._generate_csv(self.EVENTS, include_pii=False))
        assert out["hashes_match"] is True

    def test_changed_data_still_mismatches(self, monkeypatch):
        from app import fda_export_service as svc

        changed = [dict(self.EVENTS[0], quantity=-6), self.EVENTS[1]]
        original = svc._generate_csv_earlier_numeric_cells(changed, include_pii=False, v2=False)
        out = self._verify(monkeypatch, original)
        assert out["hashes_match"] is False
        assert out["data_integrity"] == "MISMATCH_DETECTED"


class TestCellRenderingVersionGate:
    """A row that names the current cell rendering is verified against that
    rendering only. Trying the earlier one for it would let changed data
    regenerate the original bytes."""

    BLANK_KDE = [
        {
            "id": "synthetic-1",
            "traceability_lot_code": "LOT-SYN-1",
            "quantity": 5,
            "kdes": {},
        }
    ]
    ZERO_KDE = [
        {
            "id": "synthetic-1",
            "traceability_lot_code": "LOT-SYN-1",
            "quantity": 5,
            "kdes": {"temperature": 0},
        }
    ]
    TEXT_NEGATIVE = [
        {
            "id": "synthetic-1",
            "traceability_lot_code": "LOT-SYN-1",
            "quantity": 5,
            "kdes": {"temperature": "'-18"},
        }
    ]
    NUMBER_NEGATIVE = [
        {
            "id": "synthetic-1",
            "traceability_lot_code": "LOT-SYN-1",
            "quantity": 5,
            "kdes": {"temperature": -18},
        }
    ]

    def _verify(self, monkeypatch, original_csv, events, cell_rendering_version):
        return TestEarlierNumericCellRendering()._verify(
            monkeypatch,
            original_csv,
            cell_rendering_version=cell_rendering_version,
            events=events,
        )

    def test_blank_kde_that_became_zero_is_a_mismatch(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv([dict(e) for e in self.BLANK_KDE])
        # The earlier rendering of the changed data equals the exported bytes,
        # which is exactly why it must not be tried for this row.
        assert svc._generate_csv_earlier_numeric_cells(
            [dict(e) for e in self.ZERO_KDE], include_pii=False, v2=False
        ) == exported

        result = self._verify(monkeypatch, exported, self.ZERO_KDE, svc.CELL_RENDERING_VERSION)

        assert result["hashes_match"] is False
        assert result["data_integrity"] == "MISMATCH_DETECTED"

    def test_text_negative_that_became_a_number_is_a_mismatch(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv([dict(e) for e in self.TEXT_NEGATIVE])
        assert svc._generate_csv_earlier_numeric_cells(
            [dict(e) for e in self.NUMBER_NEGATIVE], include_pii=False, v2=False
        ) == exported

        result = self._verify(monkeypatch, exported, self.NUMBER_NEGATIVE, svc.CELL_RENDERING_VERSION)

        assert result["hashes_match"] is False

    def test_unchanged_export_with_current_version_verifies(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv([dict(e) for e in self.ZERO_KDE])

        result = self._verify(monkeypatch, exported, self.ZERO_KDE, svc.CELL_RENDERING_VERSION)

        assert result["hashes_match"] is True
        assert result["data_integrity"] == "VERIFIED"

    def test_row_without_version_still_tries_the_earlier_rendering(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv_earlier_numeric_cells(
            [dict(e) for e in self.NUMBER_NEGATIVE], include_pii=False, v2=False
        )
        assert exported != svc._generate_csv([dict(e) for e in self.NUMBER_NEGATIVE])

        result = self._verify(monkeypatch, exported, self.NUMBER_NEGATIVE, None)

        assert result["hashes_match"] is True

    def test_before_open_gaps_layout_is_not_tried_for_a_versioned_row(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv_before_open_gaps(
            [dict(e) for e in self.ZERO_KDE], include_pii=False, v2=False
        )

        result = self._verify(monkeypatch, exported, self.ZERO_KDE, svc.CELL_RENDERING_VERSION)

        assert result["hashes_match"] is False

    def test_unknown_version_is_not_reproducible_rather_than_tampered(self, monkeypatch):
        from app import fda_export_service as svc

        exported = svc._generate_csv([dict(e) for e in self.ZERO_KDE])

        with pytest.raises(HTTPException) as exc_info:
            self._verify(monkeypatch, exported, self.ZERO_KDE, svc.CELL_RENDERING_VERSION + 1)

        assert exc_info.value.status_code == 409
        assert "not a tamper finding" in exc_info.value.detail

    def test_lookup_reads_the_version_column(self, monkeypatch):
        from app import fda_export_service as svc

        statements = []

        class _RecordingSession(_FakeSession):
            def execute(self, stmt, params):
                statements.append(str(stmt))
                return super().execute(stmt, params)

        sess = _RecordingSession(row=TestEarlierNumericCellRendering()._row("h"))
        persist = _FakePersistence(sess)
        persist.tlc_return = []
        _install_deps(monkeypatch, session=sess, persistence=persist)
        asyncio.run(v.verify_export_handler("exp-synthetic", "tenant-synthetic"))

        assert "cell_rendering_version" in statements[0]
        assert svc.CELL_RENDERING_VERSION == 2
