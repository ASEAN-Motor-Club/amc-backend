import re
import logging
from django.core.cache import cache
from amc.mod_server import set_character_name

logger = logging.getLogger(__name__)

PUSHED_NAME_TTL = 3600  # 1 hour

# Login streak shown in the name only once it is ABOVE this many days, as L<days>.
LOGIN_STREAK_TAG_MIN = 4

# Regexes for stripping tags — covers both new compact and legacy formats
TAG_PATTERNS = [
    # New compact format: must start with X/C/M/G/P/R/L or *, optionally followed by more letters/digits/stars
    # e.g. [X], [C], [M], [R], [G3], [CM], [MG3], [CMG12], [*****], [C***], [MP], [MPG3], [MC1***G3], [RMG3], [XM], [L12]
    re.compile(r"\[(?=[XCMGPRL*])[XCMGPRL\d*]+\]\s*"),
    # Legacy formats with W-prefix or Unicode stars (for players who logged in before star refactor)
    re.compile(r"\[(?=[CMGPW\u2605])[CMGPW\d\u2605]+\]\s*"),
    # Legacy compact format with Unicode subscript digits (e.g. [G₃], [MG₂₃])
    re.compile(r"\[(?=[CMGP])[CMGP₀₁₂₃₄₅₆₇₈₉]+\]\s*"),
    # Legacy formats (for players who logged in before the refactor)
    re.compile(r"\[CRIM\]\s*", re.IGNORECASE),
    re.compile(r"\[MODS\]\s*", re.IGNORECASE),
    re.compile(r"\[MOD\]\s*", re.IGNORECASE),
    re.compile(r"\[GOV\d*\]\s*", re.IGNORECASE),
    # Fire Department duty tag (multi-word, applied by /fireduty), with the
    # optional on-duty rank: [AMC FD] or [AMC FD SGT].
    re.compile(r"\[AMC FD(?:\s+[A-Z]+)?\]\s*", re.IGNORECASE),
    # NOTE: [DOT] is intentionally NOT stripped — it is a permanent player tag.
]

# Guild abbreviation suffix: e.g. "PlayerOne[GOP]" → "PlayerOne"
GUILD_SUFFIX_PATTERN = re.compile(r"\[[A-Z]+\]$")


def strip_all_tags(name: str) -> str:
    """Remove all known tag prefixes from a name."""
    clean_name = name
    for pattern in TAG_PATTERNS:
        clean_name = pattern.sub("", clean_name)
    # Strip guild suffix
    clean_name = GUILD_SUFFIX_PATTERN.sub("", clean_name)
    return clean_name.strip()


def name_has_mod_tag(name: str) -> bool:
    """Return True if the name currently carries a mod-parts tag."""
    return bool(
        re.search(r"\[MODS?\]", name, re.IGNORECASE)
        or re.search(r"\[[XRCGPWL0-9₀-₉*]*M[XCGPWL0-9₀-₉*]*\]", name)
    )


