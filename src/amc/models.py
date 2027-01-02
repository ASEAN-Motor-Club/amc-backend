import math
import asyncstdlib as a
from datetime import timedelta
from deepdiff import DeepHash
from django.contrib import admin
from django.contrib.gis.db import models
from django.db.models import (
    Q,
    F,
    Sum,
    Max,
    Window,
    Count,
    When,
    Case,
    OuterRef,
    Subquery,
    Exists,
)
from django.db.models.functions import RowNumber, Lead, Lag
from django.db.models.lookups import GreaterThan, GreaterThanOrEqual
from django.db import IntegrityError, transaction
from decimal import Decimal
from django.core.validators import MinValueValidator, MaxValueValidator
from django.contrib.postgres.fields import ArrayField
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.contrib.auth import get_user_model
from django.contrib.postgres.fields import DateTimeRangeField
from django.contrib.postgres.search import SearchVector
from django.contrib.postgres.indexes import GinIndex
from typing import override, final, ClassVar, TYPE_CHECKING, Optional
from amc.server_logs import (
    PlayerVehicleLogEvent,
    PlayerEnteredVehicleLogEvent,
    PlayerExitedVehicleLogEvent,
    PlayerBoughtVehicleLogEvent,
    PlayerSoldVehicleLogEvent,
)
from amc.mod_server import spawn_dealership
from amc.enums import CargoKey, VehicleKey

User = get_user_model()


class PlayerQuerySet(models.QuerySet):
    def with_total_session_time(self):
        return self.annotate(
            total_session_time=Sum(
                "characters__status_logs__duration", default=timedelta(0)
            )
        )

    def with_last_login(self):
        return self.annotate(
            last_login=Max(
                "characters__status_logs__timespan__startswith", default=None
            )
        )


@final
class PlayerManager(models.Manager.from_queryset(PlayerQuerySet)):  # type: ignore[misc]
    pass


@final
class Player(models.Model):
    unique_id = models.PositiveBigIntegerField(primary_key=True)
    discord_user_id = models.PositiveBigIntegerField(unique=True, null=True, blank=True)
    discord_name = models.CharField(max_length=200, null=True, blank=True)
    user = models.OneToOneField(
        User, models.SET_NULL, related_name="player", null=True, blank=True
    )
    suspect = models.BooleanField(default=False)
    adminstrator = models.BooleanField(default=False)
    displayer = models.BooleanField(
        default=False, help_text="Livery artists, showcase etc"
    )
    # Admin-imposed name lock. When set, this overrides the player's chosen
    # name on every character — they cannot change it via /rename or by
    # switching characters until an admin clears it.
    forced_name = models.CharField(
        max_length=200,
        null=True,
        blank=True,
        help_text=(
            "Admin-imposed display name that overrides the player's chosen name "
            "across all their characters. Cleared by /clear_forced_name."
        ),
    )
    # Persistent mute. None = not muted; a future datetime = muted until then
    # (temp); PERMANENT_MUTE_UNTIL sentinel = permanent. The mod only keeps
    # mutes in session RAM, so the backend re-applies this on player login.
    muted_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Absolute time the player's mute expires, or the permanent sentinel "
            "(year 9999) for a permanent mute. Re-applied to the mod on login."
        ),
    )
    social_score = models.IntegerField(default=0)
    # Daily login streak is ACCOUNT-level (SteamID64), not per character: one
    # Steam account owns several characters, and a login that resolves to a
    # different character row must not restart the streak.
    login_streak = models.PositiveIntegerField(default=0)
    last_login_reward_date = models.DateField(null=True, blank=True)
    # Shield days: one is earned per SHIELD_EARN_DAYS consecutive login days
    # (streak // 7) and can be spent to skip a day without breaking the streak.
    # ``*_used`` counts how many earned shields have been spent — available
    # shields = login_streak // 7 - login_shields_used (see amc.login_reward).
    login_shields_used = models.PositiveIntegerField(default=0)
    # Job-completion streak is ACCOUNT-level (SteamID64): one account owns
    # several characters and a completion on any of them continues the streak.
    job_streak = models.PositiveIntegerField(default=0)
    last_job_streak_date = models.DateField(null=True, blank=True)
    longest_job_streak = models.PositiveIntegerField(default=0)
    language = models.CharField(
        max_length=10,
        default="en-gb",
        choices=[("en-gb", "English"), ("id", "Indonesian")],
    )
    notes = models.TextField(blank=True)

    if TYPE_CHECKING:
        characters: "CharacterManager"
        team_memberships: models.Manager["TeamMembership"]
        teams_owned: models.Manager["Team"]
        teams: models.Manager["Team"]
        scheduled_events: "ScheduledEventManager"
        outbox_messages: models.Manager["PlayerMailMessage"]
        inbox_messages: models.Manager["PlayerMailMessage"]
        contracts_signed: models.Manager["ServerSignContractLog"]
        passengers_delivered: models.Manager["ServerPassengerArrivedLog"]
        tow_requests_delivered: models.Manager["ServerTowRequestArrivedLog"]
        tickets: models.Manager["Ticket"]
        tickets_issued: models.Manager["Ticket"]
        decals: models.Manager["VehicleDecal"]
        shifts: models.Manager["PlayerShift"]
        rescue_responses: models.Manager["RescueRequest"]
        ministry_terms: models.Manager["MinistryTerm"]
        elections_won: models.Manager["MinistryElection"]
        ministry_candidacies: models.Manager["MinistryCandidacy"]
        ministry_votes: models.Manager["MinistryVote"]
        delivered_cargos: models.Manager["ServerCargoArrivedLog"]
        character_names: list[str]
        characters_count: int

    objects: ClassVar[PlayerManager] = PlayerManager()

    @override
    def __str__(self) -> str:
        if self.discord_name:
            return self.discord_name
        character = self.characters.first()
        if character is None:
            return str(self.unique_id)
        return f"{character.name} {self.unique_id}"

    @property
    @admin.display(
        description="Whether user is verified",
        boolean=True,
    )
    def verified(self):
        return self.discord_user_id is not None

    async def get_latest_character(self):
        character = await (
            self.characters.with_last_login()
            .filter(last_login__isnull=False)
            .alatest("last_login")
        )
        return character


class CharacterQuerySet(models.QuerySet):
    def with_total_session_time(self):
        return self.annotate(
            total_session_time=Sum("status_logs__duration", default=timedelta(0))
        )

    def with_last_login(self):
        return self.annotate(
            last_login=Max(
                "status_logs__timespan__startswith",
            )
        )


@final
class CharacterManager(models.Manager.from_queryset(CharacterQuerySet)):  # type: ignore[misc]
    if TYPE_CHECKING:
        model: type["Character"]

        def get_queryset(self) -> CharacterQuerySet: ...

    async def aget_or_create_character_player(
        self, player_name, player_id, character_guid=None
    ):
        """
        Gets or creates a character and its associated player.

        This method handles multiple identification scenarios:
        1. Adding a GUID to a character that was previously created without one.
        2. Changing the name of a character identified by its GUID.
        3. Finding a character by name, even if it now has a GUID.
        4. Creating new characters with or without a GUID.
        """
        # Log lines carry the runtime-tagged display name ("[M] Hamster",
        # "[XR] Player", ...). Tags are backend-applied display state, never
        # part of the character's real name — strip them up front so they
        # can't leak into character.name via the update/rename paths below
        # (incident 2026-09-06: a vehicle-EXIT log line tagged "[M] Hamster"
        # rewrote character.name and the mod tag then never fully cleared).
        from amc.player_tags import strip_all_tags

        player_name = strip_all_tags(player_name)

        player, player_created = await Player.objects.aget_or_create(
            unique_id=player_id
        )
        assert character_guid != self.model.INVALID_GUID, "Invalid character id"

        if character_guid:
            # A GUID is provided. First, attempt to "claim" a character that matches the name
            # but currently has no GUID. This handles the 'test_add_guid' case.
            try:
                await (
                    self.get_queryset()
                    .filter(player=player, name=player_name, guid__isnull=True)
                    .aupdate(guid=character_guid)
                )
            except Exception:
                pass

            # Now, use aupdate_or_create with the GUID as the definitive lookup key.
            # This will find the character (either pre-existing or the one just updated)
            # and update its name if it has changed, or create a new character if none exists.
            # Handle race condition: concurrent log lines for the same player may both
            # attempt to create the character simultaneously.
            try:
                (
                    character,
                    character_created,
                ) = await self.get_queryset().aupdate_or_create(
                    guid=character_guid, player=player, defaults={"name": player_name}
                )
            except IntegrityError:
                character = await self.get_queryset().aget(guid=character_guid)
                character_created = False

            if character_created:
                import logging

                logging.getLogger("amc.models").warning(
                    f"Created new character {character.id} for player {player.unique_id} "
                    f"with GUID {character_guid} — name={player_name}. "
                    f"A GUID-less character may already exist."
                )
        else:
            # No GUID provided. We look up by name first.
            # Use filter instead of aget_or_create to handle potential duplicates.
            # Prefer characters with GUIDs (more authoritative).
            character = await (
                self.get_queryset()
                .filter(name=player_name, player=player)
                .order_by(F("guid").asc(nulls_last=True), "-id")
                .afirst()
            )
            if character:
                character_created = False
            else:
                # No name match. Fall back to the player's most recent GUID-ful
                # character — the player may have renamed in-game.  Creating a
                # brand-new GUID-less character for a known player_id is almost
                # always wrong (it produces orphan duplicates).
                character = await (
                    self.get_queryset()
                    .filter(player=player, guid__isnull=False)
                    .order_by("-id")
                    .afirst()
                )
                if character:
                    character.name = player_name
                    await character.asave(update_fields=["name"])
                    character_created = False
                else:
                    # Player has no characters at all and we have no GUID.
                    # Do NOT create a GUID-less character — it produces orphan
                    # duplicates and breaks downstream logic that assumes every
                    # character has a GUID.
                    character = None
                    character_created = False

        return (character, player, character_created, player_created)


@final
class Character(models.Model):
    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="characters"
    )
    guid = models.CharField(max_length=32, unique=True, editable=False, null=True)
    name = models.CharField(max_length=200)
    custom_name = models.CharField(max_length=200, null=True, blank=True)
    money = models.PositiveIntegerField(null=True, blank=True)
    # levels
    driver_level = models.PositiveIntegerField(null=True, blank=True)
    bus_level = models.PositiveIntegerField(null=True, blank=True)
    taxi_level = models.PositiveIntegerField(null=True, blank=True)
    police_level = models.PositiveIntegerField(null=True, blank=True)
    truck_level = models.PositiveIntegerField(null=True, blank=True)
    wrecker_level = models.PositiveIntegerField(null=True, blank=True)
    racer_level = models.PositiveIntegerField(null=True, blank=True)
    exclusive_progression = models.BooleanField(
        null=True,
        blank=True,
        help_text=(
            "True = every level gain observed in play on this server (armed when "
            "a character's entire level table is all-1); False = the client "
            "showed levels above what observed play left behind, i.e. the "
            "player leveled outside; null = not tracked."
        ),
    )
    saving_rate = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("1.00")),
        ],
    )
    loan_repayment_rate = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("1.00")),
        ],
    )
    rp_mode = models.BooleanField(default=False)
    # Backend-pushed invisible no-teleport flag (MTDediMod NoTeleportManager):
    # the mod blocks ServerTeleportCharacter/Vehicle/RespawnCharacter for
    # flagged GUIDs. Persisted so it survives game restarts (the mod's set is
    # memory-only; re-asserted on every player login). Set/cleared by the
    # admin /noteleport command.
    no_teleport = models.BooleanField(
        default=False,
        help_text="Teleport-locked server-side via the mod's invisible no-teleport flag.",
    )
    reject_ubi = models.BooleanField(default=False)
    ubi_multiplier = models.FloatField(default=1.0)
    # Cached from CharacterLocation — updated by monitor_locations
    last_location = models.PointField(srid=0, dim=3, null=True, blank=True)
    last_vehicle_key = models.CharField(max_length=100, null=True, blank=True)
    # /display cap: how many vehicles this character may keep as permanent
    # world displays. Default 1; raise per character in the admin to allow
    # more (livery artists, event showcases).
    max_display_vehicles = models.PositiveIntegerField(
        default=1,
        help_text=(
            "Maximum number of vehicles this character may keep marked as "
            "permanent world displays via /display. Raise per character to "
            "allow more; 0 blocks /display entirely."
        ),
    )
    last_online = models.DateTimeField(null=True, blank=True)
    # Legacy per-character login reward columns, retained for rollback safety.
    # Live streak state is account-level on Player (see above); these are no
    # longer read or written. Consecutive calendar days are Asia/Bangkok.
    login_streak = models.PositiveIntegerField(default=0)
    last_login_reward_date = models.DateField(null=True, blank=True)
    # Set to timezone.now() by _check_shortcut_zones when a player
    # penetrates BEYOND the shortcut zone's 20m grace buffer (a shallow
    # entry is not penalised); read by webhook.process_events as a rolling
    # 1-hour taint window; never cleared — it ages out on its own.
    # Rolling delivery-taint window for shortcut-zone pass-through: a
    # delivery is penalised if shortcut_zone_entered_at is within this many
    # seconds. Single source of truth — locations.py (popup debounce) and
    # webhook.py (penalty check) both import this.
    SHORTCUT_ZONE_TAINT_WINDOW_SECONDS = 3600

    shortcut_zone_entered_at = models.DateTimeField(null=True, blank=True)

    total_donations = models.PositiveBigIntegerField(default=0)

    # Credit score: 0–200, default 100 (neutral). Affects loan fees.
    credit_score = models.IntegerField(default=100)

    # Underground racing respect (Yuuka 2026-09-29). Lifetime counter,
    # credited by the auto-poster's rotation-end payout. Rate currently 0.
    respect = models.PositiveIntegerField(default=0)

    # Government Employee
    gov_employee_until = models.DateTimeField(null=True, blank=True)
    gov_employee_level = models.PositiveIntegerField(default=0)
    gov_employee_contributions = models.PositiveBigIntegerField(default=0)

    # /markwanted flag: while now < marked_wanted_until, the character's next
    # illegal delivery triggers a Wanted with 100% chance (the 1km
    # cop-proximity attenuation still applies). Timestamp-based so it expires
    # on its own; cleared on the triggering delivery. TTL comes from
    # WantedSystemConfig.markwanted_ttl_minutes.
    marked_wanted_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Wanted-mark flag: the next illicit delivery before this timestamp "
            "triggers a Wanted with certainty (cop-proximity attenuation still "
            "applies). Set by /markwanted; expires on its own and is cleared "
            "once the marked delivery triggers."
        ),
    )

    # Criminal
    # criminal_score: the single tracking ledger for criminal activity.
    # Cumulative illicit delivery payments; level = floor(score / 50_000) + 1.
    # Decays in real time after 48h without an illicit delivery (see
    # criminals.tick_criminal_score_decay); an arrest negates the wanted
    # bounty from it (see commands.faction.execute_arrest).
    criminal_score = models.PositiveBigIntegerField(default=0)
    last_illicit_delivery_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Decay clock anchor — set on every illicit cargo delivery.",
    )

    # Costume tracking (updated by ServerSetEquipmentInventory webhook)
    wearing_costume = models.BooleanField(
        default=False,
        help_text="Tracks whether the character is currently wearing a costume "
        "(EquipmentSlot=4). Updated by ServerSetEquipmentInventory webhook.",
    )
    costume_item_key = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Item key of the worn costume; NULL when not wearing one.",
    )

    # Police
    police_confiscated_total = models.PositiveBigIntegerField(default=0)
    # Police Department — lifetime count of credited duty responses: patrol
    # point arrivals (deduped per point per PATROL_DEDUPE_HOURS) plus
    # on-duty pull-over penalties. Drives the /patrol all-time board and the
    # weekly bonus tiebreak; the [P<level>] badge still comes from
    # police_confiscated_total.
    police_responses = models.PositiveBigIntegerField(default=0)

    # Fire Department — lifetime cells of fire extinguished while tracked by the
    # /fire/list poller (drives the FD rank shown by /fireduty).
    fire_cells_extinguished = models.PositiveBigIntegerField(default=0)
    # Fire Department — lifetime count of fires this character was credited for
    # responding to (one per completed incident they were an eligible responder
    # on). Drives the /fire leaderboard section and the hourly Discord board.
    fire_responses = models.PositiveBigIntegerField(default=0)

    # Wealth tax crossover DM — sent once when tax > interest, 30-day cooldown
    crossover_warning_sent_at = models.DateTimeField(null=True, blank=True)

    # Jail boundary enforcement — set on arrest, cleared when current time >= jailed_until
    jailed_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Set when the player is teleported to jail. "
            "Boundary enforcement stops at this timestamp."
        ),
    )

    objects: ClassVar[CharacterManager] = CharacterManager()

    if TYPE_CHECKING:
        team_memberships: models.Manager["TeamMembership"]
        game_events: models.Manager["GameEvent"]
        bot_invocation_logs: models.Manager["BotInvocationLog"]
        song_request_logs: models.Manager["SongRequestLog"]
        status_logs: models.Manager["PlayerStatusLog"]
        chat_logs: models.Manager["PlayerChatLog"]
        restock_depot_logs: models.Manager["PlayerRestockDepotLog"]
        vehicle_logs: models.Manager["PlayerVehicleLog"]
        last_login: Optional[timezone.datetime]
        total_session_time: Optional[timedelta]

    INVALID_GUID = "00000000000000000000000000000000"

    @property
    def is_gov_employee(self):
        return (
            self.gov_employee_until is not None
            and self.gov_employee_until > timezone.now()
        )

    @override
    def __str__(self):
        return f"{self.name} ({self.player.unique_id})"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(saving_rate__gte=0) & Q(saving_rate__lte=1),
                name="saving_rate_between_0_1",
            )
        ]


