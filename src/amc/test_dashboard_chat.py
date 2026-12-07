"""Tests for the dashboard live-chat endpoints.

Async ORM writes commit outside TestCase rollback, so every row created here is
deleted explicitly (translations by source hash, chats via character cascade).
"""

import asyncio
import hashlib
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from django.test import TestCase
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.chat_translation import resolve_chat_target, resolve_target
from amc.models import ChatTranslation, PlayerChatLog
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ChatTargetTests(TestCase):
    def test_locale_aliases_map_to_supported_targets(self):
        self.assertEqual(resolve_target("en-gb"), "en")
        self.assertEqual(resolve_target("EN"), "en")
        self.assertEqual(resolve_target("id"), "id")
        self.assertEqual(resolve_target("zh-hans"), "zh-hans")
        # Unknown/absent locales fall back to English rather than failing.
        self.assertEqual(resolve_target(None), "en")
        self.assertEqual(resolve_target("xx"), "en")
        self.assertEqual(resolve_target("off"), "en")

    def test_expanded_targets_and_off_resolution(self):
        self.assertEqual(resolve_chat_target("off"), "off")
        self.assertEqual(resolve_chat_target("none"), "off")
        self.assertEqual(resolve_chat_target("ms-my"), "ms")
        self.assertEqual(resolve_chat_target("th-th"), "th")
        self.assertEqual(resolve_chat_target("vi-vn"), "vi")
        self.assertEqual(resolve_chat_target("fil"), "tl")
        self.assertEqual(resolve_chat_target("tl-ph"), "tl")
        self.assertEqual(resolve_chat_target("ja-jp"), "ja")
        self.assertEqual(resolve_chat_target("ko-kr"), "ko")


