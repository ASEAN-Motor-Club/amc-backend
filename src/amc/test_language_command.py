"""Russian locale for the in-game command system.

Covers the /language command surface and proves the shipped ru catalog
actually translates command strings (a .po that is never compiled, or a
locale that Django cannot find, would still pass a "language stored" test).
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

from django.test import TestCase
from django.utils import translation
from django.utils.translation import gettext as _

from amc.command_framework import CommandContext
from amc.commands.language import cmd_language
from amc.models import Player


def _player_id():
    # Async ORM writes bypass the test transaction in this repo, so a fixed
    # primary key collides on the second run.
    return int(uuid.uuid4().int % 9_000_000_000) + 1_000_000_000


def _ctx(player):
    ctx = MagicMock(spec=CommandContext)
    ctx.player = player
    ctx.reply = AsyncMock()
    ctx.announce = AsyncMock()
    ctx.player_info = {}
    return ctx


class LanguageCommandRussianTests(TestCase):
    async def test_list_offers_russian(self):
        player = await Player.objects.acreate(unique_id=_player_id())
        ctx = _ctx(player)

        await cmd_language(ctx)

        message = ctx.reply.call_args[0][0]
        self.assertIn("- <Highlight>ru</> (Русский)", message)
        self.assertIn("[en|id|zh|ru]", message)

    async def test_sets_russian_by_code_and_name(self):
        for alias in ("ru", "russian"):
            player = await Player.objects.acreate(unique_id=_player_id())
            ctx = _ctx(player)

            await cmd_language(ctx, alias)

            stored = await Player.objects.aget(unique_id=player.unique_id)
            self.assertEqual(stored.language, "ru")
            self.assertIn("ru", ctx.reply.call_args[0][0])

    async def test_invalid_code_mentions_russian(self):
        player = await Player.objects.acreate(unique_id=_player_id())
        ctx = _ctx(player)

        await cmd_language(ctx, "klingon")

        self.assertIn("'ru'", ctx.reply.call_args[0][0])
        self.assertEqual(ctx.player.language, "en-gb")


class RussianCatalogTests(TestCase):
    def test_catalog_translates_command_strings(self):
        with translation.override("ru"):
            self.assertEqual(_("No news at the moment."), "Сейчас новостей нет.")
            self.assertEqual(_("English"), "Английский")
            self.assertEqual(
                _("Language set to {lang}").format(lang="ru"),
                "Язык установлен: ru",
            )
            # Game rich-text tags must survive translation untouched.
            self.assertIn("<Title>", _("<Title>Usage</>\n{usage}"))

    def test_help_categories_translate(self):
        with translation.override("ru"):
            self.assertEqual(_("Vehicle Management"), "Управление машинами")
            self.assertEqual(_("RP & Rescue"), "RP и спасение")
