import asyncio

from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from amc.command_framework import registry, CommandContext
from amc.models import NewsItem
from amc.mod_server import show_popup
from amc.utils import format_in_local_tz


NEWS_POPUP_TITLE = "<Title>Server News</>"
NEWS_POPUP_FOOTER = "<Bold>Type /news in chat to reopen this.</>"
EVENT_POPUP_FOOTER = "<Bold>Type /events in chat to see the schedule.</>"
EVENT_SECTION_TITLE = "<Title>Upcoming Event</>"
EVENTS_SECTION_TITLE = "<Title>Upcoming Events</>"


def format_countdown(delta):
    """Compact countdown to an event: '2d 5h', '5h 12m', '12m'."""
    total = max(int(delta.total_seconds()), 0)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return "under a minute"


def format_event_section(events, now=None):
    """Upcoming (or currently running) events with a countdown to each start.

    The countdown is the point of this block: the player just logged in and
    wants to know how long they have, not a wall-clock timestamp. The start
    time is still printed next to it in club time (Asia/Bangkok) so the
    countdown can be planned around.
    """
    now = now or timezone.now()
    lines = []
    rendered = 0
    for event in events:
        starts_in = event.start_time - now
        if starts_in.total_seconds() > 0:
            when = f"<Bold>Starts in {format_countdown(starts_in)}</>"
        elif event.end_time is not None and event.end_time >= now:
            when = "<Bold>Happening now</>"
        else:
            # Ended or windowless event that already started — nothing useful
            # to say about it in a login popup.
            continue
        lines.append(f"<Highlight>{event.name}</>")
        lines.append(f"{when} ({format_in_local_tz(event.start_time)})")
        rendered += 1

    if not rendered:
        return ""
    title = EVENT_SECTION_TITLE if rendered == 1 else EVENTS_SECTION_TITLE
    return "\n".join([title, *lines])


def format_news_popup(news_items, events=(), now=None):
    """Format the login/news popup: news first, then upcoming events.

    Ordering is enforced here instead of trusted from the caller: the login
    popup and ``/news`` both feed this, and the newest item must be the first
    thing the player reads. The newest item gets the attention tier
    (``<Highlight>``); older items follow as a compact list so they cannot
    bury it. Events come after the news so a headline is never pushed down by
    a schedule.

    Two hard rules for this markup:
    - every tag closes with the generic ``</>`` (a named closer renders as
      literal text);
    - no emoji — the tags carry the emphasis inside the game.
    """
    items = sorted(news_items, key=lambda item: item.created_at, reverse=True)

    sections = []
    if items:
        latest = items[0]
        lines = [
            NEWS_POPUP_TITLE,
            f"<Highlight>{latest.title}</> ({latest.created_at:%d %b %Y})",
        ]
        if latest.body:
            lines.append(latest.body)

        older = items[1:]
        if older:
            lines.append("")
            for item in older:
                lines.append(f"<Bold>{item.title}</> ({item.created_at:%d %b %Y})")
                if item.body:
                    lines.append(item.body)
        sections.append("\n".join(lines))

    event_section = format_event_section(events, now)
    if event_section:
        sections.append(event_section)

    if not sections:
        return ""

    sections.append(NEWS_POPUP_FOOTER if items else EVENT_POPUP_FOOTER)
    return "\n\n".join(sections)


@registry.register(
    "/news",
    description=gettext_lazy("Show latest server news"),
    category="General",
)
async def cmd_news(ctx: CommandContext):
    news_items = await NewsItem.aget_active()
    if not news_items:
        await ctx.reply(_("No news at the moment."))
        return
    asyncio.create_task(
        show_popup(
            ctx.http_client_mod,
            format_news_popup(news_items),
            character_guid=ctx.character.guid,
            player_id=str(ctx.player.unique_id),
        )
    )
