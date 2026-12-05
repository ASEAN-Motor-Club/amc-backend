"""/repair — event-gated vehicle repair with a cancellable countdown.

Eligibility comes from the RUNNING GAME (/players joined-event list plus a
``GET /events/<guid>`` existence check), never from GameEvent rows: those go
stale and would hand out repairs outside an event.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from amc.command_framework import CommandContext, registry
from amc.commands import events as events_cmd

GUID = "A" * 32
PLAYER_ID = "76561190000000000"


def make_ctx(player_info=None):
    ctx = MagicMock(spec=CommandContext)
    ctx.reply = AsyncMock()
    ctx.announce = AsyncMock()
    ctx.player = MagicMock()
    ctx.player.unique_id = PLAYER_ID
    ctx.character = MagicMock()
    ctx.character.guid = "CHARGUID0000000000000000000000"
    ctx.http_client_mod = MagicMock()
    ctx.timestamp = timezone.now()
    ctx.player_info = player_info or {}
    return ctx


def player_payload(joined=None, x=0.0, y=0.0, z=0.0):
    # Empty Lua tables serialize as {} — mirror that shape for the empty case.
    return {
        "UniqueID": PLAYER_ID,
        "CharacterGuid": "CHARGUID0000000000000000000000",
        "Location": {"X": x, "Y": y, "Z": z},
        "JoinedEventGuids": joined if joined else {},
    }


@pytest.fixture(autouse=True)
def _fast_and_clean(monkeypatch):
    cache.clear()
    monkeypatch.setattr(events_cmd, "REPAIR_COUNTDOWN_SECONDS", 2)
    monkeypatch.setattr(events_cmd, "REPAIR_COUNTDOWN_TICK_SECONDS", 0)
    yield
    cache.clear()


@pytest.mark.asyncio
async def test_not_in_event_is_refused():
    ctx = make_ctx()
    with (
        patch(
            "amc.mod_server.get_player",
            AsyncMock(return_value=player_payload()),
        ),
        patch("amc.mod_server.get_event_state", AsyncMock()) as event_state,
        patch("amc.mod_server.repair_player", AsyncMock()) as repair,
        patch("amc.mod_server.send_message_as_player", AsyncMock()) as say,
    ):
        await registry.execute("/repair", ctx)

    assert "active event" in ctx.reply.await_args.args[0]
    event_state.assert_not_called()
    repair.assert_not_called()
    say.assert_not_called()


@pytest.mark.asyncio
async def test_joined_guid_that_no_longer_exists_is_refused():
    """Stale join list: the live event check is what closes the hole."""
    ctx = make_ctx()
    with (
        patch(
            "amc.mod_server.get_player",
            AsyncMock(return_value=player_payload([GUID])),
        ),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value=None)),
        patch("amc.mod_server.repair_player", AsyncMock()) as repair,
    ):
        await registry.execute("/repair", ctx)

    assert "active event" in ctx.reply.await_args.args[0]
    repair.assert_not_called()


@pytest.mark.asyncio
async def test_repairs_after_five_second_countdown():
    ctx = make_ctx()
    with (
        patch(
            "amc.mod_server.get_player",
            AsyncMock(return_value=player_payload([GUID])),
        ),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value={"EventGuid": GUID})),
        patch("amc.mod_server.send_message_as_player", AsyncMock()) as say,
        patch(
            "amc.mod_server.repair_player",
            AsyncMock(
                return_value=(
                    200,
                    {"parts": {"scanned": 8, "damaged": 3, "repaired": 3, "failed": 0}},
                )
            ),
        ) as repair,
    ):
        await registry.execute("/repair", ctx)
        # The command starts the countdown as a task; drive it to completion.
        import asyncio

        await asyncio.sleep(0)
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                await task

    repair.assert_awaited_once_with(ctx.http_client_mod, ctx.character.guid)
    messages = [call.args[1] for call in say.await_args_list]
    assert messages[0] == "Repair in 2..."
    assert messages[-1] == "Repaired 3 of 3 damaged parts."
    # Company chat (EMTChatCategory.Company = 2), never local/small-area chat.
    assert all(call.kwargs["category"] == 2 for call in say.await_args_list)
    assert all(call.args[2] == PLAYER_ID for call in say.await_args_list)
    # Chat lines must be plain text: rich-text markup only renders in popups.
    assert not any("<" in m or "</>" in m for m in messages)


@pytest.mark.asyncio
async def test_movement_cancels_the_countdown():
    ctx = make_ctx()
    locations = [player_payload([GUID], x=0.0), player_payload([GUID], x=900.0)]
    with (
        patch("amc.mod_server.get_player", AsyncMock(side_effect=locations)),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value={"EventGuid": GUID})),
        patch("amc.mod_server.send_message_as_player", AsyncMock()) as say,
        patch("amc.mod_server.repair_player", AsyncMock()) as repair,
    ):
        await events_cmd._repair_after_countdown(ctx, GUID, "test-lock")

    repair.assert_not_called()
    assert "you moved" in say.await_args_list[-1].args[1]


@pytest.mark.asyncio
async def test_leaving_the_event_cancels_the_countdown():
    ctx = make_ctx()
    locations = [player_payload([GUID]), player_payload()]
    with (
        patch("amc.mod_server.get_player", AsyncMock(side_effect=locations)),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value={"EventGuid": GUID})),
        patch("amc.mod_server.send_message_as_player", AsyncMock()) as say,
        patch("amc.mod_server.repair_player", AsyncMock()) as repair,
    ):
        await events_cmd._repair_after_countdown(ctx, GUID, "test-lock")

    repair.assert_not_called()
    assert "left the event" in say.await_args_list[-1].args[1]


@pytest.mark.asyncio
async def test_no_vehicle_reports_cleanly():
    ctx = make_ctx()
    with (
        patch(
            "amc.mod_server.get_player",
            AsyncMock(return_value=player_payload([GUID])),
        ),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value={"EventGuid": GUID})),
        patch("amc.mod_server.send_message_as_player", AsyncMock()) as say,
        patch(
            "amc.mod_server.repair_player",
            AsyncMock(return_value=(409, {"error": "no_vehicle"})),
        ),
    ):
        await events_cmd._repair_after_countdown(ctx, GUID, "test-lock")

    assert "not in a usable vehicle" in say.await_args_list[-1].args[1]


@pytest.mark.asyncio
async def test_countdown_lock_blocks_a_second_invocation():
    ctx = make_ctx()
    cache.add(f"repair_countdown:{PLAYER_ID}", GUID, timeout=30)
    with (
        patch(
            "amc.mod_server.get_player",
            AsyncMock(return_value=player_payload([GUID])),
        ),
        patch("amc.mod_server.get_event_state", AsyncMock(return_value={"EventGuid": GUID})),
        patch("amc.mod_server.send_message_as_player", AsyncMock()),
    ):
        await registry.execute("/repair", ctx)

    assert "already running" in ctx.reply.await_args.args[0]
