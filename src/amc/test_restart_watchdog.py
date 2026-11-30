"""Tests for the alert-only game restart / startup-event watchdog."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import amc.status
from amc.status import check_start_event_health


def _ctx():
    return {"http_client": MagicMock()}


def test_alerts_when_startup_event_missing():
    amc.status._MT_START_ALERT_KEY = None
    start_epoch = time.time() - 20 * 60
    with (
        patch(
            "amc.status._game_server_start",
            new_callable=AsyncMock,
            return_value=(start_epoch, "boot:123"),
        ),
        patch("amc.status.ServerLog.objects.filter") as mock_filter,
        patch("amc.status.announce", new_callable=AsyncMock) as mock_announce,
    ):
        mock_filter.return_value.aexists = AsyncMock(return_value=False)
        asyncio.run(check_start_event_health(_ctx()))

    mock_filter.assert_called_once()
    mock_announce.assert_awaited_once()


def test_no_alert_when_startup_event_present():
    amc.status._MT_START_ALERT_KEY = None
    start_epoch = time.time() - 20 * 60
    with (
        patch(
            "amc.status._game_server_start",
            new_callable=AsyncMock,
            return_value=(start_epoch, "boot:123"),
        ),
        patch("amc.status.ServerLog.objects.filter") as mock_filter,
        patch("amc.status.announce", new_callable=AsyncMock) as mock_announce,
    ):
        mock_filter.return_value.aexists = AsyncMock(return_value=True)
        asyncio.run(check_start_event_health(_ctx()))

    mock_filter.assert_called_once()
    mock_announce.assert_not_awaited()


def test_no_alert_too_soon_after_start():
    amc.status._MT_START_ALERT_KEY = None
    start_epoch = time.time() - 5 * 60
    with (
        patch(
            "amc.status._game_server_start",
            new_callable=AsyncMock,
            return_value=(start_epoch, "boot:123"),
        ),
        patch("amc.status.ServerLog.objects.filter") as mock_filter,
        patch("amc.status.announce", new_callable=AsyncMock) as mock_announce,
    ):
        asyncio.run(check_start_event_health(_ctx()))

    mock_filter.assert_not_called()
    mock_announce.assert_not_awaited()


def test_alerts_only_once_per_start_epoch():
    amc.status._MT_START_ALERT_KEY = None
    start_epoch = time.time() - 20 * 60
    with (
        patch(
            "amc.status._game_server_start",
            new_callable=AsyncMock,
            return_value=(start_epoch, "boot:123"),
        ),
        patch("amc.status.ServerLog.objects.filter") as mock_filter,
        patch("amc.status.announce", new_callable=AsyncMock) as mock_announce,
    ):
        mock_filter.return_value.aexists = AsyncMock(return_value=False)
        asyncio.run(check_start_event_health(_ctx()))
        asyncio.run(check_start_event_health(_ctx()))

    assert mock_filter.call_count == 2
    mock_announce.assert_awaited_once()