def build_display_name(
    base_name: str,
    *,
    criminal_level: int = 0,
    has_custom_parts: bool = False,
    police_level: int = 0,
    gov_level: int = 0,
    wanted_stars: int = 0,
    rp_mode: bool = False,
    police_on_duty: bool = False,
    fire_duty: bool = False,
    fire_rank: str | None = None,
    guild_abbreviation: str | None = None,
    muted: bool = False,
    login_streak: int = 0,
) -> str:
    """Build the definitive display name with a single compact tag.

    Tag format: [XRMP1*****C1G3L12] BaseName[ABV]  (order: X, R, M, P, stars, C, G, L; guild suffix at end)
      X = Muted (persisted mute active — cannot chat)
      R = RP mode toggled on ONLY. Wanted suspects and on-duty police are
          NO LONGER tagged R — their teleport lock rides the invisible
          backend-pushed no-teleport flag (amc/no_teleport.py → the mod's
          NoTeleportManager), which reveals nothing in the name
      M = Modded vehicle parts
      P1 = Police level (active session)
      ***** = Wanted level (1–5 stars, based on wanted_remaining heat)
      C1 = Criminal level (suppressed when police is active)
      G3 = Government employee level
      L12 = Daily login streak in days (only above LOGIN_STREAK_TAG_MIN)
      [ABV] = Guild abbreviation suffix (appended after base name)

    Args:
        base_name: The player's original name (stripped of any existing tags)
        criminal_level: Criminal level (0 = no active criminal record)
        has_custom_parts: Whether the player's current vehicle has custom/modded parts
        police_level: Police level (0 = not on duty)
        gov_level: Government employee level (0 = not a gov employee)
        wanted_stars: Wanted level (0–5, 0 = not wanted)
        rp_mode: Whether the character is currently in RP mode
        police_on_duty: Whether the character has an active police session
        fire_duty: Whether the character is on Fire Department duty ([AMC FD])
        fire_rank: Fire Department rank earned (e.g. "SGT"), shown only while
            on duty as [AMC FD SGT]
        guild_abbreviation: Active guild abbreviation (e.g. "GOP"), or None
        muted: Whether the player is currently muted
        login_streak: Consecutive-day login streak (account-wide)
    """
    clean_name = strip_all_tags(base_name)
    tag = ""

    if muted:
        tag += "X"

    if rp_mode:
        tag += "R"

    if has_custom_parts:
        tag += "M"

    if police_level > 0:
        tag += f"P{police_level}"

    if wanted_stars > 0:
        tag += "*" * wanted_stars

    # DEPRECATED: P and C tags — may be restored in the future
    # if criminal_level > 0 and police_level == 0:
    #     tag += f"C{criminal_level}"

    if gov_level > 0:
        tag += f"G{gov_level}"

    if login_streak >= LOGIN_STREAK_TAG_MIN:
        tag += f"L{login_streak}"

    display_name = clean_name
    if guild_abbreviation:
        display_name = f"{clean_name}[{guild_abbreviation}]"

    if tag:
        display_name = f"[{tag}] {display_name}"

    # [AMC FD] is a standalone prefix rather than a letter in the compact tag
    # run: it is a role badge (Fire Department), read as its own word like the
    # permanent [DOT] tag transport members carry. An earned rank rides inside
    # the same badge: [AMC FD SGT] — recognition only, no pay.
    if fire_duty:
        badge = f"[AMC FD {fire_rank}]" if fire_rank else "[AMC FD]"
        display_name = f"{badge} {display_name}"

    return display_name


