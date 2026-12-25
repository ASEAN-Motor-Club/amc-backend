"""Tests for the proxied live-player list (GET /api/v1/players/)."""

from unittest.mock import patch

import pytest
from ninja.testing import TestAsyncClient

from amc.api.v1.routes import players_router

pytestmark = [pytest.mark.asyncio]

client = TestAsyncClient(players_router)


def _player(name: str, guid: str) -> dict:
    return {"PlayerName": name, "CharacterGuid": guid}


class TestOnlinePlayers:
    async def test_passes_the_mod_envelope_through(self):
        """The client parses `{"data": [...]}` from the mod directly, so the
        proxy must not reshape it."""
        players = [_player("Yuyou", "AAAAAAAA"), _player("Meehoi", "BBBBBBBB")]
        with patch("amc.mod_server.get_players", return_value=players):
            response = await client.get("/")

        assert response.status_code == 200
        assert response.json() == {"data": players}

    async def test_empty_when_nobody_is_online(self):
        """`get_players` answers None when the mod reports no players."""
        with patch("amc.mod_server.get_players", return_value=None):
            response = await client.get("/")

        assert response.status_code == 200
        assert response.json() == {"data": []}

    async def test_503_when_the_mod_server_is_down(self):
        with patch("amc.mod_server.get_players", side_effect=OSError("refused")):
            response = await client.get("/")

        assert response.status_code == 503
        assert response.json()["detail"] == "Mod server unavailable"
