"""Dashboard Auth — JWT-based authentication for Discord Activity + Steam Login.

Provides:
- DashboardJWTBearer: Django Ninja auth class for validating JWTs → Player
- create_session_token: Issue a signed JWT after successful login
- discord_token_exchange: Exchange Discord OAuth2 code → access_token → Player
- verify_steam_openid: Validate Steam OpenID 2.0 callback → Player
"""

import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

import aiohttp
import jwt
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from ninja.security import HttpBearer

from amc.models import Player

log = logging.getLogger(__name__)

DISCORD_API = "https://discord.com/api/v10"

# Simple in-memory cache for Discord user info (keyed by access_token).
# Short TTL (~5 min) to avoid redundant Discord API calls during auth window.
_discord_user_cache: dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 300  # seconds
_DISCORD_CACHE_MAX_ENTRIES = 512
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=10)

DISCOVERY_SCOPES = ["identify", "guilds"]


def dashboard_redirect_uri() -> str:
    """The one redirect URI advertised to the browser OAuth2 flow."""
    return f"{settings.DASHBOARD_PUBLIC_URL.rstrip('/')}/auth/callback"


_STEAM_STATE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_STEAM_CLAIMED_ID_RE = re.compile(r"^https://steamcommunity\.com/openid/id/(\d+)$")


def steam_realm() -> str:
    """The canonical OpenID realm derived from DASHBOARD_PUBLIC_URL."""
    return f"{settings.DASHBOARD_PUBLIC_URL.rstrip('/')}/"


def steam_callback_uri(state: str | None = None) -> str:
    """Canonical Steam OpenID callback URI, with optional validated state."""
    base = f"{settings.DASHBOARD_PUBLIC_URL.rstrip('/')}/auth/steam/callback"
    if state is None:
        return base
    if not _STEAM_STATE_RE.fullmatch(state):
        raise ValueError("invalid_state")
    return f"{base}?{urlencode({'state': state})}"


@dataclass
class DashboardUser:
    """Authenticated dashboard user, attached to request.auth."""

    player: Player | None
    provider: str  # "discord" or "steam"
    discord_user: dict | None = None  # Discord user object (id, username, avatar)
    steam_id: int | None = None
    member: bool = False


class DashboardJWTBearer(HttpBearer):
    """Django Ninja auth class that validates dashboard JWTs."""

    async def authenticate(self, request, token: str) -> DashboardUser | None:
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            return None
        except jwt.InvalidTokenError:
            return None

        provider = payload.get("provider", "unknown")
        player_id = payload.get("player_id")
        player = None

        if player_id is not None:
            try:
                player = await Player.objects.aget(unique_id=player_id)
            except Player.DoesNotExist:
                pass

        return DashboardUser(
            player=player,
            provider=provider,
            discord_user=payload.get("discord_user"),
            steam_id=payload.get("steam_id"),
            member=bool(payload.get("member", False)),
        )


def create_session_token(
    player: Player | None,
    provider: str,
    *,
    discord_user: dict | None = None,
    steam_id: int | None = None,
    member: bool = False,
) -> str:
    """Create a signed JWT session token."""
    payload = {
        "provider": provider,
        "player_id": player.unique_id if player else None,
        "member": member,
        "exp": int(time.time()) + settings.DASHBOARD_JWT_EXPIRY_HOURS * 3600,
        "iat": int(time.time()),
    }
    if discord_user:
        # Store minimal Discord info in JWT for /auth/me
        payload["discord_user"] = {
            "id": discord_user["id"],
            "username": discord_user["username"],
            "global_name": discord_user.get("global_name"),
            "avatar": discord_user.get("avatar"),
        }
    if steam_id:
        payload["steam_id"] = steam_id
    return jwt.encode(payload, settings.SECRET_KEY, algorithm="HS256")


