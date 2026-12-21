import discord
from discord.ext import commands
import aiohttp
from django.conf import settings
from amc_cogs.moderation import ModerationCog
from amc_cogs.auth import AuthenticationCog
from amc_cogs.events import EventsCog
from amc_cogs.economy import EconomyCog
from amc_cogs.chat import ChatCog
from amc_cogs.status import StatusCog
from amc_cogs.shuto_status import ShutoStatusCog
from amc_cogs.jobs import JobsCog
from amc_cogs.roleplay import RoleplayCog
from amc_cogs.leaderboard import LeaderboardCog
from amc_cogs.economy_board import EconomyBoardCog
from amc_cogs.delivery_stats import DeliveryStatsCog
from amc_cogs.server import ServerCog
from amc_cogs.profile import PlayerProfileCog
from amc_cogs.supply_chain import SupplyChainCog
from amc_cogs.tuning_workshop import TuningWorkshopCog
from amc_cogs.faction import FactionCog
from amc_cogs.crime_stats import CrimeStatsCog
from amc_cogs.housing import HousingCog
from amc_cogs.power_calc import PowerCalcCog
from amc_cogs.parts_audit import PartsAuditCog
from amc_cogs.beammp_status import BeamMPStatusCog
from amc_cogs.name_review import NameReviewCog
from amc_cogs.active_role import ActiveRoleCog
from amc_cogs.questionnaire import QuestionnaireCog
from amc_cogs.exam import ExamCog
from amc_cogs.license import DriversLicenseCog
from amc_cogs.vouchers import VouchersCog


class AMCDiscordBot(commands.Bot):
    # Bounds every cog command's HTTP call so interactions answer inside the
    # token window — mirrors GAME_SERVER_TIMEOUT in amc_backend/worker.py
    # (can't import it here: worker imports this module).
    GAME_SERVER_TIMEOUT = aiohttp.ClientTimeout(total=10)

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("command_prefix", "/")
        super().__init__(*args, **kwargs)
        # Shuto's native game web API (separate instance on amc-peripheral).
        self.shuto_http_client_game: aiohttp.ClientSession
        # Live manual-review views keyed by NameModerationLog id (kept alive for
        # button callbacks).
        self._review_views: dict[int, discord.ui.View] = {}

    async def setup_hook(self):
        self.http_client_game = aiohttp.ClientSession(
            base_url=settings.GAME_SERVER_API_URL, timeout=self.GAME_SERVER_TIMEOUT
        )
        self.http_client_mod = aiohttp.ClientSession(
            base_url=settings.MOD_SERVER_API_URL, timeout=self.GAME_SERVER_TIMEOUT
        )
        self.event_http_client_game = aiohttp.ClientSession(
            base_url=settings.EVENT_GAME_SERVER_API_URL, timeout=self.GAME_SERVER_TIMEOUT
        )
        self.event_http_client_mod = aiohttp.ClientSession(
            base_url=settings.EVENT_MOD_SERVER_API_URL, timeout=self.GAME_SERVER_TIMEOUT
        )
        self.shuto_http_client_game = aiohttp.ClientSession(
            base_url=settings.SHUTO_GAME_SERVER_API_URL
        )
        guild = discord.Object(id=settings.DISCORD_GUILD_ID)
        await self.add_cog(ModerationCog(self), guild=guild)
        await self.add_cog(AuthenticationCog(self), guild=guild)
        await self.add_cog(EventsCog(self), guild=guild)
        await self.add_cog(EconomyCog(self), guild=guild)
        await self.add_cog(ChatCog(self), guild=guild)
        await self.add_cog(StatusCog(self), guild=guild)
        await self.add_cog(ShutoStatusCog(self), guild=guild)
        await self.add_cog(JobsCog(self), guild=guild)
        await self.add_cog(RoleplayCog(self), guild=guild)
        await self.add_cog(LeaderboardCog(self), guild=guild)
        await self.add_cog(EconomyBoardCog(self), guild=guild)
        await self.add_cog(DeliveryStatsCog(self), guild=guild)
        await self.add_cog(ServerCog(self), guild=guild)
        await self.add_cog(PlayerProfileCog(self), guild=guild)
        await self.add_cog(SupplyChainCog(self), guild=guild)
        await self.add_cog(TuningWorkshopCog(self), guild=guild)
        await self.add_cog(FactionCog(self), guild=guild)
        await self.add_cog(CrimeStatsCog(self), guild=guild)
        await self.add_cog(HousingCog(self), guild=guild)
        await self.add_cog(PowerCalcCog(self), guild=guild)
        await self.add_cog(PartsAuditCog(self), guild=guild)
        await self.add_cog(BeamMPStatusCog(self), guild=guild)
        await self.add_cog(NameReviewCog(self), guild=guild)
        await self.add_cog(ActiveRoleCog(self), guild=guild)
        await self.add_cog(QuestionnaireCog(self), guild=guild)
        await self.add_cog(ExamCog(self), guild=guild)
        await self.add_cog(DriversLicenseCog(self), guild=guild)
        await self.add_cog(VouchersCog(self), guild=guild)
        await self.tree.sync(guild=guild)


intents = discord.Intents.default()
intents.messages = True
intents.members = True
intents.message_content = True
intents.guild_scheduled_events = True

bot = AMCDiscordBot(intents=intents)