class ForcedNameLog(models.Model):
    """Audit trail for admin force-renames and their later removal.

    Records who set/cleared a player's name lock, the before/after values,
    and when. One row per set/clear action, signed by either an in-game
    character+player or a Discord user.
    """

    class Action(models.TextChoices):
        SET = "set"
        CLEAR = "clear"

    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="forced_name_logs"
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    old_name = models.CharField(max_length=200, null=True, blank=True)
    new_name = models.CharField(max_length=200, null=True, blank=True)
    # In-game actor (admin's character / player account).
    actor_character = models.ForeignKey(
        Character, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    actor_player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Discord actor (slash-command user id).
    actor_discord_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class NameModerationLog(models.Model):
    """Audit trail for every auto-moderation name decision.

    Records one row per login-name moderation decision (blocklist, LLM, or
    cache), regardless of whether an action was taken, so verdicts and the
    auto-rename actions they caused are reviewable and tunable. Distinct from
    ForcedNameLog (which records only the actual name locks).
    """

    class VerdictSource(models.TextChoices):
        BLOCKLIST = "blocklist"
        LLM = "llm"
        CACHE = "cache"
        ERROR = "error"
        WHITELIST = "whitelist"

    class Action(models.TextChoices):
        RENAME = "rename"
        NONE = "none"
        MANUAL_REVIEW = "manual_review"
        WHITELIST = "whitelist"
        UNDONE = "undone"

    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="name_moderation_logs"
    )
    character = models.ForeignKey(
        Character, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    base_name = models.CharField(max_length=64)
    verdict_source = models.CharField(max_length=16, choices=VerdictSource.choices)
    is_violation = models.BooleanField()
    confidence = models.FloatField(default=0.0)
    categories = ArrayField(models.CharField(max_length=32), default=list, blank=True)
    action = models.CharField(max_length=16, choices=Action.choices, default=Action.NONE)
    suggested_name = models.CharField(max_length=64, null=True, blank=True)
    llm_model = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class NameWhitelist(models.Model):
    """A per-player approved display name so the LLM judge skips it forever.

    ``name`` is stored lowercased. Uniqueness is scoped per ``player`` so one
    account approving a name does not bless it for the whole server.
    """

    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="name_whitelists"
    )
    name = models.CharField(max_length=64)
    added_by = models.PositiveBigIntegerField(null=True, blank=True)  # discord id
    reason = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["player", "name"], name="unique_name_whitelist_per_player"
            )
        ]
        ordering = ["-created_at"]


@final
class Confiscation(models.Model):
    character = models.ForeignKey(
        Character,
        on_delete=models.CASCADE,
        related_name="confiscations_received",
        null=True,
        blank=True,
    )
    officer = models.ForeignKey(
        Character,
        on_delete=models.CASCADE,
        related_name="confiscations_made",
        null=True,
        blank=True,
    )
    cargo_key = models.CharField(max_length=100)
    amount = models.IntegerField(
        help_text=(
            "Confiscated amount in dollars. "
            "Negative values indicate wrongful arrest compensation paid to the suspect."
        )
    )
    created_at = models.DateTimeField(auto_now_add=True)
    deliveries = models.ManyToManyField(
        "Delivery",
        blank=True,
        related_name="confiscations",
    )

    class Meta:
        indexes = [models.Index(fields=["character", "created_at"])]

    @override
    def __str__(self):
        officer_name = self.officer.name if self.officer else "Teleport penalty"
        char_name = self.character.name if self.character else "Unknown"
        return f"{officer_name} confiscated {self.cargo_key} (${self.amount:,}) from {char_name}"


@final
class Wanted(models.Model):
    """Active wanted status for a criminal who delivered illicit cargo.

    Wanted status is **permanent** until police physically chase the suspect
    and reduce ``wanted_remaining`` through proximity.  There is no automatic
    time-based countdown or expiry.

    Police proximity decay uses the inverse-square law (1/r²):
    - Close police → fast decay (point-blank clears in ~30s)
    - 100m → ~5 minutes to clear
    - 200m → ~20 minutes
    - 400m+ → negligible effect

    The ``amount`` field tracks the cumulative illicit delivery payment
    associated with this wanted record (used for confiscation calculations).
    """

    INITIAL_WANTED_LEVEL = 600  # 5★-worth of heat; historical reference value

    # Scale-with-delivery tier table (freeman 2026-09-28): a chase is issued
    # at 3★ minimum, then +1 star as the illicit delivery payment crosses each
    # threshold below; beyond the last threshold, +1 star per full
    # WANTED_STAR_BEYOND_STEP. initial_heat records the heat value the chase
    # was issued at (stars × LEVEL_PER_STAR) so the running-growth cap in
    # tick_wanted_countdown matches the issued chase.
    WANTED_STAR_FLOOR = 3
    WANTED_STAR_BEYOND_STEP = 250_000  # +1★ per $250k above $1M
    WANTED_STAR_TIERS = (  # (payment threshold, stars issued at/above it)
        (150_000, 4),
        (200_000, 5),
        (350_000, 6),
        (450_000, 7),
        (550_000, 8),
        (650_000, 9),
        (750_000, 10),
        (1_000_000, 11),
    )

    # 1/r² decay constants (game units; 100 units = 1 metre)
    REF_DISTANCE = 20_000  # 200m — distance where decay_rate = 1.0/tick
    MIN_DISTANCE = 5000  # 50m — clamp to avoid infinity
    MAX_DECAY = 10.0  # cap at very close range

    LEVEL_PER_STAR = INITIAL_WANTED_LEVEL / 5  # equal bands for W1–W5 display

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="wanted_records"
    )
    wanted_remaining = models.FloatField()  # seconds (float for fractional decrements)
    chase_quality = models.FloatField(
        default=0.0,
        help_text=(
            "Chase-quality meter in [0, 1] (freeman 2026-09-26): accrues each "
            "tick from cop proximity + speed while an organic wanted is "
            "active. On evasion the criminal-score bonus is "
            "EVASION_MAX_BONUS × this meter instead of a flat 10%."
        ),
    )
    initial_heat = models.IntegerField(
        default=INITIAL_WANTED_LEVEL,
        help_text=(
            "Heat value this chase was issued at (stars × LEVEL_PER_STAR). "
            "Caps mid-chase running-heat regrowth; never re-priced by decay."
        ),
    )
    amount = models.BigIntegerField(
        default=0,
        help_text=(
            "Cumulative illicit delivery payment for this wanted record. "
            "Negative values indicate a wrongful wanted (innocent civilian)."
        ),
    )  # cumulative illicit delivery payment; negative = wrongful wanted
    created_at = models.DateTimeField(auto_now_add=True)
    expired_at = models.DateTimeField(null=True, blank=True)
    set_by = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wants_set",
        help_text="Police officer who set this wanted status.",
    )
    origin = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        help_text=(
            "What triggered this wanted: NULL = illicit cargo, "
            "'fugitive_passenger' = guild fugitive passenger, "
            "'event_race' = illegal-race event enforcement (Yuuka "
            "2026-09-27). Fugitive-origin records are exempt from the "
            "dormant amnesty — they persist through dormant ticks and "
            "resume normal decay once a cop is back on duty (Hamster "
            "2026-09-27). Event-race origin shares the dormant exemption "
            "(the race IS the enforcement, cops or not)."
        ),
    )
    mod_vehicles_allowed = models.BooleanField(
        default=False,
        help_text=(
            "When True, the wanted-tick modded-vehicle despawn pass skips "
            "this record (Yuuka 2026-09-27): the race enforcement must not "
            "despawn players' modded vehicles. Anchored to the "
            "event-race origin but kept as its own field so other "
            "future origins can opt in per record."
        ),
    )

    class Meta:
        verbose_name_plural = "wants"

    @override
    def __str__(self):
        return f"Wanted: {self.character.name} ({self.wanted_remaining}s remaining)"


@final
class PendingWanted(models.Model):
    """A wanted trigger currently inside its warning grace period.

    When an illicit delivery rolls a wanted trigger, the Wanted row is NOT
    created immediately: the criminal first gets a private popup warning and
    a ``WANTED_GRACE_SECONDS`` head start before the police learn anything
    (freeman 2026-09-20).  At ``apply_at`` the wanted status is applied
    (bounty + laundered announce + compass) by ``tick_wanted_countdown``.

    Between trigger and apply the criminal is NOT wanted — no stars, no
    compass, no portal/logout arrest.  Logging out during the window is
    treated as an arrest (``escalate_heat_on_logout``), and the pending row
    is dropped while the wanted system is dormant (zero effective cops).
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="pending_wanted_records"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    apply_at = models.DateTimeField()
    trigger_amount = models.BigIntegerField(
        default=0,
        help_text=(
            "Accumulated illicit delivery amount that fired the trigger "
            "(used for the laundered announce when the wanted applies)."
        ),
    )

    class Meta:
        verbose_name_plural = "pending wants"

    @override
    def __str__(self):
        return f"PendingWanted: {self.character.name} (applies at {self.apply_at})"


class PendingWalletPayout(models.Model):
    """A queued bank -> wallet transfer delivered at the player's next login.

    Used when a moderation/economy correction must move money out of a
    player's bank account while they are offline. Delivered by
    ``amc.pending_payout.deliver_pending_wallet_payouts`` in the login hook;
    two-phase (``booked_at`` ledger leg, then ``paid_at`` wallet transfer) so
    a failed transfer retries without double-withdrawing.
    """

    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="pending_wallet_payouts"
    )
    amount = models.PositiveBigIntegerField(
        help_text="Bank -> wallet amount in game currency."
    )
    reason = models.CharField(
        max_length=200,
        help_text="Short audit label shown in the ledger description.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    booked_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Set once the ledger withdrawal leg is booked.",
    )
    paid_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Set once the wallet transfer succeeded.",
    )

    class Meta:
        ordering = ["created_at"]

    @override
    def __str__(self):
        return (
            f"PendingWalletPayout: {self.player.unique_id} "
            f"{self.amount} ({'paid' if self.paid_at else 'pending'})"
        )


class FactionChoice(models.TextChoices):
    COP = "cop", "Cop"
    CRIMINAL = "criminal", "Criminal"


@final
class FactionMembership(models.Model):
    player = models.OneToOneField(
        Player, on_delete=models.CASCADE, related_name="faction_membership"
    )
    faction = models.CharField(max_length=10, choices=FactionChoice.choices)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_switched_at = models.DateTimeField(null=True, blank=True)

    @override
    def __str__(self):
        return f"{self.player} — {self.get_faction_display()}"

    @property
    def cooldown_remaining(self) -> timedelta:
        """Return remaining cooldown duration, or zero if cooldown has elapsed."""
        from django.conf import settings

        if self.last_switched_at is None:
            return timedelta(0)
        cooldown = timedelta(
            hours=getattr(settings, "FACTION_SWITCH_COOLDOWN_HOURS", 24)
        )
        elapsed = timezone.now() - self.last_switched_at
        remaining = cooldown - elapsed
        return max(remaining, timedelta(0))

    @property
    def can_switch(self) -> bool:
        return self.cooldown_remaining == timedelta(0)


@final
class PoliceSession(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="police_sessions"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["character", "ended_at"])]

    @override
    def __str__(self):
        status = "active" if self.ended_at is None else f"ended {self.ended_at}"
        return f"{self.character.name} — {status}"


@final
class RPSession(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="rp_sessions"
    )
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="NULL = active session. Set when the player toggles RP mode off.",
    )

    class Meta:
        indexes = [models.Index(fields=["character", "expires_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["character"],
                condition=Q(expires_at__isnull=True),
                name="unique_active_rp_session_per_character",
            )
        ]

    @override
    def __str__(self):
        status = (
            "active" if self.expires_at is None else f"ended {self.expires_at:%Y-%m-%d}"
        )
        return f"{self.character.name} — RP ({status})"

    @classmethod
    async def aget_active(cls, character):
        return await cls.objects.filter(
            character=character, expires_at__isnull=True
        ).afirst()


@final
class Team(models.Model):
    name = models.CharField(max_length=200)
    tag = models.CharField(max_length=6)
    description = models.TextField(blank=True)
    discord_thread_id = models.PositiveBigIntegerField(unique=True)
    owners = models.ManyToManyField(Player, related_name="teams_owned")
    logo = models.FileField(upload_to="team_logos", null=True, blank=True)
    bg_color = models.CharField(max_length=6, default="FFFFFF")
    text_color = models.CharField(max_length=6, default="000000")
    racing = models.BooleanField(default=True)

    players = models.ManyToManyField(
        Player, through="TeamMembership", related_name="teams"
    )

    @override
    def __str__(self):
        return f"[{self.tag}] {self.name}"


@final
class TeamMembership(models.Model):
    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="team_memberships"
    )
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, null=True, related_name="team_memberships"
    )
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    date_joined = models.DateTimeField(default=timezone.now)

    @final
    class Meta:
        # This constraint ensures that a player can only be a member
        # of a specific team once.
        unique_together = ("player", "team")

    @override
    def __str__(self):
        return f"{self.player.discord_name} in {self.team.name}"


@final
class FireDutySession(models.Model):
    """An on-duty stretch for the Fire Department ([AMC FD]) role.

    Free toggle (`/fireduty`) — no duration cap, no verification code. Salary
    rides the existing UBI tick (see `amc.ubi`), so the session only has to
    answer "is this character on duty right now?".
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="fire_duty_sessions"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["character", "ended_at"], name="fire_duty_char_idx")
        ]

    @override
    def __str__(self):
        status = "active" if self.ended_at is None else f"ended {self.ended_at}"
        return f"{self.character.name} — {status}"


@final
class FireIncident(models.Model):
    """One row per fire observed by the /fire/list poller.

    The game's Host Web API exposes fires but no payout and no history, so the
    poller keeps the timeline: when a fire first/last appeared, how big it got,
    who was on scene, and how it closed. A fire that disappears while nobody
    was ever near it closed by itself (expired); one that disappears after
    responders were tracked counts as extinguished and pays a flat reward.

    `fire_id` is a game-side unsigned 32-bit value (seen at 4,133,727,198), hence
    BigInteger rather than Integer. It is deliberately NOT unique: staging was
    observed serving four distinct fires all reporting the same id, so identity
    is (fire_id, nearby location) and enforced by the poller, not the schema.
    """

    fire_id = models.BigIntegerField(db_index=True)
    # Game coordinates, ~1 cm per unit (same convention as CharacterLocation).
    x = models.FloatField()
    y = models.FloatField()
    z = models.FloatField()
    peak_cells = models.PositiveIntegerField(default=0)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    # "extinguished" | "expired"
    closed_reason = models.CharField(max_length=16, blank=True, default="")
    reward_total = models.PositiveBigIntegerField(default=0)
    # Identity precedence: which signal minted this incident's AMC id (the pk).
    # "announcement" (spotting-announcement pair) outranks "poll" (/fire/list).
    first_source = models.CharField(max_length=16, default="poll")
    # Nearest place name and spotting time from the announcement, when seen.
    place = models.CharField(max_length=100, blank=True, default="")
    spotted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["closed_at"], name="fire_incident_closed_idx"),
        ]

    @override
    def __str__(self):
        return f"fire {self.fire_id} ({self.peak_cells} cells)"


