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

from amc.chat_translation import resolve_target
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
