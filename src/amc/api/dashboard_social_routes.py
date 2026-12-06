"""Dashboard social, community, criminals board, and credits endpoints.

Endpoints: EP-41 (criminals), EP-72 (thank), EP-73 (thanks), plus
dashboard-scoped ``/community`` and ``/credits`` summary endpoints.
"""

from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from ninja import Query, Router, Schema

from amc.api.dashboard_deps import (
    ErrorResponse,
    require_member,
    resolve_character,
)
from amc.api.dashboard_write_support import (
    MAX_CHARACTER_GUID_LENGTH,
    check_rate_limit,
    record_audit,
    require_online_character,
)
from amc.api.player_positions_common import get_players_mod
from amc.criminals import compute_stars
from amc.game_server import get_players
from amc.mod_server import FAST_TIMEOUT, send_system_message
from amc.models import Character, NewsItem, Player, PoliceSession, Thank, Wanted
from amc.player_tags import strip_all_tags
from amc.special_cargo import (
    calculate_boss_cut_ratio,
    calculate_criminal_level,
    wanted_trigger_chance,
)
from amc_backend.dashboard_auth import DashboardJWTBearer

logger = logging.getLogger(__name__)

dashboard_social_router = Router(tags=["dashboard-social"])

ONLINE_WINDOW_SECONDS = 60
THANK_COOLDOWN_SECONDS = 3600
THANK_RATE_LIMIT = 15
THANK_RATE_WINDOW_SECONDS = 3600
MAX_REASON_LENGTH = 200
MAX_TARGET_NAME_LENGTH = 64

_MARKUP_RE = re.compile(r"</?(?:[A-Za-z][A-Za-z0-9_]*)?>|</>")
_RISK_LADDER_TIERS: tuple[tuple[int, str], ...] = (
    (10_000, "$10k"),
    (50_000, "$50k"),
    (100_000, "$100k"),
    (250_000, "$250k"),
    (500_000, "$500k"),
    (750_000, "$750k"),
    (1_000_000, "$1M"),
)