@final
class FireIncidentResponder(models.Model):
    """A character observed inside an incident's radius while it was burning."""

    incident = models.ForeignKey(
        FireIncident, on_delete=models.CASCADE, related_name="responders"
    )
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="fire_incident_responses"
    )
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    rewarded = models.BooleanField(default=False)
    # Opted in with /respond (declares intent before spraying).
    declared = models.BooleanField(default=False)
    # Position-tracked at least once inside the fire's radius.
    observed = models.BooleanField(default=False)
    # The game itself listed this character in the fire's
    # `extinguishing_players` — the exact, unambiguous "they sprayed it"
    # signal. Presence can only ever prove someone was nearby.
    spray_reported = models.BooleanField(default=False)

    class Meta:
        unique_together = (("incident", "character"),)
        indexes = [
            models.Index(
                fields=["character", "rewarded"], name="fire_response_char_idx"
            )
        ]

    @override
    def __str__(self):
        return f"{self.character.name} @ fire {self.incident.fire_id}"


@final
class FireWeeklyResponse(models.Model):
    """Credited fire responses bucketed by game-local week.

    The separate 1-week counter behind the weekly top-3 payout: Character
    .fire_responses counts for life, this counts per week so the Monday award
    never mixes weeks. Rows are written when a fire closes; awarded_rank and
    awarded_amount record the payout so a retried cron cannot pay twice.
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="fire_weekly_responses"
    )
    # Monday of the game-local (Asia/Bangkok) week the responses fall in.
    week_start = models.DateField()
    responses = models.PositiveIntegerField(default=0)
    cells = models.PositiveBigIntegerField(default=0)
    awarded_rank = models.PositiveSmallIntegerField(null=True, blank=True)
    awarded_amount = models.PositiveBigIntegerField(default=0)

    class Meta:
        unique_together = (("character", "week_start"),)
        indexes = [
            models.Index(
                fields=["week_start", "-responses"], name="fire_weekly_board_idx"
            ),
        ]

    @override
    def __str__(self):
        return f"{self.character_id} week {self.week_start}: {self.responses} fires"


@final
class FirePlaceSample(models.Model):
    """A coordinate the game announced as ``Near <place>``.

    Seeded from historical spotting announcements and extended by every new
    one; the poller only sees coordinates, so this is the coordinate→place
    lookup behind the ``/fire`` board's ``Near <place>`` line. Coordinates are
    rounded to whole game units (~1 cm) so repeated announcements dedupe.
    """

    place = models.CharField(max_length=100)
    x = models.FloatField()
    y = models.FloatField()
    z = models.FloatField()

    class Meta:
        unique_together = (("place", "x", "y", "z"),)

    @override
    def __str__(self):
        return f"{self.place} ({self.x:.0f}, {self.y:.0f}, {self.z:.0f})"


@final
class RaceSetup(models.Model):
    config = models.JSONField(null=True, blank=True)
    hash = models.CharField(max_length=200, unique=True)
    name = models.CharField(max_length=200, null=True)
    lateral_spacing = models.IntegerField(
        default=600, help_text="Horizonal spacing between starting grid"
    )
    longitudinal_spacing = models.IntegerField(
        default=1000, help_text="Vertical spacing between starting grid"
    )
    initial_offset = models.IntegerField(
        default=1000, help_text="Gap between starting line and first row"
    )
    pole_side_right = models.BooleanField(
        default=True, help_text="If true, the first position is on the right side"
    )
    reverse_starting_direction = models.BooleanField(
        default=False,
        help_text="If true, the starting grid will be on the opposite side of the starting line",
    )

    @staticmethod
    def normalize_config(race_setup):
        """Recursively coerce integer leaves to float and quantize floats so
        that drift between serialization paths does not produce different
        hashes for the same setup.

        Two drift sources, both observed live:
        - int/float leaf drift (``0`` vs ``0.0``, ``10`` vs ``10.0``) between
          older stored rows and game re-emissions;
        - quaternion float64 noise: the game re-emits ``Rotation`` quaternions
          with run-to-run double-precision jitter (~1e-14, verified 2026-09-05:
          the same ``/setup_event`` route hashed to different rows with
          ``Rotation.W = 0.22719833571551`` vs ``0.22719833571552617``).
          Rounding every float to 6 decimals collapses that jitter while
          staying far below game physics precision.

        Bools are instances of int in Python and are preserved as-is.
        """
        if isinstance(race_setup, bool):
            return race_setup
        if isinstance(race_setup, int):
            return float(race_setup)
        if isinstance(race_setup, float):
            return round(race_setup, 6)
        if isinstance(race_setup, dict):
            return {
                key: RaceSetup.normalize_config(value)
                for key, value in race_setup.items()
            }
        if isinstance(race_setup, (list, tuple)):
            return [RaceSetup.normalize_config(value) for value in race_setup]
        return race_setup

    @staticmethod
    def calculate_hash(race_setup):
        normalized = RaceSetup.normalize_config(race_setup)
        hashes = DeepHash(normalized)
        return hashes[normalized]

    @override
    def __str__(self):
        try:
            if self.config is None:
                return "Unknown race setup (no config)"
            route_name = self.config["Route"]["RouteName"]
            num_laps = self.config["NumLaps"]
            return f"{route_name} ({num_laps} laps) - {self.hash[:8]}"
        except Exception:
            return "Unknown race setup"

    @property
    def route_name(self):
        if self.name is not None:
            return self.name
        if self.config is None:
            return None
        return self.config.get("Route", {}).get("RouteName")

    @property
    def num_laps(self):
        if self.config is None:
            return 0
        return self.config.get("NumLaps", 0)

    @property
    def vehicles(self):
        if self.config is None:
            return []
        return self.config.get("VehicleKeys", [])

    @property
    def engines(self):
        if self.config is None:
            return []
        return self.config.get("EngineKeys", [])

    @property
    def num_sections(self):
        return len(self.waypoints)

    @property
    def waypoints(self):
        if self.config is None:
            return []
        return self.config.get("Route", {}).get("Waypoints", [])


@final
class Championship(models.Model):
    name = models.CharField(max_length=200)
    discord_thread_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    description = models.TextField(blank=True)

    personal_prize_by_position = [
        4_800_000,
        2_400_000,
        1_440_000,
        960_000,
        720_000,
        480_000,
        360_000,
        300_000,
        300_000,
        240_000,
    ]
    team_prize_by_position = [
        2_700_000,
        1_500_000,
        900_000,
        600_000,
        300_000,
    ]

    @override
    def __str__(self):
        return self.name

    async def calculate_personal_prizes(self):
        personal_standings = ChampionshipPoint.objects.personal_standings(self.id)[
            : len(self.personal_prize_by_position)
        ]
        return [
            (
                await Character.objects.select_related("player").aget(
                    pk=standing["character_id"]
                ),
                self.personal_prize_by_position[i],
            )
            async for i, standing in a.builtins.enumerate(personal_standings)
        ]

    async def calculate_team_prizes(self):
        team_standings = ChampionshipPoint.objects.team_standings(self.id)[
            : len(self.team_prize_by_position)
        ]

        async def calculate_team_member_prizes(standing, total_team_prize):
            total_participations = await ChampionshipPoint.objects.filter(
                championship=self, team__id=standing["team__id"]
            ).acount()
            member_contributions = (
                ChampionshipPoint.objects.filter(
                    championship=self, team__id=standing["team__id"]
                )
                .values("participant__character")
                .annotate(
                    points=Count("id"), character_id=F("participant__character__id")
                )
            )
            return [
                (
                    await Character.objects.select_related("player").aget(
                        pk=member_contribution["character_id"]
                    ),
                    total_team_prize
                    * member_contribution["points"]
                    / total_participations,
                )
                async for member_contribution in member_contributions
            ]

        return [
            character_prize
            async for i, standing in a.builtins.enumerate(team_standings)
            for character_prize in await calculate_team_member_prizes(
                standing, self.team_prize_by_position[i]
            )
        ]


class ScheduledEventQuerySet(models.QuerySet):
    def filter_active_at(self, timestamp):
        return self.filter(
            start_time__lte=timestamp,
            end_time__gte=timestamp,
        )


@final
class ScheduledEventManager(models.Manager.from_queryset(ScheduledEventQuerySet)):  # type: ignore[misc]
    pass


def _default_underground_vehicle_types() -> list[str]:
    """Empty = no vehicle-type restriction (Yuuka 2026-12-08).

    Modded vehicles carry no ``vehicle_type`` in their data table, so a
    default whitelist DQ'd them as unverifiable.  An empty list means every
    vehicle type is allowed and skips the vehicle-type check entirely.
    """
    return []


@final
class TTClass(models.Model):
    """A time-trial power tier (Yuuka 2026-09-24).

    Engine parts are regulated to ``max_hp`` (+ :data:`amc.tt_rules.HP_BUFFER`
    tolerance); tires must be vanilla. Auto-posted TT events pick a random
    class per posted event; manual events may pin one via
    ``ScheduledEvent.tt_class``.
    """

    name = models.CharField(max_length=60, unique=True)
    max_hp = models.PositiveIntegerField()
    allowed_vehicle_types = ArrayField(
        models.CharField(max_length=32),
        default=_default_underground_vehicle_types,
        blank=True,
        help_text=(
            "Vehicle types allowed in races of this class. Values are gamedata "
            "vehicle_type strings (Small, Pickup, Truck, SemiTractor, "
            "SemiTrailer, Bus, SmallTrailer, Bike, Kart, HeavyMachinery, "
            "Racecar, Motorhome). Empty = no restriction (every vehicle type "
            "allowed). When set, fail-closed: an unmapped vehicle type is a "
            "violation."
        ),
    )

    class Meta:
        ordering = ["max_hp"]

    @override
    def __str__(self):
        return f"{self.name} ({self.max_hp}hp)"

    @classmethod
    def get_or_create_for_hp(cls, hp: int) -> "TTClass":
        """The class carrying exactly *hp* — any name — else create ``IR-<hp>``.

        Lookup keys on ``max_hp`` FIRST so one value always maps to one rule
        set (rows are unique by ``name``, not ``max_hp``; two rows with the
        same ``max_hp`` would make the ``_parse_tt_class_tag`` IR lookup
        ambiguous about allowed vehicle types). Never deletes or renames the
        seeded ladder rows — historical FKs reference them.
        """
        hp = int(hp)
        existing = cls.objects.filter(max_hp=hp).first()
        if existing is not None:
            return existing
        return cls.objects.get_or_create(name=f"IR-{hp}", defaults={"max_hp": hp})[0]

    @classmethod
    async def aget_or_create_for_hp(cls, hp: int) -> "TTClass":
        """Async variant of :meth:`get_or_create_for_hp` (worker paths)."""
        hp = int(hp)
        existing = await cls.objects.filter(max_hp=hp).afirst()
        if existing is not None:
            return existing
        return (await cls.objects.aget_or_create(name=f"IR-{hp}", defaults={"max_hp": hp}))[0]


class ScheduledEvent(models.Model):
    name = models.CharField(max_length=200)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True, blank=True)
    discord_event_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    discord_thread_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    discord_message_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    race_setup = models.ForeignKey(
        RaceSetup, on_delete=models.SET_NULL, null=True, related_name="scheduled_events"
    )
    championship = models.ForeignKey(
        Championship,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scheduled_events",
    )
    players = models.ManyToManyField(
        Player, through="ScheduledEventPlayer", related_name="scheduled_events"
    )
    description = models.TextField(blank=True)
    description_in_game = models.TextField(
        blank=True,
        help_text="This will be shown when players use /events. Defaults to description",
    )
    time_trial = models.BooleanField(default=False)
    tt_class = models.ForeignKey(
        TTClass,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scheduled_events",
        verbose_name="HP class",
        help_text="Optional pinned TT power class; auto-posted events override per instance",
    )
    allowed_vehicle_types = ArrayField(
        models.CharField(max_length=32),
        null=True,
        blank=True,
        default=_default_underground_vehicle_types,
        help_text=(
            "Allowed vehicle types. Empty = no restriction (every vehicle "
            "type allowed, including modded vehicles with no vehicle_type); "
            "otherwise this list overrides the pinned HP class's list."
        ),
    )
    is_rotation_instance = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "True = SE row mirrored from an auto-posted event instance "
            "(never a rotation candidate); False = hand-made template."
        ),
    )
    staggered_start_delay = models.PositiveIntegerField(
        default=0,
        help_text="Delay between staggered start, in seconds. This can be overridden in the game",
    )
    objects: ClassVar[ScheduledEventManager] = ScheduledEventManager()

    @classmethod
    async def aget_upcoming(cls, within_days=3, limit=3):
        """Race events starting within *within_days* (plus any running now).

        Drives the login popup countdown, so it is deliberately narrow:

        - **Time trials are excluded** — the popup is about races people can
          enter; a TT event has no grid to show up for.
        - **One row per window.** Event creation leaves a second row for the
          same start/end (one carries ``race_setup``, the other the Discord
          event). The popup keeps the race-setup row and drops the twin
          instead of printing the same race twice.
        - Rows with ``end_time = NULL`` are instantaneous: they qualify while
          upcoming and drop out the moment their start passes, so a windowless
          row can never sit in the popup as "happening now" forever.
        """
        now = timezone.now()
        horizon = now + timedelta(days=within_days)
        qs = (
            cls.objects.filter(
                Q(start_time__gte=now, start_time__lte=horizon)
                | Q(end_time__gte=now)
            )
            .filter(time_trial=False)
            .order_by("start_time", "id")
        )

        # Over-fetch so dropping twins cannot starve the limit.
        by_window: dict = {}
        async for event in qs[: limit * 5]:
            key = (event.start_time, event.end_time)
            kept = by_window.get(key)
            if kept is None or (kept.race_setup_id is None and event.race_setup_id):
                by_window[key] = event

        events = sorted(by_window.values(), key=lambda event: event.start_time)
        return events[:limit]

    @override
    def __str__(self):
        return self.name


@final
class ScheduledEventPlayer(models.Model):
    player = models.ForeignKey(Player, on_delete=models.CASCADE)
    scheduled_event = models.ForeignKey(ScheduledEvent, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["player", "scheduled_event"],
                name="unique_player_scheduled_event",
            )
        ]


@final
class GameEvent(models.Model):
    name = models.CharField(max_length=200)
    guid = models.CharField(max_length=32, db_index=True, editable=False)
    start_time = models.DateTimeField(editable=False, auto_now_add=True)
    last_updated = models.DateTimeField(editable=False, auto_now=True)
    scheduled_event = models.ForeignKey(
        ScheduledEvent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="game_events",
    )
    race_setup = models.ForeignKey(
        RaceSetup, on_delete=models.SET_NULL, null=True, related_name="game_events"
    )
    state = models.IntegerField()
    auto_created = models.BooleanField(default=False)
    tt_class = models.ForeignKey(
        TTClass,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="game_events",
        verbose_name="HP class",
        help_text="TT power class for this event instance (parsed from the [TT-…] name tag)",
    )
    RACE_LEGALITY_CHOICES = (("legal", "Legal"), ("illegal", "Illegal"))
    race_legality = models.CharField(
        max_length=7,
        choices=RACE_LEGALITY_CHOICES,
        default="legal",
        help_text="Illegal races get start-line DQ, the 60s announcement and the star Wanted. Defaults to legal — only events explicitly classed illegal (e.g. stamped with a TT class by the auto-poster) are enforced.",
    )
    discord_message_id = models.PositiveBigIntegerField(null=True)
    owner = models.ForeignKey(Character, models.SET_NULL, null=True, blank=True)
    rewards_paid = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "True once the underground rotation-end payout settled this event "
            "(idempotency marker for the Blood Money/Respect payout)."
        ),
    )

    characters = models.ManyToManyField(
        Character, through="GameEventCharacter", related_name="game_events"
    )

    @override
    def __str__(self):
        return self.name


class ParticipantQuerySet(models.QuerySet):
    def filter_best_time_per_player(self):
        return (
            self.annotate(
                attempts_count=Window(
                    expression=Count("id", filter=Q(finished=True)),
                    partition_by=[F("character")],
                )
            )
            .alias(
                p_rank=Window(
                    expression=RowNumber(),
                    partition_by=[F("character")],
                    order_by=[
                        F("disqualified").asc(),
                        F("finished").desc(),
                        F("net_time").asc(),
                    ],
                ),
            )
            .filter(p_rank=1)
        )

    def filter_by_scheduled_event(self, scheduled_event):
        if scheduled_event.time_trial:
            criteria = Q(
                Q(game_event__scheduled_event=scheduled_event)
                | Q(game_event__race_setup=scheduled_event.race_setup),
                game_event__start_time__gte=scheduled_event.start_time,
                game_event__start_time__lte=scheduled_event.end_time,
            )
        else:
            criteria = Q(game_event__scheduled_event=scheduled_event)
        return self.filter(criteria)

    def filter_by_track(self, track):
        return self.filter(game_event__race_setup=track)

    def results_for_scheduled_event(self, scheduled_event):
        return (
            self.select_related(
                "character",
                "character__player",
                "championship_point",
                "championship_point__team",
            )
            .filter_by_scheduled_event(scheduled_event)
            .filter_best_time_per_player()
            .order_by(
                "disqualified",
                "wrong_engine",
                "wrong_vehicle",
                "-finished",
                "laps",
                "section_index",
                "net_time",
            )
        )

    def results_for_track(self, track):
        return (
            self.select_related(
                "character",
                "character__player",
                "championship_point",
                "championship_point__team",
            )
            .filter(finished=True, disqualified=False)
            .filter_by_track(track)
            .filter_best_time_per_player()
            .order_by(
                "disqualified",
                "wrong_engine",
                "wrong_vehicle",
                "-finished",
                "laps",
                "section_index",
                "net_time",
            )
        )


@final
class ParticipantManager(models.Manager.from_queryset(ParticipantQuerySet)):  # type: ignore[misc]
    pass


@final
class GameEventCharacter(models.Model):
    character = models.ForeignKey(Character, on_delete=models.CASCADE)
    game_event = models.ForeignKey(
        GameEvent, on_delete=models.CASCADE, related_name="participants"
    )
    rank = models.IntegerField()  # raw game value
    laps = models.IntegerField(default=0)
    section_index = models.IntegerField(default=-1)
    first_section_total_time_seconds = models.FloatField(null=True, blank=True)
    last_section_total_time_seconds = models.FloatField(null=True, blank=True)
    penalty_seconds = models.FloatField(default=0)
    net_time = models.GeneratedField(
        expression=F("last_section_total_time_seconds")
        - F("first_section_total_time_seconds")
        + F("penalty_seconds"),
        output_field=models.FloatField(null=True, blank=True),
        db_persist=True,
    )
    best_lap_time = models.FloatField(null=True, blank=True)
    lap_times = ArrayField(  # raw game value
        models.FloatField(),
        default=list,
        null=True,
        blank=True,
    )
    wrong_engine = models.BooleanField(default=False)
    wrong_vehicle = models.BooleanField(default=False)
    disqualified = models.BooleanField(default=False)
    finished = models.BooleanField(default=False)
    objects: ClassVar[ParticipantManager] = ParticipantManager()

    class Meta:
        ordering = ["disqualified", "-finished", "-laps", "-section_index", "net_time"]
        constraints = [
            models.UniqueConstraint(
                fields=["character", "game_event"], name="unique_character_game_event"
            )
        ]


class ChampionshipPointQuerySet(models.QuerySet):
    def personal_standings(request, championship_id):
        return (
            ChampionshipPoint.objects.filter(
                championship=championship_id,
            )
            .values("participant__character")
            .annotate(
                total_points=Sum("points"),
                player_id=F("participant__character__player__unique_id"),
                character_id=F("participant__character__id"),
                character_name=F("participant__character__name"),
            )
            .order_by("-total_points")
        )

    def team_standings(request, championship_id):
        top_results_subquery = (
            ChampionshipPoint.objects.select_related("team")
            .filter(
                championship=championship_id,
                team__isnull=False,
            )
            .annotate(
                team_pos=Window(
                    expression=RowNumber(),
                    partition_by=[
                        F("team"),
                        F("participant__game_event__scheduled_event"),
                    ],
                    order_by=[F("points").desc()],
                )
            )
            .filter(team_pos__lte=2)
        )
        return (
            ChampionshipPoint.objects.filter(pk__in=top_results_subquery.values("pk"))
            .values("team__id", "team__tag", "team__name")
            .annotate(total_points=Sum("points"))
            .order_by("-total_points")
        )


@final
class ChampionshipPointManager(models.Manager.from_queryset(ChampionshipPointQuerySet)):  # type: ignore[misc]
    pass


@final
class ChampionshipPoint(models.Model):
    championship = models.ForeignKey(Championship, models.SET_NULL, null=True)
    participant = models.OneToOneField(
        GameEventCharacter, models.CASCADE, related_name="championship_point"
    )
    team = models.ForeignKey(Team, models.SET_NULL, null=True, blank=True)
    points = models.PositiveIntegerField(default=0, blank=True)
    prize = models.PositiveIntegerField(default=0, blank=True)

    objects: ClassVar[ChampionshipPointManager] = ChampionshipPointManager()

    event_prize_by_position = [
        900000,
        540000,
        360000,
        300000,
        240000,
        180000,
        150000,
        120000,
        105000,
        105000,
    ]
    time_trial_prize_by_position = [
        300000,
        180000,
        120000,
        100000,
        80000,
        60000,
        50000,
        40000,
        35000,
        35000,
    ]
    event_points_by_position = [25, 20, 16, 13, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1]
    time_trial_points_by_position = [10, 8, 6, 5, 4, 3, 2, 1]

    @classmethod
    def get_event_points_for_position(self, position: int, time_trial: bool = False):
        try:
            if time_trial:
                return self.time_trial_points_by_position[position]
            return self.event_points_by_position[position]
        except IndexError:
            return 0

    @classmethod
    def get_time_trial_points_for_position(self, position: int):
        try:
            return self.time_trial_points_by_position[position]
        except IndexError:
            return 0

    @classmethod
    def get_event_prize_for_position(
        self, position: int, time_trial: bool = False, base_pay=50_000
    ):
        try:
            if time_trial:
                return self.time_trial_prize_by_position[position] + base_pay
            return self.event_prize_by_position[position] + base_pay
        except IndexError:
            return base_pay


class LapSectionTimeQuerySet(models.QuerySet):
    def annotate_net_time(self):
        return self.annotate(
            net_time=F("total_time_seconds")
            - F("game_event_character__first_section_total_time_seconds")
        )

    def annotate_deltas(self):
        return self.annotate(
            section_duration=Window(
                expression=Lead("total_time_seconds"),
                partition_by=[F("game_event_character")],
                order_by=[F("lap").asc(), F("section_index").asc()],
            ),
        )


@final
class LapSectionTimeManager(models.Manager.from_queryset(LapSectionTimeQuerySet)):  # type: ignore[misc]
    pass


@final
class LapSectionTime(models.Model):
    game_event_character = models.ForeignKey(
        GameEventCharacter, on_delete=models.CASCADE, related_name="lap_section_times"
    )
    section_index = models.IntegerField()
    lap = models.IntegerField()
    rank = models.IntegerField()
    total_time_seconds = models.FloatField()
    objects: ClassVar[LapSectionTimeManager] = LapSectionTimeManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["game_event_character", "section_index", "lap"],
                name="unique_event_lap_section_time",
            )
        ]


@final
class Vehicle(models.Model):
    id = models.PositiveBigIntegerField(primary_key=True)
    name = models.CharField(max_length=200)

    @override
    def __str__(self):
        return f"{self.name} ({self.id})"


@final
class Company(models.Model):
    name = models.CharField(max_length=200)
    description = models.CharField(max_length=250, blank=True)
    owner = models.ForeignKey(Character, on_delete=models.CASCADE)
    is_corp = models.BooleanField()
    first_seen_at = models.DateTimeField(blank=True)
    money = models.IntegerField(null=True, blank=True)
    guid = models.CharField(max_length=32, null=True, blank=True)
    has_tp_permission = models.BooleanField(default=False)

    class Meta:
        verbose_name = _("Company")
        verbose_name_plural = _("Companies")

    @override
    def __str__(self):
        return f"{self.name} ({self.id})"


@final
class ServerLog(models.Model):
    timestamp = models.DateTimeField()
    log_path = models.CharField(max_length=500, null=True)
    hostname = models.CharField(max_length=100, default="asean-mt-server")
    tag = models.CharField(max_length=100, default="mt-server")
    text = models.TextField()
    event_processed = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["timestamp", "text"], name="unique_event_log_entry"
            )
        ]
        indexes = [
            GinIndex(
                SearchVector("text", config="english"),
                name="log_text_search_idx",
            )
        ]


@final
class BotInvocationLog(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="bot_invocation_logs"
    )
    timestamp = models.DateTimeField()
    prompt = models.TextField()


@final
class SongRequestLog(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="song_request_logs"
    )
    timestamp = models.DateTimeField()
    song = models.TextField()


@final
class ExclusiveProgressionBreak(models.Model):
    """Audit row for a broken exclusive-progression flag.

    Created when an armed character's login snapshot shows a level above what
    the player's own observed sessions on this server left behind.  The journald
    warning is ephemeral; this row is the durable who/when/old→new record and
    the paper trail an admin consults before re-arming via /exclusive_unbreak.
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="progression_breaks"
    )
    level_field = models.CharField(max_length=30)
    stored_level = models.PositiveIntegerField(null=True)
    seen_level = models.PositiveIntegerField()
    detected_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "exclusive progression break"
        verbose_name_plural = "exclusive progression breaks"

    def __str__(self):
        return (
            f"{self.character.name}: {self.level_field} "
            f"{self.stored_level} → {self.seen_level}"
        )


