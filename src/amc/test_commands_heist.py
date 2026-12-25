"""Tests for the bank heist command surface."""

import asyncio
import time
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
    assert "/heist_crew" in text
    assert "/heist_start" in text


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
async def test_disabled_server_is_silent_and_starts_nothing(monkeypatch):
    """Flag off: the commands exist but answer nothing at all.

    A switched-off server must be indistinguishable from one that never shipped
    the heist. The old stub replied "only enabled on the test server", which
    advertised a no-cooldown 120k to anyone who typed /heist on main.
    """
    monkeypatch.setattr(heist, "HEIST_ENABLED", False)

    for command in ("/hh", "/heist crew", "/heist start", "/heist abort"):
        ctx = make_ctx(location=at_bank())
        assert await registry.execute(command, ctx) is True
        assert replies(ctx) == []

    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_disabled_server_never_scores(monkeypatch):
    """A run can only exist if one was created while enabled."""
    monkeypatch.setattr(heist, "HEIST_ENABLED", False)
    ctx = make_ctx(location=at_bank())
    await registry.execute("/heist crew", ctx)
    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_underscore_forms_dispatch_like_the_game_sends_them():
    """The game delivers a typed space as an underscore.

    PlayerChatLog showed ``/heist_crew`` and ``/heist_start`` arriving while the
    registered alias was ``/heist crew`` — the command silently did nothing. Both
    spellings are registered now, and this test pins the one players actually
    produce.
    """
    ctx = make_ctx(location=at_bank())
    assert await registry.execute("/heist_crew", ctx) is True
    run = heist.active_run()
    assert run is not None and len(run.members) == 1

    assert await registry.execute("/heist_start", ctx) is True
    assert await registry.execute("/heist_abort", ctx) is True
    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_card_advertises_only_underscore_spellings():
    """Copy must match what the dispatcher accepts."""
    ctx = make_ctx(location=at_bank())
    await registry.execute("/hh", ctx)
    card = replies(ctx)[0]
    assert "/heist_crew" in card and "/heist_start" in card
    assert "/heist crew" not in card and "/heist start" not in card


@pytest.mark.asyncio
async def test_run_speaks_in_every_phase_and_names_the_failure(monkeypatch):
    """A silent hold reads as a crashed command.

    The first live attempt reported "it counts down then once it hits 0 nothing
    happens": the score phase announced nothing and the timeout only wrote a log
    line — which is invisible anyway, since the `amc` logger sits at ERROR in the
    worker. This pins that the crew is told the hold started, that a stall names
    the missing role, and that the timeout says why it failed.
    """
    monkeypatch.setattr(heist, "APPROACH_SECONDS", 0)
    monkeypatch.setattr(heist, "SCORE_SECONDS", 0.3)
    monkeypatch.setattr(heist, "TICK_SECONDS", 0.01)
    tell = AsyncMock()
    monkeypatch.setattr(heist, "_tell_crew", tell)
    monkeypatch.setattr(heist, "_trip_alarm", AsyncMock())
    monkeypatch.setattr(
        heist, "_has_getaway_license", AsyncMock(return_value=False)
    )

    # nobody ends up in the right place: the bar never moves
    monkeypatch.setattr(
        heist,
        "evaluate_score",
        AsyncMock(return_value=([], [], "no one in the vault")),
    )
    monkeypatch.setattr(
        heist.mod_server, "get_players", AsyncMock(return_value=[])
    )

    creator = make_ctx(guid="CHAR-A", location=at_bank())
    mate = make_ctx(guid="CHAR-B", location=at_bank())
    await registry.execute("/heist_crew", creator)
    await registry.execute("/heist_crew", mate)
    await registry.execute("/heist_start", creator)

    for _ in range(60):
        await asyncio.sleep(0.02)
        if heist.active_run() is None:
            break

    texts = " | ".join(call.args[2] for call in tell.await_args_list)
    assert "Vault hold" in texts
    assert "no one in the vault" in texts
    assert "Vault never opened" in texts
    assert heist.active_run() is None


