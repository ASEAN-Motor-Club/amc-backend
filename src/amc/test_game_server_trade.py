"""Tests for the cached game trade snapshot client."""

from unittest.mock import AsyncMock, patch

import pytest

from amc.game_server import (
    _FALLBACK_SENTINEL,
    get_cached_trade_snapshot,
    get_trade_snapshot,
)


@pytest.mark.asyncio
async def test_get_trade_snapshot_returns_normalised_data():
    balance = {
        "succeeded": True,
        "data": {"balance": -100, "effective_max_balance": 2000},
    }
    history = {
        "succeeded": True,
        "data": {
            "total_last_7days": {
                "export_count": 10,
                "export_amount": 100,
                "import_count": 20,
                "import_amount": 300,
                "balance_delta_policy": -50,
                "balance_delta_total": -250,
            }
        },
    }
    with (
        patch("amc.game_server.game_api_request", new_callable=AsyncMock) as req,
        patch("amc.game_server.cache") as c,
    ):
        c.get.return_value = None
        req.side_effect = [balance, history]
        result = await get_trade_snapshot(object())
    assert result["balance"] == -100.0
    assert result["max_balance"] == 2000.0
    assert result["export_count"] == 10
    assert result["import_count"] == 20
    assert req.await_args_list[0].args[1] == "/town/trade/balance"
    assert req.await_args_list[1].args[1] == "/town/trade/history"


@pytest.mark.asyncio
async def test_get_trade_snapshot_fails_soft_and_negative_caches():
    with (
        patch("amc.game_server.game_api_request", new_callable=AsyncMock) as req,
        patch("amc.game_server.cache") as c,
    ):
        c.get.return_value = None
        req.side_effect = RuntimeError("down")
        assert await get_trade_snapshot(object()) is None
    c.set.assert_called_once_with("game_trade_snapshot", _FALLBACK_SENTINEL, timeout=60)


@pytest.mark.asyncio
async def test_get_trade_snapshot_uses_cached_snapshot_without_hitting_api():
    sample = {"balance": 42.0}
    with (
        patch("amc.game_server.game_api_request", new_callable=AsyncMock) as req,
        patch("amc.game_server.cache") as c,
    ):
        c.get.return_value = sample
        assert await get_trade_snapshot(object()) is sample
    req.assert_not_called()


def test_get_cached_trade_snapshot_unwraps_sentinel():
    with patch("amc.game_server.cache") as c:
        c.get.return_value = None
        assert get_cached_trade_snapshot() == ("empty", None)
        c.get.return_value = _FALLBACK_SENTINEL
        assert get_cached_trade_snapshot() == ("unavailable", None)
        sample = {"balance": 10.0}
        c.get.return_value = sample
        assert get_cached_trade_snapshot() == ("ok", sample)