@final
class PlayerStatusLog(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="status_logs"
    )
    host = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text=(
            "Game-server host that emitted the login event. Used so a restart "
            "on one host closes only its own sessions. Empty for legacy rows "
            "written before the column existed."
        ),
    )
    timespan = DateTimeRangeField()
    duration = models.GeneratedField(
        expression=F("timespan__endswith") - F("timespan__startswith"),
        output_field=models.DurationField(),
        db_persist=True,
    )
    original_log = models.ForeignKey(ServerLog, on_delete=models.CASCADE, null=True)

    @property
    def login_time(self):
        return self.timespan.lower

    @property
    def logout_time(self):
        return self.timespan.upper

    class Meta:
        ordering = ["-timespan__startswith"]


@final
class PlayerChatLog(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="chat_logs"
    )
    timestamp = models.DateTimeField()
    text = models.TextField()
    # Game chat channel: 0 = normal (public) chat; non-zero values are the
    # Company/Proximity channels the mod uses when redirecting muted players.
    # Dashboard chat exposes ONLY category 0 so private channels never leak.
    category = models.SmallIntegerField(default=0, db_index=True)

    class Meta:
        indexes = [
            GinIndex(
                SearchVector("text", config="english"),
                name="chat_text_search_idx",
            )
        ]


@final
class ChatTranslation(models.Model):
    """Cached machine translation, keyed by the source text hash.

    Chat is translated on demand for the dashboard (viewer's language) and for
    the live SSE feed. Keying on the hash instead of a PlayerChatLog FK lets the
    live path cache a translation before/without a row lookup, and identical
    messages share one translation.
    """

    source_hash = models.CharField(max_length=64, db_index=True)
    source_language = models.CharField(max_length=16, blank=True)
    language = models.CharField(max_length=16)
    text = models.TextField()
    model = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_hash", "language"],
                name="chat_translation_unique_source_lang",
            )
        ]


@final
class DiscordChatMessage(models.Model):
    """Public message originating in one of Discord's translation channels."""

    discord_message_id = models.BigIntegerField(unique=True)
    channel_id = models.BigIntegerField(db_index=True)
    source_language = models.CharField(max_length=16, blank=True, default="")
    author_name = models.CharField(max_length=128)
    discord_user_id = models.BigIntegerField(null=True, blank=True)
    text = models.TextField()
    timestamp = models.DateTimeField(db_index=True)


@final
class PlayerRestockDepotLog(models.Model):
    timestamp = models.DateTimeField()
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="restock_depot_logs"
    )
    depot_name = models.CharField(max_length=200)


@final
class PlayerVehicleLog(models.Model):
    class Action(models.TextChoices):
        ENTERED = "EN", _("Entered")
        EXITED = "EX", _("Exited")
        BOUGHT = "BO", _("Bought")
        SOLD = "SO", _("Sold")

    timestamp = models.DateTimeField()
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="vehicle_logs"
    )
    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, null=True)
    vehicle_game_id = models.PositiveBigIntegerField(null=True, db_index=True)
    vehicle_name = models.CharField(max_length=100, null=True)
    action = models.CharField(max_length=2, choices=Action)

    @classmethod
    def action_for_event(cls, event: PlayerVehicleLogEvent):
        match event:
            case PlayerEnteredVehicleLogEvent():
                return cls.Action.ENTERED
            case PlayerExitedVehicleLogEvent():
                return cls.Action.EXITED
            case PlayerBoughtVehicleLogEvent():
                return cls.Action.BOUGHT
            case PlayerSoldVehicleLogEvent():
                return cls.Action.SOLD
            case _:
                raise ValueError("Unknown vehicle log event")

    class Meta:
        ordering = ["-timestamp"]
        constraints = [
            models.UniqueConstraint(
                fields=["timestamp", "character", "vehicle", "action"],
                name="unique_vehicle_log_entry",
            )
        ]


@final
class CharacterLocationManager(models.Manager):
    def filter_character_activity(self, character, start_time, end_time):
        return self.filter(
            character=character, timestamp__gte=start_time, timestamp__lt=end_time
        ).annotate(
            prev_location=Window(
                expression=Lag("location"),
                partition_by=[F("character")],
                order_by=[F("timestamp").asc()],
            )
        )

    def filter_characters_activity(self, characters, start_time, end_time):
        """Batch version: fetch location rows for multiple characters in one query."""
        return (
            self.filter(
                character__in=characters,
                timestamp__gte=start_time,
                timestamp__lt=end_time,
            )
            .annotate(
                prev_location=Window(
                    expression=Lag("location"),
                    partition_by=[F("character")],
                    order_by=[F("timestamp").asc()],
                )
            )
            .order_by("character_id", "timestamp")
        )


@final
class CharacterLocation(models.Model):
    timestamp = models.DateTimeField(db_index=True, auto_now_add=True)
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="locations"
    )
    location = models.PointField(srid=0, dim=3)
    vehicle_key = models.CharField(max_length=100, null=True, choices=VehicleKey)
    yaw = models.FloatField(null=True, blank=True)
    speed = models.FloatField(null=True, blank=True)
    velocity_x = models.FloatField(null=True, blank=True)
    velocity_y = models.FloatField(null=True, blank=True)
    velocity_z = models.FloatField(null=True, blank=True)
    rpm = models.FloatField(null=True, blank=True)
    gear = models.SmallIntegerField(null=True, blank=True)
    objects: ClassVar[CharacterLocationManager] = CharacterLocationManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["timestamp", "character"], name="unique_character_location"
            )
        ]
        indexes = [
            models.Index(
                fields=["character", "-timestamp"], name="charloc_char_ts_idx"
            ),
        ]

    @classmethod
    async def get_character_activity(
        self,
        character,
        start_time,
        end_time,
        afk_treshold=1000,
        teleport_treshold=10000,
    ):
        qs = self.objects.filter_character_activity(character, start_time, end_time)
        if not await qs.aexists():
            return (False, False)

        total_dis = 0
        async for cl in qs:
            if cl.prev_location is None:
                continue
            dis = cl.prev_location.distance(cl.location)
            if dis > teleport_treshold:
                continue
            total_dis += dis
            if total_dis > afk_treshold:
                return (True, True)
        return (True, False)

    @classmethod
    async def batch_get_character_activity(
        cls,
        characters,
        start_time,
        end_time,
        afk_threshold=1000,
        teleport_threshold=10000,
    ):
        """
        Batch activity check for multiple characters in a single query.
        Returns dict[character_id, (is_online, is_active)].
        """
        qs = cls.objects.filter_characters_activity(characters, start_time, end_time)

        # Accumulate distance per character
        totals: dict[int, float] = {}
        result: dict[int, tuple[bool, bool]] = {}

        # Mark all queried characters as offline by default
        for c in characters:
            result[c.id] = (False, False)

        async for cl in qs:
            char_id = cl.character_id
            if char_id not in totals:
                totals[char_id] = 0.0
                result[char_id] = (True, False)  # online but not yet proven active

            if cl.prev_location is None:
                continue

            dis = cl.prev_location.distance(cl.location)
            if dis > teleport_threshold:
                continue

            totals[char_id] += dis
            if totals[char_id] > afk_threshold:
                result[char_id] = (True, True)

        return result


@final
class PlayerMailMessage(models.Model):
    from_player = models.ForeignKey(
        Player, models.CASCADE, related_name="outbox_messages", null=True, blank=True
    )
    to_player = models.ForeignKey(Player, models.CASCADE, related_name="inbox_messages")
    content = models.TextField()
    sent_at = models.DateTimeField(editable=False, auto_now_add=True)
    received_at = models.DateTimeField(editable=False, null=True, blank=True)


