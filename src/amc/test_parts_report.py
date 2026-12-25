"""Tests for the read-only parts/mod report (amc/parts_report.py + API route)."""

import uuid
from unittest.mock import patch

import pytest
from django.test import TestCase
from ninja.testing import TestAsyncClient

from amc.api.v1.routes import characters_router
from amc.factories import CharacterFactory
from amc.parts_report import build_document

pytestmark = [pytest.mark.asyncio]


def _part(key: str, slot: int, damage: int = 0) -> dict:
    return {"ID": 0, "Key": key, "Slot": slot, "Damage": damage}


def _stock_parts() -> list[dict]:
    return [_part("SmallBlock_240HP", 2), _part("201_50", 19), _part("201_50", 20)]


class TestBuildDocument:
    async def test_stock_parts_have_no_flags(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=_stock_parts(),
        )
        assert doc["title"].startswith("Elisa2")
        assert "Yuyou" in doc["title"]
        headings = [s["heading"] for s in doc["sections"]]
        assert any(h.startswith("Parts (") for h in headings)
        body = "\n".join(line for s in doc["sections"] for line in s["lines"])
        assert "[unknown]" not in body
        assert "[incompatible]" not in body

    async def test_unknown_part_is_flagged(self):
        # Detection itself is covered by its own tests and needs the game
        # catalogue, which the test env does not ship — stub the verdicts and
        # assert the rendering contract this module owns.
        parts = _stock_parts() + [_part("TotallyCustomV8", 2)]
        with (
            patch("amc.parts_report.detect_custom_parts", return_value=[parts[-1]]),
            patch("amc.parts_report.detect_incompatible_parts", return_value=[]),
            patch("amc.parts_report.match_known_mod_parts", return_value=[]),
        ):
            doc = build_document(
                character_name="Yuyou",
                vehicle_full_name="Elisa2_C Default__Elisa2",
                parts=parts,
            )
        body = "\n".join(line for s in doc["sections"] for line in s["lines"])
        assert "[unknown]" in body
        assert "unknown part(s)" in doc["subtitle"]

    async def test_known_mod_part_is_labelled(self):
        parts = [_part("MoreTuning_Turbo", 7)]
        with (
            patch("amc.parts_report.detect_custom_parts", return_value=parts),
            patch("amc.parts_report.detect_incompatible_parts", return_value=[]),
            patch(
                "amc.parts_report.match_known_mod_parts",
                return_value=[(parts[0], "More Tuning")],
            ),
        ):
            doc = build_document(
                character_name="Yuyou",
                vehicle_full_name="Elisa2_C Default__Elisa2",
                parts=parts,
            )
        body = "\n".join(line for s in doc["sections"] for line in s["lines"])
        assert "[More Tuning]" in body
        assert "[unknown]" not in body
        assert "1 More Tuning part(s)" in doc["subtitle"]

    async def test_mods_mode_hides_full_part_list(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=_stock_parts(),
            mode="mods",
        )
        headings = [s["heading"] for s in doc["sections"]]
        assert not any(h.startswith("Parts (") for h in headings)
        assert "Flagged parts" in headings

    async def test_empty_parts_still_renders(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=[],
        )
        assert doc["sections"]
        assert "No installed parts" in doc["footer"]

    async def test_footer_states_read_only_limits(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=_stock_parts(),
        )
        assert "[MODS] name tag" in doc["footer"]
        assert "whitelist" in doc["footer"]

    async def test_document_carries_the_power_curve(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=_stock_parts(),
        )
        curve = doc["curve"]
        assert curve["available"] is True
        assert curve["engine_part"] == "SmallBlock_240HP"
        assert len(curve["points"]) > 10
        assert {"rpm", "torque_nm", "power_hp"} <= set(curve["points"][0])

    async def test_curve_is_unavailable_without_an_engine(self):
        doc = build_document(
            character_name="Yuyou",
            vehicle_full_name="Elisa2_C Default__Elisa2",
            parts=[],
        )
        assert doc["curve"]["available"] is False
        assert doc["curve"]["reason"]


