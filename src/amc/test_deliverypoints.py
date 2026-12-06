"""Tests for the delivery-point board poller (amc.deliverypoints).

The poller runs every 30s and rewrites every storage row in one
``ON CONFLICT DO UPDATE`` batch, so a single payload quirk that duplicates a
conflict key takes the whole board down until it stops appearing:

- pak-added points that never registered a GUID report ``"0" * 32`` for every
  site, collapsing several points onto one primary key (live incident: five
  sites, ``ProgrammingError: ON CONFLICT DO UPDATE command cannot affect row a
  second time``, every 30s, storage amounts frozen for the whole board);
- the same GUID can be listed twice in one payload.

These tests pin that a poll with unusable GUIDs still updates the healthy
points and never raises.
"""

import asyncio
from unittest.mock import AsyncMock, patch

from django.contrib.gis.geos import Point
from django.test import TestCase

from amc.deliverypoints import is_addressable_guid, monitor_deliverypoints
from amc.models import DeliveryPoint, DeliveryPointStorage

ZERO_GUID = "0" * 32


def _inv(name, cargo_key, amount):
    return {
        "amount": amount,
        "max_amount": 100,
        "cargo": {"name": name, "cargo_key": cargo_key},
    }


def _site(guid, name, location="X=1 Y=2 Z=3", inputs=None, outputs=None):
    return {
        "guid": guid,
        "name": name,
        "location": location,
        "InputInventory": {str(i): inv for i, inv in enumerate(inputs or [])},
        "OutputInventory": {str(i): inv for i, inv in enumerate(outputs or [])},
        "Deliveries": {},
    }


class DeliveryPointGuidTests(TestCase):
    def setUp(self):
        self._guids = []

    def tearDown(self):
        asyncio.run(self._cleanup())

    async def _cleanup(self):
        if not self._guids:
            return
        await DeliveryPointStorage.objects.filter(
            delivery_point_id__in=self._guids
        ).adelete()
        await DeliveryPoint.objects.filter(guid__in=self._guids).adelete()

    async def _poll(self, payload):
        with patch(
            "amc.deliverypoints.get_deliverypoints",
            new=AsyncMock(return_value={"succeeded": True, "data": payload}),
        ):
            await monitor_deliverypoints({"http_client": None})

    def test_is_addressable_guid(self):
        self.assertFalse(is_addressable_guid(ZERO_GUID))
        self.assertFalse(is_addressable_guid(""))
        self.assertTrue(is_addressable_guid("0000abcd" + "0" * 24))

    def test_points_without_guid_do_not_break_the_poll(self):
        """Zero-GUID sites are skipped; healthy points still sync in full."""

        async def _body():
            real_guid = "aa11bb22cc33dd44ee55ff6600112233"
            payload_guid = real_guid.upper()
            self._guids += [ZERO_GUID, real_guid]
            payload = {
                "0": _site(
                    ZERO_GUID,
                    "Idle Launch Pad",
                    location="X=-10 Y=-20 Z=-30",
                    inputs=[_inv("Fuel", "Fuel", 0)],
                ),
                "1": _site(
                    ZERO_GUID,
                    "Missile Assembly Plant",
                    location="X=40 Y=50 Z=60",
                    inputs=[
                        _inv("Fuel", "Fuel", 0),
                        _inv("Container 20ft", "Container_20ft_01", 0),
                    ],
                ),
                "2": _site(
                    payload_guid,
                    "Uranium Enrichment Plant",
                    inputs=[_inv("Fuel", "Fuel", 42)],
                    outputs=[_inv("BrickPallet", "BrickPallet", 7)],
                ),
            }

            try:
                await self._poll(payload)

                self.assertFalse(
                    await DeliveryPoint.objects.filter(guid=ZERO_GUID).aexists(),
                    "a zero-GUID point must not be stored under a shared key",
                )
                dp = await DeliveryPoint.objects.aget(guid=real_guid)
                self.assertEqual(dp.name, "Uranium Enrichment Plant")
                self.assertEqual(dp.coord.coords, (1.0, 2.0, 3.0))

                amounts = {
                    (s.kind, s.cargo_key): s.amount
                    async for s in DeliveryPointStorage.objects.filter(
                        delivery_point_id=real_guid
                    )
                }
                self.assertEqual(
                    amounts,
                    {("IN", "Fuel"): 42, ("OU", "BrickPallet"): 7},
                )
            finally:
                await self._cleanup()
                self._guids = []

        asyncio.run(_body())

    def test_existing_zero_guid_row_is_marked_removed(self):
        """A zero-GUID row left by the old code is retired, not updated."""

        async def _body():
            self._guids += [ZERO_GUID]
            await DeliveryPoint.objects.acreate(
                guid=ZERO_GUID,
                name="Missile Assembly Plant",
                coord=Point(1, 2, 3, srid=3857),
            )
            try:
                await self._poll({"0": _site(ZERO_GUID, "Missile Assembly Plant")})
                dp = await DeliveryPoint.objects.aget(guid=ZERO_GUID)
                self.assertTrue(dp.removed)
            finally:
                await self._cleanup()
                self._guids = []

        asyncio.run(_body())

    def test_duplicate_guid_in_payload_is_processed_once(self):
        """Two entries for one GUID collapse to the first instead of doubling rows."""

        async def _body():
            guid = "bb22cc33dd44ee55ff66001122334455"
            payload_guid = guid.upper()
            self._guids += [guid]
            payload = {
                "0": _site(
                    payload_guid, "Dasa Checkpoint", inputs=[_inv("Fuel", "Fuel", 10)]
                ),
                "1": _site(
                    payload_guid, "Dasa Checkpoint", inputs=[_inv("Fuel", "Fuel", 20)]
                ),
            }
            try:
                await self._poll(payload)
                storages = [
                    s
                    async for s in DeliveryPointStorage.objects.filter(
                        delivery_point_id=guid
                    )
                ]
                self.assertEqual(len(storages), 1)
                self.assertEqual(storages[0].amount, 10)
            finally:
                await self._cleanup()
                self._guids = []

        asyncio.run(_body())
