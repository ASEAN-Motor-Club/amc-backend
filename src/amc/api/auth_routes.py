"""Dashboard auth API routes.

Endpoints for Discord Activity and Steam Login authentication flows.
After successful auth, returns a JWT session token for subsequent API calls.
"""

from django.conf import settings
from ninja import Router, Schema

from amc.api.dashboard_deps import require_member
from amc_backend.dashboard_auth import (
    DISCOVERY_SCOPES,
    DashboardJWTBearer,
    DashboardUser,
    build_steam_openid_redirect_url,
    create_session_token,
    dashboard_redirect_uri,
    discord_token_exchange,
    link_discord_to_player,
    verify_steam_openid,
)

auth_router = Router(tags=["auth"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class DiscordTokenRequest(Schema):
    code: str
    redirect_uri: str | None = None


class DiscordConfigResponse(Schema):
    client_id: str | None = None
    redirect_uri: str
    scopes: list[str]


class PlayerInfo(Schema):
    unique_id: int
    discord_name: str | None = None
    display_name: str | None = None
    verified: bool


class AuthResponse(Schema):
    session_token: str
    player: PlayerInfo | None = None
    discord_user: dict | None = None
    steam_id: int | None = None


class MeResponse(Schema):
    provider: str
    player: PlayerInfo | None = None
    discord_user: dict | None = None
    steam_id: int | None = None


class SteamLoginRedirect(Schema):
    redirect_url: str


class ErrorResponse(Schema):
    error: str
    detail: str | None = None


async def _player_info(player) -> dict:
    char_name = (
        await player.characters.order_by("-id")
        .values_list("name", flat=True)
        .afirst()
    )
    display_name = player.discord_name or char_name or f"Player {player.unique_id}"
    return {
        "unique_id": player.unique_id,
        "discord_name": player.discord_name,
        "display_name": display_name,
        "verified": player.verified,
    }


# ---------------------------------------------------------------------------
# Discord Activity auth
# ---------------------------------------------------------------------------


@auth_router.get(
    "/discord/config",
    response={200: DiscordConfigResponse},
    summary="Public OAuth2 client configuration for the website",
)
async def discord_config(request):
    """Advertise the callback URI; the browser reads this instead of hardcoding it."""
    return {
        "client_id": settings.DASHBOARD_DISCORD_CLIENT_ID,
        "redirect_uri": dashboard_redirect_uri(),
        "scopes": list(DISCOVERY_SCOPES),
    }


@auth_router.post(
    "/discord/token",
    response={200: AuthResponse, 400: ErrorResponse},
    summary="Exchange Discord OAuth2 code for session token",
)
async def discord_token(request, body: DiscordTokenRequest):
    """Exchange a Discord Activity OAuth2 code for a JWT session token.

    The frontend calls this after SDK.authorize() returns a code.
    """
    discord_user, player, is_member = await discord_token_exchange(
        body.code, body.redirect_uri
    )
    if discord_user is None:
        return 400, {"error": "token_exchange_failed"}

    token = create_session_token(
        player, "discord", discord_user=discord_user, member=is_member
    )

    result = {"session_token": token, "discord_user": discord_user}
    if player:
        result["player"] = await _player_info(player)
    return 200, result


@auth_router.post(
    "/discord/link",
    response={200: AuthResponse, 400: ErrorResponse, 403: ErrorResponse, 409: ErrorResponse},
    auth=DashboardJWTBearer(),
    summary="Link a Discord account onto the currently signed-in player",
)
async def discord_link(request, body: DiscordTokenRequest):
    """Bind Discord identity onto an authenticated player without /verify."""
    user, err = require_member(request.auth)
    if err or user is None or user.player is None:
        return 403, {"error": err or "not_member"}

    discord_user, _is_member, link_err = await link_discord_to_player(
        user.player, body.code, body.redirect_uri
    )
    if link_err in ("discord_already_linked", "player_already_linked"):
        return 409, {"error": link_err}
    if link_err or discord_user is None:
        return 400, {"error": link_err or "token_exchange_failed"}

    await user.player.arefresh_from_db()
    token = create_session_token(
        user.player,
        user.provider,
        discord_user=discord_user,
        steam_id=user.steam_id,
        member=True,
    )
    result: dict = {
        "session_token": token,
        "discord_user": discord_user,
        "player": await _player_info(user.player),
    }
    if user.steam_id is not None:
        result["steam_id"] = user.steam_id
    return 200, result


# ---------------------------------------------------------------------------
# Steam OpenID auth
# ---------------------------------------------------------------------------


@auth_router.get(
    "/steam/login",
    response={200: SteamLoginRedirect, 400: ErrorResponse},
    summary="Get Steam OpenID login redirect URL",
)
async def steam_login(
    request, callback_url: str | None = None, state: str | None = None
):
    """Return the Steam OpenID redirect URL.

    The frontend redirects the user to this URL. After Steam login,
    the user is redirected back to the callback URL with OpenID params.
    """
    try:
        redirect_url = build_steam_openid_redirect_url(callback_url, state=state)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    return 200, {"redirect_url": redirect_url}


@auth_router.get(
    "/steam/callback",
    response={200: AuthResponse, 400: ErrorResponse},
    summary="Handle Steam OpenID callback",
)
async def steam_callback(request):
    """Validate Steam OpenID callback and return a JWT session token.

    The frontend calls this with the full query string from Steam's redirect.
    """
    params = dict(request.GET.items())
    steam_id, player = await verify_steam_openid(params)
    if steam_id is None:
        return 400, {"error": "steam_validation_failed"}

    token = create_session_token(
        player, "steam", steam_id=steam_id, member=(player is not None)
    )

    result: dict = {"session_token": token, "steam_id": steam_id}
    if player:
        result["player"] = await _player_info(player)
    return 200, result


# ---------------------------------------------------------------------------
# Authenticated endpoints
# ---------------------------------------------------------------------------


@auth_router.get(
    "/me",
    response=MeResponse,
    auth=DashboardJWTBearer(),
    summary="Get current authenticated user info",
)
async def auth_me(request):
    """Return the current authenticated user's player info."""
    user: DashboardUser = request.auth
    result: dict = {
        "provider": user.provider,
        "discord_user": user.discord_user,
        "steam_id": user.steam_id,
    }
    if user.player:
        result["player"] = await _player_info(user.player)
    return result