class DashboardChatTests(TestCase):
    def setUp(self):
        import importlib

        module = importlib.import_module("amc.api.dashboard_chat_routes")
        self.api_client = TestAsyncClient(module.dashboard_chat_router)
        self.fixtures = DashboardFixtures()
        self._hashes: set[str] = set()

    def tearDown(self):
        asyncio.run(self._cleanup())

    async def _cleanup(self):
        if self._hashes:
            await ChatTranslation.objects.filter(
                source_hash__in=list(self._hashes)
            ).adelete()
        await self.fixtures.cleanup()

    async def _seed(self):
        player = await self.fixtures.make_member(character_names=["Chatter"])
        character = await player.characters.afirst()
        assert character is not None
        now = timezone.now()
        rows = [
            await PlayerChatLog.objects.acreate(
                character=character,
                timestamp=now - timedelta(minutes=2),
                text="Halo semua",
                category=0,
            ),
            await PlayerChatLog.objects.acreate(
                character=character,
                timestamp=now - timedelta(minutes=1),
                text="/bank",
                category=0,
            ),
            await PlayerChatLog.objects.acreate(
                character=character,
                timestamp=now,
                text="private company note",
                category=1,
            ),
        ]
        self._hashes.update(_hash(row.text) for row in rows)
        return player, character

    def _get(self, path: str, token: str | None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return asyncio.run(cast(Any, self.api_client.get(path, headers=headers)))

    async def _get_async(self, path: str, token: str | None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await cast(Any, self.api_client.get(path, headers=headers))

    def test_history_requires_auth(self):
        response = self._get("/chat", None)
        self.assertEqual(response.status_code, 401)

    def test_history_rejects_non_member(self):
        async def run():
            player, _ = await self._seed()
            return await self._get_async("/chat", signed_token(player, member=False))

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "not_member"})

    def test_history_exposes_only_public_non_command_chat(self):
        async def run():
            player, _ = await self._seed()
            return await self._get_async("/chat", signed_token(player, member=True))

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["target_language"], "en")
        self.assertEqual([m["text"] for m in data["messages"]], ["Halo semua"])
        self.assertNotIn("private company note", str(data))
        self.assertNotIn("/bank", str(data))
        message = data["messages"][0]
        self.assertEqual(message["character_name"], "Chatter")
        # No API key in tests -> original only, no fake translation.
        self.assertIsNone(message["translated_text"])

    def test_history_returns_cached_translation_and_skips_llm(self):
        async def run():
            player, _ = await self._seed()
            with patch(
                "amc.chat_translation._call_llm",
                new=AsyncMock(return_value={1: ("id", "Hello everyone")}),
            ) as llm:
                first = await self._get_async(
                    "/chat", signed_token(player, member=True)
                )
                second = await self._get_async(
                    "/chat", signed_token(player, member=True)
                )
            return first, second, llm

        first, second, llm = asyncio.run(run())
        self.assertEqual(
            first.json()["messages"][0]["translated_text"], "Hello everyone"
        )
        self.assertEqual(first.json()["messages"][0]["detected_language"], "id")
        # Second read is served from ChatTranslation; the LLM is not called again.
        self.assertEqual(
            second.json()["messages"][0]["translated_text"], "Hello everyone"
        )
        self.assertEqual(llm.await_count, 1)

    def test_same_language_translation_is_hidden(self):
        async def run():
            player, _ = await self._seed()
            with patch(
                "amc.chat_translation._call_llm",
                new=AsyncMock(return_value={1: ("en", "Halo semua")}),
            ):
                return await self._get_async("/chat", signed_token(player, member=True))

        response = asyncio.run(run())
        # Detected as already-English: keep the UI free of a duplicate block.
        self.assertIsNone(response.json()["messages"][0]["translated_text"])

    def test_stream_rejects_non_member(self):
        async def run():
            player, _ = await self._seed()
            return await self._get_async(
                "/chat/stream", signed_token(player, member=False)
            )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 403)

    def test_stream_degrades_gracefully_when_translation_fails(self):
        import importlib
        import json

        module = importlib.import_module("amc.api.dashboard_chat_routes")

        class FakePubSub:
            def __init__(self):
                self._calls = 0

            async def subscribe(self, channel):
                return None

            async def get_message(self, ignore_subscribe_messages=True, timeout=12):
                self._calls += 1
                if self._calls == 1:
                    return {
                        "type": "message",
                        "data": json.dumps(
                            {
                                "type": "chat_message",
                                "player_name": "Chatter",
                                "message": "Halo dunia",
                                "timestamp": "2026-01-01T00:00:00+00:00",
                            }
                        ).encode(),
                    }
                raise asyncio.CancelledError()

            async def unsubscribe(self, channel):
                return None

            async def aclose(self):
                return None

        class FakeRedis:
            def pubsub(self):
                return FakePubSub()

            async def aclose(self):
                return None

        async def run():
            from types import SimpleNamespace

            from amc_backend.dashboard_auth import DashboardUser

            player, _ = await self._seed()
            req = SimpleNamespace(
                auth=DashboardUser(player=player, provider="discord", member=True)
            )
            with (
                patch.object(module.aioredis, "from_url", return_value=FakeRedis()),
                patch.object(
                    module,
                    "translate_texts",
                    AsyncMock(side_effect=RuntimeError("translator down")),
                ),
            ):
                response = await module.chat_stream(req)
                self.assertEqual(response.status_code, 200)
                chunks = []
                try:
                    async for chunk in response.streaming_content:
                        chunks.append(
                            chunk.decode() if isinstance(chunk, bytes) else chunk
                        )
                except asyncio.CancelledError:
                    pass
                return chunks

        chunks = asyncio.run(run())
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("data: "))
        payload = json.loads(chunks[0][len("data: ") :].strip())
        self.assertEqual(payload["text"], "Halo dunia")
        self.assertIsNone(payload["translated_text"])

    def test_history_translates_all_50_uncached_messages_including_newest(self):
        async def run():
            player = await self.fixtures.make_member(character_names=["BatchChatter"])
            character = await player.characters.afirst()
            assert character is not None
            now = timezone.now()
            texts = [f"pesan-{i:02d}" for i in range(1, 51)]
            for idx, text in enumerate(texts):
                await PlayerChatLog.objects.acreate(
                    character=character,
                    timestamp=now - timedelta(minutes=60 - idx),
                    text=text,
                    category=0,
                )
            self._hashes.update(_hash(text) for text in texts)

            seen_batches: list[list[str]] = []

            async def fake_llm(batch: list[str], target: str):
                seen_batches.append(list(batch))
                return {
                    i: ("id", f"en:{line}") for i, line in enumerate(batch, start=1)
                }

            with patch("amc.chat_translation._call_llm", side_effect=fake_llm):
                resp = await self._get_async(
                    "/chat?limit=50", signed_token(player, member=True)
                )
            return resp, texts, seen_batches

        resp, texts, seen_batches = asyncio.run(run())
        self.assertEqual(resp.status_code, 200)
        messages = resp.json()["messages"]
        self.assertEqual(len(messages), 50)
        self.assertEqual(len(seen_batches), 4)
        # First chunk covers the newest 15 (#36..#50).
        self.assertEqual(seen_batches[0], list(reversed(texts[35:])))
        for orig, item in zip(texts, messages):
            self.assertEqual(item["text"], orig)
            self.assertEqual(item["translated_text"], f"en:{orig}")

    def test_history_target_query_param_and_off(self):
        async def run():
            player, _ = await self._seed()
            token = signed_token(player, member=True)

            async def fake_llm(batch: list[str], target: str):
                return {
                    i: ("id", f"{target}:{line}")
                    for i, line in enumerate(batch, start=1)
                }

            with patch("amc.chat_translation._call_llm", side_effect=fake_llm) as llm:
                resp_ja = await self._get_async("/chat?target=ja", token)
                resp_ms = await self._get_async("/chat?target=ms-my", token)
                calls_before_off = llm.call_count
                resp_off = await self._get_async("/chat?target=off", token)
                calls_after_off = llm.call_count
            return resp_ja, resp_ms, resp_off, calls_before_off, calls_after_off

        resp_ja, resp_ms, resp_off, calls_before_off, calls_after_off = asyncio.run(
            run()
        )
        self.assertEqual(resp_ja.status_code, 200)
        self.assertEqual(resp_ja.json()["target_language"], "ja")
        self.assertEqual(
            resp_ja.json()["messages"][0]["translated_text"], "ja:Halo semua"
        )
        self.assertEqual(resp_ms.status_code, 200)
        self.assertEqual(resp_ms.json()["target_language"], "ms")
        self.assertEqual(
            resp_ms.json()["messages"][0]["translated_text"], "ms:Halo semua"
        )
        self.assertEqual(resp_off.status_code, 200)
        self.assertEqual(resp_off.json()["target_language"], "off")
        self.assertIsNone(resp_off.json()["messages"][0]["translated_text"])
        self.assertIsNone(resp_off.json()["messages"][0]["detected_language"])
        self.assertEqual(calls_before_off, calls_after_off)

    def test_stream_honours_target_query_param_and_off(self):
        import importlib
        import json

        from amc.chat_translation import Translation

        module = importlib.import_module("amc.api.dashboard_chat_routes")

        class FakePubSub:
            def __init__(self):
                self._calls = 0

            async def subscribe(self, channel):
                return None

            async def get_message(self, ignore_subscribe_messages=True, timeout=12):
                self._calls += 1
                if self._calls == 1:
                    return {
                        "type": "message",
                        "data": json.dumps(
                            {
                                "type": "chat_message",
                                "player_name": "Chatter",
                                "message": "Hello world",
                                "timestamp": "2026-01-01T00:00:00+00:00",
                            }
                        ).encode(),
                    }
                raise asyncio.CancelledError()

            async def unsubscribe(self, channel):
                return None

            async def aclose(self):
                return None

        class FakeRedis:
            def pubsub(self):
                return FakePubSub()

            async def aclose(self):
                return None

        async def run_stream(target_param: str):
            from types import SimpleNamespace

            from amc_backend.dashboard_auth import DashboardUser

            player, _ = await self._seed()
            req = SimpleNamespace(
                auth=DashboardUser(player=player, provider="discord", member=True)
            )
            tr_mock = AsyncMock(
                return_value={
                    "Hello world": Translation(
                        text="Halo dunia", source_language="en", translated=True
                    )
                }
            )
            with (
                patch.object(module.aioredis, "from_url", return_value=FakeRedis()),
                patch.object(module, "translate_texts", tr_mock),
            ):
                response = await module.chat_stream(req, target=target_param)
                chunks = []
                try:
                    async for chunk in response.streaming_content:
                        chunks.append(
                            chunk.decode() if isinstance(chunk, bytes) else chunk
                        )
                except asyncio.CancelledError:
                    pass
            return chunks, tr_mock

        off_chunks, off_mock = asyncio.run(run_stream("off"))
        off_payload = json.loads(off_chunks[0][len("data: ") :].strip())
        self.assertIsNone(off_payload["translated_text"])
        off_mock.assert_not_awaited()

        id_chunks, id_mock = asyncio.run(run_stream("id"))
        id_payload = json.loads(id_chunks[0][len("data: ") :].strip())
        self.assertEqual(id_payload["translated_text"], "Halo dunia")
        id_mock.assert_awaited_once_with(["Hello world"], "id", cached_only=True)

    def test_chat_history_cached_only_skips_llm_and_reports_pending(self):
        async def run():
            player, char = await self._seed()
            token = signed_token(player, member=True)
            await PlayerChatLog.objects.acreate(
                timestamp=timezone.now() + timedelta(seconds=1),
                character=char,
                text="Sudah diterjemahkan",
                category=0,
            )
            await PlayerChatLog.objects.acreate(
                timestamp=timezone.now() + timedelta(seconds=2),
                character=char,
                text="Belum diterjemahkan",
                category=0,
            )
            self._hashes.update(
                [_hash("Sudah diterjemahkan"), _hash("Belum diterjemahkan")]
            )
            await ChatTranslation.objects.acreate(
                source_hash=_hash("Sudah diterjemahkan"),
                source_language="id",
                language="en",
                text="Already translated",
                model="test-model",
            )
            with patch(
                "amc.chat_translation._call_llm", new=AsyncMock()
            ) as llm:
                response = await self._get_async(
                    "/chat?limit=50&target=en&cached_only=true", token
                )
            llm.assert_not_awaited()
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body["target_language"], "en")
            self.assertTrue(body["has_pending_translations"])
            by_text = {msg["text"]: msg for msg in body["messages"]}
            self.assertEqual(
                by_text["Sudah diterjemahkan"]["translated_text"], "Already translated"
            )
            self.assertIsNone(by_text["Belum diterjemahkan"]["translated_text"])

            off_resp = await self._get_async(
                "/chat?limit=50&target=off&cached_only=true", token
            )
            self.assertFalse(off_resp.json()["has_pending_translations"])

        asyncio.run(run())

    def test_ingest_translation_caches_and_merges_discord_channel_messages(self):
        from amc.api.dashboard_chat_routes import dashboard_chat_router
        from amc.models import DiscordChatMessage
        from django.test import override_settings
        from ninja.testing import TestAsyncClient

        async def run():
            player = await self.fixtures.make_member(character_names=["GameChatter"])
            character = await player.characters.afirst()
            assert character is not None
            token = signed_token(player, member=True)

            t1 = timezone.now() - timedelta(minutes=2)
            t2 = timezone.now() - timedelta(minutes=1)
            await PlayerChatLog.objects.acreate(
                character=character,
                timestamp=t1,
                text="Butuh bensin",
                category=0,
            )
            self._hashes.add(_hash("Butuh bensin"))
            self._hashes.add(_hash("Saya kirim sekarang"))

            client = TestAsyncClient(dashboard_chat_router)
            with override_settings(RADIO_INTERNAL_TOKEN="bridge-secret"):
                # Missing/wrong token fails closed
                unauth = await client.post(
                    "/chat/ingest-translation",
                    json={"text": "Butuh bensin", "translations": {"en": "Need fuel"}},
                )
                self.assertEqual(unauth.status_code, 401)

                # Ingest game-chat translations from Discord TranslationCog
                res1 = await client.post(
                    "/chat/ingest-translation",
                    headers={"X-Internal-Token": "bridge-secret"},
                    json={
                        "text": "Butuh bensin",
                        "source_language": "id",
                        "model": "google/gemma-4-31b-it",
                        "translations": {
                            "en": "Need fuel",
                            "zh-hans": "需要燃料",
                        },
                    },
                )
                self.assertEqual(res1.status_code, 200)
                self.assertEqual(res1.json()["cached_count"], 2)
                self.assertFalse(res1.json()["discord_saved"])

                # Ingest message posted directly in Discord's Indonesian channel
                with patch("amc.api.dashboard_chat_routes.emit_bot_event", new=AsyncMock()) as emit_mock:
                    res2 = await client.post(
                        "/chat/ingest-translation",
                        headers={"X-Internal-Token": "bridge-secret"},
                        json={
                            "text": "Saya kirim sekarang",
                            "source_language": "indonesian",
                            "model": "google/gemma-4-31b-it",
                            "translations": {
                                "en": "I am delivering now",
                                "id": "Saya kirim sekarang",
                            },
                            "discord_message": {
                                "discord_message_id": 9876543210,
                                "channel_id": 1346744118130245682,
                                "author_name": "DiscordDriver",
                                "discord_user_id": 11223344,
                                "timestamp": t2.isoformat(),
                            },
                        },
                    )
                    self.assertEqual(res2.status_code, 200)
                    self.assertTrue(res2.json()["discord_saved"])
                    emit_mock.assert_awaited_once()
                    emitted = emit_mock.await_args.args[0]
                    self.assertEqual(emitted["source"], "discord")
                    self.assertEqual(emitted["player_name"], "DiscordDriver")

            # Reading /chat?target=en&cached_only=true hits pre-populated cache with 0 LLM calls
            with patch("amc.chat_translation._call_llm", new=AsyncMock()) as llm:
                resp = await self._get_async("/chat?limit=50&target=en&cached_only=true", token)
            llm.assert_not_awaited()
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body["has_pending_translations"])
            msgs = body["messages"]
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[0]["source"], "game")
            self.assertEqual(msgs[0]["translated_text"], "Need fuel")
            self.assertEqual(msgs[1]["source"], "discord")
            self.assertEqual(msgs[1]["character_name"], "DiscordDriver")
            self.assertEqual(msgs[1]["translated_text"], "I am delivering now")

            # Check /chat/cached-translations returns pre-populated cache (including ru)
            with override_settings(RADIO_INTERNAL_TOKEN="bridge-secret"):
                cached_resp = await client.get(
                    "/chat/cached-translations?text=Butuh+bensin",
                    headers={"X-Internal-Token": "bridge-secret"},
                )
                self.assertEqual(cached_resp.status_code, 200)
                self.assertEqual(
                    cached_resp.json()["translations"],
                    {"en": "Need fuel", "zh-hans": "需要燃料"},
                )

            await DiscordChatMessage.objects.filter(discord_message_id=9876543210).adelete()

        asyncio.run(run())
