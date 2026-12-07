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
        # Direct call, so no registry language override: English text.
        self.assertIn("- <Highlight>ru</> (Russian)", message)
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


class CatalogTests(TestCase):
    # A compiled .mo must exist for each locale: an untranslated catalog
    # silently falls back to English, which looks like a working build.
    def test_catalogs_translate_command_strings(self):
        cases = {
            "ru": ("No news at the moment.", "Сейчас новостей нет."),
            "id": ("No news at the moment.", "Belum ada berita saat ini."),
            "zh-hans": ("No news at the moment.", "目前没有新闻。"),
        }
        for lang, (source, expected) in cases.items():
            with self.subTest(lang=lang), translation.override(lang):
                self.assertEqual(_(source), expected)
                # Placeholders and game rich-text tags survive translation.
                text = _("<Title>Usage</>\n{usage}").format(usage="x")
                self.assertIn("<Title>", text)
                self.assertTrue(text.endswith("x"))

    def test_help_categories_translate(self):
        cases = {
            "ru": ("Управление машинами", "RP и спасение"),
            "id": ("Manajemen Kendaraan", "RP & Penyelamatan"),
            "zh-hans": ("车辆管理", "RP 与救援"),
        }
        for lang, (vehicle, rescue) in cases.items():
            with self.subTest(lang=lang), translation.override(lang):
                self.assertEqual(_("Vehicle Management"), vehicle)
                self.assertEqual(_("RP & Rescue"), rescue)
