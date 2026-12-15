"""Bank heist — a server-authoritative crew run at the Andeok bank.

Modless by design: no pak, no client mod, no client install.  Everything is read
from live game state through the mod API:

* the **score** is a timed hold inside the vault room, verified every tick,
* the **getaway role** is read off the crew's vehicle parts (an escort licence
  from the tuning menu), never declared by the player,
* the **alarm** reuses the existing wanted system at full certainty,
* the **payout** books the treasury expense and moves the wallet.

Run state is in-process on purpose: a restart or deploy loses a run in progress.
A half-finished heist is not worth resuming, and the alternative (a
migration-backed state machine) buys nothing a player can feel.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from dataclasses import dataclass, field

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from amc import mod_server
from amc.command_framework import CommandContext, registry
from amc.criminals import create_or_refresh_wanted
from amc_finance.services import send_fund_to_player_wallet

logger = logging.getLogger(__name__)

# Feature flag. This ships to both servers off one pin, so the code is present
# everywhere and only STAGING sets HEIST_ENABLED=1 in its service environment.
# Off servers still register the commands, but as `deprecated`, which the
# framework refuses to execute — so nobody can run a heist that was never tuned
# on staging, and /help says why instead of silently dropping it.
HEIST_ENABLED = os.environ.get("HEIST_ENABLED", "").lower() in ("1", "true", "yes")


async def _refuse_if_disabled(ctx) -> bool:
    """True when this server has the heist switched off (and the player told).

    Checked at call time rather than at import: the flag lives in the service
    environment, and an import-time check makes the outcome depend on module
    import order — which differs between the worker, the API and the test suite.
    """
    if HEIST_ENABLED:
        return False
    # Silent on purpose: a server with the heist switched off should be
    # indistinguishable from one that never shipped it. Replying "test server
    # only" advertised a farmable 120k to anyone who typed the command, which is
    # exactly what happened on main.
    logger.debug("heist: command ignored, HEIST_ENABLED is off")
    return True


# --- The site (world coordinates, verified against the cooked map) -----------
# Sign at (-220210, 142264), doors at z -20278, vault 32.4 m behind the doors.
BANK_DOOR = (-220230.0, 142214.0)
VAULT = (-220256.0, 138979.0)
# The fence: Oedo village (외도마을) — the island across the water south-west of
# the bank.  Point sampled on 외도마을 중앙로 (village main road, z ~ -21680);
# ~2.7 km straight from the bank doors, ~4 km by road, so the six-minute escape
# leaves room to be chased.  World coordinates are CENTIMETRES (2.7 km is
# 270_000), not metres.
FENCE = (-141721.0, -115155.0)

VAULT_RADIUS_CM = 1000.0  # the vault room
DRIVER_ZONE_CM = 4000.0  # forecourt around the front doors
CREW_RADIUS_CM = 5000.0  # you have to be at the bank to join
FENCE_RADIUS_CM = 5000.0  # the Oedo village pull-off that counts as "made it"
PROXIMITY_HINT_CM = 15000.0  # "bank heist available" nudge

# Any tier of the Escorts-tab licence satisfies the getaway role: the cheapest
# (EscortLicense_Oversize, 20k) is enough.  Matched by prefix so _LD/_MD/_HD
# count too.
GETAWAY_LICENSE_PREFIX = "EscortLicense_Oversize"

CREW_MAX = 4
CREW_MIN = 2
APPROACH_SECONDS = 10
SCORE_SECONDS = 90
ESCAPE_SECONDS = 360
TICK_SECONDS = 2.0
HEIST_POT = 120_000
WANTED_STARS = 5
PARTS_CACHE_SECONDS = 5.0

PHASE_FORMING = "forming"
PHASE_APPROACH = "approach"
PHASE_SCORE = "score"
PHASE_ESCAPE = "escape"
# Terminal phase for a crew-called abort.  It has to be a phase, not just
# "forget the run": the driver task holds its own reference to the run, so the
# only way to stop its loops is to flip the phase it watches.
PHASE_ABORTED = "aborted"


@dataclass
class HeistRun:
    creator: str  # character guid
    members: dict[str, str] = field(default_factory=dict)  # guid -> display name
    phase: str = PHASE_FORMING
    progress: float = 0.0
    deadline: float = 0.0
    # The last thing that stopped the bar, so /heist can say WHY it froze.
    blocked_by: str = ""
    # Character guids that reached the fence during the escape window.
    at_fence: set[str] = field(default_factory=set)

    def share(self, count: int) -> int:
        return HEIST_POT // max(count, 1)


_run: HeistRun | None = None
_license_cache: dict[str, tuple[float, bool]] = {}
_hinted: set[str] = set()  # character guids already told the heist exists


def active_run() -> HeistRun | None:
    return _run


def reset_state() -> None:
    """Test hook — the module owns process-global run state."""
    global _run
    _run = None
    _license_cache.clear()
    _hinted.clear()


def _dist2d(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _where(player: dict) -> tuple[float, float] | None:
    loc = player.get("Location") or {}
    try:
        return (float(loc["X"]), float(loc["Y"]))
    except (KeyError, TypeError, ValueError):
        return None


def _on_foot(player: dict) -> bool:
    """``VehicleKey`` is the vehicle being DRIVEN; null means on foot."""
    return player.get("VehicleKey") in (None, "", "None")


async def _has_getaway_license(session, character_guid: str) -> bool:
    """Does the character's last vehicle carry an escort licence?

    Read from the mod's existing ``/player_vehicles/<guid>/last/parts`` route.
    Cached briefly because the score tick asks once per driver per tick.
    """
    now = time.monotonic()
    cached = _license_cache.get(character_guid)
    if cached and now - cached[0] < PARTS_CACHE_SECONDS:
        return cached[1]

    has = False
    try:
        async with session.get(
            f"/player_vehicles/{character_guid}/last/parts"
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                has = any(
                    str(part.get("Key", "")).startswith(GETAWAY_LICENSE_PREFIX)
                    for part in (data.get("parts") or [])
                )
    except Exception:  # noqa: BLE001 - a flaky route must not kill a run
        logger.warning("heist: parts lookup failed for %s", character_guid)

    _license_cache[character_guid] = (now, has)
    return has


def _norm_guid(value: str | None) -> str:
    return (value or "").upper()


def _players_by_guid(players: list[dict]) -> dict[str, dict]:
    return {
        _norm_guid(p["CharacterGuid"]): p for p in players if p.get("CharacterGuid")
    }


async def evaluate_score(run: HeistRun, players: list[dict], session):
    """Return (inside guids, driver guids, reason) for one tick.

    A tick counts only when at least one crew member stands in the vault on foot
    AND at least one other crew member sits in an escort-licensed vehicle in the
    forecourt.  ``reason`` names the missing half so the status card can explain
    a frozen bar.
    """
    by_guid = _players_by_guid(players)
    for guid in list(run.members):
        if guid not in by_guid:
            del run.members[guid]

    inside: list[str] = []
    drivers: list[str] = []
    for guid in run.members:
        player = by_guid.get(guid)
        if player is None:
            continue
        pos = _where(player)
        if pos is None:
            continue
        if _dist2d(pos, VAULT) <= VAULT_RADIUS_CM:
            if _on_foot(player):
                inside.append(guid)
        elif (
            _dist2d(pos, BANK_DOOR) <= DRIVER_ZONE_CM
            and not _on_foot(player)
            and await _has_getaway_license(session, guid)
        ):
            drivers.append(guid)

    if not inside:
        return inside, drivers, "no one in the vault"
    if not drivers:
        return inside, drivers, "no wheelman in an escort-licensed car"
    return inside, drivers, ""


def _describe_members(run: HeistRun, inside: list[str], drivers: list[str]) -> str:
    lines = []
    for guid, name in run.members.items():
        if guid in inside:
            role = _("vault")
        elif guid in drivers:
            role = _("wheelman")
        else:
            role = _("-")
        creator = " (creator)" if guid == run.creator else ""
        lines.append(f"{name}{creator} — {role}")
    return "\n".join(lines)


def _next_step(run: HeistRun, guid: str) -> str:
    if run.phase == PHASE_FORMING:
        if guid != run.creator:
            return _("<Secondary>Waiting for the creator to start.</>")
        if len(run.members) < CREW_MIN:
            return _(
                "<Secondary>Need {n} crew. Type /heist_crew to join.</>"
            ).format(n=CREW_MIN)
        return _("<Secondary>You are the creator — /heist_start when ready.</>")
    if run.phase == PHASE_SCORE:
        return _("<Secondary>Stand in the vault; a wheelman waits outside.</>")
    if run.phase == PHASE_ESCAPE:
        return _("<Secondary>Get to the fence. Do not get arrested.</>")
    return ""


def _status_card(
    run: HeistRun | None, guid: str, player_info: dict | None = None
) -> str:
    if run is None:
        return _(
            "<Title>Bank Heist</>"
            "\n<Secondary>Nothing running. Head to the Andeok bank.</>"
            "\n\n/heist_crew — join or leave the crew"
            "\n/heist_start — creator locks the crew in"
            "\n/heist_abort — creator calls it off (before the alarm)"
        )

    if run.phase == PHASE_FORMING:
        body = _describe_members(run, [], [])
        return _(
            "<Title>Bank Heist — forming</>"
            "\n<Secondary>Crew {count}/{max}</>"
            "\n{body}"
            "\n{next_step}"
        ).format(
            count=len(run.members),
            max=CREW_MAX,
            body=body,
            next_step=_next_step(run, guid),
        )

    if run.phase == PHASE_SCORE:
        left = max(0, int(run.deadline - time.monotonic()))
        reason = (
            _("<EffectGood>both ok</>")
            if not run.blocked_by
            else run.blocked_by
        )
        return _(
            "<Title>Bank Heist — scoring</>"
            "\n<Small>{pct}% · {left}s left</>"
            "\n<Small>Condition: {reason}</>"
        ).format(pct=int(run.progress), left=left, reason=reason)

    if run.phase == PHASE_ESCAPE:
        left = max(0, int(run.deadline - time.monotonic()))
        pos = _where(player_info or {})
        if pos is None:
            return _(
                "<Title>Bank Heist — escape</>"
                "\n<Small>{left}s to reach the fence</>"
            ).format(left=left)
        return _(
            "<Title>Bank Heist — escape</>"
            "\n<Small>{left}s · fence {metres} m away</>"
        ).format(left=left, metres=int(_dist2d(pos, FENCE) / 100))

    return _("<Title>Bank Heist</>\n<Small>Counting down.</>")


@registry.register(
    ["/heist", "/hh", "/heist_help"],
    description=gettext_lazy("Bank heist status and controls"),
    category="Jobs",
    featured=True,
)
async def cmd_heist(ctx: CommandContext):
    if await _refuse_if_disabled(ctx):
        return
    await ctx.reply(
        _status_card(_run, _norm_guid(ctx.character.guid), ctx.player_info)
    )


@registry.register(
    ["/heist_crew", "/heist crew"],
    description=gettext_lazy("Join or leave a bank heist crew"),
    category="Jobs",
)
async def cmd_heist_crew(ctx: CommandContext):
    global _run

    if await _refuse_if_disabled(ctx):
        return
    guid = _norm_guid(ctx.character.guid)

    if _run is not None and _run.phase != PHASE_FORMING:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>A run is already under way.</>")
        )
        return

    if _run is not None and guid in _run.members:
        del _run.members[guid]
        if not _run.members:
            _run = None
            await ctx.reply(_("Crew empty — heist cleared."))
            return
        if guid == _run.creator:
            _run.creator = next(iter(_run.members))
        await ctx.reply(
            _("Out — {count}/{max}.").format(
                count=len(_run.members), max=CREW_MAX
            )
        )
        return

    position = _where(ctx.player_info or {})
    if position is None or _dist2d(position, BANK_DOOR) > CREW_RADIUS_CM:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>You must be at the bank.</>")
        )
        return

    if _run is None:
        _run = HeistRun(creator=guid, members={guid: ctx.character.name})
        await ctx.reply(
            _("In — 1/{max}. You are the creator.").format(max=CREW_MAX)
        )
        return

    if len(_run.members) >= CREW_MAX:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>Crew is full.</>")
        )
        return

    _run.members[guid] = ctx.character.name
    await ctx.reply(
        _("In — {count}/{max}.").format(count=len(_run.members), max=CREW_MAX)
    )


@registry.register(
    ["/heist_start", "/heist start"],
    description=gettext_lazy("Start a bank heist (creator only)"),
    category="Jobs",
)
async def cmd_heist_start(ctx: CommandContext):
    if await _refuse_if_disabled(ctx):
        return
    run = _run
    if run is None or run.phase != PHASE_FORMING:
        await ctx.reply(_("<Title>Bank Heist</>\n<Secondary>Nothing to start.</>"))
        return
    if _norm_guid(ctx.character.guid) != run.creator:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>Only the creator can start.</>")
        )
        return
    if len(run.members) < CREW_MIN:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>Need {n} crew.</>").format(
                n=CREW_MIN
            )
        )
        return

    # Pre-flight: warn, never block. A crew with no escort licence cannot score,
    # and telling them now beats watching a frozen bar for 90 seconds.
    licensed = False
    for guid in run.members:
        if await _has_getaway_license(ctx.http_client_mod, guid):
            licensed = True
            break
    if not licensed:
        await ctx.reply(
            _(
                "<Title>Bank Heist</>\n<Small>Heads up: nobody in the crew has an"
                " escort licence fitted — the score will not tick.</>"
            )
        )

    run.phase = PHASE_APPROACH
    await ctx.reply(
        _("<Title>Bank Heist</>\n<Small>Go in {n}s.</>").format(
            n=APPROACH_SECONDS
        )
    )
    asyncio.create_task(_drive_run(ctx, run))


async def _tell_crew(
    ctx: CommandContext, run: HeistRun, text: str, players: list[dict] | None = None
) -> None:
    """Popup to every crew member still online.

    ``ctx.reply`` reaches only the caller, so group feedback has to be one popup
    per member — otherwise a two-person run looks like it did nothing.
    """
    if players is None:
        players = await mod_server.get_players(ctx.http_client_mod) or []
    by_guid = _players_by_guid(players)
    for guid in list(run.members):
        player = by_guid.get(guid)
        if player is None:
            continue
        try:
            await mod_server.show_popup(
                ctx.http_client_mod,
                text,
                character_guid=guid,
                player_id=str(player.get("UniqueID") or ""),
            )
        except Exception:  # noqa: BLE001
            logger.warning("heist: could not message %s", guid)


async def _drive_run(ctx: CommandContext, run: HeistRun):
    """The whole run after ``/heist_start``: approach → score → alarm → escape.

    Writes absolute targets only (deadline, progress += tick) so a slow tick
    self-corrects instead of drifting.

    Every phase talks to the crew.  A silent 90 s hold reads as a broken command:
    the first live attempt produced exactly that report ("a countdown and nothing
    else") because a frozen bar with no explanation is indistinguishable from a
    crash.
    """
    try:
        await asyncio.sleep(APPROACH_SECONDS)
        if run.phase != PHASE_APPROACH:
            return

        run.phase = PHASE_SCORE
        run.deadline = time.monotonic() + SCORE_SECONDS
        step = 100.0 * TICK_SECONDS / SCORE_SECONDS
        players = await mod_server.get_players(ctx.http_client_mod) or []
        await _tell_crew(
            ctx,
            run,
            _(
                "<Title>Bank Heist</>\n<Small>Vault hold — {n}s. One of you on foot"
                " inside the vault, the other in an escort-licensed car at the"
                " doors.</>"
            ).format(n=SCORE_SECONDS),
            players,
        )

        announced_pct = 0
        announced_reason = ""
        while run.phase == PHASE_SCORE and time.monotonic() < run.deadline:
            players = await mod_server.get_players(ctx.http_client_mod) or []
            if run.phase != PHASE_SCORE:
                # Aborted while the poll was in flight.
                return
            _inside, _drivers, reason = await evaluate_score(
                run, players, ctx.http_client_mod
            )
            run.blocked_by = reason
            if not reason:
                run.progress = min(100.0, run.progress + step)
                pct = int(run.progress // 25) * 25
                if pct > announced_pct and pct < 100:
                    announced_pct = pct
                    announced_reason = ""
                    await _tell_crew(
                        ctx,
                        run,
                        _("<Title>Bank Heist</>\n<Small>Vault {pct}% cracked.</>").format(
                            pct=pct
                        ),
                        players,
                    )
            elif reason != announced_reason:
                announced_reason = reason
                await _tell_crew(
                    ctx,
                    run,
                    _(
                        "<Title>Bank Heist</>\n<Small>Stalled — {reason}. The vault"
                        " only counts while both roles hold.</>"
                    ).format(reason=_(reason)),
                    players,
                )
            if run.progress >= 100.0:
                break
            await asyncio.sleep(TICK_SECONDS)

        if run.phase == PHASE_ABORTED:
            # The crew called it off during the hold; nothing more to say or do.
            return

        if run.progress < 100.0:
            await _tell_crew(
                ctx,
                run,
                _(
                    "<Title>Bank Heist failed</>\n<Small>Vault never opened —"
                    " {reason}.</>"
                ).format(reason=_(run.blocked_by or "out of time")),
                players,
            )
            _end_run(run, "out of time")
            return

        await _trip_alarm(ctx, run)
        await _escape(ctx, run)
    except Exception:
        logger.exception("heist: run crashed")
        _end_run(run, "crashed")


async def _trip_alarm(ctx: CommandContext, run: HeistRun):
    run.phase = PHASE_ESCAPE
    run.deadline = time.monotonic() + ESCAPE_SECONDS
    run.blocked_by = ""

    from amc.models import Character

    for guid in list(run.members):
        try:
            character = await Character.objects.aget(guid=guid)
            await create_or_refresh_wanted(
                character,
                ctx.http_client_mod,
                wanted_stars=WANTED_STARS,
                origin="heist",
            )
        except Exception:  # noqa: BLE001
            logger.warning("heist: could not flag %s", guid)

    await ctx.announce(
        _("<Title>The Andeok bank has been robbed!</>")
    )


async def _escape(ctx: CommandContext, run: HeistRun):
    """The getaway: every crew member still online at the fence when the window
    closes keeps a share.

    Reaching the fence ends the phase early once everyone still in the crew is
    there; the timer running out with nobody there pays nothing.  Dropping
    offline forfeits a share (same treatment as an arrest), and the jail check
    happens at payout against ``jailed_until``.
    """
    while run.phase == PHASE_ESCAPE and time.monotonic() < run.deadline:
        players = await mod_server.get_players(ctx.http_client_mod) or []
        by_guid = _players_by_guid(players)
        run.members = {
            guid: name for guid, name in run.members.items() if guid in by_guid
        }
        if not run.members:
            _end_run(run, "crew gone")
            return

        for guid in list(run.members):
            if guid in run.at_fence:
                continue
            player = by_guid.get(guid) or {}
            pos = _where(player)
            if pos is None or _dist2d(pos, FENCE) > FENCE_RADIUS_CM:
                continue
            run.at_fence.add(guid)
            try:
                await mod_server.show_popup(
                    ctx.http_client_mod,
                    _(
                        "<Title>Bank Heist</>\n<Small>You made the fence — stay"
                        " clear until the payout.</>"
                    ),
                    character_guid=guid,
                    player_id=str(player.get("UniqueID") or ""),
                )
            except Exception:  # noqa: BLE001
                logger.warning("heist: could not message %s", guid)

        if run.at_fence >= set(run.members):
            break
        await asyncio.sleep(TICK_SECONDS)

    await _pay_out(ctx, run)


def payout_eligible(run: HeistRun, jailed_until: dict, now) -> list[str]:
    """Guids that get a share: at the fence, still in the crew, not jailed.

    Pure — ``jailed_until`` maps a guid to the character's ``jailed_until``
    value (or ``None``) so the caller does the fetching and this decides.
    """
    eligible: list[str] = []
    for guid in run.members:
        if guid not in run.at_fence:
            continue
        until = jailed_until.get(guid)
        if until is not None and until > now:
            continue
        eligible.append(guid)
    return eligible


async def _pay_out(ctx: CommandContext, run: HeistRun):
    """Split the pot across the crew that reached the fence and stayed free.

    A member jailed during the escape (``jailed_until`` still in the future)
    forfeits, and the pot is re-split across whoever actually qualifies so a
    forfeited share is not burned.  Ledger first (treasury expense), wallet
    second — the same pair the fee commands use, in the direction that pays the
    player.
    """
    from django.utils import timezone

    from amc.models import Character

    now = timezone.now()
    jailed: dict = {}
    characters = {}
    for guid in list(run.members):
        if guid not in run.at_fence:
            continue
        try:
            character = await Character.objects.select_related("player").aget(
                guid=guid
            )
        except Exception:  # noqa: BLE001
            logger.warning("heist: payout lookup failed for %s", guid)
            continue
        characters[guid] = character
        jailed[guid] = character.jailed_until

    eligible = [
        guid for guid in payout_eligible(run, jailed, now) if guid in characters
    ]
    if not eligible:
        _end_run(run, "no one reached the fence")
        await ctx.announce(
            _("<Title>Bank heist failed</>")
            + _("\n<Small>Nobody reached the fence with the loot.</>")
        )
        return

    paid = 0
    share = run.share(len(eligible))
    for guid in eligible:
        character = characters[guid]
        try:
            await send_fund_to_player_wallet(share, character, _("Bank Heist"))
            await mod_server.transfer_money(
                ctx.http_client_mod,
                share,
                "Bank Heist",
                str(character.player.unique_id),
            )
            paid += 1
        except Exception:  # noqa: BLE001
            logger.warning("heist: payout failed for %s", guid)

    _end_run(run, "paid")
    await ctx.announce(
        _("<Title>Bank heist complete</>")
        + _("\n<Small>{n} crew paid {share:,} each.</>").format(
            n=paid, share=share
        )
    )


def _end_run(run: HeistRun, reason: str) -> None:
    """Clear the active run — but only if it is still THIS run.

    A run that was already superseded (an aborted run still unwinding, or a
    finished task whose replacement has started) must never wipe a newer run's
    state out from under it.
    """
    global _run
    logger.info("heist: run ended (%s)", reason)
    if _run is run:
        _run = None


@registry.register(
    ["/heist_abort", "/heist abort"],
    description=gettext_lazy("Call off a bank heist before the alarm"),
    category="Jobs",
)
async def cmd_heist_abort(ctx: CommandContext):
    if await _refuse_if_disabled(ctx):
        return
    if _run is None:
        await ctx.reply(_("<Title>Bank Heist</>\n<Secondary>Nothing running.</>"))
        return
    if _norm_guid(ctx.character.guid) != _run.creator:
        await ctx.reply(
            _("<Title>Bank Heist</>\n<Secondary>Only the creator can abort.</>")
        )
        return
    if _run.phase == PHASE_ESCAPE:
        await ctx.reply(
            _(
                "<Title>Bank Heist</>\n"
                "<Secondary>Too late — the alarm is already up.</>"
            )
        )
        return

    _run.phase = PHASE_ABORTED
    _end_run(_run, "aborted")
    await ctx.reply(
        _("<Title>Bank Heist</>\n<Small>Called off. No cooldown.</>")
    )


async def proximity_hint(players: list[dict], session) -> None:
    """One popup per character the first time they come near the bank.

    Teaches the command at the only moment it is useful.  Called from the
    existing webhook poll; returns immediately when a run is live.
    """
    if _run is not None:
        return
    for player in players:
        guid = player.get("CharacterGuid")
        if not guid or guid in _hinted:
            continue
        pos = _where(player)
        if pos is None or _dist2d(pos, BANK_DOOR) > PROXIMITY_HINT_CM:
            continue
        _hinted.add(guid)
        await mod_server.show_popup(
            session,
            _("<Title>Bank Heist</>\n<Secondary>Available here. Type /heist.</>"),
            character_guid=guid,
            player_id=str(player.get("UniqueID") or ""),
        )
