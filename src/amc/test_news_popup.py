"""Login news popup: novelty formatting, 10 s delay, 24 h throttle.

These are plain pytest-asyncio tests with everything external mocked, so they
run in ~1 s and don't need the Postgres/Redis gate.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone

from amc.commands.news import NEWS_POPUP_FOOTER, format_news_popup
from amc.models import NewsItem
from amc.tasks import (
    NEWS_POPUP_DELAY_SECONDS,
    NEWS_POPUP_THROTTLE_SECONDS,
    _announce_login_news,
    _news_popup_cache_key,
    _show_news_popup_after_delay,
)

GUID = "0123456789abcdef0123456789abcdef"
PLAYER_ID = 76561198000000001


def _item(title, hours_ago, body=""):
    return SimpleNamespace(
        title=title,
        body=body,
        created_at=timezone.now() - timedelta(hours=hours_ago),
    )


class TestNewsPopupFormatting:
    def test_newest_item_leads_even_when_caller_order_is_oldest_first(self):
        """The popup must not depend on the caller's queryset ordering."""
        text = format_news_popup(
            [_item("Older item", 30), _item("Newest item", 1)]
        )
        lines = [line for line in text.splitlines() if line.strip()]
        # line 0 is the <Title>, line 1 is the highlighted newest item
        assert lines[1].startswith("<Highlight>Newest item</>")
        assert text.index("Newest item") < text.index("Older item")

    def test_latest_item_uses_highlight_tag(self):
        text = format_news_popup([_item("Big announcement", 2, "Body here")])
        assert text.startswith("<Title>Server News</>")
        assert "<Highlight>Big announcement</>" in text
        assert "Body here" in text
        assert NEWS_POPUP_FOOTER in text

    def test_tags_close_generically(self):
        """A named closer renders as literal text in game."""
        text = format_news_popup(
            [_item("New", 1, "b1"), _item("Old", 40, "b2")]
        )
        for closer in ("</Bold>", "</Highlight>", "</Title>", "</Warning>"):
            assert closer not in text

    def test_no_emoji(self):
        text = format_news_popup([_item("News", 1, "body")])
        assert text.isascii()

    def test_no_items_renders_nothing(self):
        assert format_news_popup([]) == ""


class TestLoginNewsThrottle:
    @pytest.mark.asyncio
    async def test_schedules_delayed_popup_and_reserves_24h_key(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock,
                return_value=[_item("News", 1)],
            ),
            patch("amc.tasks.cache.aget", new_callable=AsyncMock, return_value=None),
            patch("amc.tasks.cache.aset", new_callable=AsyncMock) as aset,
            patch(
                "amc.tasks._show_news_popup_after_delay",
                new_callable=AsyncMock,
            ) as delayed,
        ):
            await _announce_login_news("client", GUID, PLAYER_ID)
            await asyncio.sleep(0)  # let the scheduled task start

        aset.assert_awaited_once()
        assert aset.await_args.args[0] == _news_popup_cache_key(GUID)
        assert aset.await_args.kwargs["timeout"] == NEWS_POPUP_THROTTLE_SECONDS
        assert NEWS_POPUP_THROTTLE_SECONDS == 86_400
        delayed.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_second_login_within_24h_is_silent(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock,
                return_value=[_item("News", 1)],
            ),
            patch(
                "amc.tasks.cache.aget", new_callable=AsyncMock, return_value=True
            ),
            patch("amc.tasks.cache.aset", new_callable=AsyncMock) as aset,
            patch(
                "amc.tasks._show_news_popup_after_delay",
                new_callable=AsyncMock,
            ) as delayed,
        ):
            await _announce_login_news("client", GUID, PLAYER_ID)

        aset.assert_not_awaited()
        delayed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_active_news_does_not_consume_the_window(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock, return_value=[]
            ),
            patch("amc.tasks.cache.aget", new_callable=AsyncMock, return_value=None),
            patch("amc.tasks.cache.aset", new_callable=AsyncMock) as aset,
        ):
            await _announce_login_news("client", GUID, PLAYER_ID)

        aset.assert_not_awaited()


class TestDelayedDelivery:
    @pytest.mark.asyncio
    async def test_waits_ten_seconds_then_shows_popup(self):
        with (
            patch("amc.tasks.asyncio.sleep", new_callable=AsyncMock) as sleep,
            patch("amc.tasks.show_popup", new_callable=AsyncMock) as show,
        ):
            await _show_news_popup_after_delay("client", [_item("News", 1)], GUID, PLAYER_ID)

        sleep.assert_awaited_once_with(NEWS_POPUP_DELAY_SECONDS)
        assert NEWS_POPUP_DELAY_SECONDS == 10
        show.assert_awaited_once()
        assert "News" in show.await_args.args[1]
        assert show.await_args.kwargs["character_guid"] == GUID
        assert show.await_args.kwargs["player_id"] == str(PLAYER_ID)

    @pytest.mark.asyncio
    async def test_failed_delivery_releases_the_throttle(self):
        with (
            patch("amc.tasks.asyncio.sleep", new_callable=AsyncMock),
            patch(
                "amc.tasks.show_popup",
                new_callable=AsyncMock,
                side_effect=RuntimeError("mod unreachable"),
            ),
            patch("amc.tasks.cache.adelete", new_callable=AsyncMock) as adelete,
        ):
            await _show_news_popup_after_delay("client", [_item("News", 1)], GUID, PLAYER_ID)

        adelete.assert_awaited_once_with(_news_popup_cache_key(GUID))