@final
class DeliveryPoint(models.Model):
    guid = models.CharField(max_length=200, primary_key=True)
    name = models.CharField(max_length=200)
    type = models.CharField(max_length=200, blank=True, default="")
    coord = models.PointField(srid=3857, dim=3)
    data = models.JSONField(null=True, blank=True)
    last_updated = models.DateTimeField(editable=False, auto_now=True, null=True)
    removed = models.BooleanField(default=False)

    class TradeRole(models.TextChoices):
        NONE = "NONE", "None"
        IMPORT = "IM", "Import"
        EXPORT = "EX", "Export"
        BOTH = "BO", "Both"

    trade_role = models.CharField(
        max_length=4,
        choices=TradeRole,
        default=TradeRole.NONE,
        db_index=True,
        help_text="Game trade role of this point; seeded from the client pak by migration 0276.",
    )

    def __str__(self):
        return f"{self.name} ({self.type})"

    class Meta:
        ordering = ["name"]


class DeliveryPointStorageQuerySet(models.QuerySet):
    def annotate_default_capacity(self):
        return self.annotate(
            capacity_normalized=Case(
                When(capacity__isnull=False, then=F("capacity")),
                default=Subquery(
                    DeliveryPointStorage.objects.filter(
                        delivery_point=OuterRef("delivery_point"),
                        cargo=OuterRef("cargo__type"),
                        kind=OuterRef("kind"),
                    ).values("capacity")
                ),
            )
        )


@final
class DeliveryPointStorageManager(
    models.Manager.from_queryset(
        DeliveryPointStorageQuerySet
    )  # pyrefly: ignore [invalid-inheritance]
):  # type: ignore[misc]
    pass


class DeliveryPointStorage(models.Model):
    class Kind(models.TextChoices):
        INPUT = "IN", "Input"
        OUTPUT = "OU", "Output"

    delivery_point = models.ForeignKey(
        DeliveryPoint, models.CASCADE, related_name="storages"
    )
    kind = models.CharField(max_length=2, choices=Kind)
    cargo_key = models.CharField(max_length=200, db_index=True, choices=CargoKey)
    cargo = models.ForeignKey(
        "Cargo", models.CASCADE, related_name="storages", null=True
    )
    amount = models.PositiveIntegerField()
    capacity = models.PositiveIntegerField(null=True, blank=True)
    objects: ClassVar[DeliveryPointStorageManager] = DeliveryPointStorageManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["delivery_point", "kind", "cargo_key"],
                name="unique_delivery_point_storage",
            ),
        ]


@final
class CharacterAFKReminder(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="afk_reminders"
    )
    destination = models.PointField(srid=0, dim=3)
    created_at = models.DateTimeField(editable=False, auto_now_add=True)


@final
class House(models.Model):
    """Game DataTable row for a housing plot. Populated from PAK extraction."""

    key = models.CharField(
        max_length=100,
        unique=True,
        help_text="DataTable RowName (e.g. GimNyungBeach_01)",
    )
    cost = models.PositiveIntegerField(
        help_text="Base house cost from FMTHouseRow.Cost",
    )

    class Meta:
        ordering = ["key"]

    def __str__(self):
        return f"{self.key} (₱{self.cost:,})"


@final
class HousingLicense(models.Model):
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="housing_licenses"
    )
    house_key = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="House GUID — null means applies to all houses",
    )
    rebate_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=100,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Rebate percentage (0–100)",
    )
    note = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(rebate_pct__gte=0) & Q(rebate_pct__lte=100),
                name="housing_license_rebate_pct_between_0_100",
            )
        ]

    def __str__(self):
        target = self.house_key or "all houses"
        return f"{self.character.name} — {self.rebate_pct}% — {target}"


@final
class Delivery(models.Model):
    timestamp = models.DateTimeField()
    character = models.ForeignKey(
        Character, on_delete=models.SET_NULL, null=True, related_name="deliveries"
    )
    cargo_key = models.CharField(max_length=200, db_index=True, choices=CargoKey)
    quantity = models.PositiveIntegerField()
    payment = models.PositiveBigIntegerField()
    subsidy = models.PositiveBigIntegerField(default=0)
    rp_mode = models.BooleanField(default=False)
    sender_point = models.ForeignKey(
        "DeliveryPoint",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_deliveries_out",
    )
    destination_point = models.ForeignKey(
        "DeliveryPoint",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="batch_deliveries_in",
    )
    job = models.ForeignKey(
        "DeliveryJob", models.SET_NULL, null=True, blank=True, related_name="deliveries"
    )


@final
class ServerCargoArrivedLog(models.Model):
    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="delivered_cargos"
    )
    character = models.ForeignKey(
        Character, on_delete=models.SET_NULL, null=True, related_name="delivered_cargos"
    )
    cargo_key = models.CharField(max_length=200, db_index=True, choices=CargoKey)
    payment = models.PositiveBigIntegerField()
    weight = models.FloatField(null=True, blank=True)
    damage = models.FloatField(null=True, blank=True)
    # Game-side delivery job id (Net_DeliveryId), kept as payload provenance:
    # a multi-unit delivery emits N webhook cargo entries that all share ONE
    # id and the per-unit payment (N rows = N delivered units — verified
    # against the live board, FEMBOY 38-unit SunflowerSeed delivery). Any
    # future duplicate-suppression needs per-delivery provenance, not this
    # column alone. Null for non-job deliveries (DeliveryId 0/absent).
    delivery_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    sender_point = models.ForeignKey(
        "DeliveryPoint",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="deliveries_out",
    )
    destination_point = models.ForeignKey(
        "DeliveryPoint",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="deliveries_in",
    )
    data = models.JSONField(null=True, blank=True)
    guild_session = models.ForeignKey(
        "GuildSession",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="cargo_logs",
    )


@final
class DeliveryQuoteCache(models.Model):
    """Last-known registration for an in-flight delivery, per character.

    Rewritten every telemetry tick from the online players' vehicle cargo
    payload.  Exists for one case: the game resets ``Net_DeliveryId`` to 0
    when a player disconnects and reconnects mid-haul, so the arriving row
    can no longer be matched to its live snapshot and would be judged by
    (stale) route history instead of the game's own computed payment.
    Matching an unregistered arrival against this cache recovers the real
    ``BaseValue``; cargo picked up in single-player never has a row here, so
    it still falls through to history (2026-10-23).
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="delivery_quote_cache"
    )
    delivery_id = models.BigIntegerField()
    cargo_key = models.CharField(max_length=200, db_index=True)
    weight = models.FloatField(null=True, blank=True)
    vehicle = models.CharField(max_length=200, null=True, blank=True)
    base_value = models.FloatField(null=True, blank=True)
    sender_x = models.FloatField(null=True, blank=True)
    sender_y = models.FloatField(null=True, blank=True)
    sender_z = models.FloatField(null=True, blank=True)
    dest_x = models.FloatField(null=True, blank=True)
    dest_y = models.FloatField(null=True, blank=True)
    dest_z = models.FloatField(null=True, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)

    class Meta:
        unique_together = [("character", "delivery_id", "cargo_key", "weight")]
        indexes = [
            models.Index(fields=["character", "last_seen"]),
            models.Index(fields=["cargo_key", "last_seen"]),
        ]


@final
class ServerSignContractLog(models.Model):
    timestamp = models.DateTimeField()
    guid = models.CharField(max_length=32, db_index=True, editable=False, null=True)
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="contracts_signed"
    )
    cargo_key = models.CharField(max_length=200, db_index=True)
    amount = models.FloatField()
    finished_amount = models.FloatField(default=0)
    cost = models.PositiveIntegerField()
    payment = models.PositiveIntegerField()
    delivered = models.BooleanField(default=False)
    data = models.JSONField(null=True, blank=True)


@final
class ServerPassengerArrivedLog(models.Model):
    class PassengerType(models.IntegerChoices):
        Unknown = (0,)
        Hitchhiker = (1,)
        Taxi = (2,)
        Ambulance = (3,)
        Bus = (4,)

    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        related_name="passengers_delivered",
    )
    passenger_type = models.IntegerField(db_index=True, choices=PassengerType)
    distance = models.FloatField()
    payment = models.PositiveIntegerField()
    arrived = models.BooleanField(default=True)
    comfort = models.BooleanField(null=True)
    urgent = models.BooleanField(null=True)
    limo = models.BooleanField(null=True)
    offroad = models.BooleanField(null=True)
    comfort_rating = models.IntegerField(null=True)
    urgent_rating = models.IntegerField(null=True)
    data = models.JSONField(null=True, blank=True)
    guild_session = models.ForeignKey(
        "GuildSession",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="passenger_logs",
    )


@final
class ServerTowRequestArrivedLog(models.Model):
    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        related_name="tow_requests_delivered",
    )
    payment = models.PositiveIntegerField()
    data = models.JSONField(null=True, blank=True)


@final
class PolicePatrolLog(models.Model):
    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="police_patrols"
    )
    patrol_point_id = models.IntegerField()
    base_payment = models.IntegerField(default=0)
    area_bonus_payment = models.IntegerField(default=0)
    data = models.JSONField(null=True, blank=True)


@final
class PolicePenaltyLog(models.Model):
    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="police_penalties"
    )
    warning_only = models.BooleanField()
    data = models.JSONField(null=True, blank=True)


@final
class PoliceShiftLog(models.Model):
    class Action(models.TextChoices):
        START = "START", "Started Shift"
        END = "END", "Ended Shift"

    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="police_shifts"
    )
    action = models.CharField(max_length=5, choices=Action)
    data = models.JSONField(null=True, blank=True)


@final
class PoliceResponse(models.Model):
    """One credited on-duty police response.

    Written by `amc.police_duty.credit_police_response` when an officer with
    an open `PoliceSession` arrives at a patrol point or answers a pull-over.
    Patrol arrivals are deduped per (character, patrol_point_id) over
    `police_duty.PATROL_DEDUPE_HOURS`; pull-overs are one row per penalty
    event. `source_id` points at the `PolicePatrolLog` / `PolicePenaltyLog`
    row that produced the credit.
    """

    class Kind(models.TextChoices):
        PATROL = "patrol", "Patrol point"
        PULLOVER = "pullover", "Pull-over"

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="police_response_log"
    )
    kind = models.CharField(max_length=16, choices=Kind)
    patrol_point_id = models.IntegerField(null=True, blank=True)
    source_id = models.BigIntegerField(null=True, blank=True)
    credited_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(
                fields=["character", "patrol_point_id", "credited_at"],
                name="police_resp_point_idx",
            ),
            models.Index(fields=["credited_at"], name="police_resp_time_idx"),
        ]

    @override
    def __str__(self):
        return f"{self.character_id} {self.kind} @ {self.credited_at}"


@final
class PoliceWeeklyResponse(models.Model):
    """Credited police responses bucketed by game-local week.

    The separate 1-week counter behind the weekly top-3 payout (mirrors
    FireWeeklyResponse). `awarded_rank`/`awarded_amount` record the payout so
    a retried cron cannot pay twice.
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="police_weekly_responses"
    )
    # Monday of the game-local (Asia/Bangkok) week the responses fall in.
    week_start = models.DateField()
    responses = models.PositiveIntegerField(default=0)
    awarded_rank = models.PositiveSmallIntegerField(null=True, blank=True)
    awarded_amount = models.PositiveBigIntegerField(default=0)

    class Meta:
        unique_together = (("character", "week_start"),)
        indexes = [
            models.Index(
                fields=["week_start", "-responses"], name="police_weekly_board_idx"
            ),
        ]

    @override
    def __str__(self):
        return f"{self.character_id} week {self.week_start}: {self.responses} duties"


@final
class ServerTeleportLog(models.Model):
    timestamp = models.DateTimeField()
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, related_name="teleport_logs"
    )
    character = models.ForeignKey(
        Character, on_delete=models.SET_NULL, null=True, related_name="teleport_logs"
    )
    hook = models.CharField(max_length=50)
    data = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["character", "-timestamp"])]


@final
class TeleportPoint(models.Model):
    name = models.CharField(max_length=20)
    character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        related_name="teleport_points",
        null=True,
        blank=True,
    )
    location = models.PointField(srid=0, dim=3)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name", "character"], name="unique_character_teleport_point"
            )
        ]


@final
class TeleportPortal(models.Model):
    name = models.CharField(max_length=200)
    source = models.PointField(srid=0, dim=3)
    source_radius = models.PositiveIntegerField(default=120)
    target = models.PointField(srid=0, dim=3)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


@final
class VehicleDealership(models.Model):
    vehicle_key = models.CharField(max_length=100, null=True, choices=VehicleKey)
    location = models.PointField(srid=0, dim=3)
    yaw = models.FloatField()
    spawn_on_restart = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    async def spawn(self, http_client_mod):
        await spawn_dealership(
            http_client_mod,
            self.vehicle_key,
            {"X": self.location.x, "Y": self.location.y, "Z": self.location.z},
            self.yaw,
        )


@final
class Garage(models.Model):
    config = models.JSONField(null=True, blank=True)
    hostname = models.CharField(max_length=128)
    spawn_on_restart = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    tag = models.CharField(max_length=256, null=True, blank=True)


@final
class Thank(models.Model):
    sender_character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="thanks_given"
    )
    recipient_character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="thanks_received"
    )
    timestamp = models.DateTimeField()


@final
class Cargo(models.Model):
    key = models.CharField(max_length=200, primary_key=True)
    label = models.CharField(max_length=200)
    type = models.ForeignKey(
        "self", models.SET_NULL, null=True, blank=True, related_name="subtypes"
    )

    def __str__(self):
        return self.label


class DeliveryJobQuerySet(models.QuerySet):
    def filter_active(self):
        now = timezone.now()
        return self.filter(fulfilled=False, requested_at__lte=now, expired_at__gte=now)

    def annotate_active(self):
        now = timezone.now()
        return self.annotate(
            active=~F("fulfilled")
            & GreaterThan(now, F("requested_at"))
            & GreaterThan(F("expired_at"), now)
        )

    def exclude_has_conflicting_active_job(self):
        return self.exclude(
            Exists(
                self.model.objects.filter_active().filter(
                    Q(cargo_key=OuterRef("cargo_key"))
                    | Q(cargos__in=OuterRef("cargos")),
                    Q(source_points__in=OuterRef("source_points"))
                    | Q(destination_points__in=OuterRef("destination_points")),
                )
            )
        )

    def exclude_recently_posted(self, hours_since=12):
        return self.exclude(
            Exists(
                self.model.objects.filter(
                    name=OuterRef("name"),
                    expired_at__gte=timezone.now() - timedelta(hours=hours_since),
                    template=False,
                )
            )
        )

    def filter_by_delivery(self, delivery_source, delivery_destination, cargo_key):
        return self.filter(
            Q(source_points=delivery_source) | Q(source_points=None),
            Q(destination_points=delivery_destination) | Q(destination_points=None),
            Q(cargo_key=cargo_key)
            | Q(cargos__key=cargo_key)
            | Q(cargos__type__key=cargo_key)
            | Exists(
                Cargo.objects.filter(
                    key=cargo_key,
                    type__in=OuterRef("cargos"),
                )
            ),
        )


class DeliveryJobTemplateQuerySet(models.QuerySet):
    def exclude_has_conflicting_active_job(self):
        # Exclude templates that:
        # 1. Already have an active job created from them, OR
        # 2. Have overlapping cargos AND overlapping source/destination points with any active job
        return self.exclude(
            Exists(
                DeliveryJob.objects.filter_active().filter(
                    Q(created_from=OuterRef("pk"))
                    | Q(
                        Q(cargos__in=OuterRef("cargos")),
                        Q(source_points__in=OuterRef("source_points"))
                        | Q(destination_points__in=OuterRef("destination_points")),
                    )
                )
            )
        )

    def exclude_recently_posted(self, hours_since=12):
        # Matches logic in DeliveryJobQuerySet.exclude_recently_posted but adapted for created_from
        return self.exclude(
            Exists(
                DeliveryJob.objects.filter(
                    created_from=OuterRef("pk"),
                    requested_at__gte=timezone.now() - timedelta(hours=hours_since),
                )
            )
        )


@final
class DeliveryJobTemplateManager(
    models.Manager.from_queryset(
        DeliveryJobTemplateQuerySet
    )  # pyrefly: ignore [invalid-inheritance]
):  # type: ignore[misc]
    pass