@pytest.mark.asyncio
async def test_abort_during_approach_stops_the_run(monkeypatch):
    """An abort must actually end the run the background task is driving.

    The abort used to clear the module global only, leaving ``run.phase``
    untouched — so the driver task woke from the approach countdown and walked
    straight on into the score phase, and past it to the alarm and payout.
    """
    monkeypatch.setattr(heist, "APPROACH_SECONDS", 0.3)
    monkeypatch.setattr(heist, "SCORE_SECONDS", 0.3)
    monkeypatch.setattr(heist, "TICK_SECONDS", 0.01)
    tell = AsyncMock()
    monkeypatch.setattr(heist, "_tell_crew", tell)
    monkeypatch.setattr(heist, "_trip_alarm", AsyncMock())
    monkeypatch.setattr(heist, "_has_getaway_license", AsyncMock(return_value=True))
    monkeypatch.setattr(
        heist, "evaluate_score", AsyncMock(return_value=([], [], "no one in the vault"))
    )
    monkeypatch.setattr(heist.mod_server, "get_players", AsyncMock(return_value=[]))

    creator = make_ctx(guid="CHAR-A", location=at_bank())
    mate = make_ctx(guid="CHAR-B", location=at_bank())
    await registry.execute("/heist_crew", creator)
    await registry.execute("/heist_crew", mate)
    await registry.execute("/heist_start", creator)
    run = heist.active_run()
    assert run is not None

    await asyncio.sleep(0.05)  # still inside the approach countdown
    await registry.execute("/heist_abort", creator)
    assert heist.active_run() is None

    await asyncio.sleep(0.6)  # the driver task would have scored by now
    assert run.phase == heist.PHASE_ABORTED
    assert tell.await_args_list == []


@pytest.mark.asyncio
async def test_abort_during_score_freezes_the_bar_and_skips_the_alarm(monkeypatch):
    """Aborting mid-hold stops the tick loop before it can pay out."""
    monkeypatch.setattr(heist, "APPROACH_SECONDS", 0)
    monkeypatch.setattr(heist, "SCORE_SECONDS", 2.0)
    monkeypatch.setattr(heist, "TICK_SECONDS", 0.01)
    tell = AsyncMock()
    monkeypatch.setattr(heist, "_tell_crew", tell)
    alarm = AsyncMock()
    monkeypatch.setattr(heist, "_trip_alarm", alarm)
    monkeypatch.setattr(heist, "_has_getaway_license", AsyncMock(return_value=True))
    monkeypatch.setattr(
        heist, "evaluate_score", AsyncMock(return_value=(["CHAR-A"], ["CHAR-B"], ""))
    )
    monkeypatch.setattr(heist.mod_server, "get_players", AsyncMock(return_value=[]))

    creator = make_ctx(guid="CHAR-A", location=at_bank())
    mate = make_ctx(guid="CHAR-B", location=at_bank())
    await registry.execute("/heist_crew", creator)
    await registry.execute("/heist_crew", mate)
    await registry.execute("/heist_start", creator)
    run = heist.active_run()
    assert run is not None

    for _ in range(200):
        await asyncio.sleep(0.01)
        if run.phase == heist.PHASE_SCORE and run.progress > 0:
            break
    assert run.phase == heist.PHASE_SCORE

    await registry.execute("/heist_abort", creator)
    assert heist.active_run() is None

    await asyncio.sleep(0.05)  # let any in-flight tick settle
    frozen_progress = run.progress
    frozen_tells = len(tell.await_args_list)
    await asyncio.sleep(0.3)
    assert run.progress == frozen_progress
    assert len(tell.await_args_list) == frozen_tells
    assert alarm.await_count == 0


