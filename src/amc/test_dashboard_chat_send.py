"""Tests for the dashboard chat WRITE path (preview + send).

Every async ORM write here commits outside a ``TestCase`` rollback, so the
fixtures are torn down explicitly in ``finally`` blocks. Async ``TestCase``
methods are silently skipped (vacuous) under pytest — which is why these are
``pytest.mark.asyncio`` functions with explicit cleanup instead of
``async def test_*`` on ``django.test.TestCase``.

Send-path fixtures deliberately use ASCII text: the CI check's throwaway Postgres
is initialised without a locale (SQL_ASCII), so non-ASCII cannot round-trip
through a ``jsonb`` column there. Production is UTF-8 and the read-path tests
already cover CJK text; what matters here is WHICH string is delivered.
"""

import asyncio
import importlib
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from ninja.testing import TestAsyncClient

from amc.chat_translation import Translation, reset_translation_budget_cache
from amc.mute import PERMANENT_MUTE_UNTIL
from amc.models import ChatTranslation, DashboardChatSend, DashboardIdempotencyKey
from amc.test_dashboard_helpers import DashboardFixtures, signed_token

MODULE = importlib.import_module("amc.api.dashboard_chat_routes")


def _headers(token: str, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def _cleanup(fixtures: DashboardFixtures, hashes: set[str]) -> None:
    player_ids = list(fixtures.tracked_players)
    if player_ids:
        await DashboardChatSend.objects.filter(player_id__in=player_ids).adelete()
        await DashboardIdempotencyKey.objects.filter(player_id__in=player_ids).adelete()
    if hashes:
        await ChatTranslation.objects.filter(source_hash__in=list(hashes)).adelete()
    await fixtures.cleanup()


class _Harness:
    """Fixtures + mocks for one test; every test gets a fresh instance."""

    def __init__(self, fixtures: DashboardFixtures) -> None:
        self.fixtures = fixtures
        self.client = TestAsyncClient(MODULE.dashboard_chat_router)
        self.hashes: set[str] = set()
        self.translate = AsyncMock()
        self.send = AsyncMock()
        self.announce = AsyncMock()
        MODULE.clear_preview_rate_limit()
        reset_translation_budget_cache()

    @contextmanager
    def patcher(self, roster: Any = None):
        """Patch every Host API + translation seam the routes touch."""
        with (
            patch.object(MODULE, "translate_texts", self.translate),
            patch.object(MODULE, "send_message_as_player", self.send),
            patch.object(MODULE, "announce", self.announce),
            patch.object(MODULE, "get_players_mod", roster),
        ):
            yield


async def _seed(harness: _Harness, *, names=("Alpha", "Beta")):
    player = await harness.fixtures.make_member(character_names=list(names))
    character = await player.characters.filter(name=names[0]).afirst()
    assert character is not None
    return player, character


# --------------------------------------------------------------------------- #
# preview
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_translates_and_never_delivers():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            assert target == "en"
            return {
                text: Translation(
                    text="Hello everyone", source_language="ja", translated=True
                )
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(return_value=[])
        with (
            patch.object(MODULE, "translate_texts", harness.translate),
            patch.object(MODULE, "send_message_as_player", harness.send),
            patch.object(MODULE, "announce", harness.announce),
            patch.object(MODULE, "get_players_mod", roster),
        ):
            response = await harness.client.post(
                "/chat/preview",
                json={"text": "  みんな   こんにちは  "},
                headers=_headers(token),
            )
        assert response.status_code == 200
        assert response.json() == {
            "text": "みんな こんにちは",
            "translated_text": "Hello everyone",
            "target": "en",
            "translated": True,
        }
        harness.send.assert_not_awaited()
        harness.announce.assert_not_awaited()
        roster.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_honours_requested_language():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            assert target == "id"
            return {
                text: Translation(
                    text="Halo semuanya", source_language="en", translated=True
                )
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        with patch.object(MODULE, "translate_texts", harness.translate):
            response = await harness.client.post(
                "/chat/preview",
                json={"text": "hello everyone", "language": "id"},
                headers=_headers(token),
            )
        assert response.status_code == 200
        assert response.json()["target"] == "id"
        assert response.json()["translated_text"] == "Halo semuanya"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_off_bypasses_llm():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)
        with patch.object(MODULE, "translate_texts", harness.translate):
            response = await harness.client.post(
                "/chat/preview",
                json={"text": "  halo   dunia ", "language": "off"},
                headers=_headers(token),
            )
        assert response.status_code == 200
        assert response.json() == {
            "text": "halo dunia",
            "translated_text": "halo dunia",
            "target": "off",
            "translated": False,
        }
        harness.translate.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("lang", ["ms", "th", "vi", "tl", "ja", "ko"])
async def test_preview_accepts_expanded_language_targets(lang):
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            assert target == lang
            return {
                text: Translation(
                    text=f"{lang}:{text}", source_language="en", translated=True
                )
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        with patch.object(MODULE, "translate_texts", harness.translate):
            response = await harness.client.post(
                "/chat/preview",
                json={"text": "hello", "language": lang},
                headers=_headers(token),
            )
        assert response.status_code == 200
        assert response.json()["target"] == lang
        assert response.json()["translated_text"] == f"{lang}:hello"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_rejects_invalid_language_target():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)
        with patch.object(MODULE, "translate_texts", harness.translate):
            response = await harness.client.post(
                "/chat/preview",
                json={"text": "hello", "language": "klingon"},
                headers=_headers(token),
            )
        assert response.status_code == 422
        harness.translate.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_rejects_blank_slash_and_overlong_text():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)
        with patch.object(MODULE, "translate_texts", harness.translate):
            for body, expected in [
                ({"text": "   "}, "invalid_text"),
                ({"text": "\u200b\u200b\x00"}, "invalid_text"),
                ({"text": "/bank 100"}, "invalid_text"),
                ({"text": "a" * 201}, "text_too_long"),
            ]:
                response = await harness.client.post(
                    "/chat/preview", json=body, headers=_headers(token)
                )
                assert response.status_code == 422, body
                assert response.json()["error"] == expected
        harness.translate.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_rate_limit_is_20_per_minute():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        with patch.object(MODULE, "translate_texts", harness.translate):
            for _ in range(MODULE.PREVIEW_RATE_LIMIT):
                ok = await harness.client.post(
                    "/chat/preview", json={"text": "hi there"}, headers=_headers(token)
                )
                assert ok.status_code == 200
            blocked = await harness.client.post(
                "/chat/preview", json={"text": "hi there"}, headers=_headers(token)
            )
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "rate_limited"
        assert blocked.json()["retry_after_s"] >= 1
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_preview_requires_membership():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        response = await harness.client.post(
            "/chat/preview",
            json={"text": "hello"},
            headers=_headers(signed_token(player, member=False)),
        )
        assert response.status_code == 403
        assert response.json()["error"] == "not_member"
    finally:
        await _cleanup(fixtures, harness.hashes)


# --------------------------------------------------------------------------- #
# send: validation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_rejects_non_member():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "hello", "client_id": "c1"},
                headers=_headers(signed_token(player, member=False)),
            )
        assert response.status_code == 403
        assert response.json()["error"] == "not_member"
        harness.send.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_rejects_foreign_character_guid():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        other = await fixtures.make_other_player()
        other_character = await other.characters.afirst()
        assert other_character is not None
        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "hello", "client_id": "c1"},
                headers=_headers(signed_token(player, member=True)),
                query_params={"character_guid": other_character.guid},
            )
        assert response.status_code == 403
        assert response.json()["error"] == "invalid_character"
        harness.send.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_validation_errors_never_touch_the_game():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)
        with harness.patcher(AsyncMock(return_value=[])):
            cases = [
                ({"text": "   ", "client_id": "a"}, 400, "invalid_text"),
                ({"text": "/kick 1", "client_id": "b"}, 400, "invalid_text"),
                ({"text": "x" * 201, "client_id": "c"}, 422, "text_too_long"),
                ({"text": "hello", "client_id": "  "}, 400, "invalid_client_id"),
            ]
            for body, status, error in cases:
                response = await harness.client.post(
                    "/chat", json=body, headers=_headers(token)
                )
                assert response.status_code == status, body
                assert response.json()["error"] == error
        harness.send.assert_not_awaited()
        harness.announce.assert_not_awaited()
        assert await DashboardChatSend.objects.filter(player=player).acount() == 0
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_rejects_duplicate_within_ten_seconds():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)
        await DashboardChatSend.objects.acreate(
            player=player,
            character_guid=character.guid,
            original_text="same line",
            sent_text="same line",
            delivered_as="announce",
        )
        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "  same   line ", "client_id": "dup"},
                headers=_headers(token),
            )
        assert response.status_code == 409
        assert response.json()["error"] == "duplicate_message"
        harness.send.assert_not_awaited()
        harness.announce.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_muted_player_is_refused_and_nothing_is_delivered():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)
        # The year-9999 sentinel is how a permanent mute is stored.
        player.muted_until = PERMANENT_MUTE_UNTIL
        await player.asave(update_fields=["muted_until"])

        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "let me talk", "client_id": "muted"},
                headers=_headers(token),
            )
        assert response.status_code == 403
        assert response.json()["error"] == "muted"
        harness.send.assert_not_awaited()
        harness.announce.assert_not_awaited()
        harness.translate.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