async def _fetch_discord_user(
    session: aiohttp.ClientSession, access_token: str
) -> dict | None:
    """Fetch Discord user from /users/@me, with in-memory cache."""
    # Check cache
    now = time.time()
    cached = _discord_user_cache.get(access_token)
    if cached and (now - cached[1]) < _CACHE_TTL:
        return cached[0]

    async with session.get(
        f"{DISCORD_API}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
    ) as resp:
        if resp.status != 200:
            return None
        user = await resp.json()

    # Store in cache
    _discord_user_cache[access_token] = (user, now)

    # Evict expired entries (simple cleanup)
    expired = [k for k, (_, ts) in _discord_user_cache.items() if now - ts > _CACHE_TTL]
    for k in expired:
        _discord_user_cache.pop(k, None)

    # Bound cache size by evicting oldest entries
    if len(_discord_user_cache) > _DISCORD_CACHE_MAX_ENTRIES:
        excess = len(_discord_user_cache) - _DISCORD_CACHE_MAX_ENTRIES
        oldest = sorted(_discord_user_cache, key=lambda k: _discord_user_cache[k][1])[
            :excess
        ]
        for k in oldest:
            _discord_user_cache.pop(k, None)

    return user


async def fetch_guild_ids(session: aiohttp.ClientSession, access_token: str) -> set[str]:
    """Read the guild ids the token owner belongs to (identify guilds scope)."""
    async with session.get(
        f"{DISCORD_API}/users/@me/guilds",
        headers={"Authorization": f"Bearer {access_token}"},
    ) as resp:
        if resp.status != 200:
            log.warning("Discord guild lookup failed: %s", resp.status)
            return set()
        try:
            guilds = await resp.json()
        except (aiohttp.ContentTypeError, ValueError):
            return set()
    return {str(guild["id"]) for guild in guilds if "id" in guild}


async def exchange_discord_oauth_code(
    code: str, redirect_uri: str | None = None
) -> tuple[dict | None, bool]:
    """Exchange a Discord OAuth2 code for (discord_user, is_member).

    ``redirect_uri=None`` preserves the Discord Activity URI used by existing
    in-client callers. A supplied URI is honoured ONLY when it byte-matches the
    dashboard callback derived from settings; a foreign URI is rejected before
    any request reaches Discord.
    """
    client_id = settings.DASHBOARD_DISCORD_CLIENT_ID
    client_secret = settings.DASHBOARD_DISCORD_CLIENT_SECRET

    if not client_id or not client_secret:
        log.error("DASHBOARD_DISCORD_CLIENT_ID/SECRET not configured")
        return None, False

    if redirect_uri is None:
        # Existing Activity clients use the SDK-provided code with this URI.
        redirect_uri = f"https://{client_id}.discordsays.com"
    elif redirect_uri != dashboard_redirect_uri():
        log.warning("Rejected unexpected Discord redirect_uri")
        return None, False

    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        # Step 1: Exchange code for access_token
        async with session.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ) as resp:
            try:
                data = await resp.json()
            except (aiohttp.ContentTypeError, ValueError):
                data = {}
            if resp.status != 200:
                log.warning("Discord token exchange failed: status %s", resp.status)
                return None, False
            access_token = data.get("access_token")
            if not access_token:
                log.warning("Discord token exchange returned no access_token")
                return None, False

        # Steps 2 and 3: identity and guild membership
        discord_user = await _fetch_discord_user(session, access_token)
        if not discord_user:
            return None, False
        guild_ids = await fetch_guild_ids(session, access_token)

    configured_guild = settings.DASHBOARD_GUILD_ID
    is_member = bool(configured_guild and str(configured_guild) in guild_ids)
    return discord_user, is_member


async def discord_token_exchange(
    code: str, redirect_uri: str | None = None
) -> tuple[dict | None, Player | None, bool]:
    """Exchange a Discord OAuth2 code, then resolve the caller's Player and guild.

    Returns (discord_user, player, is_member). All three are the failure value
    (None, None, False) when any step fails — the caller sees one generic error.
    """
    discord_user, is_member = await exchange_discord_oauth_code(code, redirect_uri)
    if not discord_user:
        return None, None, False

    # Step 4: Resolve to Player
    discord_id = int(discord_user["id"])
    try:
        player = await Player.objects.aget(discord_user_id=discord_id)
    except Player.DoesNotExist:
        player = None

    return discord_user, player, is_member


def _bind_discord_to_player_sync(
    player_unique_id: int, discord_id: int, discord_display: str | None
) -> str | None:
    with transaction.atomic():
        locked = Player.objects.select_for_update().get(unique_id=player_unique_id)
        if (
            Player.objects.filter(discord_user_id=discord_id)
            .exclude(unique_id=locked.unique_id)
            .exists()
        ):
            return "discord_already_linked"
        if locked.discord_user_id is not None and locked.discord_user_id != discord_id:
            return "player_already_linked"
        locked.discord_user_id = discord_id
        locked.discord_name = discord_display
        locked.save(update_fields=["discord_user_id", "discord_name"])
    return None