@final
class DeliveryJobTemplate(models.Model):
    name = models.CharField(max_length=200, help_text="Give the template a name")
    description = models.TextField(blank=True, null=True)
    cargos = models.ManyToManyField(
        "Cargo",
        related_name="job_templates",
        blank=True,
        help_text="Use either Cargo Key or this field for multiple cargo types",
    )
    source_points = models.ManyToManyField(
        "DeliveryPoint", related_name="job_templates_out", blank=True
    )
    destination_points = models.ManyToManyField(
        "DeliveryPoint", related_name="job_templates_in", blank=True
    )

    default_quantity = models.PositiveIntegerField(
        help_text="Default quantity requested"
    )
    bonus_multiplier = models.FloatField(default=0)
    completion_bonus = models.PositiveIntegerField(default=50000)
    rp_mode = models.BooleanField(
        default=False, help_text="Requires the job to be done in RP mode"
    )
    enabled = models.BooleanField(
        default=True, help_text="Disabled templates are skipped during job posting"
    )

    # Template specific settings
    expected_player_count_for_quantity = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="When player count is lower than this, quantity will be scaled down",
    )
    job_posting_probability = models.FloatField(
        default=1.0,
        help_text="The probability at which the job is posted. Defaults to 100% (1.0)",
    )
    duration_hours = models.FloatField(
        default=5.0, help_text="The number of hours to complete the job"
    )

    # Adaptive posting equilibrium (updated automatically)
    success_score = models.FloatField(
        default=1.0,
        help_text="Adaptive posting multiplier [0.1-2.0]. Boosted on completion, decayed on expiry.",
    )
    lifetime_completions = models.PositiveIntegerField(
        default=0, help_text="Total jobs completed from this template (observability)"
    )
    lifetime_expirations = models.PositiveIntegerField(
        default=0, help_text="Total jobs expired from this template (observability)"
    )

    objects: ClassVar[DeliveryJobTemplateManager] = DeliveryJobTemplateManager()

    def __str__(self):
        return self.name


@final
class MinistryTerm(models.Model):
    minister = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="ministry_terms"
    )
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()
    initial_budget = models.DecimalField(max_digits=16, decimal_places=2)
    current_budget = models.DecimalField(max_digits=16, decimal_places=2)
    total_spent = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)

    # Anti-Embezzlement Audit
    created_jobs_count = models.IntegerField(default=0)
    expired_jobs_count = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(start_date__lt=F("end_date")),
                name="ministry_term_start_before_end",
            )
        ]

    @override
    def __str__(self):
        return f"Ministry Term ({self.start_date.date()} - {self.end_date.date()})"


@final
class MinistryElection(models.Model):
    class Phase(models.TextChoices):
        CANDIDACY = "CANDIDACY", "Candidacy"
        POLLING = "POLLING", "Polling"
        FINALIZED = "FINALIZED", "Finalized"

    created_at = models.DateTimeField(auto_now_add=True)
    candidacy_end_at = models.DateTimeField()
    poll_end_at = models.DateTimeField()
    winner = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="elections_won",
    )
    term_created = models.OneToOneField(
        "MinistryTerm",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="election",
    )
    is_processed = models.BooleanField(default=False)

    if TYPE_CHECKING:
        candidates: models.Manager["MinistryCandidacy"]
        votes: models.Manager["MinistryVote"]

    @property
    def phase(self):
        now = timezone.now()
        if self.winner_id or self.term_created:
            return self.Phase.FINALIZED
        if now < self.candidacy_end_at:
            return self.Phase.CANDIDACY
        if now < self.poll_end_at:
            return self.Phase.POLLING
        return self.Phase.FINALIZED

    def __str__(self):
        return f"Ministry Election {self.id} ({self.phase.label})"


@final
class MinistryCandidacy(models.Model):
    election = models.ForeignKey(
        MinistryElection, on_delete=models.CASCADE, related_name="candidates"
    )
    candidate = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="ministry_candidacies"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    manifesto = models.TextField(blank=True)

    if TYPE_CHECKING:
        votes: models.Manager["MinistryVote"]

    class Meta:
        unique_together = ("election", "candidate")
        verbose_name_plural = "Ministry Candidacies"


@final
class MinistryVote(models.Model):
    election = models.ForeignKey(
        MinistryElection, on_delete=models.CASCADE, related_name="votes"
    )
    voter = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="ministry_votes"
    )
    candidate = models.ForeignKey(
        MinistryCandidacy, on_delete=models.CASCADE, related_name="votes"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("election", "voter")


@final
class DeliveryJobManager(models.Manager.from_queryset(DeliveryJobQuerySet)):  # type: ignore[misc]
    pass


@final
class DeliveryJob(models.Model):
    name = models.CharField(
        max_length=200,
        null=True,
        help_text="Give the job a name so it can be identified",
    )
    cargo_key = models.CharField(
        max_length=200, db_index=True, choices=CargoKey, null=True, blank=True
    )  # deprecated, use `cargos` instead
    quantity_requested = models.PositiveIntegerField()
    quantity_fulfilled = models.PositiveIntegerField(default=0)
    requested_at = models.DateTimeField(auto_now_add=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True, editable=False)
    expired_at = models.DateTimeField(
        null=True, blank=True, help_text="Required for non-template jobs"
    )
    bonus_multiplier = models.FloatField(default=0)
    completion_bonus = models.PositiveIntegerField(default=0)
    cargos = models.ManyToManyField(
        "Cargo",
        related_name="jobs",
        blank=True,
        help_text="Use either Cargo Key or this field for multiple cargo types",
    )
    source_points = models.ManyToManyField(
        "DeliveryPoint", related_name="jobs_out", blank=True
    )
    destination_points = models.ManyToManyField(
        "DeliveryPoint", related_name="jobs_in", blank=True
    )
    discord_message_id = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="For bot use only, leave blank"
    )
    description = models.TextField(blank=True, null=True)
    rp_mode = models.BooleanField(
        default=False, help_text="Requires the job to be done in RP mode"
    )
    created_from = models.ForeignKey(
        DeliveryJobTemplate, models.SET_NULL, null=True, blank=True, related_name="jobs"
    )

    # Ministry Funding
    funding_term = models.ForeignKey(
        MinistryTerm, models.SET_NULL, null=True, blank=True, related_name="funded_jobs"
    )
    escrowed_amount = models.PositiveIntegerField(
        default=0, help_text="Amount sequestered from Ministry budget"
    )

    fulfilled = models.GeneratedField(
        expression=GreaterThanOrEqual(F("quantity_fulfilled"), F("quantity_requested")),
        output_field=models.BooleanField(),
        db_persist=True,
    )
    expiration_processed = models.BooleanField(
        default=False,
        help_text="True after cleanup_expired_jobs has paid out partial contributors",
    )

    if TYPE_CHECKING:
        bonus_percentage: int

    objects: ClassVar[DeliveryJobManager] = DeliveryJobManager()

    class Meta:
        indexes = [
            models.Index(fields=["fulfilled_at"], name="deljob_fulfilled_at_idx"),
        ]

    def __str__(self):
        return f"{self.name} ({self.id})"

    async def is_postable(self):
        job = self
        cargos = job.cargos.all()
        source_points = job.source_points.all()
        destination_points = job.destination_points.all()

        non_type_cargos = [c for c in cargos if "T::" not in c.key]
        destination_storages = DeliveryPointStorage.objects.filter(
            Q(cargo__in=non_type_cargos) | Q(cargo__type__in=cargos),
            delivery_point__in=destination_points,
        ).annotate_default_capacity()
        source_storages = DeliveryPointStorage.objects.filter(
            Q(cargo=job.cargo_key)
            | Q(cargo__in=non_type_cargos)
            | Q(cargo__type__in=cargos),
            delivery_point__in=source_points,
        ).annotate_default_capacity()

        destination_storage_capacities = [
            (storage.amount, storage.capacity_normalized or 0)
            async for storage in destination_storages
        ]
        source_storage_capacities = [
            (storage.amount, storage.capacity_normalized or 0)
            async for storage in source_storages
        ]
        destination_amount = sum(
            [amount for amount, capacity in destination_storage_capacities]
        )
        destination_capacity = sum(
            [capacity for amount, capacity in destination_storage_capacities]
        )
        source_amount = sum([amount for amount, capacity in source_storage_capacities])
        source_capacity = sum(
            [capacity for amount, capacity in source_storage_capacities]
        )

        quantity_requested = job.quantity_requested

        if destination_capacity == 0:
            is_destination_empty = True
        else:
            is_destination_empty = (
                (destination_amount / destination_capacity) <= 0.15
            ) or (destination_capacity - destination_amount >= quantity_requested)

        if destination_capacity > 0:
            quantity_requested = min(
                quantity_requested, destination_capacity - destination_amount
            )

        if source_capacity == 0:
            is_source_enough = True
        elif source_amount >= source_capacity * 0.85:
            is_source_enough = True
        else:
            is_source_enough = source_amount >= quantity_requested

        print(
            f"{job.name}: {source_amount}/{source_capacity} {destination_amount}/{destination_capacity}"
        )

        return is_destination_empty and is_source_enough


@final
class DeliveryActivityLogQuerySet(models.QuerySet):
    def active(self, minutes: int = 120):
        """Accepted / picked-up deliveries with no arrival inside the window.

        This is the "who is actively working a delivery right now" view: an
        accept or pickup that never reached an arrival inside ``minutes`` is
        either abandoned or still in transit.
        """
        cutoff = timezone.now() - timedelta(minutes=minutes)
        arrived = ServerCargoArrivedLog.objects.filter(
            delivery_id=OuterRef("delivery_id"), timestamp__gte=cutoff
        )
        return (
            self.filter(timestamp__gte=cutoff, delivery_id__gt=0)
            .annotate(arrived=Exists(arrived))
            .filter(arrived=False)
        )


@final
class DeliveryActivityLogManager(
    models.Manager.from_queryset(
        DeliveryActivityLogQuerySet
    )  # pyrefly: ignore [invalid-inheritance]
):  # type: ignore[misc]
    pass


@final
class DeliveryActivityLog(models.Model):
    """Who accepted / picked up which game delivery, and which AMC job it feeds.

    One row per hook event, NOT per cargo unit: ``ServerAcceptDelivery`` fires
    when a player takes a delivery off the board, ``ServerPickupCargo`` when a
    cargo actor is picked up.  The game ``delivery_id`` is the join key across
    accept → pickup → arrival (``ServerCargoArrivedLog.delivery_id``), so the
    whole chain can be reconstructed per player.

    ``job`` is the AMC ``DeliveryJob`` the activity counts toward.  It is
    resolved at write time from the live delivery snapshot when the route is
    known, and (re)stamped by the arrival handler, which is where job
    attribution is authoritative.
    """

    class Kind(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        PICKED_UP = "picked_up", "Picked up"

    timestamp = models.DateTimeField(db_index=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    player = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        related_name="delivery_activities",
    )
    character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        related_name="delivery_activities",
    )
    # Game-side delivery id (Net_DeliveryId / ServerAcceptDelivery DeliveryId).
    delivery_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    cargo_key = models.CharField(max_length=200, db_index=True, null=True, blank=True)
    sender_point = models.ForeignKey(
        DeliveryPoint,
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="delivery_activities_out",
    )
    destination_point = models.ForeignKey(
        DeliveryPoint,
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="delivery_activities_in",
    )
    payment = models.PositiveBigIntegerField(null=True, blank=True)
    weight = models.FloatField(null=True, blank=True)
    job = models.ForeignKey(
        DeliveryJob,
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="activities",
    )
    data = models.JSONField(null=True, blank=True)

    objects: ClassVar[DeliveryActivityLogManager] = DeliveryActivityLogManager()

    class Meta:
        ordering = ["-timestamp"]
        indexes = [
            models.Index(
                fields=["delivery_id", "kind"], name="del_activity_delivery_kind_idx"
            ),
            models.Index(fields=["job", "timestamp"], name="del_activity_job_ts_idx"),
        ]

    def __str__(self):
        who = self.character.name if self.character else "unknown"
        return f"{who} {self.kind} {self.cargo_key or '?'} (delivery {self.delivery_id})"


@final
class Ticket(models.Model):
    class Infringement(models.TextChoices):
        GRIEFING = "griefing", "Griefing"
        TROLLING = "trolling", "Trolling"
        NUISANCE = "nuisance", "Public Nuisance"
        CLUTERRING = "cluterring", "Cluterring"
        MISDEMEANOR = "misdemeanor", "Misdemeanor"
        OTHER = "other", "Other"

    character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets",
    )
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, blank=True, related_name="tickets"
    )
    infringement = models.CharField(max_length=200, choices=Infringement)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(editable=False, auto_now_add=True)
    issued_by = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets_issued",
    )

    @classmethod
    def get_social_score_deduction(self, infringement):
        match infringement:
            case self.Infringement.GRIEFING:
                social_score_deduction = 20
            case self.Infringement.TROLLING:
                social_score_deduction = 15
            case self.Infringement.NUISANCE:
                social_score_deduction = 8
            case self.Infringement.CLUTERRING:
                social_score_deduction = 5
            case self.Infringement.MISDEMEANOR:
                social_score_deduction = 2
            case self.Infringement.OTHER:
                social_score_deduction = 1
            case _:
                social_score_deduction = 3
        return social_score_deduction


@final
class ServerStatus(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    num_players = models.PositiveIntegerField()
    fps = models.PositiveIntegerField()
    used_memory = models.PositiveBigIntegerField()
    fd_total = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Total open file descriptors across motortown wineserver + GameThread",
    )
    fd_max_num = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Highest FD number across motortown processes (FD_SETSIZE limit = 1024)",
    )

    class Meta:
        indexes = [
            models.Index(fields=["-timestamp"], name="amc_serverstatus_ts_desc_idx"),
        ]


@final
class VehicleDecal(models.Model):
    name = models.CharField(max_length=128)
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, blank=True, related_name="decals"
    )
    config = models.JSONField(null=True, blank=True)
    hash = models.CharField(max_length=200, unique=True)
    vehicle_key = models.CharField(max_length=100, null=True)
    private = models.BooleanField(default=True)
    price = models.PositiveIntegerField(default=0)

    @staticmethod
    def calculate_hash(decal_config):
        hashes = DeepHash(decal_config)
        return hashes[decal_config]

    @override
    def __str__(self):
        return f"{self.name} - {self.hash[:8]}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["hash", "player"], name="unique_player_decal_hash"
            ),
            models.UniqueConstraint(
                fields=["name", "player"], name="unique_player_decal_name"
            ),
        ]


@final
class Guild(models.Model):
    name = models.CharField(max_length=128, unique=True)
    abbreviation = models.CharField(max_length=10, unique=True)
    welcome_message = models.TextField(blank=True, default="")
    discord_thread_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    @override
    def __str__(self):
        return f"[{self.abbreviation}] {self.name}"


@final
class GuildVehicle(models.Model):
    guild = models.ForeignKey(Guild, on_delete=models.CASCADE, related_name="vehicles")
    vehicle_key = models.CharField(max_length=100)
    decal = models.ForeignKey(
        VehicleDecal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="guild_vehicles",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["guild", "vehicle_key"], name="unique_guild_vehicle_key"
            ),
        ]

    @override
    def __str__(self):
        return f"{self.guild.abbreviation} — {self.vehicle_key}"


@final
class GuildVehiclePart(models.Model):
    guild_vehicle = models.ForeignKey(
        GuildVehicle, on_delete=models.CASCADE, related_name="parts"
    )
    part_key = models.CharField(max_length=200)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["guild_vehicle", "part_key"], name="unique_guild_vehicle_part"
            ),
        ]

    @override
    def __str__(self):
        return f"{self.guild_vehicle} — {self.part_key}"


@final
class GuildCargoRequirement(models.Model):
    guild = models.OneToOneField(
        Guild, on_delete=models.CASCADE, related_name="cargo_requirement"
    )
    allowed_cargo_keys = models.JSONField(default=list, blank=True)
    excluded_cargo_keys = models.JSONField(default=list, blank=True)
    max_damage = models.FloatField(null=True, blank=True)
    min_payment = models.PositiveIntegerField(null=True, blank=True)
    max_payment = models.PositiveIntegerField(null=True, blank=True)
    bonus_pct = models.FloatField(
        default=0,
        help_text="Bonus percentage applied to payment when criteria are met (e.g. 10 = +10%).",
    )

    @override
    def __str__(self):
        return f"Cargo req — {self.guild}"


@final
class GuildPassengerRequirement(models.Model):
    guild = models.OneToOneField(
        Guild, on_delete=models.CASCADE, related_name="passenger_requirement"
    )
    allowed_passenger_types = models.JSONField(default=list, blank=True)
    require_comfort = models.BooleanField(null=True, blank=True)
    require_urgent = models.BooleanField(null=True, blank=True)
    require_limo = models.BooleanField(null=True, blank=True)
    require_offroad = models.BooleanField(null=True, blank=True)
    min_comfort_rating = models.IntegerField(null=True, blank=True)
    max_comfort_rating = models.IntegerField(null=True, blank=True)
    bonus_pct = models.FloatField(
        default=0,
        help_text="Bonus percentage applied to payment when criteria are met (e.g. 10 = +10%).",
    )
    fugitive_chance = models.FloatField(
        default=0.0,
        help_text="Probability (0.0–1.0) that a matched passenger is a fugitive, triggering Wanted status.",
    )

    @override
    def __str__(self):
        return f"Passenger req — {self.guild}"