_AUTH_RESPONSES = {
    403: ErrorResponse,
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ActiveBountyOut(Schema):
    name: str
    stars: int
    bounty: int
    wanted_remaining: float
    online: bool
    origin: str | None = None
    is_self: bool = False


class CriminalLeaderOut(Schema):
    rank: int
    name: str
    criminal_score: int
    criminal_level: int
    is_boss: bool = False
    is_self: bool = False


class CriminalBossOut(Schema):
    name: str
    criminal_score: int
    criminal_level: int
    is_self: bool = False


class CallerWantedOut(Schema):
    stars: int
    bounty: int
    wanted_remaining: float
    origin: str | None = None


class CallerCriminalRecordOut(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    criminal_score: int = 0
    criminal_level: int = 1
    rank: int | None = None
    is_boss: bool = False
    boss_cut_ratio: float = 0.0
    boss_cut_percent: int = 0
    is_wanted: bool = False
    active_wanted: CallerWantedOut | None = None


class RiskLadderEntryOut(Schema):
    pay: int
    label: str
    chance: float
    percent: int
    guaranteed: bool


class CriminalsBoardResponse(Schema):
    active_bounties: list[ActiveBountyOut] = []
    leaderboard: list[CriminalLeaderOut] = []
    boss: CriminalBossOut | None = None
    boss_cut_ratio: float = 0.0
    boss_cut_percent: int = 0
    total_active_bounty: int = 0
    caller: CallerCriminalRecordOut
    risk_ladder: list[RiskLadderEntryOut] = []


class ThankRequest(Schema):
    character_guid: str | None = None
    target_name: str = ""
    reason: str = ""


class ThankActionResponse(Schema):
    status: str
    id: int
    recipient_name: str
    reason: str = ""
    timestamp: str


class ThankEntryOut(Schema):
    id: int
    direction: str
    sender_name: str
    recipient_name: str
    timestamp: datetime


class ThankLeaderboardEntryOut(Schema):
    rank: int
    name: str
    thanks_30d: int


class OnlineRecipientOut(Schema):
    name: str
    cooldown_active: bool = False
    cooldown_remaining_seconds: int = 0


class ThanksListResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    received_30d: int = 0
    given_30d: int = 0
    recent: list[ThankEntryOut] = []
    leaderboard_30d: list[ThankLeaderboardEntryOut] = []
    online_recipients: list[OnlineRecipientOut] = []


class NewsItemOut(Schema):
    id: int
    title: str
    body: str
    created_at: datetime
    expires_at: datetime | None = None


class RecentCommunityThankOut(Schema):
    id: int
    sender_name: str
    recipient_name: str
    timestamp: datetime


class CommunityThanksSummaryOut(Schema):
    received_30d: int = 0
    given_30d: int = 0


class CommunityResponse(Schema):
    character_guid: str | None = None
    character_name: str | None = None
    news: list[NewsItemOut] = []
    top_thanked: list[ThankLeaderboardEntryOut] = []
    recent_thanks: list[RecentCommunityThankOut] = []
    online_count: int = 0
    online_players: list[str] = []
    active_bounties_count: int = 0
    my_thanks: CommunityThanksSummaryOut


class CreditEntryOut(Schema):
    label: str | None = None
    names: list[str] = []
    note: str | None = None
    raw: str


class CreditSectionOut(Schema):
    title: str
    subtitle: str | None = None
    entries: list[CreditEntryOut] = []


class CreditsResponse(Schema):
    title: str
    intro: str
    sections: list[CreditSectionOut] = []
    raw_lines: list[str] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _mod_client_session():
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=mod_url, timeout=FAST_TIMEOUT) as session:
        yield session


@asynccontextmanager
async def _game_client_session():
    game_url = getattr(settings, "GAME_SERVER_API_URL", None)
    if not game_url:
        yield None
        return
    async with aiohttp.ClientSession(base_url=game_url, timeout=FAST_TIMEOUT) as session:
        yield session


async def _resolve_member_character(player, raw_guid: str | None):
    if raw_guid is not None:
        stripped = raw_guid.strip()
        if not stripped or len(stripped) > MAX_CHARACTER_GUID_LENGTH:
            return None, (403, {"error": "invalid_character"})
        character = await resolve_character(player, stripped)
        if character is None:
            return None, (403, {"error": "invalid_character"})
        return character, None
    return await resolve_character(player, None), None


async def _fetch_online_roster_entries() -> list[dict[str, str]] | None:
    """Return live online ``[{guid, name}]`` from mod/game server, or None if unreachable."""
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if mod_url:
        try:
            async with _mod_client_session() as session:
                if session is not None:
                    roster = await get_players_mod(session, use_cache=False)
                    if roster is not None:
                        entries: list[dict[str, str]] = []
                        for entry in roster:
                            if not isinstance(entry, dict):
                                continue
                            guid = str(entry.get("CharacterGuid") or "").strip()
                            if not guid:
                                continue
                            name = str(
                                entry.get("CharacterName")
                                or entry.get("PlayerName")
                                or ""
                            ).strip()
                            entries.append({"guid": guid.upper(), "name": name})
                        return entries
        except Exception:
            logger.debug("Mod roster unavailable for social routes", exc_info=True)

    game_url = getattr(settings, "GAME_SERVER_API_URL", None)
    if game_url:
        try:
            async with _game_client_session() as session:
                if session is not None:
                    players = await get_players(session)
                    if players is not None:
                        entries = []
                        for _uid, pdata in players:
                            if not isinstance(pdata, dict):
                                continue
                            guid = str(pdata.get("character_guid") or "").strip()
                            if not guid:
                                continue
                            name = str(pdata.get("name") or "").strip()
                            entries.append({"guid": guid.upper(), "name": name})
                        return entries
        except Exception:
            logger.debug("Game roster unavailable for social routes", exc_info=True)

    return None


async def _online_characters_snapshot() -> tuple[set[str], list[Character]]:
    """Return ``(uppercased_online_guids, online_characters)`` with DB fallback."""
    roster = await _fetch_online_roster_entries()
    if roster is not None:
        guids = {entry["guid"] for entry in roster if entry["guid"]}
        if not guids:
            return set(), []
        chars = [
            char
            async for char in Character.objects.filter(
                guid__in=list(guids)
            ).select_related("player")
        ]
        # Preserve only characters whose uppercased guid actually matched.
        matched_chars = [c for c in chars if c.guid and c.guid.upper() in guids]
        return guids, matched_chars

    threshold = timezone.now() - timedelta(seconds=ONLINE_WINDOW_SECONDS)
    chars = [
        char
        async for char in Character.objects.filter(
            last_online__gte=threshold
        ).select_related("player")
    ]
    guids = {c.guid.upper() for c in chars if c.guid}
    return guids, chars


def _match_character_by_name(
    candidates: list[Character], query: str
) -> Character | None:
    """Match a character by exact name, tag-stripped exact name, or prefix."""
    clean_query = strip_all_tags(query.strip()).strip().casefold()
    if not clean_query:
        return None

    # 1. Exact raw or tag-stripped match
    for char in candidates:
        raw_name = (char.name or "").strip().casefold()
        stripped_name = strip_all_tags(char.name or "").strip().casefold()
        if raw_name == clean_query or stripped_name == clean_query:
            return char

    # 2. Prefix match (mirrors cmd_thank's startswith behavior)
    for char in candidates:
        raw_name = (char.name or "").strip().casefold()
        stripped_name = strip_all_tags(char.name or "").strip().casefold()
        if raw_name.startswith(clean_query) or stripped_name.startswith(clean_query):
            return char

    return None


async def _resolve_thank_target(
    player: Player, target_name: str
) -> tuple[Character | None, tuple[int, dict[str, str]] | None]:
    clean_target = strip_all_tags((target_name or "").strip()).strip()
    if not clean_target or len(clean_target) > MAX_TARGET_NAME_LENGTH:
        return None, (400, {"error": "invalid_target"})

    _, online_chars = await _online_characters_snapshot()
    matched = _match_character_by_name(online_chars, clean_target)
    if matched is not None:
        if matched.player_id == player.pk:
            return None, (400, {"error": "self_thank"})
        return matched, None

    # Not in online snapshot: distinguish self-thank / offline vs unknown.
    db_candidates = [
        char
        async for char in Character.objects.filter(
            Q(name__iexact=clean_target) | Q(name__icontains=clean_target)
        )
        .select_related("player")
        .order_by("id")[:20]
    ]
    db_match = _match_character_by_name(db_candidates, clean_target)
    if db_match is not None:
        if db_match.player_id == player.pk:
            return None, (400, {"error": "self_thank"})
        return None, (409, {"error": "target_offline"})

    return None, (404, {"error": "target_not_found"})


async def _notify_thank_in_game(
    sender_char: Character, target_char: Character
) -> None:
    """Best-effort in-game system message notification; never raises."""
    mod_url = getattr(settings, "MOD_SERVER_API_URL", None)
    if not mod_url:
        return
    try:
        async with _mod_client_session() as session:
            if session is None:
                return
            if sender_char.guid:
                await send_system_message(
                    session, "Thank sent", character_guid=str(sender_char.guid)
                )
            if target_char.guid:
                await send_system_message(
                    session,
                    f"{sender_char.name} thanked you",
                    character_guid=str(target_char.guid),
                )
    except Exception:
        logger.debug("Failed to deliver in-game thank notification", exc_info=True)


def _strip_mt_markup(text: str) -> str:
    return _MARKUP_RE.sub("", text)


def _parse_credit_line(line: str) -> dict[str, Any]:
    """Parse a single line from ``settings.CREDITS_TEXT`` into structured fields."""
    tagged_names = [
        _strip_mt_markup(match).strip()
        for match in re.findall(r"<(?:EffectGood|Whisper)>([^<]+)</>", line)
        if _strip_mt_markup(match).strip()
    ]
    clean_line = re.sub(r"\s+", " ", _strip_mt_markup(line)).strip()

    label: str | None = None
    note: str | None = None

    if ":" in clean_line:
        prefix, suffix = clean_line.split(":", 1)
        prefix_clean = prefix.strip()
        suffix_clean = suffix.strip()
        if prefix_clean in {"Patreon", "Discord boosts", "DOT"}:
            label = prefix_clean
            note = suffix_clean or None
        else:
            note = suffix_clean or None
            if not tagged_names and prefix_clean:
                tagged_names = [prefix_clean]
            elif tagged_names and prefix_clean != tagged_names[0]:
                # Handles cases like "<EffectGood>drpsyk</>o: UE4SS..." -> "drpsyko"
                tagged_names = [prefix_clean]

    return {
        "label": label,
        "names": tagged_names,
        "note": note,
        "raw": clean_line,
    }


def parse_credits_text(raw_text: str) -> dict[str, Any]:
    """Parse ``settings.CREDITS_TEXT`` into structured title, intro, and sections."""
    lines = [line.strip() for line in raw_text.splitlines()]
    title = "Credits"
    intro_lines: list[str] = []
    sections: list[dict[str, Any]] = []
    raw_lines: list[str] = []
    current_section: dict[str, Any] | None = None

    for line in lines:
        if not line:
            continue
        clean = re.sub(r"\s+", " ", _strip_mt_markup(line)).strip()
        if not clean:
            continue
        raw_lines.append(clean)

        if line.startswith("<Title>") and line.endswith("</>"):
            title = clean
            continue

        if line.startswith("<Bold>") and line.endswith("</>"):
            current_section = {
                "title": clean,
                "subtitle": None,
                "entries": [],
            }
            sections.append(current_section)
            continue

        if current_section is None:
            intro_lines.append(clean)
            continue

        if (
            line.startswith("<Secondary>")
            and line.endswith("</>")
            and not current_section["subtitle"]
        ):
            current_section["subtitle"] = clean
            continue

        if ":" not in line and "<EffectGood>" not in line and "<Whisper>" not in line:
            if not current_section["subtitle"] and not current_section["entries"]:
                current_section["subtitle"] = clean
                continue

        current_section["entries"].append(_parse_credit_line(line))

    return {
        "title": title,
        "intro": " ".join(intro_lines),
        "sections": sections,
        "raw_lines": raw_lines,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@dashboard_social_router.get(
    "/criminals",
    response={200: CriminalsBoardResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Criminal board, boss cut, active bounties, and risk ladder (EP-41)",
)
async def criminals_board(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    online_guids, _ = await _online_characters_snapshot()

    active_cop_ids: set[int] = {
        cid
        async for cid in PoliceSession.objects.filter(
            ended_at__isnull=True
        ).values_list("character_id", flat=True)
    }

    active_bounties: list[dict[str, Any]] = []
    total_active_bounty = 0
    caller_active_wanted: dict[str, Any] | None = None

    async for wanted in (
        Wanted.objects.filter(expired_at__isnull=True, wanted_remaining__gt=0)
        .select_related("character")
        .order_by("-amount", "-wanted_remaining")
    ):
        stars = compute_stars(wanted.wanted_remaining)
        is_self = character is not None and wanted.character_id == character.pk
        if is_self and caller_active_wanted is None:
            caller_active_wanted = {
                "stars": stars,
                "bounty": int(wanted.amount),
                "wanted_remaining": round(float(wanted.wanted_remaining), 1),
                "origin": wanted.origin,
            }
        if wanted.character_id in active_cop_ids:
            continue
        online = bool(
            wanted.character.guid and wanted.character.guid.upper() in online_guids
        )
        bounty_amt = int(wanted.amount)
        total_active_bounty += bounty_amt
        active_bounties.append(
            {
                "name": wanted.character.name,
                "stars": stars,
                "bounty": bounty_amt,
                "wanted_remaining": round(float(wanted.wanted_remaining), 1),
                "online": online,
                "origin": wanted.origin,
                "is_self": is_self,
            }
        )

    active_bounties.sort(
        key=lambda e: (not e["online"], -e["bounty"], -e["wanted_remaining"], e["name"])
    )

    leaderboard: list[dict[str, Any]] = []
    idx = 0
    async for char in Character.objects.filter(criminal_score__gt=0).order_by(
        "-criminal_score", "name"
    )[:10]:
        idx += 1
        leaderboard.append(
            {
                "rank": idx,
                "name": char.name,
                "criminal_score": int(char.criminal_score),
                "criminal_level": calculate_criminal_level(char.criminal_score),
                "is_boss": idx == 1,
                "is_self": character is not None and char.pk == character.pk,
            }
        )

    boss_char = (
        await Character.objects.filter(criminal_score__gt=0)
        .order_by("-criminal_score", "pk")
        .afirst()
    )
    boss_out = (
        {
            "name": boss_char.name,
            "criminal_score": int(boss_char.criminal_score),
            "criminal_level": calculate_criminal_level(boss_char.criminal_score),
            "is_self": character is not None and boss_char.pk == character.pk,
        }
        if boss_char is not None
        else None
    )

    my_score = int(character.criminal_score) if character is not None else 0
    my_level = calculate_criminal_level(my_score)
    my_rank: int | None = None
    is_boss = False
    boss_cut_ratio = 0.0

    if character is not None and my_score > 0:
        ahead = await Character.objects.filter(criminal_score__gt=my_score).acount()
        ties = await Character.objects.filter(
            criminal_score=my_score, name__lt=character.name
        ).acount()
        my_rank = ahead + ties + 1
        if boss_char is not None:
            is_boss = boss_char.pk == character.pk
            if not is_boss:
                boss_level = calculate_criminal_level(boss_char.criminal_score)
                boss_cut_ratio = calculate_boss_cut_ratio(my_level, boss_level)

    boss_cut_percent = round(boss_cut_ratio * 100)

    risk_ladder = []
    for pay, label in _RISK_LADDER_TIERS:
        chance = wanted_trigger_chance(pay, my_score, None)
        risk_ladder.append(
            {
                "pay": pay,
                "label": label,
                "chance": round(chance, 4),
                "percent": round(chance * 100),
                "guaranteed": chance >= 1.0,
            }
        )

    return {
        "active_bounties": active_bounties,
        "leaderboard": leaderboard,
        "boss": boss_out,
        "boss_cut_ratio": round(boss_cut_ratio, 4),
        "boss_cut_percent": boss_cut_percent,
        "total_active_bounty": total_active_bounty,
        "caller": {
            "character_guid": character.guid if character else None,
            "character_name": character.name if character else None,
            "criminal_score": my_score,
            "criminal_level": my_level,
            "rank": my_rank,
            "is_boss": is_boss,
            "boss_cut_ratio": round(boss_cut_ratio, 4),
            "boss_cut_percent": boss_cut_percent,
            "is_wanted": caller_active_wanted is not None,
            "active_wanted": caller_active_wanted,
        },
        "risk_ladder": risk_ladder,
    }


@dashboard_social_router.post(
    "/social/thank",
    response={
        200: ThankActionResponse,
        400: ErrorResponse,
        403: ErrorResponse,
        404: ErrorResponse,
        409: ErrorResponse,
        429: ErrorResponse,
    },
    auth=DashboardJWTBearer(),
    summary="Send a thank-you to an online player (EP-72)",
)
async def send_thank(request, payload: ThankRequest | None = None):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    if payload is None:
        return 400, {"error": "invalid_target"}

    if await check_rate_limit(
        "thank", player.unique_id, THANK_RATE_LIMIT, THANK_RATE_WINDOW_SECONDS
    ):
        return 429, {"error": "rate_limited"}

    sender_char, online_err = await require_online_character(
        player, payload.character_guid
    )
    if online_err is not None:
        return online_err
    assert sender_char is not None

    target_char, target_err = await _resolve_thank_target(
        player, payload.target_name
    )
    if target_err is not None:
        return target_err
    assert target_char is not None

    now = timezone.now()
    cooldown_cutoff = now - timedelta(seconds=THANK_COOLDOWN_SECONDS)

    def _create_thank_atomic():
        with transaction.atomic():
            Player.objects.select_for_update().get(pk=player.pk)
            if Thank.objects.filter(
                sender_character__player_id=player.pk,
                recipient_character__player_id=target_char.player_id,
                timestamp__gte=cooldown_cutoff,
            ).exists():
                return None
            created = Thank.objects.create(
                sender_character=sender_char,
                recipient_character=target_char,
                timestamp=now,
            )
            Player.objects.filter(pk=target_char.player_id).update(
                social_score=F("social_score") + 1
            )
            return created

    thank = await sync_to_async(_create_thank_atomic)()
    if thank is None:
        return 409, {"error": "cooldown_active"}

    clean_reason = (payload.reason or "").strip()[:MAX_REASON_LENGTH]

    await _notify_thank_in_game(sender_char, target_char)
    await record_audit(
        player,
        sender_char,
        "social.thank",
        target_kind="character",
        target_id=str(target_char.pk),
        detail={
            "recipient_name": target_char.name,
            "reason": clean_reason,
        },
        request=request,
    )

    return {
        "status": "ok",
        "id": thank.pk,
        "recipient_name": target_char.name,
        "reason": clean_reason,
        "timestamp": now.isoformat(),
    }


@dashboard_social_router.get(
    "/social/thanks",
    response={200: ThanksListResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="30-day thank-you counts and recent history (EP-73)",
)
async def list_thanks(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    now = timezone.now()
    since = now - timedelta(days=30)
    cooldown_cutoff = now - timedelta(seconds=THANK_COOLDOWN_SECONDS)

    received_30d = 0
    given_30d = 0
    recent: list[dict[str, Any]] = []
    cooldown_by_recipient: dict[int, datetime] = {}

    if character is not None:
        received_30d = await Thank.objects.filter(
            recipient_character=character, timestamp__gte=since
        ).acount()
        given_30d = await Thank.objects.filter(
            sender_character=character, timestamp__gte=since
        ).acount()

        async for row in (
            Thank.objects.filter(
                Q(recipient_character=character) | Q(sender_character=character),
                timestamp__gte=since,
            )
            .select_related("sender_character", "recipient_character")
            .order_by("-timestamp")[:25]
        ):
            direction = (
                "received" if row.recipient_character_id == character.pk else "given"
            )
            recent.append(
                {
                    "id": row.pk,
                    "direction": direction,
                    "sender_name": row.sender_character.name,
                    "recipient_name": row.recipient_character.name,
                    "timestamp": row.timestamp,
                }
            )

        async for row in (
            Thank.objects.filter(
                sender_character__player_id=player.pk,
                timestamp__gte=cooldown_cutoff,
            )
            .order_by("-timestamp")
            .values("recipient_character__player_id", "timestamp")
        ):
            rpid = row["recipient_character__player_id"]
            if rpid not in cooldown_by_recipient:
                cooldown_by_recipient[rpid] = row["timestamp"]

    leaderboard_30d: list[dict[str, Any]] = []
    rank_idx = 0
    async for agg in (
        Thank.objects.filter(timestamp__gte=since)
        .values("recipient_character__name")
        .annotate(thanks_30d=Count("id"))
        .order_by("-thanks_30d", "recipient_character__name")[:10]
    ):
        rank_idx += 1
        leaderboard_30d.append(
            {
                "rank": rank_idx,
                "name": agg["recipient_character__name"],
                "thanks_30d": int(agg["thanks_30d"]),
            }
        )

    _, online_chars = await _online_characters_snapshot()
    online_recipients: list[dict[str, Any]] = []
    for oc in sorted(online_chars, key=lambda c: (c.name or "").casefold()):
        if oc.player_id == player.pk:
            continue
        last_ts = cooldown_by_recipient.get(oc.player_id)
        remaining = 0
        if last_ts is not None:
            elapsed = (now - last_ts).total_seconds()
            remaining = max(0, int(THANK_COOLDOWN_SECONDS - elapsed))
        online_recipients.append(
            {
                "name": oc.name,
                "cooldown_active": remaining > 0,
                "cooldown_remaining_seconds": remaining,
            }
        )

    return {
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        "received_30d": received_30d,
        "given_30d": given_30d,
        "recent": recent,
        "leaderboard_30d": leaderboard_30d,
        "online_recipients": online_recipients,
    }


@dashboard_social_router.get(
    "/community",
    response={200: CommunityResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Community news, top thanked leaderboard, and online highlights",
)
async def community_hub(request, character_guid: str | None = Query(None)):
    user, error = require_member(getattr(request, "auth", None))
    if error or user is None:
        return 403, {"error": error or "not_member"}
    player = user.player
    assert player is not None

    character, char_err = await _resolve_member_character(player, character_guid)
    if char_err is not None:
        return char_err

    now = timezone.now()
    since = now - timedelta(days=30)

    news_items = await NewsItem.aget_active(limit=6)
    news_out = [
        {
            "id": item.pk,
            "title": item.title,
            "body": item.body,
            "created_at": item.created_at,
            "expires_at": item.expires_at,
        }
        for item in news_items
    ]

    top_thanked: list[dict[str, Any]] = []
    rank_idx = 0
    async for agg in (
        Thank.objects.filter(timestamp__gte=since)
        .values("recipient_character__name")
        .annotate(thanks_30d=Count("id"))
        .order_by("-thanks_30d", "recipient_character__name")[:10]
    ):
        rank_idx += 1
        top_thanked.append(
            {
                "rank": rank_idx,
                "name": agg["recipient_character__name"],
                "thanks_30d": int(agg["thanks_30d"]),
            }
        )

    recent_thanks = [
        {
            "id": row.pk,
            "sender_name": row.sender_character.name,
            "recipient_name": row.recipient_character.name,
            "timestamp": row.timestamp,
        }
        async for row in Thank.objects.filter(timestamp__gte=since)
        .select_related("sender_character", "recipient_character")
        .order_by("-timestamp")[:12]
    ]

    _, online_chars = await _online_characters_snapshot()
    online_players = sorted(
        {oc.name for oc in online_chars if oc.player_id != player.pk and oc.name},
        key=str.casefold,
    )

    active_cop_ids = [
        cid
        async for cid in PoliceSession.objects.filter(
            ended_at__isnull=True
        ).values_list("character_id", flat=True)
    ]
    active_bounties_count = await (
        Wanted.objects.filter(expired_at__isnull=True, wanted_remaining__gt=0)
        .exclude(character_id__in=active_cop_ids)
        .acount()
    )

    received_30d = 0
    given_30d = 0
    if character is not None:
        received_30d = await Thank.objects.filter(
            recipient_character=character, timestamp__gte=since
        ).acount()
        given_30d = await Thank.objects.filter(
            sender_character=character, timestamp__gte=since
        ).acount()

    return {
        "character_guid": character.guid if character else None,
        "character_name": character.name if character else None,
        "news": news_out,
        "top_thanked": top_thanked,
        "recent_thanks": recent_thanks,
        "online_count": len(online_chars),
        "online_players": online_players,
        "active_bounties_count": active_bounties_count,
        "my_thanks": {
            "received_30d": received_30d,
            "given_30d": given_30d,
        },
    }


@dashboard_social_router.get(
    "/credits",
    response={200: CreditsResponse, **_AUTH_RESPONSES},
    auth=DashboardJWTBearer(),
    summary="Club credits and community contributors",
)
async def club_credits(request):
    _, error = require_member(getattr(request, "auth", None))
    if error:
        return 403, {"error": error}

    credits_text = getattr(settings, "CREDITS_TEXT", "") or ""
    return parse_credits_text(credits_text)
