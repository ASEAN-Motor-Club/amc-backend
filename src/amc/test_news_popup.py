"""Login popup: news + upcoming-event countdown, 10 s delay, 24 h throttle.

Everything external (cache, mod HTTP, news/event queries) is mocked except the
``aget_upcoming`` DB test, so this runs in a couple of seconds.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone

from amc.commands.news import (
    NEWS_POPUP_FOOTER,
    format_countdown,
    format_event_section,
    format_news_popup,
)
from amc.models import NewsItem, RaceSetup, ScheduledEvent
from amc.tasks import (
    EVENT_POPUP_HORIZON_DAYS,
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


def _event(name, starts_in_hours, length_hours=None):
    start = timezone.now() + timedelta(hours=starts_in_hours)
    end = start + timedelta(hours=length_hours) if length_hours else None
    return SimpleNamespace(name=name, start_time=start, end_time=end)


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


class TestCountdown:
    def test_days_and_hours(self):
        assert format_countdown(timedelta(days=2, hours=5, minutes=59)) == "2d 5h"

    def test_hours_and_minutes(self):
        assert format_countdown(timedelta(hours=5, minutes=12)) == "5h 12m"

    def test_minutes(self):
        assert format_countdown(timedelta(minutes=12, seconds=30)) == "12m"

    def test_under_a_minute(self):
        assert format_countdown(timedelta(seconds=30)) == "under a minute"

    def test_negative_clamps(self):
        assert format_countdown(timedelta(minutes=-5)) == "under a minute"


class TestEventSection:
    def test_future_event_shows_countdown(self):
        section = format_event_section([_event("Sunday Meet", starts_in_hours=50)])
        assert section.startswith("<Title>Upcoming Event</>")
        assert "<Highlight>Sunday Meet</>" in section
        assert "<Bold>Starts in 2d 1h</>" in section
        # Absolute start time rides along in club time (Asia/Bangkok).
        assert "GMT+07" in section

    def test_running_event_says_happening_now(self):
        section = format_event_section(
            [_event("Live Race", starts_in_hours=-1, length_hours=2)]
        )
        assert "<Bold>Happening now</>" in section

    def test_started_windowless_event_is_dropped(self):
        """A NULL end_time row is instantaneous — never 'happening now' forever."""
        assert format_event_section([_event("Stale", starts_in_hours=-3)]) == ""

    def test_multiple_events_use_plural_title(self):
        section = format_event_section(
            [_event("First", starts_in_hours=2), _event("Second", starts_in_hours=30)]
        )
        assert section.startswith("<Title>Upcoming Events</>")

    def test_event_only_popup_is_self_contained(self):
        text = format_news_popup([], [_event("Sunday Meet", starts_in_hours=5)])
        assert text.startswith("<Title>Upcoming Event</>")
        assert "Starts in 4h" in text
        assert "Type /events in chat" in text
        assert "Type /news in chat" not in text

    def test_news_and_event_both_render_news_first(self):
        text = format_news_popup([_item("News", 1)], [_event("Race", starts_in_hours=5)])
        assert text.index("News") < text.index("Upcoming Event")
        assert NEWS_POPUP_FOOTER in text

    def test_nothing_to_say_renders_nothing(self):
        assert format_news_popup([], []) == ""


class TestLoginPopupTrigger:
    @pytest.mark.asyncio
    async def test_schedules_delayed_popup_and_reserves_24h_key(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock,
                return_value=[_item("News", 1)],
            ),
            patch.object(
                ScheduledEvent, "aget_upcoming", new_callable=AsyncMock,
                return_value=[],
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
    async def test_upcoming_event_alone_fires_the_popup(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock, return_value=[]
            ),
            patch.object(
                ScheduledEvent, "aget_upcoming", new_callable=AsyncMock,
                return_value=[_event("Sunday Meet", starts_in_hours=20)],
            ) as upcoming,
            patch("amc.tasks.cache.aget", new_callable=AsyncMock, return_value=None),
            patch("amc.tasks.cache.aset", new_callable=AsyncMock) as aset,
            patch(
                "amc.tasks._show_news_popup_after_delay",
                new_callable=AsyncMock,
            ) as delayed,
        ):
            await _announce_login_news("client", GUID, PLAYER_ID)
            await asyncio.sleep(0)

        assert upcoming.await_args.kwargs["within_days"] == EVENT_POPUP_HORIZON_DAYS
        assert EVENT_POPUP_HORIZON_DAYS == 3
        aset.assert_awaited_once()
        delayed.assert_awaited_once()
        assert delayed.await_args.args[2]  # events handed to the sender

    @pytest.mark.asyncio
    async def test_second_login_within_24h_is_silent(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock,
                return_value=[_item("News", 1)],
            ),
            patch.object(
                ScheduledEvent, "aget_upcoming", new_callable=AsyncMock,
                return_value=[_event("Race", starts_in_hours=5)],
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
    async def test_no_news_and_no_event_does_not_consume_the_window(self):
        with (
            patch.object(
                NewsItem, "aget_active", new_callable=AsyncMock, return_value=[]
            ),
            patch.object(
                ScheduledEvent, "aget_upcoming", new_callable=AsyncMock,
                return_value=[],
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
            await _show_news_popup_after_delay(
                "client", [_item("News", 1)], [], GUID, PLAYER_ID
            )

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
            await _show_news_popup_after_delay(
                "client", [_item("News", 1)], [], GUID, PLAYER_ID
            )

        adelete.assert_awaited_once_with(_news_popup_cache_key(GUID))


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_aget_upcoming_window_and_ordering():
    """3-day horizon, plus whatever is running right now, nearest first."""
    now = timezone.now()
    names = ["E2E-In2d", "E2E-Out5d", "E2E-Running", "E2E-In1d"]
    try:
        await ScheduledEvent.objects.acreate(
            name="E2E-In2d", start_time=now + timedelta(days=2)
        )
        await ScheduledEvent.objects.acreate(
            name="E2E-Out5d", start_time=now + timedelta(days=5)
        )
        await ScheduledEvent.objects.acreate(
            name="E2E-Running",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
        )
        await ScheduledEvent.objects.acreate(
            name="E2E-In1d", start_time=now + timedelta(days=1)
        )

        # Only our own rows: other suite tests write ScheduledEvents outside the
        # pytest transaction, so an exact full-list comparison is not stable.
        events = await ScheduledEvent.aget_upcoming(within_days=3, limit=50)
        ours = [e.name for e in events if e.name.startswith("E2E-")]
        assert ours == ["E2E-Running", "E2E-In1d", "E2E-In2d"]
        # The 5-day-out row is outside the horizon entirely.
        assert "E2E-Out5d" not in [e.name for e in events]
    finally:
        await ScheduledEvent.objects.filter(name__in=names).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_aget_upcoming_skips_time_trials_and_collapses_twins():
    """Races only, one line per window: TT excluded, duplicate row collapsed."""
    now = timezone.now()
    setup = await RaceSetup.objects.acreate(hash="E2E2-hash", name="E2E2 setup")
    try:
        await ScheduledEvent.objects.acreate(
            name="E2E2-TT",
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=1, hours=2),
            time_trial=True,
        )
        # Same window twice: the race-setup row and its twin.
        await ScheduledEvent.objects.acreate(
            name="E2E2-Race",
            start_time=now + timedelta(days=2),
            end_time=now + timedelta(days=2, hours=3),
            race_setup=setup,
        )
        await ScheduledEvent.objects.acreate(
            name="E2E2-RaceTwin",
            start_time=now + timedelta(days=2),
            end_time=now + timedelta(days=2, hours=3),
        )

        events = await ScheduledEvent.aget_upcoming(within_days=3, limit=50)
        names = [e.name for e in events if e.name.startswith("E2E2-")]

        assert "E2E2-TT" not in names
        assert names == ["E2E2-Race"]
    finally:
        await ScheduledEvent.objects.filter(name__startswith="E2E2-").adelete()
        await RaceSetup.objects.filter(hash__startswith="E2E2-").adelete()
