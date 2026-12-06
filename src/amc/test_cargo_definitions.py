"""Tests for the cargo definition rows (Schedule I / vanilla / mod ingest)."""

from django.test import SimpleTestCase

from amc.cargo_definitions import (
    CARGO_ROWS,
    GAME_VERSION,
    MOD_ROWS,
    SCHEDULE_I_ROWS,
    VANILLA_ROWS,
    cargo_is_known,
    get_cargo_row,
)


class CargoDefinitionsTests(SimpleTestCase):
    def test_schedule_i_rows_present(self):
        """The 21 illicit Schedule I cargos (absent from vanilla gamedata)
        are available — Moonshine is the 2026-10-20 claw-forensics anchor."""
        self.assertEqual(len(SCHEDULE_I_ROWS), 21)
        moonshine = get_cargo_row("Moonshine")
        self.assertIsNotNone(moonshine)
        self.assertEqual(moonshine["payment_per_km"], 200)
        self.assertEqual(moonshine["payment_multiplier"], 3.0)
        self.assertEqual(moonshine["base_payment"], 300)
        self.assertEqual(moonshine["weight_min"], 80)
        self.assertEqual(moonshine["weight_max"], 100)

    def test_vanilla_rows_present(self):
        self.assertEqual(len(VANILLA_ROWS), 92)
        kerosene = get_cargo_row("Kerosene")
        self.assertIsNotNone(kerosene)
        self.assertEqual(kerosene["payment_per_km"], 300)
        self.assertEqual(kerosene["payment_multiplier"], 2.0)
        self.assertEqual(kerosene["weight_max"], 800)

    def test_mod_rows_present(self):
        """Mod cargos are keyed exactly as the mod's DataTable rows and the
        webhook `Net_CargoKey` values."""
        self.assertEqual(len(MOD_ROWS), 4)
        row = MOD_ROWS["TurbineEngine"]
        self.assertEqual(get_cargo_row("TurbineEngine"), row)
        self.assertEqual(row["payment_per_km"], 4000)
        self.assertEqual(row["payment_multiplier"], 2.0)
        self.assertEqual(row["base_payment"], 5000)
        self.assertEqual(row["weight_min"], 200000)
        self.assertEqual(row["weight_max"], 200000)
        self.assertEqual(row["num_cargo_min"], 5)
        self.assertEqual(row["num_cargo_max"], 20)

    def test_amc_missile_rows_present(self):
        """Missile, UraniumOre and EnrichedUranium come from the same mod
        origin: amc-missile v0.1.4, table Cargos_AMCMissile (0.7.20). Values
        are the cooked rows from the shipped PAK, not the build config:
        UraniumOre is a 5-20 count Dump/Stone cargo, the other two are
        single Flatbed loads."""
        self.assertEqual(sorted(MOD_ROWS), ["EnrichedUranium", "Missile", "TurbineEngine", "UraniumOre"])

        ore = MOD_ROWS["UraniumOre"]
        self.assertEqual(ore["cargo_type"], "Stone")
        self.assertEqual(ore["payment_per_km"], 550)
        self.assertEqual(ore["payment_multiplier"], 1.3)
        self.assertEqual(ore["weight_min"], 2400)
        self.assertEqual(ore["weight_max"], 4200)
        self.assertEqual(ore["num_cargo_min"], 5)
        self.assertEqual(ore["num_cargo_max"], 20)

        enriched = MOD_ROWS["EnrichedUranium"]
        self.assertEqual(enriched["payment_per_km"], 2500)
        self.assertEqual(enriched["payment_multiplier"], 1.0)
        self.assertEqual(enriched["weight_min"], 11500)
        self.assertEqual(enriched["weight_max"], 12500)
        self.assertEqual(enriched["num_cargo_max"], 1)
        self.assertEqual(enriched["fragile"], 0.8)

        missile = MOD_ROWS["Missile"]
        self.assertEqual(missile["payment_per_km"], 3200)
        self.assertEqual(missile["payment_multiplier"], 1.5)
        self.assertEqual(missile["weight_min"], 32000)
        self.assertEqual(missile["weight_max"], 36000)
        self.assertEqual(missile["num_cargo_max"], 1)

    def test_unknown_cargo_returns_none(self):
        """Fail-safe contract: unknown keys MUST return None (never a row
        with zero/empty bounds) so downstream checks can skip instead of
        assuming pay 0 or infinity."""
        self.assertIsNone(get_cargo_row("NotACargoKey_999"))
        self.assertFalse(cargo_is_known("NotACargoKey_999"))
        self.assertTrue(cargo_is_known("Moonshine"))
        self.assertTrue(cargo_is_known("TurbineEngine"))
        self.assertTrue(cargo_is_known("UraniumOre"))
        self.assertTrue(cargo_is_known("EnrichedUranium"))
        self.assertTrue(cargo_is_known("Missile"))

    def test_rows_have_required_pricing_fields(self):
        for key, row in CARGO_ROWS.items():
            for field in (
                "payment_per_km",
                "payment_multiplier",
                "base_payment",
                "weight_min",
                "weight_max",
            ):
                self.assertIn(field, row, f"{key} missing {field}")

    def test_game_version_recorded(self):
        self.assertEqual(GAME_VERSION, "v0.7.19")
