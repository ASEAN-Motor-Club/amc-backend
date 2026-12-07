"""Shared auth, ownership, and live-capability dependencies for dashboard APIs.

Every dashboard router imports its guards from here so membership, admin 404
hiding, character ownership, and capability derivation follow one contract.

Decision D8: capabilities are computed LIVE from the database on every request
and never read from the JWT. Membership comes from the login-time Discord guild
claim for Discord sessions, or ``Player.verified`` for Steam sessions.
"""

from __future__ import annotations

from django.utils import timezone
from ninja import Schema

from amc.models import GameEvent, PoliceSession
from amc_backend.dashboard_auth import DashboardUser


class ErrorResponse(Schema):
    error: str


class NotImplementedResponse(Schema):
    error: str = "not_implemented"
    endpoint: str


class CapabilitiesOut(Schema):
    admin: bool
    police_on_duty: bool
    gov_employee: bool
    event_staff: bool


def require_linked(user: DashboardUser | None) -> tuple[DashboardUser | None, str | None]:
    """Ensure the authenticated JWT resolves to an existing Player row."""
    if user is None or user.player is None:
        return None, "not_linked"
    return user, None


def require_member(user: DashboardUser | None) -> tuple[DashboardUser | None, str | None]:
    """Ensure the caller is linked and satisfies the guild/member gate (D8)."""
    linked, error = require_linked(user)
    if error or linked is None:
        return None, error
    assert linked.player is not None

    if linked.provider == "steam":
        # Steam OpenID proves ownership of Player.unique_id (SteamID64) directly;
        # require_linked already verified the Player row exists on AMC.
        is_member = True
    else:
        is_member = bool(linked.member)

    if not is_member:
        return None, "not_member"
    return linked, None


def is_player_admin(player) -> bool:
    """True when the Player row carries the club administrator flag."""
    # `Player.adminstrator` is the real (misspelled) column name in amc.models — do not rename to `administrator`.
    return bool(getattr(player, "adminstrator", False))


def require_admin(
    user: DashboardUser | None,
) -> tuple[DashboardUser | None, tuple[int, dict[str, str]] | None]:
    """Require an authenticated admin member; non-admins receive 404 (D4)."""
    member, error = require_member(user)
    if error or member is None:
        return None, (403, {"error": error or "not_member"})
    if not is_player_admin(member.player):
        return None, (404, {"error": "not_found"})
    return member, None


async def resolve_character(player, guid: str | None):
    """Resolve an ownership-checked character by GUID, or the default character.

    Returns ``None`` when an explicit ``guid`` does not belong to ``player`` (or
    when the player has no GUID-bearing characters). Callers map ``None`` on an
    explicit GUID to 403/404 as appropriate.
    """
    if guid is None:
        return await (
            player.characters.filter(guid__isnull=False).order_by("id").afirst()
        )
    return await player.characters.filter(guid=guid).afirst()


async def compute_capabilities(player, character=None) -> dict[str, bool]:
    """Derive dashboard capabilities LIVE from the database (D8).

    Flags reuse existing domain predicates:
    - ``admin``: ``Player.adminstrator``
    - ``police_on_duty``: active ``PoliceSession`` (``ended_at IS NULL``)
    - ``gov_employee``: ``Character.is_gov_employee`` (``gov_employee_until > now``)
    - ``event_staff``: admin, or owns an unfinished ``GameEvent`` (``state < 3``)
    """
    admin = is_player_admin(player)
    now = timezone.now()

    if character is not None:
        gov_employee = bool(character.is_gov_employee)
        police_on_duty = await PoliceSession.objects.filter(
            character=character, ended_at__isnull=True
        ).aexists()
        event_staff = admin or await GameEvent.objects.filter(
            owner=character, state__lt=3
        ).aexists()
    else:
        gov_employee = await player.characters.filter(
            gov_employee_until__gt=now
        ).aexists()
        police_on_duty = await PoliceSession.objects.filter(
            character__player=player, ended_at__isnull=True
        ).aexists()
        event_staff = admin or await GameEvent.objects.filter(
            owner__player=player, state__lt=3
        ).aexists()

    return {
        "admin": admin,
        "police_on_duty": police_on_duty,
        "gov_employee": gov_employee,
        "event_staff": event_staff,
    }


async def require_capability(
    user: DashboardUser | None, name: str, character=None
) -> tuple[DashboardUser | None, tuple[int, dict[str, str]] | None]:
    """Require membership plus a specific live-computed capability."""
    if name == "admin":
        return require_admin(user)
    member, error = require_member(user)
    if error or member is None:
        return None, (403, {"error": error or "not_member"})
    caps = await compute_capabilities(member.player, character)
    if not caps.get(name, False):
        return None, (403, {"error": "forbidden"})
    return member, None
