"""Tests for ``amc.events.match_scheduled_event`` (ScheduledEvent association)."""

from datetime import timedelta

from asgiref.sync import sync_to_async
from django.test import TestCase
from django.utils import timezone

from amc.events import match_scheduled_event
from amc.models import RaceSetup, ScheduledEvent

_ROUTE_A = {
    "VehicleKeys": {},
    "Route": {
        "Waypoints": [
            {
                "Rotation": {"Z": 0.0, "W": 1.0, "X": 0.0, "Y": -0.0},
                "Scale3D": {"Z": 10.0, "X": 1.0, "Y": 20.0},
                "Location": {
                    "Z": -19609.658969609,
                    "X": -254858.28075295,
                    "Y": 118884.42245999,
                },
            }
        ],
        "RouteName": "My Event Route",
    },
    "EngineKeys": {},
    "NumLaps": 0,
}

# Same route in the game's re-emitted key shape (Location→Translation) —
# the hash over the whole config differs even though the route is identical.
_ROUTE_A_TRANSLATED = {
    "VehicleKeys": [],
    "Route": {
        "Waypoints": [
            {
                "Rotation": {"Z": 0.0, "W": 1.0, "X": 0.0, "Y": -0.0},
                "Scale3D": {"Z": 10.0, "X": 1.0, "Y": 20.0},
                "Translation": {
                    "Z": -19609.658969609,
                    "X": -254858.28075295,
                    "Y": 118884.42245999,
                },
            }
        ],
        "RouteName": "My Event Route",
    },
    "EngineKeys": [],
    "NumLaps": 0,
}


class ScheduledEventMatchTests(TestCase):
    async def _make_scheduled_event(
        self, name, config, start_delta_hours, end_delta_hours
    ):
        def _create():
            rs = RaceSetup.objects.create(
                config=config, hash=RaceSetup.calculate_hash(config)
            )
            now = timezone.now()
            return ScheduledEvent.objects.create(
                name=name,
                race_setup=rs,
                start_time=now + timedelta(hours=start_delta_hours),
                end_time=now + timedelta(hours=end_delta_hours),
                time_trial=True,
                description="",
            )

        return await sync_to_async(_create)()

    async def _race_setup(self, config):
        def _create():
            rs, _ = RaceSetup.objects.get_or_create(
                hash=RaceSetup.calculate_hash(config),
                defaults={
                    "config": config,
                    "name": config["Route"]["RouteName"],
                },
            )
            return rs

        return await sync_to_async(_create)()

    async def test_linked_by_race_setup_hash(self):
        se = await self._make_scheduled_event(
            "Get the Priest", _ROUTE_A, start_delta_hours=-1, end_delta_hours=1
        )
        race_setup = await self._race_setup(_ROUTE_A)
        matched = await match_scheduled_event("Get the Priest - IR - 620", race_setup)
        self.assertIsNotNone(matched)
        self.assertEqual(matched.id, se.id)

    async def test_linked_by_name_prefix_when_hash_drifts(self):
        """The stored template config and the game's re-emission can differ in
        key shape (Location/Translation, VehicleKeys) — same route, different
        hash. The IR-suffix name match must rescue the link."""
        se = await self._make_scheduled_event(
            "Get the Priest", _ROUTE_A, start_delta_hours=-1, end_delta_hours=1
        )
        race_setup = await self._race_setup(_ROUTE_A_TRANSLATED)
        matched = await match_scheduled_event("Get the Priest - IR - 620", race_setup)
        self.assertIsNotNone(matched)
        self.assertEqual(matched.id, se.id)

    async def test_player_event_stays_unlinked(self):
        """A player ad-hoc event whose name only coincidentally shares a prefix
        fragment must NOT match a scheduled event."""
        await self._make_scheduled_event(
            "Get the Priest", _ROUTE_A, start_delta_hours=-1, end_delta_hours=1
        )
        race_setup = await self._race_setup(_ROUTE_A_TRANSLATED)
        matched = await match_scheduled_event("Get the Priests Private Run", race_setup)
        self.assertIsNone(matched)

    async def test_name_match_ignored_outside_window(self):
        await self._make_scheduled_event(
            "Get the Priest", _ROUTE_A, start_delta_hours=2, end_delta_hours=3
        )
        race_setup = await self._race_setup(_ROUTE_A_TRANSLATED)
        matched = await match_scheduled_event("Get the Priest - IR - 620", race_setup)
        self.assertIsNone(matched)
