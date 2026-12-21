import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from amc.models import Player, Wanted
from amc.player_tags import (
    strip_all_tags,
    build_display_name,
    name_has_mod_tag,
    refresh_player_name,
)


@pytest.fixture(autouse=True)
def clear_cache():
    from django.core.cache import cache
    cache.clear()


# --- build_display_name ---


def test_build_display_name_no_tags():
    assert build_display_name("PlayerOne") == "PlayerOne"
    assert (
        build_display_name("PlayerOne", has_custom_parts=False, gov_level=0)
        == "PlayerOne"
    )


def test_build_display_name_mod_only():
    assert build_display_name("PlayerOne", has_custom_parts=True) == "[M] PlayerOne"


def test_build_display_name_gov_only():
    assert build_display_name("PlayerOne", gov_level=3) == "[G3] PlayerOne"


def test_build_display_name_gov_multi_digit():
    assert build_display_name("PlayerOne", gov_level=23) == "[G23] PlayerOne"


def test_build_display_name_mod_and_gov():
    assert (
        build_display_name("PlayerOne", has_custom_parts=True, gov_level=3)
        == "[MG3] PlayerOne"
    )


def test_build_display_name_police_only():
    assert build_display_name("PlayerOne", police_level=1) == "[P1] PlayerOne"


def test_build_display_name_police_and_mods():
    assert (
        build_display_name("PlayerOne", police_level=1, has_custom_parts=True)
        == "[MP1] PlayerOne"
    )


def test_build_display_name_police_and_gov():
    assert (
        build_display_name("PlayerOne", police_level=1, gov_level=3)
        == "[P1G3] PlayerOne"
    )


def test_build_display_name_police_mods_and_gov():
    assert (
        build_display_name(
            "PlayerOne", police_level=1, has_custom_parts=True, gov_level=3
        )
        == "[MP1G3] PlayerOne"
    )


def test_build_display_name_police_suppresses_crim():
    """Police membership suppresses criminal tag."""
    assert (
        build_display_name("PlayerOne", police_level=1, criminal_level=1)
        == "[P1] PlayerOne"
    )


# --- Login streak tag ---


def test_build_display_name_streak_below_threshold_has_no_tag():
    assert build_display_name("PlayerOne", login_streak=2) == "PlayerOne"
    assert build_display_name("PlayerOne", login_streak=3) == "PlayerOne"


def test_build_display_name_streak_above_threshold_tags_days():
    assert build_display_name("PlayerOne", login_streak=4) == "[L4] PlayerOne"
    assert build_display_name("PlayerOne", login_streak=12) == "[L12] PlayerOne"
    assert build_display_name("PlayerOne", login_streak=365) == "[L365] PlayerOne"


def test_build_display_name_streak_tag_stacks_after_gov():
    assert (
        build_display_name(
            "PlayerOne", police_level=1, has_custom_parts=True, login_streak=9
        )
        == "[MP1L9] PlayerOne"
    )


def test_strip_all_tags_removes_login_streak_tag():
    assert strip_all_tags("[L12] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MP1L9] PlayerOne") == "PlayerOne"