async def link_discord_to_player(
    player: Player, code: str, redirect_uri: str | None = None
) -> tuple[dict | None, bool, str | None]:
    """Exchange a Discord OAuth2 code and bind Discord identity onto ``player``."""
    discord_user, is_member = await exchange_discord_oauth_code(code, redirect_uri)
    if discord_user is None:
        return None, False, "token_exchange_failed"

    discord_id = int(discord_user["id"])
    discord_display = discord_user.get("global_name") or discord_user.get("username")
    err = await sync_to_async(_bind_discord_to_player_sync)(
        player.unique_id, discord_id, discord_display
    )
    if err is not None:
        return None, False, err

    from amc.api.dashboard_write_support import record_audit

    await record_audit(
        player,
        None,
        "settings.link_discord",
        target_kind="player",
        target_id=str(player.unique_id),
        detail={"discord_user_id": str(discord_id)},
    )
    return discord_user, is_member, None


# ---------------------------------------------------------------------------
# Steam OpenID 2.0
# ---------------------------------------------------------------------------

STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"


def build_steam_openid_redirect_url(
    callback_url: str | None = None, *, state: str | None = None
) -> str:
    """Build the Steam OpenID login redirect URL.

    If ``callback_url`` is supplied, it must match our configured Steam callback
    origin and path; otherwise the canonical server-derived callback is used.
    """
    expected = urlparse(steam_callback_uri())
    if callback_url is None:
        return_to = steam_callback_uri(state=state)
    else:
        parsed = urlparse(callback_url)
        if (parsed.scheme, parsed.netloc, parsed.path) != (
            expected.scheme,
            expected.netloc,
            expected.path,
        ):
            raise ValueError("invalid_callback_url")
        if state is not None:
            return_to = steam_callback_uri(state=state)
        else:
            return_to = callback_url

    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": steam_realm(),
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return f"{STEAM_OPENID_URL}?{urlencode(params)}"


async def verify_steam_openid(params: dict) -> tuple[int | None, Player | None]:
    """Validate Steam OpenID callback params and resolve to Player.

    Returns (steam_id, player). steam_id is None if validation fails.
    player is None if no Player exists with that Steam ID.
    """
    if params.get("openid.mode") != "id_res":
        log.warning("Invalid Steam openid.mode: %s", params.get("openid.mode"))
        return None, None

    if params.get("openid.op_endpoint") != STEAM_OPENID_URL:
        log.warning(
            "Invalid Steam openid.op_endpoint: %s", params.get("openid.op_endpoint")
        )
        return None, None

    expected_return = urlparse(steam_callback_uri())
    actual_return = urlparse(params.get("openid.return_to", ""))
    if (actual_return.scheme, actual_return.netloc, actual_return.path) != (
        expected_return.scheme,
        expected_return.netloc,
        expected_return.path,
    ):
        log.warning(
            "Mismatched Steam openid.return_to: %s", params.get("openid.return_to")
        )
        return None, None

    # Verify the claimed_id format and identity equality
    claimed_id = params.get("openid.claimed_id", "")
    match = _STEAM_CLAIMED_ID_RE.match(claimed_id)
    if not match or params.get("openid.identity") != claimed_id:
        log.warning("Invalid Steam claimed_id/identity")
        return None, None

    steam_id = int(match.group(1))

    # Validate with Steam by replaying the assertion
    validation_params = dict(params)
    validation_params["openid.mode"] = "check_authentication"

    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        async with session.post(
            STEAM_OPENID_URL,
            data=validation_params,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ) as resp:
            if resp.status != 200:
                log.warning("Steam OpenID verification HTTP %s", resp.status)
                return None, None
            body = await resp.text()
            if "is_valid:true" not in body:
                log.warning("Steam OpenID validation failed: %s", body)
                return None, None

    # Resolve to Player
    try:
        player = await Player.objects.aget(unique_id=steam_id)
    except Player.DoesNotExist:
        player = None

    return steam_id, player