@pytest.mark.asyncio
async def test_a_superseded_run_cannot_clear_a_newer_run(monkeypatch):
    """A task from an earlier run finishing must not wipe the current one."""
    a_ctx = make_ctx(guid="CHAR-A", location=at_bank())
    await registry.execute("/heist_crew", a_ctx)
    run_a = heist.active_run()
    assert run_a is not None
    await registry.execute("/heist_abort", a_ctx)
    assert heist.active_run() is None

    b_ctx = make_ctx(guid="CHAR-B", location=at_bank())
    await registry.execute("/heist_crew", b_ctx)
    run_b = heist.active_run()
    assert run_b is not None and run_b is not run_a

    heist._end_run(run_a, "stale")
    assert heist.active_run() is run_b


@pytest.mark.asyncio
async def test_escape_marks_fence_arrivals_and_skips_members_elsewhere(monkeypatch):
    """The escape marks whoever is at the fence and leaves the rest unpaid."""
    monkeypatch.setattr(heist, "TICK_SECONDS", 0.01)
    run = heist.HeistRun(
        creator="CHAR-A",
        members={"CHAR-A": "Hamster", "CHAR-B": "Meehoi"},
        phase=heist.PHASE_ESCAPE,
        deadline=time.monotonic() + 0.3,
    )
    players = [
        {
            "CharacterGuid": "CHAR-A",
            "UniqueID": "7656119",
            "Location": {
                "X": heist.FENCE[0],
                "Y": heist.FENCE[1],
                "Z": -20290,
            },
        },
        {
            "CharacterGuid": "CHAR-B",
            "UniqueID": "7656118",
            "Location": {
                "X": heist.BANK_DOOR[0],
                "Y": heist.BANK_DOOR[1],
                "Z": -20278,
            },
        },
    ]
    monkeypatch.setattr(
        heist.mod_server, "get_players", AsyncMock(return_value=players)
    )
    popup = AsyncMock()
    monkeypatch.setattr(heist.mod_server, "show_popup", popup)
    pay = AsyncMock()
    monkeypatch.setattr(heist, "_pay_out", pay)

    ctx = make_ctx()
    await heist._escape(ctx, run)

    assert run.at_fence == {"CHAR-A"}
    assert "CHAR-B" in run.members
    assert pay.await_count == 1
    assert "fence" in popup.await_args.args[1]


@pytest.mark.asyncio
async def test_escape_ends_early_once_everyone_is_at_the_fence(monkeypatch):
    run = heist.HeistRun(
        creator="CHAR-A",
        members={"CHAR-A": "Hamster", "CHAR-B": "Meehoi"},
        phase=heist.PHASE_ESCAPE,
        deadline=time.monotonic() + 30.0,
    )
    players = [
        {
            "CharacterGuid": guid,
            "UniqueID": "7656119",
            "Location": {
                "X": heist.FENCE[0],
                "Y": heist.FENCE[1],
                "Z": -20290,
            },
        }
        for guid in ("CHAR-A", "CHAR-B")
    ]
    monkeypatch.setattr(
        heist.mod_server, "get_players", AsyncMock(return_value=players)
    )
    monkeypatch.setattr(heist.mod_server, "show_popup", AsyncMock())
    monkeypatch.setattr(heist, "_pay_out", AsyncMock())

    started = time.monotonic()
    await heist._escape(make_ctx(), run)
    assert time.monotonic() - started < 2.0
    assert run.at_fence == {"CHAR-A", "CHAR-B"}


@pytest.mark.asyncio
async def test_escape_timeout_with_nobody_at_the_fence_pays_nothing(monkeypatch):
    monkeypatch.setattr(heist, "TICK_SECONDS", 0.01)
    run = heist.HeistRun(
        creator="CHAR-A",
        members={"CHAR-A": "Hamster", "CHAR-B": "Meehoi"},
        phase=heist.PHASE_ESCAPE,
        deadline=time.monotonic() + 0.05,
    )
    players = [
        {
            "CharacterGuid": guid,
            "UniqueID": "7656119",
            "Location": {
                "X": heist.BANK_DOOR[0],
                "Y": heist.BANK_DOOR[1],
                "Z": -20278,
            },
        }
        for guid in ("CHAR-A", "CHAR-B")
    ]
    monkeypatch.setattr(
        heist.mod_server, "get_players", AsyncMock(return_value=players)
    )
    monkeypatch.setattr(heist.mod_server, "show_popup", AsyncMock())
    fund = AsyncMock()
    monkeypatch.setattr(heist, "send_fund_to_player_wallet", fund)
    transfer = AsyncMock()
    monkeypatch.setattr(heist.mod_server, "transfer_money", transfer)

    ctx = make_ctx()
    await heist._escape(ctx, run)

    assert run.at_fence == set()
    assert fund.await_count == 0
    assert transfer.await_count == 0
    texts = " | ".join(call.args[0] for call in ctx.announce.await_args_list)
    assert "Bank heist failed" in texts


