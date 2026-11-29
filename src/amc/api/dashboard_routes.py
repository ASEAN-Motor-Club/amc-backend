"""Authenticated, read-only dashboard API.

Identity comes only from the signed JWT (never from query or body parameters)
and every handler shares the same membership guard. This router has no write
routes; state-changing commands stay out of v1.
"""

from datetime import datetime

from ninja import Router, Schema

from amc_backend.dashboard_auth import DashboardJWTBearer, DashboardUser

dashboard_router = Router(tags=["dashboard"])


class CharacterSummary(Schema):
    id: int
    name: str
    last_online: datetime | None = None


class MeResponse(Schema):
    player_id: int
    discord_name: str | None = None
    verified: bool
    member: bool
    characters: list[CharacterSummary]


class ErrorResponse(Schema):
    error: str


async def _require_member(request) -> tuple[DashboardUser | None, str | None]:
    """Return (authenticated user, error code) for every dashboard handler.

    The auth class already rejects a missing/invalid token with 401. A token
    whose player no longer exists, or which predates the membership claim, is
    rejected here so no handler can serve one player's rows to another.
    """
    user: DashboardUser | None = getattr(request, "auth", None)
    if user is None or user.player is None:
        return None, "not_linked"
    if not user.member:
        return None, "not_member"
    return user, None


@dashboard_router.get(
    "/me",
    response={200: MeResponse, 403: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Current dashboard identity and characters",
)
async def me(request):
    """Return only the authenticated member's own identity and characters."""
    user, error = await _require_member(request)
    if error:
        return 403, {"error": error}

    player = user.player
    assert player is not None  # narrowed by _require_member
    # .values() + async iteration: no lazy FK reads from an async handler.
    characters = [
        {
            "id": row["id"],
            "name": row["name"],
            "last_online": row["last_online"],
        }
        async for row in player.characters.order_by("id").values(
            "id", "name", "last_online"
        )
    ]
    return {
        "player_id": player.unique_id,
        "discord_name": player.discord_name,
        "verified": player.verified,
        "member": user.member,
        "characters": characters,
    }
