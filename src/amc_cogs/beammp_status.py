import logging

import discord
from discord.ext import tasks, commands
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from amc.discord_client import AMCDiscordBot
from django.conf import settings
from amc.beammp import query_beammp

logger = logging.getLogger(__name__)

# The board's visible title is the BeamMP server name, which can change, so the
# footer is what identifies our own message when re-attaching after a restart.
BOARD_FOOTER = "Updated every 30 seconds"


class BeamMPStatusCog(commands.Cog):
    def __init__(
        self,
        bot: "AMCDiscordBot",
        beammp_channel_id=settings.DISCORD_BEAMMP_STATUS_CHANNEL_ID,
    ):
        self.bot = bot
        self.beammp_channel_id = beammp_channel_id
        self.last_embed_message = None

    async def cog_load(self):
        self.update_status.start()

    async def cog_unload(self):
        self.update_status.cancel()

    def _build_embed(self, info: dict) -> discord.Embed:
        embed = discord.Embed(
            title=info["name"],
            color=discord.Color.green(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Player Count",
            value=f"{info['players']}/{info['max_players']}",
            inline=True,
        )

        if info["player_names"]:
            players_str = "\n".join(
                discord.utils.escape_markdown(n) for n in info["player_names"]
            )
            if len(players_str) > 1000:
                players_str = players_str[:1000] + "... (truncated)"
        else:
            players_str = "No players online"
        embed.add_field(name="Players", value=players_str, inline=False)

        if info["map"]:
            embed.add_field(name="Map", value=info["map"], inline=True)
        if info["version"]:
            embed.add_field(name="Version", value=info["version"], inline=True)
        if info["mods_total"]:
            embed.add_field(
                name="Mods", value=str(info["mods_total"]), inline=True
            )

        embed.set_footer(text=BOARD_FOOTER)
        return embed

    @staticmethod
    def _is_own_board(message, bot_user) -> bool:
        return message.author == bot_user and any(
            (embed.footer.text or "") == BOARD_FOOTER for embed in message.embeds
        )

    async def _adopt_existing_board(self, channel):
        """Return our newest board message, deleting stale duplicates.

        Older copies are left behind whenever a board had to be re-posted (for
        example after the live message was deleted in Discord). Pruning keeps
        the channel to exactly one board.
        """
        newest = None
        async for message in channel.history(limit=20):
            if not self._is_own_board(message, self.bot.user):
                continue
            if newest is None:
                newest = message
                continue
            try:
                await message.delete()
            except discord.HTTPException:
                logger.warning(
                    "Failed to delete duplicate BeamMP board message %s",
                    message.id,
                    exc_info=True,
                )
        return newest

    async def _upsert_message(self, channel, embed):
        if self.last_embed_message is None:
            self.last_embed_message = await self._adopt_existing_board(channel)

        if self.last_embed_message is not None:
            try:
                await self.last_embed_message.edit(embed=embed)
                return
            except discord.NotFound:
                # The board message was deleted: post a fresh one.
                self.last_embed_message = None
            except discord.Forbidden:
                logger.exception("Forbidden to edit BeamMP board message")
                return
            except discord.HTTPException:
                # Transient API error (5xx, 429): keep tracking the message and
                # retry on the next tick instead of posting a duplicate board.
                logger.warning(
                    "Failed to edit BeamMP board message", exc_info=True
                )
                return

        self.last_embed_message = await channel.send(embed=embed)

    @tasks.loop(seconds=30)
    async def update_status(self):
        channel = self.bot.get_channel(self.beammp_channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return

        info = await query_beammp(
            settings.BEAMMP_SERVER_HOST,
            settings.BEAMMP_SERVER_PORT,
        )
        if info is None:
            return

        await self._upsert_message(channel, self._build_embed(info))

    @update_status.before_loop
    async def before_update_status(self):
        await self.bot.wait_until_ready()

    @update_status.error
    async def update_status_error(self, error):
        logger.exception("BeamMP status loop error, restarting in 30s")
        self.update_status.restart()