async def refresh_player_name(
    character, session, *, has_custom_parts: bool | None = None, force: bool = False
):
    """Recompute and apply the correct display name for a character.

    This is the ONLY function that should call set_character_name.
    Reads character state (gov_employee, criminal_records, etc.) and computes the definitive name.

    Args:
        character: Character model instance (with player relation loaded)
        session: HTTP client for mod server
        has_custom_parts: If provided, use this value. If None, preserve the
            character's current MOD tag state (from custom_name).
        force: Push unconditionally, ignoring the "already pushed" cache. Use
            on login: the game does not preserve a modded name across a relog,
            so the cached marker is stale no matter what it says.
    """
    if not character:
        return

    # Determine MOD state
    if has_custom_parts is None:
        # Preserve existing state — check for both legacy [MODS]/[MOD] and new [M]
        current_name = character.custom_name or character.name
        has_custom_parts = name_has_mod_tag(current_name)

    # Determine GOV state
    gov_level = 0
    if character.is_gov_employee:
        from amc.gov_employee import calculate_gov_level

        gov_level = calculate_gov_level(character.gov_employee_contributions)

    # DEPRECATED: C tag — may be restored in the future; level would derive
    # from Character.criminal_score (floor(score / 50_000) + 1).
    criminal_level = 0

    # Determine WANTED state (W-level based on wanted_remaining heat)
    from amc.models import Wanted
    from amc.criminals import _compute_stars

    wanted_stars = 0
    try:
        wanted = await Wanted.objects.filter(
            character=character,
            expired_at__isnull=True,
        ).afirst()
        if wanted and wanted.wanted_remaining > 0:
            wanted_stars = _compute_stars(wanted.wanted_remaining)
    except Exception:
        pass

    # P tag: active police session; level derives from lifetime confiscations
    # (P1 minimum while on duty).
    from amc.police import is_police as check_police, calculate_police_level

    police_level = 0
    if await check_police(character):
        police_level = calculate_police_level(character.police_confiscated_total)

    # Police duty shares the R tag: an on-duty officer is teleport-locked
    # server-side exactly like RP players and wanted suspects.
    from amc.models import PoliceSession

    police_on_duty = await PoliceSession.objects.filter(
        character=character, ended_at__isnull=True
    ).aexists()

    # [AMC FD]: active Fire Department duty session (free toggle). The rank
    # badge derives from lifetime cells extinguished and shows only on duty.
    from amc.fire_department import fire_rank as fire_rank_for_cells
    from amc.fire_department import is_fire_duty as check_fire_duty

    fire_duty = await check_fire_duty(character)
    fire_rank = None
    if fire_duty:
        cells = character.fire_cells_extinguished
        if not isinstance(cells, int):
            from amc.models import Character as _Character

            cells = (
                await _Character.objects.filter(pk=character.pk)
                .values_list("fire_cells_extinguished", flat=True)
                .aget()
            ) or 0
        fire_rank = fire_rank_for_cells(cells)

    # Determine GUILD state
    from amc.models import GuildSession

    guild_abbreviation = None
    active_guild_session = await GuildSession.objects.filter(
        character=character, ended_at__isnull=True
    ).select_related("guild").afirst()
    if active_guild_session:
        guild_abbreviation = active_guild_session.guild.abbreviation

    # Determine base name — an admin-imposed forced name overrides the
    # player's chosen name across ALL of their characters, so switching
    # characters or re-running /rename can't escape it.
    #
    # NOTE: read forced_name via character.player_id + an async-safe query,
    # NOT character.player.forced_name. Accessing the `.player` relation
    # on a character that wasn't select_related("player") triggers a LAZY FK
    # query, which raises Django's SynchronousOnlyOperation in the async arq
    # worker context and silently aborts name enforcement.
    forced_name = None
    muted_until = None
    login_streak = 0
    if character.player_id:
        try:
            from amc.models import Player

            row = await (
                Player.objects.filter(unique_id=character.player_id)
                .values_list("forced_name", "muted_until", "login_streak")
                .afirst()
            )
            if row is not None:
                forced_name, muted_until, login_streak = row
        except Exception:
            forced_name = None
    base_name = (forced_name or character.name).strip() or character.name

    # Mute tag: X while a persisted mute is active (permanent or unexpired temp).
    from amc.mute import is_muted_value

    muted = is_muted_value(muted_until)

    # Reconstruct name
    new_name = build_display_name(
        base_name,
        criminal_level=criminal_level,
        has_custom_parts=has_custom_parts,
        police_level=police_level,
        gov_level=gov_level,
        wanted_stars=wanted_stars,
        rp_mode=character.rp_mode,
        police_on_duty=police_on_duty,
        fire_duty=fire_duty,
        fire_rank=fire_rank,
        guild_abbreviation=guild_abbreviation,
        muted=muted,
        login_streak=login_streak or 0,
    )

    # Save to DB if changed
    if new_name != character.custom_name:
        # If it matches the original character name exactly, we set custom_name to None
        if new_name == character.name:
            character.custom_name = None
        else:
            character.custom_name = new_name

        await character.asave(update_fields=["custom_name"])

    # Push to game server if GUID exists
    if session and character.guid:
        cache_key = f"pushed_name:{character.guid}"
        if not force:
            last_pushed = await cache.aget(cache_key)
            if last_pushed == new_name:
                return  # already correct on game server

        try:
            await set_character_name(session, character.guid, new_name)
            await cache.aset(cache_key, new_name, timeout=PUSHED_NAME_TTL)
        except Exception as e:
            logger.warning(f"Failed to set character name for {character.name}: {e}")