class _DummySession:
    """Stand-in for aiohttp.ClientSession; the mod calls are patched out."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@patch("amc.api.v1.routes.aiohttp.ClientSession", _DummySession)
class TestPartsEndpoint(TestCase):
    def setUp(self):
        self.client = TestAsyncClient(characters_router)
        self.character = CharacterFactory(name="Yuyou")

    async def test_returns_document_for_online_player(self):
        with (
            patch(
                "amc.mod_server.get_player_last_vehicle",
                return_value={"vehicle": {"fullName": "Elisa2_C Default__Elisa2"}},
            ),
            patch(
                "amc.mod_server.get_player_last_vehicle_parts",
                return_value={"parts": _stock_parts()},
            ),
        ):
            response = await self.client.get(
                f"/guid/{self.character.guid}/parts/?mode=parts"
            )
        assert response.status_code == 200
        payload = response.json()
        assert set(payload) == {"title", "subtitle", "sections", "footer", "curve"}
        assert payload["sections"]
        assert all({"heading", "lines"} <= set(s) for s in payload["sections"])
        assert payload["curve"]["available"] is True

    async def test_unknown_character_still_returns_a_document(self):
        # A wrong GUID is not a wrong URL: the panel renders the document and
        # says what happened instead of showing "status code 404".
        response = await self.client.get(f"/guid/{uuid.uuid4()}/parts/")
        assert response.status_code == 200
        payload = response.json()
        assert payload["title"] == "Unknown character"
        assert payload["sections"] == []
        assert "stale ID" in payload["footer"]

    async def test_guid_lookup_ignores_case(self):
        # The GUID in the game's player table does not share the store's casing.
        with (
            patch(
                "amc.mod_server.get_player_last_vehicle",
                return_value={"vehicle": {"fullName": "Elisa2_C Default__Elisa2"}},
            ),
            patch(
                "amc.mod_server.get_player_last_vehicle_parts",
                return_value={"parts": _stock_parts()},
            ),
        ):
            response = await self.client.get(
                f"/guid/{self.character.guid.upper()}/parts/?mode=parts"
            )
        assert response.status_code == 200
        assert response.json()["title"] != "Unknown character"

    async def test_bad_mode_is_400(self):
        response = await self.client.get(f"/guid/{self.character.guid}/parts/?mode=x")
        assert response.status_code == 400

    async def test_no_active_vehicle_returns_a_document(self):
        with (
            patch(
                "amc.mod_server.get_player_last_vehicle",
                return_value={"vehicle": None},
            ),
            patch(
                "amc.mod_server.get_player_last_vehicle_parts",
                return_value={"parts": []},
            ),
        ):
            response = await self.client.get(f"/guid/{self.character.guid}/parts/")
        assert response.status_code == 200
        payload = response.json()
        assert "no active vehicle" in payload["title"]
        assert payload["sections"] == []
        assert set(payload) == {"title", "subtitle", "sections", "footer"}

    async def test_mod_server_failure_is_503(self):
        with patch(
            "amc.mod_server.get_player_last_vehicle",
            side_effect=Exception("boom"),
        ):
            response = await self.client.get(f"/guid/{self.character.guid}/parts/")
        assert response.status_code == 503

    async def test_offline_player_returns_a_document_not_503(self):
        # The mod reports a disconnected character as 400 "Invalid player
        # controller"; that is "offline", not "mod server unavailable". Verified
        # against a live staging server: /player_vehicles/<guid>/last -> 400.
        with patch(
            "amc.mod_server.get_player_last_vehicle",
            side_effect=Exception("Failed to get player last vehicle (400)"),
        ):
            response = await self.client.get(f"/guid/{self.character.guid}/parts/")
        assert response.status_code == 200
        assert "no active vehicle" in response.json()["title"]
