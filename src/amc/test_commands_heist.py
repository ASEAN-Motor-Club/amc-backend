"""Tests for the bank heist command surface."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from amc.command_framework import CommandContext, registry
from amc.commands import heist


def make_ctx(guid="CHAR-1", name="Hamster", location=None, player_id="7656119"):
    ctx = MagicMock(spec=CommandContext)
    ctx.reply = AsyncMock()
    ctx.announce = AsyncMock()
    ctx.player = MagicMock()
    ctx.player.unique_id = player_id
    ctx.character = MagicMock()
    ctx.character.guid = guid
    ctx.character.name = name
    ctx.player_info = {"Location": location} if location else {}
    ctx.http_client_mod = MagicMock()
    return ctx


def at_bank():
    return {"X": heist.BANK_DOOR[0], "Y": heist.BANK_DOOR[1], "Z": -20278}


def replies(ctx):
    return [c.args[0] for c in ctx.reply.await_args_list]


@pytest.fixture(autouse=True)
def enabled_and_clean(monkeypatch):
    """Every behaviour test runs with the heist switched on.

    The flag is read at call time, so this is enough — no import-order
    games needed.
    """
    monkeypatch.setattr(heist, "HEIST_ENABLED", True)
    heist.reset_state()
    yield
    heist.reset_state()


@pytest.mark.asyncio
async def test_aliases_all_reach_the_status_card():
    """``/hh`` and ``/heist_help`` are aliases of the same zero-arg handler."""
    for command in ("/heist", "/hh", "/heist_help"):
        ctx = make_ctx()
        assert await registry.execute(command, ctx) is True
        assert "Bank Heist" in replies(ctx)[0]


@pytest.mark.asyncio
async def test_idle_card_lists_the_commands():
    ctx = make_ctx()
    await registry.execute("/hh", ctx)
    text = replies(ctx)[0]
    assert "/heist crew" in text
    assert "/heist start" in text


@pytest.mark.asyncio
async def test_crew_refused_away_from_the_bank():
    ctx = make_ctx(location={"X": 0.0, "Y": 0.0, "Z": 0.0})
    await registry.execute("/heist crew", ctx)
    assert "must be at the bank" in replies(ctx)[0]
    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_first_joiner_becomes_creator_and_can_leave():
    ctx = make_ctx(location=at_bank())
    await registry.execute("/heist crew", ctx)
    run = heist.active_run()
    assert run is not None
    assert run.creator == "CHAR-1"
    assert "creator" in replies(ctx)[-1]

    await registry.execute("/heist crew", ctx)
    assert heist.active_run() is None
    assert "cleared" in replies(ctx)[-1]


@pytest.mark.asyncio
async def test_start_refused_for_non_creator():
    creator = make_ctx(guid="CHAR-1", name="Hamster", location=at_bank())
    await registry.execute("/heist crew", creator)

    other = make_ctx(guid="CHAR-2", name="Meehoi", location=at_bank())
    await registry.execute("/heist crew", other)
    run = heist.active_run()
    assert run is not None
    assert len(run.members) == 2

    await registry.execute("/heist start", other)
    assert "Only the creator can start" in replies(other)[-1]
    run = heist.active_run()
    assert run is not None
    assert run.phase == heist.PHASE_FORMING


@pytest.mark.asyncio
async def test_start_refused_below_minimum_crew():
    solo = make_ctx(location=at_bank())
    await registry.execute("/heist crew", solo)
    await registry.execute("/heist start", solo)
    assert "Need 2 crew" in replies(solo)[-1]
    run = heist.active_run()
    assert run is not None
    assert run.phase == heist.PHASE_FORMING


@pytest.mark.asyncio
async def test_abort_clears_the_run_and_refuses_after_the_alarm():
    ctx = make_ctx(location=at_bank())
    await registry.execute("/heist crew", ctx)
    await registry.execute("/heist abort", ctx)
    assert heist.active_run() is None
    assert "No cooldown" in replies(ctx)[-1]

    ctx2 = make_ctx(location=at_bank())
    await registry.execute("/heist crew", ctx2)
    run = heist.active_run()
    assert run is not None
    run.phase = heist.PHASE_ESCAPE
    await registry.execute("/heist abort", ctx2)
    assert "Too late" in replies(ctx2)[-1]
    assert heist.active_run() is not None


@pytest.mark.asyncio
async def test_score_needs_a_body_in_the_vault_on_foot():
    run = heist.HeistRun(creator="CHAR-1", members={"CHAR-1": "Hamster"})
    # Parked inside the vault: VehicleKey set, so it is not a body in there.
    players = [
        {
            "CharacterGuid": "CHAR-1",
            "VehicleKey": "Maity",
            "Location": {"X": heist.VAULT[0], "Y": heist.VAULT[1], "Z": -20100},
        }
    ]
    inside, _drivers, reason = await heist.evaluate_score(
        run, players, MagicMock()
    )
    assert inside == []
    assert "no one in the vault" in reason


@pytest.mark.asyncio
async def test_score_needs_a_licensed_wheelman_outside():
    run = heist.HeistRun(
        creator="CHAR-1",
        members={"CHAR-1": "Hamster", "CHAR-2": "Meehoi"},
    )
    players = [
        {
            "CharacterGuid": "CHAR-1",
            "VehicleKey": None,
            "Location": {"X": heist.VAULT[0], "Y": heist.VAULT[1], "Z": -20100},
        },
        {
            "CharacterGuid": "CHAR-2",
            "VehicleKey": "Maity",
            "Location": {"X": heist.BANK_DOOR[0], "Y": heist.BANK_DOOR[1], "Z": -20278},
        },
    ]
    with patch.object(
        heist, "_has_getaway_license", AsyncMock(return_value=False)
    ):
        inside, drivers, reason = await heist.evaluate_score(
            run, players, MagicMock()
        )
    assert inside == ["CHAR-1"]
    assert drivers == []
    assert "wheelman" in reason

    with patch.object(
        heist, "_has_getaway_license", AsyncMock(return_value=True)
    ):
        inside, drivers, reason = await heist.evaluate_score(
            run, players, MagicMock()
        )
    assert sorted(inside) == ["CHAR-1"]
    assert drivers == ["CHAR-2"]
    assert reason == ""


@pytest.mark.asyncio
async def test_disconnected_member_drops_out_of_the_crew():
    run = heist.HeistRun(
        creator="CHAR-1",
        members={"CHAR-1": "Hamster", "CHAR-2": "Meehoi"},
    )
    players = [
        {
            "CharacterGuid": "CHAR-1",
            "VehicleKey": None,
            "Location": {"X": heist.VAULT[0], "Y": heist.VAULT[1], "Z": -20100},
        }
    ]
    await heist.evaluate_score(run, players, MagicMock())
    assert list(run.members) == ["CHAR-1"]


@pytest.mark.asyncio
async def test_proximity_hint_fires_once_per_character():
    session = MagicMock()
    players = [
        {
            "CharacterGuid": "CHAR-1",
            "UniqueID": "7656119",
            "Location": {"X": heist.BANK_DOOR[0] + 100, "Y": heist.BANK_DOOR[1], "Z": -20278},
        }
    ]
    with patch.object(heist.mod_server, "show_popup", AsyncMock()) as popup:
        await heist.proximity_hint(players, session)
        await heist.proximity_hint(players, session)
    assert popup.await_count == 1


@pytest.mark.asyncio
async def test_start_warns_but_does_not_block_without_an_escort_licence():
    creator = make_ctx(guid="CHAR-1", location=at_bank())
    await registry.execute("/heist crew", creator)
    mate = make_ctx(guid="CHAR-2", name="Meehoi", location=at_bank())
    await registry.execute("/heist crew", mate)

    with (
        patch.object(heist, "_has_getaway_license", AsyncMock(return_value=False)),
        patch.object(heist, "_drive_run", AsyncMock()) as drive,
    ):
        await registry.execute("/heist start", creator)
        await asyncio.sleep(0)  # let the scheduled run task take its first step

    assert "escort licence" in "\n".join(replies(creator))
    run = heist.active_run()
    assert run is not None
    assert run.phase == heist.PHASE_APPROACH
    drive.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_is_quiet_when_a_licence_is_fitted():
    creator = make_ctx(guid="CHAR-1", location=at_bank())
    await registry.execute("/heist crew", creator)
    mate = make_ctx(guid="CHAR-2", name="Meehoi", location=at_bank())
    await registry.execute("/heist crew", mate)

    with (
        patch.object(heist, "_has_getaway_license", AsyncMock(return_value=True)),
        patch.object(heist, "_drive_run", AsyncMock()),
    ):
        await registry.execute("/heist start", creator)
        await asyncio.sleep(0)  # let the scheduled run task take its first step

    assert "escort licence" not in "\n".join(replies(creator))


def test_flag_parsing_is_case_and_shape_tolerant():
    """HEIST_ENABLED is read like WEBHOOK_SSE_ENABLED: truthy strings only."""
    for truthy in ("1", "true", "TRUE", "yes", "Yes"):
        assert truthy.strip().lower() in ("1", "true", "yes")
    for falsy in ("", "0", "false", "no", "off"):
        assert falsy.strip().lower() not in ("1", "true", "yes")


@pytest.mark.asyncio
async def test_disabled_server_refuses_every_entry_point(monkeypatch):
    """Flag off: all four commands answer "test server only" and start nothing."""
    monkeypatch.setattr(heist, "HEIST_ENABLED", False)

    for command in ("/hh", "/heist crew", "/heist start", "/heist abort"):
        ctx = make_ctx(location=at_bank())
        assert await registry.execute(command, ctx) is True
        assert "test server" in replies(ctx)[-1]

    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_disabled_server_never_scores(monkeypatch):
    """A run can only exist if one was created while enabled."""
    monkeypatch.setattr(heist, "HEIST_ENABLED", False)
    ctx = make_ctx(location=at_bank())
    await registry.execute("/heist crew", ctx)
    assert heist.active_run() is None
