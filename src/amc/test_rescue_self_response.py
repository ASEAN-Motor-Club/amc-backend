"""Self-response guards for the rescue flow.

Both entry points — the in-game ``/respond <id>`` command and the Discord
reaction handler — must ignore a response coming from the player who asked
for help: answering your own rescue is not a rescue, and it inflated the
responder boards (about 14% of all response rows).

Driven with ``async_to_sync`` inside a plain ``TestCase`` because this repo's
pytest config never awaits bare ``async def test_*`` methods.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase

from amc.command_framework import CommandContext
from amc.commands.rp_rescue import cmd_respond
from amc.models import Character, Player, RescueRequest
from amc_cogs.roleplay import RoleplayCog


def _ctx(player, character):
    ctx = MagicMock(spec=CommandContext)
    ctx.reply = AsyncMock()
    ctx.announce = AsyncMock()
    ctx.discord_client = None
    ctx.player = player
    ctx.character = character
    return ctx


class RespondCommandSelfGuardTestCase(TestCase):
    def setUp(self):
        self.requester = Player.objects.create(unique_id=76561198000000011)
        self.requester_char = Character.objects.create(
            name="Stuck", player=self.requester, guid="guid-stuck"
        )
        self.helper = Player.objects.create(unique_id=76561198000000010)
        self.helper_char = Character.objects.create(
            name="Helper", player=self.helper, guid="guid-helper"
        )
        self.rescue = RescueRequest.objects.create(
            character=self.requester_char, message="flipped my truck"
        )

    def test_requester_cannot_respond_to_own_request(self):
        ctx = _ctx(self.requester, self.requester_char)

        async_to_sync(cmd_respond)(ctx, self.rescue.id)

        ctx.reply.assert_awaited_once()
        self.assertIn("own rescue request", ctx.reply.await_args.args[0])
        ctx.announce.assert_not_awaited()
        self.assertFalse(
            self.rescue.responders.filter(pk=self.requester.unique_id).exists()
        )

    def test_another_player_can_respond(self):
        ctx = _ctx(self.helper, self.helper_char)

        async_to_sync(cmd_respond)(ctx, self.rescue.id)

        ctx.announce.assert_awaited_once()
        self.assertTrue(
            self.rescue.responders.filter(pk=self.helper.unique_id).exists()
        )


class DiscordReactionSelfGuardTestCase(TestCase):
    def setUp(self):
        self.requester = Player.objects.create(
            unique_id=76561198000000021, discord_user_id=111111111111111111
        )
        self.requester_char = Character.objects.create(
            name="Stuck", player=self.requester, guid="guid-r-stuck"
        )
        self.helper = Player.objects.create(
            unique_id=76561198000000020, discord_user_id=222222222222222222
        )
        self.rescue = RescueRequest.objects.create(
            character=self.requester_char,
            message="flipped",
            discord_message_id="100",
        )

    def _react(self, player, display_name):
        message = MagicMock()
        message.id = 100
        user = MagicMock()
        user.id = player.discord_user_id
        user.display_name = display_name
        cog = MagicMock(spec=RoleplayCog)
        cog.bot = MagicMock()
        cog.bot.http_client_game = MagicMock()
        with patch(
            "amc_cogs.roleplay.announce", new=AsyncMock()
        ) as mock_announce:
            async_to_sync(RoleplayCog.on_rescue_response)(cog, message, user)
        return mock_announce

    def test_requester_reaction_is_ignored(self):
        mock_announce = self._react(self.requester, "Stuck")

        mock_announce.assert_not_awaited()
        self.assertFalse(
            self.rescue.responders.filter(pk=self.requester.unique_id).exists()
        )

    def test_helper_reaction_counts(self):
        mock_announce = self._react(self.helper, "Helper")

        mock_announce.assert_awaited_once()
        self.assertTrue(
            self.rescue.responders.filter(pk=self.helper.unique_id).exists()
        )