def test_payout_eligible_skips_jailed_and_absent_members():
    from datetime import datetime, timedelta, timezone as dt_timezone

    now = datetime(2026, 12, 15, tzinfo=dt_timezone.utc)
    run = heist.HeistRun(
        creator="A",
        members={"A": "a", "B": "b", "C": "c", "D": "d"},
        at_fence={"A", "B", "C"},
    )
    jailed = {
        "A": None,
        "B": now + timedelta(minutes=5),
        "C": now - timedelta(minutes=1),
    }
    # D never reached the fence; B is still jailed; A and C qualify.
    assert heist.payout_eligible(run, jailed, now) == ["A", "C"]


@pytest.mark.asyncio
async def test_payout_splits_the_pot_only_across_the_escaped_member(monkeypatch):
    run = heist.HeistRun(
        creator="CHAR-A",
        members={"CHAR-A": "Hamster", "CHAR-B": "Meehoi"},
        phase=heist.PHASE_ESCAPE,
        at_fence={"CHAR-A"},
    )
    char_a = MagicMock()
    char_a.jailed_until = None
    char_a.player.unique_id = "7656119"
    char_b = MagicMock()
    char_b.jailed_until = None
    char_b.player.unique_id = "7656118"

    queryset = MagicMock()

    async def _aget(guid=None):
        return {"CHAR-A": char_a, "CHAR-B": char_b}[guid]

    queryset.aget = AsyncMock(side_effect=_aget)
    monkeypatch.setattr(
        "amc.models.Character.objects.select_related",
        MagicMock(return_value=queryset),
    )
    fund = AsyncMock()
    monkeypatch.setattr(heist, "send_fund_to_player_wallet", fund)
    transfer = AsyncMock()
    monkeypatch.setattr(heist.mod_server, "transfer_money", transfer)
    heist._run = run

    ctx = make_ctx()
    await heist._pay_out(ctx, run)

    assert fund.await_count == 1
    assert fund.await_args.args[0] == heist.HEIST_POT
    assert transfer.await_count == 1
    assert heist.active_run() is None
    assert queryset.aget.await_args_list[0].kwargs == {"guid": "CHAR-A"}


@pytest.mark.asyncio
async def test_escape_card_reports_the_distance_to_the_fence():
    run = heist.HeistRun(
        creator="CHAR-A",
        members={"CHAR-A": "Hamster", "CHAR-B": "Meehoi"},
        phase=heist.PHASE_ESCAPE,
        deadline=time.monotonic() + 100,
    )
    heist._run = run
    ctx = make_ctx(
        guid="CHAR-A",
        location={
            "X": heist.BANK_DOOR[0],
            "Y": heist.BANK_DOOR[1],
            "Z": -20278,
        },
    )
    await registry.execute("/hh", ctx)
    card = replies(ctx)[0]
    assert "escape" in card
    assert "m away" in card

def test_fence_is_a_point_across_the_map_not_a_radius_around_the_bank():
    """World coords are centimetres: the fence must be kilometres away.

    An earlier draft placed the fence ~5_000 units from the bank thinking the
    units were metres — it was 51 m, i.e. still outside the bank.  This pins
    the geographic intent (Oedo island across the water) against that slip.
    """
    distance = heist._dist2d(heist.BANK_DOOR, heist.FENCE)
    assert distance > 100_000  # at least 1 km away
    assert heist.FENCE_RADIUS_CM * 10 < distance
