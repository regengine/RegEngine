"""Unit tests for ``app.epcis.extraction``.

Covers empty and malformed inputs, and SEL-598 lot-identifier parsing against
synthetic GS1-shaped identifiers (A-2165: no partner data, no real lots). The
``fixtures/sel598`` records are synthetic too. Coercion of a present ILMD
value against a recorded EPCIS document is not exercised here.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

service_dir = Path(__file__).parent.parent
sys.path.insert(0, str(service_dir))

from app.epcis.extraction import (  # noqa: E402
    _extract_event_lot,
    _extract_location_id,
    _extract_lot_data,
    _extract_party_id,
    _identifier_strings,
    _ilmd_dict,
    _lot_from_identifier,
    _lot_level_identifiers,
)
from shared.epcis_lot_identity import parse_class_uri  # noqa: E402
from shared.fsma_validation import validate_tlc  # noqa: E402


class TestExtractLotData:
    def test_none_ilmd_returns_two_empty_strings(self):
        lot_code, tlc = _extract_lot_data(None)
        assert lot_code == ""
        assert tlc == ""

    def test_empty_dict_returns_two_empty_strings(self):
        assert _extract_lot_data({}) == ("", "")

    def test_none_lot_number_falls_through(self):
        assert _extract_lot_data({"cbvmda:lotNumber": None}) == ("", "")

    def test_empty_string_lot_number_falls_through(self):
        assert _extract_lot_data({"cbvmda:lotNumber": ""}) == ("", "")

    def test_both_lot_variants_missing_returns_empty(self):
        assert _extract_lot_data({"other": "field"}) == ("", "")


class TestExtractLocationId:
    def test_missing_key_returns_empty(self):
        assert _extract_location_id({"other": 1}, "readPoint") == ""

    def test_non_dict_value_returns_empty(self):
        assert _extract_location_id({"readPoint": "oops"}, "readPoint") == ""
        assert _extract_location_id({"readPoint": None}, "readPoint") == ""
        assert _extract_location_id({"readPoint": []}, "readPoint") == ""

    def test_empty_dict_returns_empty(self):
        assert _extract_location_id({"readPoint": {}}, "readPoint") == ""

    def test_none_id_returns_empty(self):
        assert _extract_location_id({"readPoint": {"id": None}}, "readPoint") == ""

    def test_empty_id_returns_empty(self):
        assert _extract_location_id({"readPoint": {"id": ""}}, "readPoint") == ""


class TestExtractPartyId:
    def test_missing_top_key_returns_empty(self):
        assert _extract_party_id({}, "sourceList", "source") == ""

    def test_non_list_value_returns_empty(self):
        assert _extract_party_id({"sourceList": {}}, "sourceList", "source") == ""
        assert _extract_party_id({"sourceList": None}, "sourceList", "source") == ""
        assert _extract_party_id({"sourceList": "x"}, "sourceList", "source") == ""

    def test_empty_list_returns_empty(self):
        assert _extract_party_id({"sourceList": []}, "sourceList", "source") == ""

    def test_first_item_not_dict_returns_empty(self):
        assert _extract_party_id({"sourceList": ["str-not-dict"]}, "sourceList", "source") == ""
        assert _extract_party_id({"sourceList": [123]}, "sourceList", "source") == ""

    def test_missing_nested_key_returns_empty(self):
        assert _extract_party_id({"sourceList": [{"other": "x"}]}, "sourceList", "source") == ""

    def test_none_nested_value_returns_empty(self):
        assert _extract_party_id({"sourceList": [{"source": None}]}, "sourceList", "source") == ""

    def test_empty_nested_value_returns_empty(self):
        assert _extract_party_id({"sourceList": [{"source": ""}]}, "sourceList", "source") == ""


class TestEmptyEventHelpers:
    def test_identifier_helpers_on_empty_input(self):
        assert _lot_from_identifier(None) is None
        assert _lot_from_identifier("") is None
        assert _lot_from_identifier("   ") is None
        assert _identifier_strings(None) == []
        assert _lot_level_identifiers({}) == []
        assert _ilmd_dict({}) is None
        assert _extract_event_lot({}) == ("", "")


class TestLosslessLotIdentitySel598:
    """Legacy path keeps the full class URI as TLC (SEL-598)."""

    def test_lgtin_tlc_is_full_uri_not_segment(self):
        lgtin = "urn:epc:class:lgtin:0614141.107346.LotA"
        lot_code, tlc = _extract_event_lot(
            {"type": "ObjectEvent", "quantityList": [{"epcClass": lgtin, "quantity": 1}]}
        )
        assert lot_code == "LotA"
        assert tlc == lgtin

    def test_digital_link_tlc_is_full_uri(self):
        dl = "https://id.gs1.org/01/00012345678905/10/LotRebuild"
        lot_code, tlc = _lot_from_identifier(dl)
        assert lot_code == "LotRebuild"
        assert tlc == dl


def test_placeholder_digits_inside_lot_are_not_a_placeholder_product():
    uri = "urn:epc:class:lgtin:0614141.107346.0000000.000000"
    assert _lot_from_identifier(uri) == ("0000000.000000", uri)
    assert _lot_from_identifier("urn:epc:class:lgtin:0000000.000000.LOT") is None


_SEL598_FIXTURES = sorted((Path(__file__).parent / "fixtures" / "sel598").glob("*.json"))


def test_sel598_fixture_directory_is_loaded():
    assert [path.name for path in _SEL598_FIXTURES] == ["both_pass.json", "lenient_only.json"]


@pytest.mark.parametrize("path", _SEL598_FIXTURES, ids=lambda path: path.stem)
class TestSel598Fixtures:
    """Each synthetic fixture holds what it declares (lot, GTIN, TLC format)."""

    def test_ilmd_tlc_wins_over_class_uri(self, path):
        fixture = json.loads(path.read_text())
        tlc = fixture["traceability_lot_code"]
        assert _extract_event_lot(fixture["epcis_event"]) == (tlc, tlc)

    def test_class_uri_is_kept_whole_when_ilmd_is_absent(self, path):
        fixture = json.loads(path.read_text())
        event = {key: value for key, value in fixture["epcis_event"].items() if key != "ilmd"}
        epc_class = event["quantityList"][0]["epcClass"]
        assert _extract_event_lot(event) == (fixture["traceability_lot_code"], epc_class)
        parsed = parse_class_uri(epc_class)
        assert parsed is not None
        assert parsed.gtin == fixture["gtin"]

    def test_declared_tlc_format_outcomes(self, path):
        fixture = json.loads(path.read_text())
        tlc = fixture["traceability_lot_code"]
        assert validate_tlc(tlc, strict=False).is_valid is fixture["expected_lenient"]
        strict = validate_tlc(tlc, strict=True)
        # A strict mismatch is a warning, not a failure (#3719).
        matches_production_pattern = strict.is_valid and not any(
            "production pattern" in warning for warning in strict.warnings
        )
        assert matches_production_pattern is fixture["expected_strict"]
