"""Tests for the public live-chat SSE feed (the overlay admin panel's pipe).

The stream is one-way: the backend publishes in-game chat lines on the bot
events channel and the route re-emits each one with the server-side
translation. Tests drive the generator with a fake Redis pub/sub and a
mocked translator — no network, no LLM.
"""

import asyncio
import importlib
import json
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase
from django.urls import Resolver404, resolve

from amc.chat_translation import Translation


def _fake_redis(events):
    """Redis stand-in whose pub/sub yields ``events`` then ends the stream."""

    class FakePubSub:
        def __init__(self):
            self._calls = 0

        async def subscribe(self, channel):
            return None

        async def get_message(self, ignore_subscribe_messages=True, timeout=10):
            self._calls += 1
            if self._calls <= len(events):
                return {
                    "type": "message",
                    "data": json.dumps(events[self._calls - 1]).encode(),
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

    return FakeRedis()


def _run_stream(events, *, target="en", translate=None):
    """Run the route's generator over ``events``; return the SSE chunks."""
    module = importlib.import_module("amc.api.v1.routes")

    async def run():
        with (
            patch.object(module.aioredis, "from_url", return_value=_fake_redis(events)),
            patch.object(module, "translate_texts", translate or AsyncMock()),
        ):
            response = await module.chat_stream(None, target=target)
            assert response.status_code == 200
            chunks = []
            try:
                async for chunk in response.streaming_content:
                    chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
            except asyncio.CancelledError:
                pass
            return chunks

    return asyncio.run(run())


def _payloads(chunks):
    return [json.loads(chunk[len("data: ") :].strip()) for chunk in chunks]


class ChatStreamRouteTests(SimpleTestCase):
    def test_route_mounted_on_public_v1(self):
        # The overlay hardcodes https://server.aseanmotorclub.com/api/v1/...
        match = resolve("/api/v1/chat/stream/")
        self.assertIsNotNone(match.func)
        with self.assertRaises(Resolver404):
            resolve("/api/chat/stream/")


CHAT_EVENT = {
    "type": "chat_message",
    "player_name": "Chatter",
    "player_id": "1",
    "message": "Halo dunia",
    "timestamp": "2026-01-01T00:00:00+00:00",
}


class ChatStreamTests(SimpleTestCase):
    def test_stream_emits_translated_chat_event(self):
        translate = AsyncMock(
            return_value={"Halo dunia": Translation("Hello world", "id", True)}
        )
        chunks = _run_stream([CHAT_EVENT], translate=translate)
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("data: "))
        payload = _payloads(chunks)[0]
        self.assertEqual(
            payload,
            {
                "type": "chat",
                "timestamp": "2026-01-01T00:00:00+00:00",
                "player_name": "Chatter",
                "player_id": "1",
                "message": "Halo dunia",
                "translated_text": "Hello world",
                "detected_language": "id",
            },
        )
        translate.assert_awaited_once_with(["Halo dunia"], "en")

    def test_stream_skips_slash_commands(self):
        translate = AsyncMock()
        event = dict(CHAT_EVENT, message="/help")
        chunks = _run_stream([event], translate=translate)
        payloads = _payloads(chunks)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["type"], "heartbeat")
        self.assertNotIn("message", payloads[0])
        translate.assert_not_awaited()

    def test_stream_ignores_non_chat_events(self):
        translate = AsyncMock()
        chunks = _run_stream(
            [{"type": "player_login", "player_name": "Chatter"}], translate=translate
        )
        payloads = _payloads(chunks)
        self.assertEqual([p["type"] for p in payloads], ["heartbeat"])
        translate.assert_not_awaited()

    def test_stream_target_off_skips_translation(self):
        translate = AsyncMock()
        chunks = _run_stream([CHAT_EVENT], target="off", translate=translate)
        payload = _payloads(chunks)[0]
        self.assertEqual(payload["message"], "Halo dunia")
        self.assertIsNone(payload["translated_text"])
        self.assertIsNone(payload["detected_language"])
        translate.assert_not_awaited()

    def test_stream_translates_into_requested_target(self):
        translate = AsyncMock(
            return_value={"Halo dunia": Translation("Halo dunia!", "en", True)}
        )
        _run_stream([CHAT_EVENT], target="id", translate=translate)
        translate.assert_awaited_once_with(["Halo dunia"], "id")

    def test_stream_translation_failure_degrades_to_raw_text(self):
        translate = AsyncMock(side_effect=RuntimeError("translator down"))
        chunks = _run_stream([CHAT_EVENT], translate=translate)
        payload = _payloads(chunks)[0]
        self.assertEqual(payload["type"], "chat")
        self.assertEqual(payload["message"], "Halo dunia")
        self.assertIsNone(payload["translated_text"])

    def test_stream_omits_translation_identical_to_source(self):
        translate = AsyncMock(
            return_value={"Halo dunia": Translation("Halo dunia", "en", False)}
        )
        chunks = _run_stream([CHAT_EVENT], translate=translate)
        payload = _payloads(chunks)[0]
        self.assertIsNone(payload["translated_text"])
        self.assertIsNone(payload["detected_language"])
