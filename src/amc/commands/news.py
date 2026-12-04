import asyncio
from django.utils.translation import gettext_lazy
from amc.command_framework import registry, CommandContext
from amc.models import NewsItem
from amc.mod_server import show_popup


NEWS_POPUP_TITLE = "<Title>Server News</>"
NEWS_POPUP_FOOTER = "<Bold>Type /news in chat to reopen this.</>"


def format_news_popup(news_items):
    """Format news items into a popup message string, newest item first.

    Ordering is enforced here instead of trusted from the caller: the login
    popup and ``/news`` both feed this, and the newest item must be the first
    thing the player reads. The newest item gets the attention tier
    (``<Highlight>``); older items follow as a compact list so they cannot
    bury it.

    Two hard rules for this markup:
    - every tag closes with the generic ``</>`` (a named closer renders as
      literal text);
    - no emoji — the tags carry the emphasis inside the game.
    """
    items = sorted(news_items, key=lambda item: item.created_at, reverse=True)
    if not items:
        return ""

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

    lines.append("")
    lines.append(NEWS_POPUP_FOOTER)
    return "\n".join(lines)


@registry.register(
    "/news",
    description=gettext_lazy("Show latest server news"),
    category="General",
)
async def cmd_news(ctx: CommandContext):
    news_items = await NewsItem.aget_active()
    if not news_items:
        await ctx.reply("No news at the moment.")
        return
    asyncio.create_task(
        show_popup(
            ctx.http_client_mod,
            format_news_popup(news_items),
            character_guid=ctx.character.guid,
            player_id=str(ctx.player.unique_id),
        )
    )