@final
class GuildSession(models.Model):
    guild = models.ForeignKey(Guild, on_delete=models.CASCADE, related_name="sessions")
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="guild_sessions"
    )
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["character", "ended_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["character"],
                name="unique_active_guild_session",
                condition=Q(ended_at__isnull=True),
            ),
        ]

    @override
    def __str__(self):
        status = "active" if self.ended_at is None else f"ended {self.ended_at}"
        return f"{self.guild.abbreviation} — {self.character.name} ({status})"


@final
class GuildCharacter(models.Model):
    guild = models.ForeignKey(
        Guild, on_delete=models.CASCADE, related_name="characters"
    )
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="guild_memberships"
    )
    level = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["guild", "character"], name="unique_guild_character"
            ),
        ]

    @override
    def __str__(self):
        return f"{self.guild.abbreviation} — {self.character.name} (Lv{self.level})"


@final
class GuildAchievement(models.Model):
    guild = models.ForeignKey(
        Guild, on_delete=models.CASCADE, related_name="achievements"
    )
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    icon = models.CharField(max_length=50, blank=True)
    order = models.PositiveIntegerField(default=0)
    criteria = models.JSONField()

    class Meta:
        ordering = ["order", "id"]

    @override
    def __str__(self):
        return f"{self.guild.abbreviation} — {self.name}"


@final
class GuildCharacterAchievement(models.Model):
    guild_character = models.ForeignKey(
        GuildCharacter, on_delete=models.CASCADE, related_name="achievements"
    )
    achievement = models.ForeignKey(
        GuildAchievement, on_delete=models.CASCADE, related_name="completions"
    )
    progress = models.IntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("guild_character", "achievement")

    @override
    def __str__(self):
        status = "done" if self.completed_at else f"{self.progress}"
        return f"{self.guild_character} — {self.achievement.name} ({status})"


@final
class PlayerShift(models.Model):
    player = models.ForeignKey(
        Player, on_delete=models.SET_NULL, null=True, blank=True, related_name="shifts"
    )
    start_time_utc = models.TimeField(
        help_text="The start time of the user's shift in UTC."
    )
    end_time_utc = models.TimeField(
        help_text="The end time of the user's shift in UTC."
    )

    user_timezone = models.CharField(
        max_length=100,
        default="UTC",
        help_text="The user's local timezone (e.g., 'America/New_York').",
    )


@final
class RescueRequest(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="rescue_requests"
    )
    responders = models.ManyToManyField(Player, related_name="rescue_responses")
    discord_message_id = models.CharField(
        max_length=32, null=True, blank=True, unique=True
    )
    message = models.TextField(blank=True)
    location = models.PointField(srid=0, dim=3, null=True, blank=True)
    last_reminded_at = models.DateTimeField(null=True, blank=True)


@final
class CharacterVehicle(models.Model):
    character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_vehicles",
    )
    vehicle_id = models.PositiveIntegerField(db_index=True)
    alias = models.CharField(max_length=32, null=True, blank=True)
    company_guid = models.CharField(max_length=32, null=True, blank=True)
    spawn_on_restart = models.BooleanField(default=False)
    is_world_vehicle = models.BooleanField(
        default=False,
        help_text="Apply decal/parts to all vehicles of this class in the world on restart (no spawning)",
    )
    rental = models.BooleanField(default=False)
    for_sale = models.BooleanField(default=False)
    location = models.PointField(srid=0, dim=3, null=True, blank=True)
    config = models.JSONField()

    @override
    def __str__(self):
        if vehicle_name := self.config.get("VehicleName"):
            return f"{self.id} {vehicle_name}"
        return f"{self.id}"

    def save(self, *args, **kwargs):
        if self.location:
            z = self.location.z
            if z == 0 and self.config.get("Location", {}).get("Z", 0) != 0:
                z = self.config["Location"]["Z"]
            self.config["Location"] = {
                "X": self.location.x,
                "Y": self.location.y,
                "Z": z,
            }
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["character", "vehicle_id"],
                name="unique_character_vehicle_id",
                condition=Q(character__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["company_guid", "vehicle_id"],
                name="unique_company_vehicle_id",
                condition=Q(character__isnull=True),
            ),
        ]


class WorldText(models.Model):
    """
    Represents a 3D text object to be spawned in the game world.
    """

    content = models.CharField(
        max_length=255, help_text="The text to display (e.g., PANZER)"
    )

    # Location Coordinates
    location_x = models.FloatField(help_text="World X Coordinate")
    location_y = models.FloatField(help_text="World Y Coordinate")
    location_z = models.FloatField(help_text="World Z Coordinate")

    # Orientation and Scale
    yaw = models.FloatField(default=0.0, help_text="Rotation in degrees (0=X+, 90=Y+)")
    scale = models.FloatField(default=5.0, help_text="Uniform scale factor")
    separation = models.FloatField(
        default=30.0, help_text="Distance between letters relative to scale"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.content} at ({self.location_x}, {self.location_y})"

    def generate_asset_data(self):
        """
        Calculates the individual character positions based on the script logic.
        Returns a list of dictionaries ready for spawning.
        """
        output_objects = []

        # Calculate the actual world-space distance between letters
        world_spacing = self.separation * self.scale

        # Calculate the midpoint index to center the text
        text_string = self.content
        num_chars = len(text_string)
        midpoint_index = (num_chars - 1) / 2.0

        # Convert Yaw to Radians
        yaw_rad = math.radians(self.yaw)

        # Calculate Direction Vector
        dir_x = math.cos(yaw_rad)
        dir_y = math.sin(yaw_rad)

        for i, char in enumerate(text_string):
            if char == " ":
                continue

            # Calculate distance of this specific character from the center point
            dist_from_center = (i - midpoint_index) * world_spacing

            # Project distance onto the direction vector
            x_offset = dist_from_center * dir_x
            y_offset = dist_from_center * dir_y

            current_location = {
                "Z": self.location_z,
                "X": self.location_x + x_offset,
                "Y": self.location_y + y_offset,
            }

            char_upper = char.upper()
            # Dynamic asset path construction
            asset_path = f"/Game/Models/PolygonIcons/Meshes/SM_Icon_Text_{char_upper}.SM_Icon_Text_{char_upper}"

            obj = {
                "AssetPath": asset_path,
                "decal": {"DecalLayers": {}},
                "Location": current_location,
                "scale": {"X": self.scale, "Z": self.scale, "Y": self.scale},
                "Rotation": {"Roll": 0, "Pitch": 0, "Yaw": self.yaw},
            }

            output_objects.append(obj)

        return output_objects


class WorldObject(models.Model):
    """
    Represents a 3D text object to be spawned in the game world.
    """

    asset_path = models.CharField(max_length=511, help_text="The asset path")

    # Location Coordinates
    location_x = models.FloatField(help_text="World X Coordinate")
    location_y = models.FloatField(help_text="World Y Coordinate")
    location_z = models.FloatField(help_text="World Z Coordinate")

    # Orientation and Scale
    yaw = models.FloatField(default=0.0, help_text="Rotation in degrees (0=X+, 90=Y+)")
    scale = models.FloatField(default=1.0, help_text="Uniform scale factor")
    # Per-axis transform, written by /transform_object. NULL means "not set",
    # which keeps every row written before these existed on yaw + uniform scale.
    pitch = models.FloatField(null=True, blank=True, help_text="Rotation in degrees")
    roll = models.FloatField(null=True, blank=True, help_text="Rotation in degrees")
    scale_x = models.FloatField(null=True, blank=True, help_text="Length scale factor")
    scale_y = models.FloatField(null=True, blank=True, help_text="Width scale factor")
    scale_z = models.FloatField(null=True, blank=True, help_text="Height scale factor")

    tag = models.CharField(max_length=256, null=True, blank=True)
    notes = models.TextField(blank=True)

    def generate_asset_data(self):
        current_location = {
            "Z": self.location_z,
            "X": self.location_x,
            "Y": self.location_y,
        }
        # The per-axis fields win when they exist; the uniform `scale` and yaw
        # stay the fallback for rows that predate them.
        sx = self.scale_x if self.scale_x is not None else self.scale
        sy = self.scale_y if self.scale_y is not None else self.scale
        sz = self.scale_z if self.scale_z is not None else self.scale
        data = {
            "AssetPath": self.asset_path,
            "decal": {"DecalLayers": {}},
            "Location": current_location,
            "scale": {"X": sx, "Z": sz, "Y": sy},
            "Rotation": {
                "Roll": self.roll if self.roll is not None else 0,
                "Pitch": self.pitch if self.pitch is not None else 0,
                "Yaw": self.yaw,
            },
        }
        if self.tag:
            data["tag"] = self.tag
        return data


@final
class SubsidyArea(models.Model):
    name = models.CharField(max_length=200)
    polygon = models.PolygonField(srid=3857, dim=2)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name


@final
class ShortcutZone(models.Model):
    name = models.CharField(max_length=200)
    polygon = models.PolygonField(srid=3857, dim=2)
    active = models.BooleanField(default=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name


@final
class ArrestZone(models.Model):
    name = models.CharField(max_length=200)
    polygon = models.PolygonField(srid=3857, dim=2)
    active = models.BooleanField(default=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name


@final
class SubsidyRule(models.Model):
    class RewardType(models.TextChoices):
        PERCENTAGE = "PERCENTAGE", _("Percentage")
        FLAT = "FLAT", _("Flat Amount")

    name = models.CharField(max_length=200)
    active = models.BooleanField(default=True)
    priority = models.IntegerField(
        default=0, help_text="Higher number = evaluated first"
    )

    # Conditions
    cargos = models.ManyToManyField(
        "Cargo", blank=True, help_text="If empty, applies to ALL cargos"
    )
    source_areas = models.ManyToManyField(
        SubsidyArea, related_name="source_rules", blank=True
    )
    destination_areas = models.ManyToManyField(
        SubsidyArea, related_name="destination_rules", blank=True
    )
    source_delivery_points = models.ManyToManyField(
        "DeliveryPoint", related_name="source_subsidy_rules", blank=True
    )
    destination_delivery_points = models.ManyToManyField(
        "DeliveryPoint", related_name="destination_subsidy_rules", blank=True
    )
    requires_on_time = models.BooleanField(default=False)

    # Rewards
    reward_type = models.CharField(max_length=20, choices=RewardType)
    reward_value = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="Percentage (e.g. 3.0 for 300%) or Flat Amount",
    )
    scales_with_damage = models.BooleanField(
        default=False, help_text="If true, multiplies reward by health %"
    )

    # Ministry Budget Tracking
    allocation = models.DecimalField(
        max_digits=16,
        decimal_places=2,
        default=0,
        help_text="Ministry allocated budget for this rule",
    )
    spent = models.DecimalField(
        max_digits=16,
        decimal_places=2,
        default=0,
        help_text="Amount spent from the allocation",
    )

    if TYPE_CHECKING:
        reward_percentage: int

    def __str__(self):
        return f"{self.name} ({self.priority})"


@final
class JobPostingConfig(models.Model):
    """Server-wide job posting configuration. Singleton (pk=1 always)."""

    # Adaptive multiplier params
    target_success_rate = models.FloatField(
        default=0.50,
        help_text="Target job completion rate (0.0-1.0). Jobs scale up above this, down below.",
    )
    min_multiplier = models.FloatField(
        default=0.5,
        help_text="Minimum adaptive multiplier (scales down job count when success rate is low)",
    )
    max_multiplier = models.FloatField(
        default=1.5,
        help_text="Maximum adaptive multiplier (scales up job count when success rate is high)",
    )
    # Base job formula
    players_per_job = models.IntegerField(
        default=10,
        help_text="Legacy — unused since log2 curve replaced linear formula",
        validators=[MinValueValidator(1)],
    )
    min_base_jobs = models.IntegerField(
        default=1,
        help_text="Base offset for log2 job count curve (added to log2(1 + players))",
    )
    min_active_jobs = models.PositiveIntegerField(
        default=3,
        help_text=(
            "Floor on the target number of active jobs. Even with very few "
            "players, the board keeps at least this many jobs to choose from."
        ),
    )
    # Global posting probability multiplier
    posting_rate_multiplier = models.FloatField(
        default=1.0,
        help_text="Global multiplier on posting chance (0.5 = half rate, 2.0 = double rate)",
    )
    # Treasury-driven equilibrium params
    treasury_equilibrium = models.PositiveBigIntegerField(
        default=0,
        help_text=(
            "Auto-maintained treasury target (reserve days x median recent "
            "daily expenses). 0 = not yet calibrated; multiplier is neutral."
        ),
    )
    treasury_sensitivity = models.FloatField(
        default=1.5,
        help_text="How aggressively spending changes with treasury balance (higher = steeper curve)",
    )
    treasury_cap_ratio = models.FloatField(
        default=4.0,
        help_text="Ratio at which above-equilibrium multiplier reaches 2.0 (higher = slower growth)",
    )
    # Auto-maintained treasury target (no hardcoded money threshold)
    treasury_reserve_days = models.PositiveIntegerField(
        default=7,
        help_text=(
            "Days of median recent treasury expenses to hold as reserve. "
            "The derived target is written to treasury_equilibrium daily."
        ),
    )
    auto_treasury_equilibrium = models.BooleanField(
        default=True,
        help_text="Uncheck to pin treasury_equilibrium manually.",
    )

    # Counter-cyclical activity policy (homeostasis)
    activity_target_jobs_per_day = models.PositiveIntegerField(
        default=20,
        help_text=(
            "Jobs fulfilled in the rolling 24h window at which payouts are "
            "unscaled (activity multiplier = 1.0). Above this, payouts shrink; "
            "below it, they grow."
        ),
    )
    activity_sensitivity = models.FloatField(
        default=0.5,
        help_text=(
            "Strength of the inverse activity response. 0.5 means 2x the "
            "target pays ~0.71x and half the target pays ~1.41x."
        ),
    )
    activity_min_multiplier = models.FloatField(
        default=0.6,
        help_text="Floor on the activity multiplier (never pay below 0.6x).",
    )
    activity_max_multiplier = models.FloatField(
        default=1.4,
        help_text="Ceiling on the activity multiplier (never pay above 1.4x).",
    )
    max_posts_per_tick = models.PositiveIntegerField(
        default=3,
        help_text="Maximum number of new jobs to post per cron tick (rate limit)",
    )
    trade_priority_enabled = models.BooleanField(
        default=False,
        help_text="Rebalance export/import job templates toward trade_target_balance (boost exports in deficit, boost imports in surplus).",
    )
    trade_boost_multiplier = models.FloatField(
        default=2.0,
        validators=[MinValueValidator(1.0)],
        help_text="Max multiplier for the favored trade side at full pressure (>=1.0).",
    )
    trade_suppress_multiplier = models.FloatField(
        default=0.5,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Min multiplier for the discouraged trade side at full pressure (0.0-1.0).",
    )
    trade_target_balance = models.FloatField(
        default=0.0,
        help_text="Neutral trade balance (pressure = 0, both sides 1.0x). Below favors exports; above favors imports.",
    )
    trade_pressure_scale = models.FloatField(
        default=500.0,
        validators=[MinValueValidator(1.0)],
        help_text="Distance from trade_target_balance that maps to full (+/-1.0) pressure.",
    )
    storage_urgency_weight = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0.0)],
        help_text="Max extra weight multiplier from full sources / empty destinations (0 = disabled, 1.0 = up to 2x).",
    )

    class Meta:
        verbose_name = "Job Posting Configuration"
        verbose_name_plural = "Job Posting Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        pass  # Prevent deletion of singleton

    @classmethod
    async def aget_config(cls) -> "JobPostingConfig":
        config, _ = await cls.objects.aget_or_create(pk=1)
        return config

    def __str__(self):
        return "Job Posting Configuration"