def test_build_display_name_police_suppresses_crim_with_gov():
    """Police suppresses criminal tag (gov does not)."""
    assert (
        build_display_name("PlayerOne", police_level=1, criminal_level=3, gov_level=3)
        == "[P1G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_level_1():
    assert build_display_name("PlayerOne", criminal_level=1) == "[C1] PlayerOne"


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_level_5():
    assert build_display_name("PlayerOne", criminal_level=5) == "[C5] PlayerOne"


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_multi_digit():
    assert build_display_name("PlayerOne", criminal_level=12) == "[C12] PlayerOne"


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_not_suppressed_without_police():
    """Criminal tag is NOT suppressed when player is not police."""
    assert (
        build_display_name("PlayerOne", criminal_level=2, has_custom_parts=True)
        == "[MC2] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_and_mods():
    assert (
        build_display_name("PlayerOne", criminal_level=1, has_custom_parts=True)
        == "[MC1] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_crim_not_suppressed_by_gov():
    """Criminal tag is NOT suppressed by gov (only police suppresses it)."""
    assert (
        build_display_name("PlayerOne", criminal_level=3, gov_level=3)
        == "[C3G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_all_active_crim_not_suppressed():
    """All flags active: criminal NOT suppressed by gov, so [MC2G3]."""
    assert (
        build_display_name(
            "PlayerOne", criminal_level=2, has_custom_parts=True, gov_level=3
        )
        == "[MC2G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_all_flags_with_police():
    """All flags + police: criminal suppressed, so [MP1G3]."""
    assert (
        build_display_name(
            "PlayerOne",
            criminal_level=5,
            has_custom_parts=True,
            police_level=1,
            gov_level=3,
        )
        == "[MP1G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_police_level_2():
    assert build_display_name("PlayerOne", police_level=2) == "[P2] PlayerOne"


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_police_level_10():
    assert build_display_name("PlayerOne", police_level=10) == "[P10] PlayerOne"


def test_build_display_name_wanted_only():
    """Wanted players' display name is BLANKED for the whole chase."""
    assert build_display_name("PlayerOne", wanted_stars=5) == ""


def test_build_display_name_wanted_blanks_all_other_tags():
    """Wanted blanks the ENTIRE name — no mute/mod/gov tag survives."""
    assert (
        build_display_name(
            "PlayerOne", wanted_stars=1, muted=True, has_custom_parts=True, gov_level=3
        )
        == ""
    )


def test_build_display_name_wanted_w3():
    assert build_display_name("PlayerOne", wanted_stars=3) == ""


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_wanted_and_crim():
    assert (
        build_display_name("PlayerOne", criminal_level=3, wanted_stars=4)
        == "[R****C3] PlayerOne"
    )


def test_build_display_name_wanted_and_mods():
    assert (
        build_display_name("PlayerOne", has_custom_parts=True, wanted_stars=2)
        == ""
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_wanted_with_police():
    """Wanted tag shows even when police is active."""
    assert (
        build_display_name("PlayerOne", police_level=1, wanted_stars=5)
        == "[RP1*****] PlayerOne"
    )


def test_build_display_name_wanted_with_gov():
    """Wanted blanks everything, gov included."""
    assert build_display_name("PlayerOne", gov_level=3, wanted_stars=5) == ""


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_wanted_with_police_and_gov():
    """Wanted tag shows even when both police and gov are active."""
    assert (
        build_display_name("PlayerOne", police_level=1, gov_level=3, wanted_stars=5)
        == "[RP1*****G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_wanted_with_crim_police_gov():
    """Wanted shows alongside police+gov; crim suppressed."""
    assert (
        build_display_name(
            "PlayerOne", criminal_level=3, police_level=1, gov_level=3, wanted_stars=5
        )
        == "[RP1*****G3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_wanted_with_crim_mods():
    assert (
        build_display_name(
            "PlayerOne", criminal_level=1, has_custom_parts=True, wanted_stars=3
        )
        == "[RM***C1] PlayerOne"
    )


def test_build_display_name_rp_mode_only():
    assert build_display_name("PlayerOne", rp_mode=True) == "[R] PlayerOne"


def test_build_display_name_rp_mode_with_mods_and_gov():
    """R goes first: [RMG3] PlayerOne."""
    assert (
        build_display_name(
            "PlayerOne", rp_mode=True, has_custom_parts=True, gov_level=3
        )
        == "[RMG3] PlayerOne"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_rp_mode_with_police_wanted_gov():
    """R prepended before P/stars/G: [RP1**G3] PlayerOne (crim suppressed by police)."""
    assert (
        build_display_name(
            "PlayerOne",
            rp_mode=True,
            police_level=1,
            wanted_stars=2,
            criminal_level=0,
            gov_level=3,
        )
        == "[RP1**G3] PlayerOne"
    )


def test_build_display_name_rp_mode_default_false():
    """Not passing rp_mode leaves the tag unaffected."""
    assert (
        build_display_name("PlayerOne", has_custom_parts=True) == "[M] PlayerOne"
    )


# --- police duty: NO R tag (teleport lock rides the invisible flag) ---


def test_build_display_name_police_on_duty():
    assert build_display_name("PlayerOne", police_on_duty=True) == "PlayerOne"


def test_build_display_name_police_on_duty_with_gov():
    assert (
        build_display_name("PlayerOne", police_on_duty=True, gov_level=3)
        == "[G3] PlayerOne"
    )


def test_build_display_name_police_on_duty_and_wanted_stars_only():
    """Wanted blanks the name entirely — even when police_on_duty is set
    (a wanted player cannot also be on duty, but the blank wins if both)."""
    assert (
        build_display_name("PlayerOne", police_on_duty=True, wanted_stars=2)
        == ""
    )


def test_build_display_name_police_on_duty_and_rp_mode():
    assert (
        build_display_name("PlayerOne", police_on_duty=True, rp_mode=True)
        == "[R] PlayerOne"
    )


def test_build_display_name_police_off_duty_no_r():
    assert build_display_name("PlayerOne", police_on_duty=False) == "PlayerOne"


# --- mute (X) tag ---


def test_build_display_name_muted_only():
    assert build_display_name("PlayerOne", muted=True) == "[X] PlayerOne"


def test_build_display_name_mute_goes_first():
    """X is the first letter in the compact tag (wanted would blank it all —
    use rp_mode for the composite)."""
    assert (
        build_display_name(
            "PlayerOne", muted=True, has_custom_parts=True, rp_mode=True
        )
        == "[XRM] PlayerOne"
    )


def test_build_display_name_muted_with_gov():
    assert build_display_name("PlayerOne", muted=True, gov_level=3) == "[XG3] PlayerOne"


def test_build_display_name_not_muted_no_tag():
    assert build_display_name("PlayerOne", muted=False) == "PlayerOne"


# --- guild suffix ---


def test_build_display_name_guild_only():
    assert (
        build_display_name("PlayerOne", guild_abbreviation="GOP")
        == "PlayerOne[GOP]"
    )


def test_build_display_name_guild_with_mod():
    assert (
        build_display_name("PlayerOne", has_custom_parts=True, guild_abbreviation="GOP")
        == "[M] PlayerOne[GOP]"
    )


def test_build_display_name_guild_with_mod_and_gov():
    assert (
        build_display_name(
            "PlayerOne", has_custom_parts=True, gov_level=3, guild_abbreviation="RCL"
        )
        == "[MG3] PlayerOne[RCL]"
    )


@pytest.mark.skip(reason="player tags feature on hold")
def test_build_display_name_guild_with_all_flags():
    assert (
        build_display_name(
            "PlayerOne",
            rp_mode=True,
            has_custom_parts=True,
            police_level=1,
            wanted_stars=2,
            gov_level=3,
            guild_abbreviation="TXI",
        )
        == "[RMP1**G3] PlayerOne[TXI]"
    )


def test_build_display_name_guild_none():
    assert build_display_name("PlayerOne", guild_abbreviation=None) == "PlayerOne"


# --- strip_all_tags ---


def test_strip_new_format():
    assert strip_all_tags("[M] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[G3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MG3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[C] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[CM] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[CMG23] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[P] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MP] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MPG3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[PG3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[C1] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[C5] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[C12] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MC2] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MC1G3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[*****] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[W5] PlayerOne") == "PlayerOne"  # legacy W-prefix
    assert strip_all_tags("[W12] PlayerOne") == "PlayerOne"  # legacy W-prefix
    assert strip_all_tags("[C3*****] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MC1***] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[\u2605\u2605\u2605\u2605\u2605] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MC1\u2605\u2605\u2605\u2605] PlayerOne") == "PlayerOne"
    assert (
        strip_all_tags("[P1\u2605\u2605\u2605\u2605\u2605G3] PlayerOne") == "PlayerOne"
    )
    # RP mode tag
    assert strip_all_tags("[R] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[RM] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[RMG3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[RP1**G3] PlayerOne") == "PlayerOne"


def test_strip_legacy_format():
    assert strip_all_tags("[MODS] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[GOV1] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MODS] [GOV3] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[CRIM] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[CRIM] [MODS] [GOV3] PlayerOne") == "PlayerOne"
    # [DOT] is a permanent team tag — it must NOT be stripped
    assert strip_all_tags("[DOT] PlayerOne") == "[DOT] PlayerOne"


def test_strip_legacy_subscript_format():
    assert strip_all_tags("[G₃] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[MG₃] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[CMG₂₃] PlayerOne") == "PlayerOne"


def test_strip_all_tags_preserves_base_name():
    assert strip_all_tags("PlayerOne [123]") == "PlayerOne [123]"
    assert strip_all_tags("PlayerOne") == "PlayerOne"


def test_strip_guild_suffix():
    assert strip_all_tags("PlayerOne[GOP]") == "PlayerOne"
    assert strip_all_tags("[M] PlayerOne[GOP]") == "PlayerOne"
    assert strip_all_tags("[RP1**G3] PlayerOne[TXI]") == "PlayerOne"


def test_strip_guild_suffix_does_not_strip_permanent_tag():
    """[DOT] is a permanent team tag, not a guild suffix."""
    assert strip_all_tags("[DOT] PlayerOne") == "[DOT] PlayerOne"


def test_strip_mute_tag():
    assert strip_all_tags("[X] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[XM] PlayerOne") == "PlayerOne"
    assert strip_all_tags("[XR**] PlayerOne") == "PlayerOne"


def test_name_has_mod_tag_with_mute_composite():
    """A muted+modded composite tag [XM] must still count as modded."""
    assert name_has_mod_tag("[XM] PlayerOne") is True
    assert name_has_mod_tag("[X] PlayerOne") is False
    assert name_has_mod_tag("[XRM**] PlayerOne") is True


# --- refresh_player_name integration tests ---


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_updates_custom_name(mock_set_name):
    from amc.factories import CharacterFactory, PlayerFactory
    from asgiref.sync import sync_to_async

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-1",
    )

    session = MagicMock()
    await refresh_player_name(character, session, has_custom_parts=True)

    await character.arefresh_from_db()
    assert character.custom_name == "[M] TestPlayer"
    from amc.player_tags import set_character_name

    set_character_name.assert_awaited_once_with(
        session, "test-guid-1", "[M] TestPlayer"
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_preserves_mod_state_legacy(mock_set_name):
    """Preserves mod state from legacy [MODS] tag."""
    from amc.factories import CharacterFactory, PlayerFactory
    from asgiref.sync import sync_to_async

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        custom_name="[MODS] TestPlayer",
        guid="test-guid-2",
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name == "[M] TestPlayer"


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_adds_mute_tag(mock_set_name):
    """A permanently muted player's display name carries the X tag."""
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.mute import PERMANENT_MUTE_UNTIL

    player = await sync_to_async(PlayerFactory)(muted_until=PERMANENT_MUTE_UNTIL)
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-mute",
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name == "[X] TestPlayer"
    from amc.player_tags import set_character_name

    set_character_name.assert_awaited_once_with(
        session, "test-guid-mute", "[X] TestPlayer"
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_no_mute_tag_when_expired(mock_set_name):
    """An expired temporary mute must not produce the X tag."""
    from datetime import timedelta

    from asgiref.sync import sync_to_async
    from django.utils import timezone

    from amc.factories import CharacterFactory, PlayerFactory

    player = await sync_to_async(PlayerFactory)(
        muted_until=timezone.now() - timedelta(minutes=5)
    )
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-mute-expired",
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    from amc.player_tags import set_character_name

    set_character_name.assert_awaited_once_with(
        session, "test-guid-mute-expired", "TestPlayer"
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_mute_tag_survives_rename(mock_set_name):
    """A muted player who was also force-renamed keeps the X tag on the locked name."""
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.mute import PERMANENT_MUTE_UNTIL

    player = await sync_to_async(PlayerFactory)(
        muted_until=PERMANENT_MUTE_UNTIL, forced_name="FriendlyFellow"
    )
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-mute-renamed",
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    from amc.player_tags import set_character_name

    set_character_name.assert_awaited_once_with(
        session, "test-guid-mute-renamed", "[X] FriendlyFellow"
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
@patch("amc.player_tags.cache.aget", new_callable=AsyncMock)
async def test_refresh_player_name_skips_push_when_cached(mock_cache_aget, mock_set_name):
    """If the pushed_name cache already matches, skip the mod server call."""
    from amc.factories import CharacterFactory, PlayerFactory
    from asgiref.sync import sync_to_async

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-cache",
    )

    mock_cache_aget.return_value = "[M] TestPlayer"
    session = MagicMock()
    await refresh_player_name(character, session, has_custom_parts=True)

    mock_set_name.assert_not_awaited()
    mock_cache_aget.assert_awaited_once_with("pushed_name:test-guid-cache")


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
@patch("amc.player_tags.cache.aset", new_callable=AsyncMock)
@patch("amc.player_tags.cache.aget", new_callable=AsyncMock)
async def test_refresh_player_name_force_ignores_cache(
    mock_cache_aget, mock_cache_aset, mock_set_name
):
    """force=True pushes even when the cache claims the name is already correct.

    The game does not preserve a modded display name across a relog, so login
    must never trust the pushed_name marker — otherwise tags (R/X/M/P/G) are
    silently lost for up to the cache TTL.
    """
    from amc.factories import CharacterFactory, PlayerFactory
    from asgiref.sync import sync_to_async

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-cache-force",
    )

    mock_cache_aget.return_value = "[M] TestPlayer"
    session = MagicMock()
    await refresh_player_name(character, session, has_custom_parts=True, force=True)

    mock_set_name.assert_awaited_once_with(
        session, "test-guid-cache-force", "[M] TestPlayer"
    )
    mock_cache_aget.assert_not_awaited()


@pytest.mark.asyncio
@patch("amc.mod_server.cache.aset", new_callable=AsyncMock)
@patch("amc.mod_server.cache.aget", new_callable=AsyncMock)
async def test_get_player_singleflight(mock_cache_aget, mock_cache_aset):
    """Successful fetch is cached; subsequent calls hit the cache."""
    from amc.mod_server import get_player

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={"data": [{"PlayerName": "Hamster"}]})

    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_response
    mock_cm.__aexit__.return_value = False

    mock_session = MagicMock()
    mock_session.get.return_value = mock_cm

    mock_cache_aget.return_value = None

    result = await get_player(mock_session, "76561199552800721")

    assert result == {"PlayerName": "Hamster"}
    mock_cache_aset.assert_awaited_once_with(
        "mod_player_info:76561199552800721", {"PlayerName": "Hamster"}, timeout=5
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_police_on_duty_gets_p_tag(mock_set_name):
    """Active police session → P1 badge only; the lock is the invisible flag."""
    from amc.factories import CharacterFactory, PlayerFactory
    from amc.models import PoliceSession
    from asgiref.sync import sync_to_async

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-police-2",
    )

    await PoliceSession.objects.acreate(character=character)

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name == "[P1] TestPlayer"
    from amc.player_tags import set_character_name

    set_character_name.assert_awaited_once_with(
        session, "test-guid-police-2", "[P1] TestPlayer"
    )


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_police_off_duty_strips_r_tag(mock_set_name):
    """Ended police session → R tag removed, clean name."""
    from datetime import timedelta

    from asgiref.sync import sync_to_async
    from django.utils import timezone

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.models import PoliceSession

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-police-off",
        custom_name="[R] TestPlayer",
    )

    await PoliceSession.objects.acreate(
        character=character,
        ended_at=timezone.now() - timedelta(minutes=1),
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name is None


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_wanted_blanks_name(mock_set_name):
    """Active wanted → pushed display name is "" (DB name untouched)."""
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-wanted-blank",
        custom_name="[M] TestPlayer",
    )

    await Wanted.objects.acreate(character=character, wanted_remaining=600)

    try:
        session = MagicMock()
        await refresh_player_name(character, session)

        await character.arefresh_from_db()
        assert character.name == "TestPlayer"
        assert character.custom_name == ""
        from amc.player_tags import set_character_name

        set_character_name.assert_awaited_once_with(
            session, "test-guid-wanted-blank", ""
        )
    finally:
        # Async tests can leak rows across the async loop (known pytest-django
        # issue) — an active Wanted row leaking into the wanted-grace tests
        # breaks their early-return assertions. Delete explicitly.
        await Wanted.objects.all().adelete()
        await Player.objects.filter(pk=player.pk).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_wanted_expiry_restores_name(mock_set_name):
    """Expired wanted → real name comes back (no residual blank)."""
    from datetime import timedelta

    from asgiref.sync import sync_to_async
    from django.utils import timezone

    from amc.factories import CharacterFactory, PlayerFactory
    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-wanted-restore",
        custom_name="",
    )

    await Wanted.objects.acreate(
        character=character,
        wanted_remaining=0,
        expired_at=timezone.now() - timedelta(minutes=1),
    )

    try:
        session = MagicMock()
        await refresh_player_name(character, session)

        await character.arefresh_from_db()
        assert character.custom_name is None
        from amc.player_tags import set_character_name

        set_character_name.assert_awaited_once_with(
            session, "test-guid-wanted-restore", "TestPlayer"
        )
    finally:
        await Wanted.objects.all().adelete()
        await Player.objects.filter(pk=player.pk).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_police_level_scales_with_confiscations(
    mock_set_name,
):
    """Lifetime confiscations ≥ POLICE_LEVEL_STEP raise the P badge (P2)."""
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.models import PoliceSession
    from amc.police import POLICE_LEVEL_STEP

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-police-p2",
        police_confiscated_total=POLICE_LEVEL_STEP,
    )

    await PoliceSession.objects.acreate(character=character)

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name == "[P2] TestPlayer"


@pytest.mark.asyncio
@pytest.mark.django_db
@patch("amc.player_tags.set_character_name", new_callable=AsyncMock)
async def test_refresh_player_name_police_off_duty_confiscations_no_p_tag(
    mock_set_name,
):
    """P requires an ACTIVE session — off-duty veterans stay untagged."""
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="TestPlayer",
        guid="test-guid-police-retired",
        police_confiscated_total=150_000,
    )

    session = MagicMock()
    await refresh_player_name(character, session)

    await character.arefresh_from_db()
    assert character.custom_name is None


# --- log-line name resolution: runtime tags never poison character.name ---
# Incident 2026-09-06 (Hamster, staging): the vehicle-EXIT log line carried
# the tagged in-game name "[M] Hamster"; aget_or_create_character_player
# overwrote character.name with it (GUID-path defaults / no-GUID fallback
# rename), baking the [M] tag into the canonical name so the mod tag could
# never fully clear. Tags are backend-applied display state, never part of
# the real name.


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_aget_or_create_tagged_guid_line_keeps_clean_name():
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.models import Character, Player

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="Hamster",
        guid="guidtag1",
    )
    try:
        resolved, _, created, _ = await (
            Character.objects.aget_or_create_character_player(
                "[M] Hamster", player.unique_id, "guidtag1"
            )
        )
        assert resolved.pk == character.pk
        assert created is False
        await resolved.arefresh_from_db()
        assert resolved.name == "Hamster"
    finally:
        await Player.objects.filter(pk=player.pk).adelete()


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_aget_or_create_tagged_no_guid_line_keeps_clean_name():
    from asgiref.sync import sync_to_async

    from amc.factories import CharacterFactory, PlayerFactory
    from amc.models import Character, Player

    player = await sync_to_async(PlayerFactory)()
    character = await sync_to_async(CharacterFactory)(
        player=player,
        name="Hamster",
        guid="guidtag2",
    )
    try:
        resolved, _, created, _ = await (
            Character.objects.aget_or_create_character_player(
                "[M] Hamster", player.unique_id, None
            )
        )
        assert resolved.pk == character.pk
        assert created is False
        await resolved.arefresh_from_db()
        assert resolved.name == "Hamster"
    finally:
        await Player.objects.filter(pk=player.pk).adelete()


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_aget_or_create_tagged_line_creates_clean_name():
    from amc.models import Character, Player

    try:
        resolved, _, created, _ = await (
            Character.objects.aget_or_create_character_player(
                "[M] Newbie", "76561199000000002", "guidtag3"
            )
        )
        assert created is True
        await resolved.arefresh_from_db()
        assert resolved.name == "Newbie"
    finally:
        await Player.objects.filter(unique_id="76561199000000002").adelete()
