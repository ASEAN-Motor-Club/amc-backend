from ninja import Schema

# ── Economy Schemas ──────────────────────────────────────────────────


class EconomyOverviewSchema(Schema):
    treasury_balance: float
    total_donations_all_time: float
    total_subsidy_spend_all_time: float
    active_loan_count: int
    npl_count: int


class NPLLoanSchema(Schema):
    character_id: int
    character_name: str
    loan_balance: float
    total_repaid_in_period: float
    min_required_repayment: float
    repayment_period_days: int


class DonationsLeaderboardSchema(Schema):
    character_id: int
    character_name: str
    total_donations: float


# ── Delivery Point Storage Schemas ───────────────────────────────────


class StorageItemSchema(Schema):
    cargo_key: str
    cargo_label: str | None = None
    kind: str  # "IN" or "OU"
    amount: int
    capacity: int | None = None


class DeliveryPointStorageSchema(Schema):
    delivery_point_guid: str
    delivery_point_name: str
    storages: list[StorageItemSchema]


# ── Character Schemas ────────────────────────────────────────────────


class CharacterProfileSchema(Schema):
    id: int
    name: str
    player_id: str
    driver_level: int | None = None
    bus_level: int | None = None
    taxi_level: int | None = None
    police_level: int | None = None
    truck_level: int | None = None
    wrecker_level: int | None = None
    racer_level: int | None = None
    credit_score_tier: str
    is_government_employee: bool
    total_donations: float


class CharacterVehicleSchema(Schema):
    id: int
    vehicle_id: int
    vehicle_name: str | None = None
    alias: str | None = None
    for_sale: bool
    rental: bool


class CharacterDeliverySchema(Schema):
    id: int
    timestamp: str
    cargo_key: str
    quantity: int
    rp_mode: bool


class CharacterSessionSchema(Schema):
    start_time: str
    end_time: str | None = None
    duration_seconds: int


# ── Vehicle Schemas ──────────────────────────────────────────────────


class VehicleCatalogSchema(Schema):
    key: str
    label: str
    cost: int


class EnumValueSchema(Schema):
    value: str
    label: str


# ── Supply Chain Schemas ─────────────────────────────────────────────


class SupplyChainObjectiveSchema(Schema):
    id: int
    cargo_names: list[str]
    quantity_fulfilled: int
    ceiling: int | None = None
    reward_weight: int
    is_primary: bool


class SupplyChainEventSchema(Schema):
    id: int
    name: str
    description: str
    start_at: str
    end_at: str
    reward_per_item: int
    is_active: bool
    objectives: list[SupplyChainObjectiveSchema]


class SupplyChainEventListSchema(Schema):
    id: int
    name: str
    start_at: str
    end_at: str
    is_active: bool


class SupplyChainContributorSchema(Schema):
    character_id: int
    character_name: str
    total_quantity: int


# ── Economy Dashboard Schemas ────────────────────────────────────────


class ContributorSchema(Schema):
    character_id: int
    name: str
    units: int
    payment: int
    score: float


class SectorHealthSchema(Schema):
    sector: str
    amount: int
    capacity: int
    fill: float | None = None
    starved_sites: int


class SectorStorageSchema(Schema):
    cargo: str
    kind: str
    amount: int
    capacity: int | None = None


class SectorSiteSchema(Schema):
    guid: str
    name: str
    type: str
    fill: float | None = None
    starved: bool
    storages: list[SectorStorageSchema]


class SectorDrilldownSchema(Schema):
    sector: str
    fill: float | None = None
    sites: list[SectorSiteSchema]


class DepotSchema(Schema):
    guid: str
    name: str
    storages: list[SectorStorageSchema]
    units_24h: int
    deliveries_24h: int
    units_7d: int
    deliveries_7d: int


# ── Server Status Schemas ────────────────────────────────────────────


class ServerStatusSchema(Schema):
    timestamp: str
    num_players: int
    fps: int
    used_memory: int
    fd_total: int | None = None
    fd_max_num: int | None = None


# ── Police / Rescue Schemas ──────────────────────────────────────────


class PoliceStatsSchema(Schema):
    total_patrols: int
    total_penalties: int
    active_shifts: int


class PoliceLeaderboardEntrySchema(Schema):
    """One row on the police duty response board."""

    name: str
    responses: int


class PoliceLeaderboardSchema(Schema):
    """Police duty response leaderboard: this week + all time."""

    week_start: str
    week: list[PoliceLeaderboardEntrySchema]
    all_time: list[PoliceLeaderboardEntrySchema]


class RescueRequestSchema(Schema):
    id: int
    timestamp: str
    responder_count: int
    message: str
    location: dict | None = None


class ActiveRescueSchema(Schema):
    """One live rescue request for the map's rescue layer (no player names)."""

    id: int
    timestamp: str
    message: str
    location: dict | None = None
    responder_count: int


class ActiveFireSchema(Schema):
    """One fire currently burning, for the map's live fire layer."""

    id: int
    x: float
    y: float
    z: float
    place: str
    cells: int
    first_seen: str


class RescueLeaderboardEntrySchema(Schema):
    """One row on the rescue responder board (player name + responses)."""

    name: str
    count: int


class RescueLeaderboardSchema(Schema):
    """Community rescue responder leaderboard, mirroring the Discord board."""

    week_start: str
    week: list[RescueLeaderboardEntrySchema]
    all_time: list[RescueLeaderboardEntrySchema]


class FireLeaderboardEntrySchema(Schema):
    """One row on the firefighting responder board."""

    name: str
    responses: int
    cells: int
    rank: str | None = None


class FireLadderRungSchema(Schema):
    """One FD rank rung and the characters holding it."""

    rank: str
    threshold: int
    holders: list[str]


class FireNextPromotionSchema(Schema):
    """The top character and the rung they are climbing toward."""

    name: str
    cells: int
    rank: str
    threshold: int


class FireLeaderboardSchema(Schema):
    """Firefighting responder leaderboard + FD rank ladder."""

    week_start: str
    week: list[FireLeaderboardEntrySchema]
    all_time: list[FireLeaderboardEntrySchema]
    ladder: list[FireLadderRungSchema]
    next_promotion: FireNextPromotionSchema | None = None


class TeleportPointSchema(Schema):
    name: str
    x: float
    y: float
    z: float