# --------------------------------------------------------------------------- #
# send: delivery policy
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_online_character_sends_the_translated_text_through_the_controller():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(
                    text="Hello everyone", source_language="ja", translated=True
                )
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with harness.patcher(roster):
            response = await harness.client.post(
                "/chat",
                json={"text": "minna konnichiwa", "client_id": "online"},
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["delivered_as"] == "player"
        assert data["translated"] is True
        assert data["target_language"] == "en"
        assert data["roster_stale"] is False
        assert data["message"]["text"] == "minna konnichiwa"
        assert data["message"]["translated_text"] == "Hello everyone"
        assert data["message"]["character_name"] == "Alpha"

        harness.send.assert_awaited_once()
        send_args = harness.send.await_args.args
        assert send_args[1] == "Hello everyone"
        assert str(send_args[2]) == str(player.unique_id)
        harness.announce.assert_not_awaited()

        audit = await DashboardChatSend.objects.filter(player=player).afirst()
        assert audit is not None
        assert audit.sent_text == "Hello everyone"
        assert audit.original_text == "minna konnichiwa"
        assert audit.delivered_as == "player"
        assert audit.translated is True
        assert audit.source_language == "ja"
        assert audit.character_guid == character.guid
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_offline_character_falls_back_to_announce_with_name_prefix():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        with harness.patcher(
            AsyncMock(return_value=[])
        ):  # healthy roster, no one on it
            response = await harness.client.post(
                "/chat",
                json={"text": "anyone near the docks?", "client_id": "offline"},
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["delivered_as"] == "announce"
        assert data["roster_stale"] is False
        assert data["translated"] is False
        harness.send.assert_not_awaited()
        harness.announce.assert_awaited_once()
        assert harness.announce.await_args.args[0] == "Alpha: anyone near the docks?"
        audit = await DashboardChatSend.objects.filter(player=player).afirst()
        assert audit is not None
        assert audit.delivered_as == "announce"
        assert audit.sent_text == "anyone near the docks?"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_roster_failure_still_announces_and_flags_roster_stale():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        broken_roster = AsyncMock(side_effect=RuntimeError("mod server down"))
        with harness.patcher(broken_roster):
            response = await harness.client.post(
                "/chat",
                json={"text": "server hiccup?", "client_id": "stale"},
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["delivered_as"] == "announce"
        assert data["roster_stale"] is True
        harness.send.assert_not_awaited()
        harness.announce.assert_awaited_once()
        assert harness.announce.await_args.args[0] == "Alpha: server hiccup?"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translation_timeout_still_sends_the_original():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def slow_translate(texts, target):
            await asyncio.sleep(1)
            return {}

        harness.translate.side_effect = slow_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with (
            patch.object(MODULE, "translate_texts", harness.translate),
            patch.object(MODULE, "send_message_as_player", harness.send),
            patch.object(MODULE, "announce", harness.announce),
            patch.object(MODULE, "get_players_mod", roster),
            patch.object(MODULE, "TRANSLATION_BUDGET_S", 0.05),
        ):
            response = await harness.client.post(
                "/chat",
                json={"text": "mada owattenai", "client_id": "slow"},
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["translated"] is False
        assert data["message"]["translated_text"] is None
        harness.send.assert_awaited_once()
        assert harness.send.await_args.args[1] == "mada owattenai"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_host_api_down_returns_503_chat_unavailable():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        harness.announce.side_effect = RuntimeError("connection refused")
        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "is anyone there", "client_id": "down"},
                headers=_headers(token),
            )
        assert response.status_code == 503
        assert response.json()["error"] == "chat_unavailable"
        assert await DashboardChatSend.objects.filter(player=player).acount() == 0
    finally:
        await _cleanup(fixtures, harness.hashes)


# --------------------------------------------------------------------------- #
# send: rate limit + idempotency
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_seventh_message_in_a_minute_is_rate_limited():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)
        for index in range(MODULE.SEND_RATE_LIMIT_MINUTE):
            await DashboardChatSend.objects.acreate(
                player=player,
                character_guid=character.guid,
                original_text=f"earlier {index}",
                sent_text=f"earlier {index}",
                delivered_as="announce",
            )

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        with harness.patcher(AsyncMock(return_value=[])):
            response = await harness.client.post(
                "/chat",
                json={"text": "one too many", "client_id": "burst"},
                headers=_headers(token),
            )
        assert response.status_code == 429
        assert response.json()["error"] == "rate_limited"
        assert response.json()["retry_after_s"] >= 1
        harness.send.assert_not_awaited()
        harness.announce.assert_not_awaited()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_idempotency_key_replays_without_delivering_twice():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        body = {"text": "retry me", "client_id": "idem-1"}
        with harness.patcher(roster):
            first = await harness.client.post(
                "/chat", json=body, headers=_headers(token, "key-1")
            )
            second = await harness.client.post(
                "/chat", json=body, headers=_headers(token, "key-1")
            )
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["message"]["text"] == second.json()["message"]["text"]
        assert first.json()["latency_ms"] == second.json()["latency_ms"]
        harness.send.assert_awaited_once()
        assert await DashboardChatSend.objects.filter(player=player).acount() == 1
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_same_key_different_body_is_an_idempotency_conflict():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with harness.patcher(roster):
            first = await harness.client.post(
                "/chat",
                json={"text": "first draft", "client_id": "c-1"},
                headers=_headers(token, "shared-key"),
            )
            conflict = await harness.client.post(
                "/chat",
                json={"text": "second draft", "client_id": "c-2"},
                headers=_headers(token, "shared-key"),
            )
        assert first.status_code == 200
        assert conflict.status_code == 409
        assert conflict.json()["error"] == "idempotency_conflict"
        harness.send.assert_awaited_once()
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_concurrent_same_key_claims_before_deliver_and_delivers_once():
    """Two simultaneous POSTs with one key serialize; only one reaches _deliver."""
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_send(*args, **kwargs):
            entered.set()
            await release.wait()

        harness.send.side_effect = slow_send
        body = {"text": "race me", "client_id": "race-1"}
        with harness.patcher(roster):
            first_task = asyncio.create_task(
                harness.client.post(
                    "/chat", json=body, headers=_headers(token, "race-key")
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            second = await harness.client.post(
                "/chat", json=body, headers=_headers(token, "race-key")
            )
            release.set()
            first = await first_task

        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json() == {"error": "chat_in_progress"}
        harness.send.assert_awaited_once()
        assert await DashboardChatSend.objects.filter(player=player).acount() == 1
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_failed_delivery_releases_pending_key_for_retry():
    """A 503 delivery error deletes the pending row so the same key can retry."""
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, _ = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        harness.announce.side_effect = [RuntimeError("down"), None]
        body = {"text": "retry after 503", "client_id": "retry-503"}
        with harness.patcher(AsyncMock(return_value=[])):
            failed = await harness.client.post(
                "/chat", json=body, headers=_headers(token, "key-503")
            )
            retried = await harness.client.post(
                "/chat", json=body, headers=_headers(token, "key-503")
            )
        assert failed.status_code == 503
        assert retried.status_code == 200
        assert harness.announce.await_count == 2
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_with_target_language_translates_to_requested_target():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            assert target == "id"
            return {
                text: Translation(
                    text="Halo semuanya", source_language="en", translated=True
                )
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with harness.patcher(roster):
            response = await harness.client.post(
                "/chat",
                json={
                    "text": "hello everyone",
                    "client_id": "send-id",
                    "target_language": "id",
                },
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["translated"] is True
        assert data["target_language"] == "id"
        assert data["message"]["translated_text"] == "Halo semuanya"
        harness.send.assert_awaited_once()
        assert harness.send.await_args.args[1] == "Halo semuanya"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_with_target_language_off_bypasses_translation():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with harness.patcher(roster):
            response = await harness.client.post(
                "/chat",
                json={
                    "text": "halo semua",
                    "client_id": "send-off",
                    "target_language": "off",
                },
                headers=_headers(token),
            )
        assert response.status_code == 200, response.json()
        data = response.json()
        assert data["translated"] is False
        assert data["target_language"] == "off"
        assert data["message"]["text"] == "halo semua"
        assert data["message"]["translated_text"] is None
        harness.translate.assert_not_awaited()
        harness.send.assert_awaited_once()
        assert harness.send.await_args.args[1] == "halo semua"
    finally:
        await _cleanup(fixtures, harness.hashes)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_same_key_different_target_language_is_idempotency_conflict():
    fixtures = DashboardFixtures()
    harness = _Harness(fixtures)
    try:
        player, character = await _seed(harness)
        token = signed_token(player, member=True)

        async def fake_translate(texts, target):
            return {
                text: Translation(text=text, source_language="en", translated=False)
                for text in texts
            }

        harness.translate.side_effect = fake_translate
        roster = AsyncMock(
            return_value=[
                {"UniqueID": player.unique_id, "CharacterGuid": character.guid}
            ]
        )
        with harness.patcher(roster):
            first = await harness.client.post(
                "/chat",
                json={
                    "text": "same text",
                    "client_id": "c-tgt",
                    "target_language": "en",
                },
                headers=_headers(token, "shared-target-key"),
            )
            conflict = await harness.client.post(
                "/chat",
                json={
                    "text": "same text",
                    "client_id": "c-tgt",
                    "target_language": "id",
                },
                headers=_headers(token, "shared-target-key"),
            )
        assert first.status_code == 200
        assert conflict.status_code == 409
        assert conflict.json()["error"] == "idempotency_conflict"
        harness.send.assert_awaited_once()
    finally:
        await _cleanup(fixtures, harness.hashes)
