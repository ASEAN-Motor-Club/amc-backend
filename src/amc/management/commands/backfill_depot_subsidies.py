"""Pay depot-restock subsidies that were silently dropped.

The game's "[CHAT] <name> has restocked <depot>" line carries the player's
DISPLAY name. Once display-name tags landed, tagged players ("[G37L17] yuyou")
never matched a Character row, the ingestion job raised "Player not found", and
the ServerLog row stayed with ``event_processed=False`` — no restock row, no
subsidy.

This command replays those unprocessed log lines: it recreates the missing
PlayerRestockDepotLog rows and pays the configured subsidy through the normal
profit pipeline (treasury -> wallet, savings sweep, gov-employee redirect).
Each line is marked processed only after the payment lands, so a player who is
offline during the run is picked up by a later run — the command is idempotent.

    python manage.py backfill_depot_subsidies --since 2026-03-20          # dry run
    python manage.py backfill_depot_subsidies --since 2026-03-20 --apply  # pay
"""

import asyncio
import re
from collections import defaultdict
from datetime import datetime, time

import aiohttp
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_date

from amc import config
from amc.models import Character, PlayerRestockDepotLog, PlayerStatusLog, ServerLog
from amc.player_tags import strip_all_tags
from amc.webhook import on_player_profit

RESTOCK_RE = re.compile(
    r"\[CHAT\] (?P<player_name>.+?) has restocked (?P<depot_name>.+)",
)


class Command(BaseCommand):
    help = (
        "Backfill depot-restock subsidies dropped because the tagged display "
        "name never matched a character"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            default="2026-03-20",
            help="Only replay log lines at/after this date (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--until",
            default=None,
            help="Only replay log lines before this date (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--player",
            default=None,
            help="Restrict to one character base name (tags are stripped).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually create rows and pay. Without it the run is a dry run.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Stop after N log lines (0 = no limit).",
        )

    def handle(self, *args, **options):
        since = parse_date(options["since"])
        until = parse_date(options["until"]) if options["until"] else None
        if since is None:
            raise CommandError("--since must be YYYY-MM-DD")
        if until is not None and until <= since:
            raise CommandError("--until must be after --since")
        asyncio.run(
            self._handle_async(
                since=timezone.make_aware(
                    datetime.combine(since, time.min), timezone.utc
                ),
                until=(
                    timezone.make_aware(
                        datetime.combine(until, time.min), timezone.utc
                    )
                    if until
                    else None
                ),
                player=options["player"],
                apply=options["apply"],
                limit=options["limit"],
            )
        )

    async def _handle_async(self, since, until, player, apply, limit):
        amount = config.DEPOT_RESTOCK_SUBSIDY_AMOUNT
        logs = ServerLog.objects.filter(
            text__icontains="has restocked",
            event_processed=False,
            timestamp__gte=since,
        ).order_by("timestamp")
        if until:
            logs = logs.filter(timestamp__lt=until)

        totals = defaultdict(int)
        counts = defaultdict(int)
        unresolved = []
        ambiguous = []
        already = 0
        offline = []
        paid = 0

        session = None
        if apply:
            session = aiohttp.ClientSession(base_url=settings.MOD_SERVER_API_URL)

        try:
            async for log in logs:
                match = RESTOCK_RE.search((log.text or "").strip())
                if not match:
                    continue
                display_name = match.group("player_name").strip()
                depot_name = match.group("depot_name").strip()
                base_name = strip_all_tags(display_name) or display_name
                if player and base_name != strip_all_tags(player):
                    continue
                if limit and sum(counts.values()) >= limit:
                    break

                characters = [
                    c
                    async for c in Character.objects.with_last_login()
                    .select_related("player")
                    .filter(name=base_name)
                    .order_by(F("last_login").desc(nulls_last=True), "-id")
                ]
                player_ids = {c.player_id for c in characters if c.player_id}
                if not characters:
                    unresolved.append((log.timestamp, display_name, depot_name))
                    continue
                if len(player_ids) > 1:
                    # Several accounts carry a character with this name — the
                    # restocker was definitely online when the line was
                    # written, so narrow to the session that covers it.  A
                    # session with no end is a stale unclosed row, not proof
                    # of presence: skip if any candidate has a BOUNDED session.
                    bounded: list = []
                    open_ended: list = []
                    async for row in PlayerStatusLog.objects.filter(
                        character__in=characters, timespan__contains=log.timestamp
                    ).select_related("character"):
                        if row.timespan.upper_inf:
                            open_ended.append(row.character)
                        else:
                            bounded.append(row.character)
                    if len({c.player_id for c in bounded}) == 1:
                        characters = bounded
                        player_ids = {bounded[0].player_id}
                    elif not bounded and len({c.player_id for c in open_ended}) == 1:
                        characters = open_ended
                        player_ids = {open_ended[0].player_id}
                if len(player_ids) > 1:
                    ambiguous.append((log.timestamp, display_name, depot_name))
                    continue
                character = characters[0]

                if await PlayerRestockDepotLog.objects.filter(
                    timestamp=log.timestamp
                ).aexists():
                    already += 1
                    if apply:
                        log.event_processed = True
                        await log.asave(update_fields=["event_processed"])
                    continue

                counts[base_name] += 1
                totals[base_name] += amount

                if not apply:
                    continue

                await PlayerRestockDepotLog.objects.acreate(
                    timestamp=log.timestamp,
                    character=character,
                    depot_name=depot_name,
                )
                try:
                    await on_player_profit(character, amount, 0, session)
                except Exception as e:  # noqa: BLE001 — offline/mod API error, retry later
                    offline.append((log.timestamp, base_name, str(e)))
                    continue
                log.event_processed = True
                await log.asave(update_fields=["event_processed"])
                paid += 1
        finally:
            if session is not None:
                await session.close()

        if not totals:
            self.stdout.write("Nothing to backfill.")
        else:
            self.stdout.write(
                f"{'PAID' if apply else 'DRY RUN'} — "
                f"{sum(counts.values())} restocks, "
                f"{sum(totals.values()):,} coins, {len(totals)} players "
                f"(subsidy {amount:,} each):"
            )
            for name in sorted(totals, key=lambda n: -totals[n]):
                self.stdout.write(
                    f"  {name:<24} {counts[name]:>4} x {amount:,} = "
                    f"{totals[name]:>12,}"
                )

        if already:
            self.stdout.write(f"Skipped {already} lines already present in the ledger.")
        if paid:
            self.stdout.write(self.style.SUCCESS(f"Paid {paid} restocks."))
        if offline:
            self.stdout.write(
                self.style.WARNING(
                    f"{len(offline)} restocks not delivered "
                    f"(player offline / transfer failed) — re-run to retry:"
                )
            )
            for ts, name, err in offline[:20]:
                self.stdout.write(f"  {ts:%Y-%m-%d %H:%M} {name}: {err}")
        if ambiguous:
            self.stdout.write(
                self.style.WARNING(
                    f"{len(ambiguous)} lines matched characters on several "
                    f"accounts (skipped, resolve manually):"
                )
            )
            for ts, name, depot in ambiguous[:20]:
                self.stdout.write(f"  {ts:%Y-%m-%d %H:%M} {name} @ {depot}")
        if unresolved:
            self.stdout.write(
                self.style.WARNING(
                    f"{len(unresolved)} lines had no character row "
                    f"(deleted/renamed character):"
                )
            )
            for ts, name, depot in unresolved[:20]:
                self.stdout.write(f"  {ts:%Y-%m-%d %H:%M} {name} @ {depot}")