@final
class CompassTuningConfig(models.Model):
    """Live tuning for the police suspect compass. Singleton (pk=1 always).

    Editable in Django admin; changes apply on the next worker tick
    (no restart needed). Defaults mirror tuning config "A".
    """

    config_name = models.CharField(
        max_length=8,
        default="A",
        help_text="Label of which tuning preset (A, B, ...) these values match.",
    )
    c = models.FloatField(
        default=3.0e-6,
        help_text="Compass frequency constant: Hz per (metre * km/h). Higher = faster everywhere.",
    )
    min_interval = models.FloatField(
        default=3.0,
        help_text="SOLO floor in seconds (fastest possible bearing per cop).",
    )
    max_interval = models.FloatField(
        default=15.0,
        help_text="SOLO ceiling in seconds (parked suspect); also the <200m close-ping interval.",
    )
    ring_distance = models.IntegerField(
        default=20_000,
        help_text="Close-ring distance in game units (100 units = 1 m; 20000 = 200 m). Inside: fixed '<200m' ping, no bearing.",
    )
    budget_cap = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(1)],
        help_text="Force-budget cap: interval is multiplied by min(N, cap).",
    )
    active = models.BooleanField(
        default=False,
        help_text="The configuration the compass tick actually uses. Only one row may be active.",
    )

    class Meta:
        verbose_name = "Compass Tuning Configuration"
        verbose_name_plural = "Compass Tuning Configurations"
        constraints = [
            models.UniqueConstraint(
                fields=["active"],
                condition=models.Q(active=True),
                name="unique_active_compass_tuning",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.active:
            with transaction.atomic():
                type(self).objects.exclude(pk=self.pk).filter(active=True).update(
                    active=False
                )
        super().save(*args, **kwargs)

    @classmethod
    async def aget_active(cls) -> "CompassTuningConfig":
        """The active tuning row; lazily seeds config A defaults if none."""
        row = await cls.objects.filter(active=True).afirst()
        if row is None:
            row = await cls.objects.acreate(
                config_name="A",
                c=3.0e-6,
                min_interval=3.0,
                max_interval=15.0,
                ring_distance=20_000,
                budget_cap=2,
                active=True,
            )
        return row

    def __str__(self):
        flag = " (active)" if self.active else ""
        return f"Compass Tuning Configuration ({self.config_name}){flag}"


@final
class WantedSystemConfig(models.Model):
    """Live toggle for the wanted system's dependence on police presence.

    Singleton (pk=1 always). Editable in Django admin; changes apply on the
    next worker tick (no restart needed).
    """

    police_required = models.BooleanField(
        default=True,
        help_text=(
            "ON (default): zero effective cops on duty puts the wanted system "
            "dormant — no organic triggers, active organic wanteds cleared. "
            "OFF: wanted triggers fire and heat moves with zero cops on duty; "
            "the distance law treats police distance as infinite "
            "(decay F(D)=3.0x, growth A(D)=1/3x)."
        ),
    )

    markwanted_ttl_minutes = models.PositiveIntegerField(
        default=60,
        help_text=(
            "How long (minutes) a /markwanted flag stays armed on a character "
            "before expiring on its own."
        ),
    )

    class Meta:
        verbose_name = "Wanted System Configuration"
        verbose_name_plural = "Wanted System Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        pass  # Prevent deletion of singleton

    @classmethod
    async def aget_config(cls) -> "WantedSystemConfig":
        config, _ = await cls.objects.aget_or_create(pk=1)
        return config

    def __str__(self):
        return "Wanted System Configuration"


@final
class MinistryDashboard(models.Model):
    """
    Dummy model to expose the Ministry Dashboard in the Django Admin.
    """

    class Meta:
        managed = False
        verbose_name_plural = "Ministry Dashboard"


@final
class CharacterLocationStats(models.Model):
    character = models.OneToOneField(
        Character, on_delete=models.CASCADE, related_name="location_stats"
    )
    # Top vehicle by sample count
    favourite_vehicle = models.CharField(
        max_length=100, null=True, blank=True, choices=VehicleKey
    )
    # Full breakdown: {"vehicle_key": count, ...}
    vehicle_stats = models.JSONField(default=dict)
    total_location_records = models.PositiveIntegerField(default=0)
    # Timestamp of the latest CharacterLocation row that was processed
    last_computed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Character Location Stats"
        verbose_name_plural = "Character Location Stats"

    def __str__(self):
        label = (
            VehicleKey(self.favourite_vehicle).label
            if self.favourite_vehicle
            else "None"
        )
        return f"{self.character} — fav: {label}"


# ── Supply Chain Events ──────────────────────────────────────────────


class SupplyChainEventQuerySet(models.QuerySet):
    def filter_active(self):
        now = timezone.now()
        return self.filter(
            start_at__lte=now,
            end_at__gte=now,
            rewards_distributed=False,
        )

    def filter_active_or_future(self):
        now = timezone.now()
        return self.filter(end_at__gte=now, rewards_distributed=False)

    def filter_ended_not_distributed(self):
        now = timezone.now()
        return self.filter(end_at__lt=now, rewards_distributed=False)


@final
class SupplyChainEventManager(
    models.Manager.from_queryset(
        SupplyChainEventQuerySet
    )  # pyrefly: ignore [invalid-inheritance]
):  # type: ignore[misc]
    pass


@final
class SupplyChainEvent(models.Model):
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    reward_per_item = models.PositiveBigIntegerField(
        help_text="Reward per unit of primary objective delivered"
    )
    rewards_distributed = models.BooleanField(default=False)
    discord_message_id = models.PositiveBigIntegerField(null=True, blank=True)

    if TYPE_CHECKING:
        objectives: models.Manager["SupplyChainObjective"]

    objects: ClassVar[SupplyChainEventManager] = SupplyChainEventManager()

    @property
    def is_active(self):
        now = timezone.now()
        return self.start_at <= now <= self.end_at and not self.rewards_distributed

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(start_at__lt=F("end_at")),
                name="supply_chain_event_start_before_end",
            )
        ]

    def __str__(self):
        return self.name


@final
class SupplyChainObjective(models.Model):
    event = models.ForeignKey(
        SupplyChainEvent, on_delete=models.CASCADE, related_name="objectives"
    )
    cargos = models.ManyToManyField(
        Cargo, related_name="supply_chain_objectives", blank=True
    )
    destination_points = models.ManyToManyField(
        DeliveryPoint, related_name="supply_chain_objectives_in", blank=True
    )
    source_points = models.ManyToManyField(
        DeliveryPoint, related_name="supply_chain_objectives_out", blank=True
    )
    ceiling = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Max rewardable quantity. Null = uncapped.",
    )
    quantity_fulfilled = models.PositiveIntegerField(default=0)
    reward_weight = models.PositiveIntegerField(
        default=10, help_text="Relative weight for reward pool share (e.g. 40 for 40%)"
    )
    is_primary = models.BooleanField(
        default=False, help_text="Primary objectives define the main event goal"
    )

    if TYPE_CHECKING:
        contributions: models.Manager["SupplyChainContribution"]

    def __str__(self):
        cargo_names = ", ".join(c.label for c in self.cargos.all()[:3])
        return f"{self.event.name} — {cargo_names or 'any cargo'}"


@final
class SupplyChainContribution(models.Model):
    objective = models.ForeignKey(
        SupplyChainObjective, on_delete=models.CASCADE, related_name="contributions"
    )
    character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        related_name="supply_chain_contributions",
    )
    cargo_key = models.CharField(max_length=200, db_index=True, choices=CargoKey)
    quantity = models.PositiveIntegerField()
    timestamp = models.DateTimeField()
    delivery = models.ForeignKey(
        Delivery,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supply_chain_contributions",
    )


class SupplyChainEventTemplate(models.Model):
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    reward_per_item = models.PositiveBigIntegerField(default=10_000)
    duration_hours = models.FloatField(default=24.0)
    enabled = models.BooleanField(default=True)

    if TYPE_CHECKING:
        objectives: models.Manager["SupplyChainObjectiveTemplate"]

    def __str__(self):
        return self.name


@final
class SupplyChainObjectiveTemplate(models.Model):
    template = models.ForeignKey(
        SupplyChainEventTemplate, on_delete=models.CASCADE, related_name="objectives"
    )
    cargos = models.ManyToManyField(
        Cargo, related_name="sc_event_template_objectives", blank=True
    )
    destination_points = models.ManyToManyField(
        DeliveryPoint, related_name="sc_objective_templates_in", blank=True
    )
    source_points = models.ManyToManyField(
        DeliveryPoint, related_name="sc_objective_templates_out", blank=True
    )
    ceiling = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Max rewardable quantity. Null = uncapped.",
    )
    reward_weight = models.PositiveIntegerField(
        default=10, help_text="Relative weight for reward pool share (e.g. 40 for 40%)"
    )
    is_primary = models.BooleanField(
        default=False, help_text="Primary objectives define the main event goal"
    )

    def __str__(self):
        cargo_names = ", ".join(c.label for c in self.cargos.all()[:3])
        return f"{self.template.name} — {cargo_names or 'any cargo'}"


@final
class Voucher(models.Model):
    """A claimable reward voucher with a unique code.

    Vouchers can be created with or without a player. When player is null,
    anyone with the code can claim it. The code is used in-game via
    /claim_voucher <code>.
    """

    code = models.CharField(max_length=10, unique=True, db_index=True)
    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, null=True, blank=True, related_name="vouchers"
    )
    amount = models.PositiveIntegerField()
    reason = models.CharField(max_length=200)
    claimed_by = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_vouchers",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    if TYPE_CHECKING:
        objects: ClassVar[models.Manager["Voucher"]]

    @staticmethod
    def generate_code(prefix: str = "V") -> str:
        """Generate a unique voucher code like 'V-A3F8K2'."""
        import secrets
        import string

        chars = string.ascii_uppercase + string.digits
        suffix = "".join(secrets.choice(chars) for _ in range(6))
        return f"{prefix}-{suffix}"

    @property
    def is_claimed(self):
        return self.claimed_at is not None

    @override
    def __str__(self):
        status = "claimed" if self.is_claimed else "unclaimed"
        return f"Voucher {self.code} - {self.amount:,} ({status})"


@final
class NewsItem(models.Model):
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Leave blank to auto-expire 7 days after creation.",
    )

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    async def aget_active(cls, limit=4):
        """Return the latest unexpired news items.

        Items with an explicit expires_at are filtered by that date.
        Items without expires_at default to 7 days after created_at.
        """
        now = timezone.now()
        return [
            item
            async for item in cls.objects.filter(
                Q(expires_at__gt=now)
                | Q(expires_at__isnull=True, created_at__gt=now - timedelta(days=7))
            )[:limit]
        ]

    @override
    def __str__(self):
        return self.title


@final
class GovContributionLog(models.Model):
    """Per-event government-employee contribution record.

    Written by redirect_income_to_treasury so calendar-month totals ("Top
    Employees of the Month") can be aggregated. The cumulative all-time
    total stays on Character.gov_employee_contributions; this table is
    additive history only and is never mutated.
    """

    character = models.ForeignKey(
        Character,
        on_delete=models.CASCADE,
        related_name="gov_contribution_logs",
    )
    contribution = models.PositiveBigIntegerField()
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    @override
    def __str__(self):
        return f"{self.character_id} +{self.contribution}"


@final
class Questionnaire(models.Model):
    """A Discord questionnaire created via /questionnaire create.

    questions is a JSON list of
    ``{"text": str, "type": "single"|"multi", "options": list[str]}``.
    """

    class ResponseMode(models.TextChoices):
        SINGLE = "single", "One response per user"
        MULTIPLE = "multiple", "Multiple responses allowed"

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    questions = models.JSONField()
    response_mode = models.CharField(
        max_length=16, choices=ResponseMode.choices, default=ResponseMode.SINGLE
    )
    created_by_discord_id = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    closed = models.BooleanField(default=False)
    channel_id = models.CharField(max_length=32, blank=True)
    message_id = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @override
    def __str__(self):
        return self.title


@final
class QuestionnaireResponse(models.Model):
    """One set of answers to a questionnaire, keyed by Discord user."""

    questionnaire = models.ForeignKey(
        Questionnaire, on_delete=models.CASCADE, related_name="responses"
    )
    discord_user_id = models.CharField(max_length=32)
    discord_username = models.CharField(max_length=100)
    answers = models.JSONField(help_text="List of chosen option strings, per question.")
    created_at = models.DateTimeField(auto_now_add=True)

    @override
    def __str__(self):
        return f"{self.questionnaire_id} - {self.discord_username}"


class Exam(models.Model):
    """A scored exam created via /exam create.

    questions is the questionnaire-style JSON list; every graded question
    additionally carries an ``answer`` key (the correct option string for
    single/radio, a list of option strings for multi/check). ``text``
    questions are recorded but ungraded.
    """

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    questions = models.JSONField()
    pass_mark = models.PositiveSmallIntegerField(default=80)
    max_attempts = models.PositiveSmallIntegerField(default=1)
    created_by_discord_id = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    closed = models.BooleanField(default=False)
    channel_id = models.CharField(max_length=32, blank=True)
    message_id = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @override
    def __str__(self):
        return self.title


@final
class ExamAttempt(models.Model):
    """One graded submission of an exam by a Discord user."""

    exam = models.ForeignKey(
        Exam, on_delete=models.CASCADE, related_name="attempts"
    )
    discord_user_id = models.CharField(max_length=32)
    discord_username = models.CharField(max_length=100)
    answers = models.JSONField(help_text="List of submitted answers, per question.")
    correct = models.PositiveSmallIntegerField()
    graded = models.PositiveSmallIntegerField()
    score = models.PositiveSmallIntegerField(help_text="Percent 0-100.")
    passed = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True)

    @override
    def __str__(self):
        return f"{self.exam_id} - {self.discord_username} - {self.score}%"


@final
class StorageSnapshot(models.Model):
    """Hourly point-in-time copy of DeliveryPointStorage.

    Written by the worker cron `snapshot_storages` (amc.economy_dashboard).
    Feeds the economy dashboard: starvation-weighted contribution scoring
    (deficit BEFORE a delivery) and historical sector-health sparklines.
    """

    delivery_point = models.ForeignKey(
        DeliveryPoint, models.CASCADE, related_name="storage_snapshots"
    )
    kind = models.CharField(max_length=2, choices=DeliveryPointStorage.Kind)
    cargo_key = models.CharField(max_length=200, db_index=True)
    amount = models.PositiveIntegerField()
    capacity = models.PositiveIntegerField(null=True, blank=True)
    captured_at = models.DateTimeField(db_index=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["delivery_point", "cargo_key", "captured_at"],
                name="idx_storagesnap_point_cargo_ts",
            ),
        ]

    def __str__(self):
        return f"{self.delivery_point.name} {self.kind} {self.cargo_key} @ {self.captured_at:%Y-%m-%d %H:%M}"


@final
class DashboardAuditLog(models.Model):
    """Audit trail for dashboard write and admin actions."""

    actor_player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="dashboard_audit_logs",
    )
    actor_character = models.ForeignKey(
        Character,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dashboard_audit_logs",
    )
    action = models.CharField(max_length=100, db_index=True)
    target_kind = models.CharField(max_length=64, blank=True, default="")
    target_id = models.CharField(max_length=128, blank=True, default="")
    request_id = models.CharField(max_length=64, blank=True, default="")
    idempotency_key = models.CharField(max_length=255, blank=True, default="")
    outcome = models.CharField(max_length=32, default="ok")
    detail = models.JSONField(default=dict, blank=True)
    ip_hash = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["actor_player", "created_at"]),
            models.Index(fields=["idempotency_key"]),
        ]

    @override
    def __str__(self):
        return f"DashboardAuditLog({self.action}, {self.outcome})"


@final
class DashboardIdempotencyKey(models.Model):
    """Per-player idempotency record for dashboard mutation endpoints."""

    key = models.CharField(max_length=255)
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="dashboard_idempotency_keys",
    )
    endpoint = models.CharField(max_length=128)
    request_hash = models.CharField(max_length=64, blank=True, default="")
    response_code = models.PositiveSmallIntegerField(default=200)
    response_body = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["player", "key"],
                name="unique_dashboard_idempotency_player_key",
            )
        ]

    @override
    def __str__(self):
        return f"DashboardIdempotencyKey({self.player_id}, {self.endpoint})"


@final
class DashboardChatSend(models.Model):
    """One dashboard-authored line delivered to the game's public chat.

    Written by ``POST /api/dashboard/chat`` after delivery. ``original_text`` is
    what the player typed; ``sent_text`` is the English canonical line that
    actually reached the game (identical when translation was skipped or
    failed). ``delivered_as`` records which transport was used:

    - ``player``   -> ``POST /players/{id}/chat`` through the player controller
    - ``announce`` -> server announce fallback (character offline or the live
      roster read failed)

    It doubles as the rate-limit ledger: the send route counts rows per player
    over a 60 s / 1 h window, so the counters survive a process restart and are
    shared by every uvicorn worker.
    """

    class DeliveredAs(models.TextChoices):
        PLAYER = "player", _("Player controller")
        ANNOUNCE = "announce", _("Server announce")

    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="dashboard_chat_sends",
    )
    character_guid = models.CharField(max_length=64, blank=True, default="")
    original_text = models.TextField()
    sent_text = models.TextField()
    source_language = models.CharField(max_length=16, blank=True, default="")
    delivered_as = models.CharField(
        max_length=16, choices=DeliveredAs.choices, default=DeliveredAs.ANNOUNCE
    )
    translated = models.BooleanField(default=False)
    model = models.CharField(max_length=64, blank=True, default="")
    latency_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["player", "created_at"]),
        ]

    @override
    def __str__(self):
        return f"DashboardChatSend({self.player_id}, {self.delivered_as})"
