"""Tests for dashboard vehicles, catalog, rentals, and decals endpoints.

Covers EP-15..EP-18, EP-47, EP-64..EP-68, and GET /vehicles/catalog.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_vehicles_routes as MODULE
from amc.enums import VehiclePartSlot
from amc.models import (
    CharacterVehicle,
    Company,
    DashboardAuditLog,
    PoliceSession,
    VehicleDealership,
    VehicleDecal,
)
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)


@contextmanager
def _client():
    router = MODULE.dashboard_vehicles_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _cleanup(
    fixtures: DashboardFixtures,
    *,
    vehicle_ids: list[int] | None = None,
    company_ids: list[int] | None = None,
    decal_ids: list[int] | None = None,
    dealership_ids: list[int] | None = None,
) -> None:
    player_ids = list(fixtures.tracked_players)
    char_ids = list(fixtures.tracked_characters)
    if vehicle_ids:
        await CharacterVehicle.objects.filter(pk__in=vehicle_ids).adelete()
    if char_ids:
        await CharacterVehicle.objects.filter(character_id__in=char_ids).adelete()
        await PoliceSession.objects.filter(character_id__in=char_ids).adelete()
        await Company.objects.filter(owner_id__in=char_ids).adelete()
    if company_ids:
        await Company.objects.filter(pk__in=company_ids).adelete()
    if decal_ids:
        await VehicleDecal.objects.filter(pk__in=decal_ids).adelete()
    if dealership_ids:
        await VehicleDealership.objects.filter(pk__in=dealership_ids).adelete()
    if player_ids:
        await VehicleDecal.objects.filter(player_id__in=player_ids).adelete()
        await DashboardAuditLog.objects.filter(actor_player_id__in=player_ids).adelete()
    await fixtures.cleanup()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


# ---------------------------------------------------------------------------
# Auth gates & IDOR
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_vehicles_endpoints_require_auth_and_membership():
    fixtures = DashboardFixtures()
    try:
        non_member = await fixtures.make_member(character_names=["NonMember"])
        non_member_token = signed_token(non_member, member=False)

        endpoints = [
            ("get", "/vehicles"),
            ("get", "/vehicles/catalog"),
            ("get", "/vehicles/1"),
            ("get", "/vehicles/1/parts"),
            ("get", "/decals"),
            ("get", "/rentals"),
            ("post", "/vehicles/1/rental"),
            ("post", "/vehicles/1/rent"),
            ("post", "/vehicles/1/despawn"),
            ("patch", "/vehicles/1"),
            ("delete", "/decals/1"),
        ]
        with _client() as client:
            for method, path in endpoints:
                fn = getattr(client, method)
                unauth = await cast(Any, fn(path))
                assert unauth.status_code == 401, f"{method} {path} should 401"

                denied = await cast(Any, fn(path, headers=_headers(non_member_token)))
                assert denied.status_code == 403, f"{method} {path} should 403"
                assert denied.json() == {"error": "not_member"}
    finally:
        await _cleanup(fixtures)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_idor_foreign_character_and_foreign_resources_rejected():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    decal_ids: list[int] = []
    try:
        async with isolated_finance_state():
            caller = await fixtures.make_member(character_names=["CallerDriver"])
            victim = await fixtures.make_other_player(character_names=["VictimDriver"])
            victim_char = await victim.characters.afirst()
            assert victim_char is not None

            victim_vehicle = await CharacterVehicle.objects.acreate(
                character=victim_char,
                vehicle_id=9001,
                alias="VictimRide",
                config={
                    "VehicleName": "Elisa2",
                    "AssetPath": "/Game/Cars/Models/Elisa2/Elisa2.Elisa2_C",
                    "Parts": [],
                },
            )
            vehicle_ids.append(victim_vehicle.pk)

            victim_decal = await VehicleDecal.objects.acreate(
                name="VictimLivery",
                player=victim,
                hash="deadbeef12345678",
                vehicle_key="Elisa2",
                config={"DecalLayers": []},
            )
            decal_ids.append(victim_decal.pk)

            token = signed_token(caller, member=True)

            with _client() as client:
                # Foreign character_guid on list/detail/mutations -> 403 invalid_character
                for path in (
                    f"/vehicles?character_guid={victim_char.guid}",
                    f"/rentals?character_guid={victim_char.guid}",
                    f"/vehicles/{victim_vehicle.pk}?character_guid={victim_char.guid}",
                    f"/vehicles/{victim_vehicle.pk}/parts?character_guid={victim_char.guid}",
                ):
                    r = await cast(Any, client.get(path, headers=_headers(token)))
                    assert r.status_code == 403
                    assert r.json() == {"error": "invalid_character"}

                for path in (
                    f"/vehicles/{victim_vehicle.pk}/rental",
                    f"/vehicles/{victim_vehicle.pk}/rent",
                    f"/vehicles/{victim_vehicle.pk}/despawn",
                ):
                    r = await cast(
                        Any,
                        client.post(
                            path,
                            json={"character_guid": victim_char.guid},
                            headers=_headers(token),
                        ),
                    )
                    assert r.status_code == 403
                    assert r.json() == {"error": "invalid_character"}

                r_patch_char = await cast(
                    Any,
                    client.patch(
                        f"/vehicles/{victim_vehicle.pk}",
                        json={"alias": "Hijack", "character_guid": victim_char.guid},
                        headers=_headers(token),
                    ),
                )
                assert r_patch_char.status_code == 403
                assert r_patch_char.json() == {"error": "invalid_character"}

                # Foreign vehicle ID with own character -> 403 forbidden
                for path in (
                    f"/vehicles/{victim_vehicle.pk}",
                    f"/vehicles/{victim_vehicle.pk}/parts",
                ):
                    r = await cast(Any, client.get(path, headers=_headers(token)))
                    assert r.status_code == 403
                    assert r.json() == {"error": "forbidden"}

                r_rental = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{victim_vehicle.pk}/rental",
                        json={"rental": True},
                        headers=_headers(token),
                    ),
                )
                assert r_rental.status_code == 403
                assert r_rental.json() == {"error": "forbidden"}

                r_despawn = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{victim_vehicle.pk}/despawn",
                        json={},
                        headers=_headers(token),
                    ),
                )
                assert r_despawn.status_code == 403
                assert r_despawn.json() == {"error": "forbidden"}

                r_patch = await cast(
                    Any,
                    client.patch(
                        f"/vehicles/{victim_vehicle.pk}",
                        json={"alias": "Mine"},
                        headers=_headers(token),
                    ),
                )
                assert r_patch.status_code == 403
                assert r_patch.json() == {"error": "forbidden"}

                # Foreign decal delete -> 403 forbidden
                r_del = await cast(
                    Any,
                    client.delete(
                        f"/decals/{victim_decal.pk}", headers=_headers(token)
                    ),
                )
                assert r_del.status_code == 403
                assert r_del.json() == {"error": "forbidden"}
                assert await VehicleDecal.objects.filter(pk=victim_decal.pk).aexists()
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids, decal_ids=decal_ids)


# ---------------------------------------------------------------------------
# EP-15, EP-16, Catalog: List, Detail, Company Ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_list_and_detail_vehicles_includes_owned_company_vehicles():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    company_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Boss", "Alt"])
        chars = [c async for c in player.characters.order_by("id")]
        boss, alt = chars[0], chars[1]

        other = await fixtures.make_other_player(character_names=["Rival"])
        rival = await other.characters.afirst()
        assert rival is not None

        owned_company = await Company.objects.acreate(
            name="Jeju Logistics",
            owner=boss,
            is_corp=True,
            first_seen_at=timezone.now(),
            guid="COMP0000000000000000000000000001",
        )
        company_ids.append(owned_company.pk)

        rival_company = await Company.objects.acreate(
            name="Rival Haulers",
            owner=rival,
            is_corp=True,
            first_seen_at=timezone.now(),
            guid="COMP0000000000000000000000000002",
        )
        company_ids.append(rival_company.pk)

        personal_v = await CharacterVehicle.objects.acreate(
            character=boss,
            vehicle_id=101,
            alias="Weekend Elisa",
            rental=False,
            location=Point(100.0, 200.0, 10.0, srid=0),
            config={
                "VehicleName": "Elisa2",
                "AssetPath": "/Game/Cars/Models/Elisa2/Elisa2.Elisa2_C",
                "Parts": [{"Key": "SmallBlock_240HP", "Slot": 2}],
                "Decal": {"DecalLayers": [{"DecalKey": "Stripe"}]},
            },
        )
        vehicle_ids.append(personal_v.pk)

        company_v = await CharacterVehicle.objects.acreate(
            character=None,
            company_guid=owned_company.guid,
            vehicle_id=202,
            alias="Fleet Semi",
            rental=True,
            spawn_on_restart=True,
            config={
                "VehicleName": "FL1",
                "AssetPath": "/Game/Cars/Models/FL1/FL1.FL1_C",
                "CompanyGuid": owned_company.guid,
                "CompanyName": "Jeju Logistics",
                "Parts": [],
            },
        )
        vehicle_ids.append(company_v.pk)

        alt_v = await CharacterVehicle.objects.acreate(
            character=alt,
            vehicle_id=303,
            config={
                "VehicleName": "Hana",
                "AssetPath": "/Game/Cars/Models/Hana/Hana.Hana_C",
                "Parts": [],
            },
        )
        vehicle_ids.append(alt_v.pk)

        rival_v = await CharacterVehicle.objects.acreate(
            character=None,
            company_guid=rival_company.guid,
            vehicle_id=404,
            config={
                "VehicleName": "Titan",
                "AssetPath": "/Game/Cars/Models/Titan/Titan.Titan_C",
                "CompanyName": "Rival Haulers",
                "Parts": [],
            },
        )
        vehicle_ids.append(rival_v.pk)

        token = signed_token(player, member=True)
        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/vehicles?character_guid={boss.guid}",
                    headers=_headers(token),
                ),
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["character_guid"] == boss.guid
            assert data["character_name"] == "Boss"
            returned_ids = {item["id"] for item in data["items"]}
            assert returned_ids == {personal_v.pk, company_v.pk}

            by_id = {item["id"]: item for item in data["items"]}
            assert by_id[personal_v.pk]["vehicle_key"] == "Elisa2"
            assert by_id[personal_v.pk]["label"] == "Elisa 2"
            assert by_id[personal_v.pk]["is_company"] is False
            assert by_id[personal_v.pk]["has_decal"] is True
            assert by_id[personal_v.pk]["parts_count"] == 1
            assert by_id[personal_v.pk]["cost"] == 20000

            assert by_id[company_v.pk]["vehicle_key"] == "SemiTruck_01"
            assert by_id[company_v.pk]["is_company"] is True
            assert by_id[company_v.pk]["company_name"] == "Jeju Logistics"
            assert by_id[company_v.pk]["rental"] is True

            # Detail for owned company vehicle succeeds
            detail_resp = await cast(
                Any,
                client.get(
                    f"/vehicles/{company_v.pk}?character_guid={boss.guid}",
                    headers=_headers(token),
                ),
            )
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["id"] == company_v.pk
            assert detail["is_company"] is True
            assert detail["company_name"] == "Jeju Logistics"

            # Alt character cannot manage Boss's company vehicle when explicitly scoped
            alt_forbidden = await cast(
                Any,
                client.get(
                    f"/vehicles/{company_v.pk}?character_guid={alt.guid}",
                    headers=_headers(token),
                ),
            )
            assert alt_forbidden.status_code == 403
            assert alt_forbidden.json() == {"error": "forbidden"}

            # Missing vehicle -> 404
            missing = await cast(
                Any,
                client.get("/vehicles/9999999", headers=_headers(token)),
            )
            assert missing.status_code == 404
            assert missing.json() == {"error": "not_found"}
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids, company_ids=company_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_vehicle_catalog_static_route_returns_catalog_and_dealership_counts():
    fixtures = DashboardFixtures()
    dealership_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Shopper"])
        token = signed_token(player, member=True)

        d1 = await VehicleDealership.objects.acreate(
            vehicle_key="Elisa2",
            location=Point(10.0, 20.0, 0.0, srid=0),
            yaw=90.0,
            notes="Jeju City Dealer",
        )
        dealership_ids.append(d1.pk)

        with _client() as client:
            resp = await cast(
                Any, client.get("/vehicles/catalog", headers=_headers(token))
            )
        assert resp.status_code == 200
        payload = resp.json()
        items = payload["items"]
        assert len(items) > 50
        elisa2 = next((i for i in items if i["key"] == "Elisa2"), None)
        assert elisa2 is not None
        assert elisa2["label"] == "Elisa 2"
        assert elisa2["cost"] == 20000
        assert elisa2["dealership_count"] >= 1
    finally:
        await _cleanup(fixtures, dealership_ids=dealership_ids)


# ---------------------------------------------------------------------------
# EP-17: Parts, power, weight, mod detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_vehicle_parts_returns_power_and_custom_part_flags():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Tuner"])
        character = await player.characters.afirst()
        assert character is not None

        vehicle = await CharacterVehicle.objects.acreate(
            character=character,
            vehicle_id=505,
            config={
                "VehicleName": "Elisa2",
                "AssetPath": "/Game/Cars/Models/Elisa2/Elisa2.Elisa2_C",
                "Parts": [
                    {
                        "Key": "SmallBlock_240HP",
                        "Slot": VehiclePartSlot.Engine.value,
                        "Damage": 0.0,
                    },
                    {
                        "Key": "Turbocharger_Stage1",
                        "Slot": VehiclePartSlot.Turbocharger.value,
                        "Damage": 0.1,
                    },
                    {
                        "Key": "FD3_5",
                        "Slot": VehiclePartSlot.FinalDriveRatio.value,
                    },
                    {
                        "Key": "MyModdedSuperPart",
                        "Slot": VehiclePartSlot.Transmission.value,
                    },
                ],
            },
        )
        vehicle_ids.append(vehicle.pk)

        token = signed_token(player, member=True)
        fake_stock = {"smallblock_240hp", "turbocharger_stage1", "fd3_5"}

        with patch("amc.mod_detection.get_stock_part_keys", return_value=fake_stock):
            with _client() as client:
                resp = await cast(
                    Any,
                    client.get(
                        f"/vehicles/{vehicle.pk}/parts?character_guid={character.guid}",
                        headers=_headers(token),
                    ),
                )

        assert resp.status_code == 200
        data = resp.json()
        assert data["vehicle_id"] == vehicle.pk
        assert data["modded"] is True
        assert len(data["parts"]) == 4
        assert len(data["custom_parts"]) == 1
        assert data["custom_parts"][0]["key"] == "MyModdedSuperPart"

        parts_by_key = {p["key"]: p for p in data["parts"]}
        assert parts_by_key["FD3_5"]["final_drive_ratio"] == "3.5"
        assert parts_by_key["MyModdedSuperPart"]["is_custom"] is True
        assert parts_by_key["SmallBlock_240HP"]["is_custom"] is False

        assert data["power"]["engine_key"] == "SmallBlock_240HP"
        assert data["power"]["peak_hp"] is not None
        assert data["power"]["peak_hp"] > 0
        assert "weight" in data
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids)


# ---------------------------------------------------------------------------
# EP-18 & EP-68: Decals list + delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_decals_list_and_delete():
    fixtures = DashboardFixtures()
    decal_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Painter"])
        other = await fixtures.make_other_player(character_names=["OtherPainter"])

        own_decal = await VehicleDecal.objects.acreate(
            name="Club Racing",
            player=player,
            hash="abc12345deadbeef",
            vehicle_key="Elisa2",
            private=False,
            price=2500,
            config={
                "DecalLayers": [
                    {"DecalKey": "Stripe01", "Color": {"R": 255, "G": 0, "B": 0, "A": 255}},
                    {"DecalKey": "Logo", "Color": {"R": 16, "G": 32, "B": 48, "A": 255}},
                ]
            },
        )
        decal_ids.append(own_decal.pk)

        other_decal = await VehicleDecal.objects.acreate(
            name="Not Yours",
            player=other,
            hash="fff0001112223334",
            vehicle_key="Koma",
            private=False,
            config={"DecalLayers": []},
        )
        decal_ids.append(other_decal.pk)

        token = signed_token(player, member=True)
        with _client() as client:
            list_resp = await cast(Any, client.get("/decals", headers=_headers(token)))
            assert list_resp.status_code == 200
            items = list_resp.json()["items"]
            assert [item["id"] for item in items] == [own_decal.pk]
            assert items[0]["name"] == "Club Racing"
            assert items[0]["hash"] == "abc12345deadbeef"
            assert items[0]["vehicle_label"] == "Elisa 2"
            assert items[0]["layers_count"] == 2
            assert items[0]["preview_colors"] == ["#ff0000", "#102030"]
            assert items[0]["can_apply"] is True

            del_resp = await cast(
                Any, client.delete(f"/decals/{own_decal.pk}", headers=_headers(token))
            )
            assert del_resp.status_code == 200
            assert del_resp.json()["status"] == "deleted"
            assert not await VehicleDecal.objects.filter(pk=own_decal.pk).aexists()

            missing_resp = await cast(
                Any, client.delete(f"/decals/{own_decal.pk}", headers=_headers(token))
            )
            assert missing_resp.status_code == 404

        audit = await DashboardAuditLog.objects.filter(
            actor_player=player, action="decal.delete", outcome="ok"
        ).afirst()
        assert audit is not None
        assert audit.target_id == str(own_decal.pk)
    finally:
        await _cleanup(fixtures, decal_ids=decal_ids)


# ---------------------------------------------------------------------------
# EP-47, EP-64, EP-65, EP-66, EP-67: Rentals, Toggle, Rent, Despawn, Patch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rentals_list_and_toggle_rental():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["FleetOwner"])
        char = await player.characters.afirst()
        assert char is not None

        other = await fixtures.make_other_player(character_names=["MarketHost"])
        other_char = await other.characters.afirst()
        assert other_char is not None

        own_car = await CharacterVehicle.objects.acreate(
            character=char,
            vehicle_id=601,
            alias="Daily Driver",
            rental=False,
            config={
                "VehicleName": "Elisa2",
                "AssetPath": "/Game/Cars/Models/Elisa2/Elisa2.Elisa2_C",
                "Parts": [],
            },
        )
        vehicle_ids.append(own_car.pk)

        market_car = await CharacterVehicle.objects.acreate(
            character=other_char,
            vehicle_id=602,
            alias="Community Hauler",
            rental=True,
            config={
                "VehicleName": "Titan",
                "AssetPath": "/Game/Cars/Models/Titan/Titan.Titan_C",
                "Parts": [],
            },
        )
        vehicle_ids.append(market_car.pk)

        token = signed_token(player, member=True)
        with _client() as client:
            # Toggle on
            on_resp = await cast(
                Any,
                client.post(
                    f"/vehicles/{own_car.pk}/rental",
                    json={"rental": True, "character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert on_resp.status_code == 200
            assert on_resp.json()["rental"] is True
            await own_car.arefresh_from_db()
            assert own_car.rental is True
            assert own_car.spawn_on_restart is True

            # Rentals list partitions own vs market
            rentals_resp = await cast(
                Any,
                client.get(
                    f"/rentals?character_guid={char.guid}", headers=_headers(token)
                ),
            )
            assert rentals_resp.status_code == 200
            rdata = rentals_resp.json()
            assert [v["id"] for v in rdata["own"]] == [own_car.pk]
            assert any(v["id"] == market_car.pk for v in rdata["market"])
            assert all(v["id"] != own_car.pk for v in rdata["market"])

            # Toggle off calls best-effort despawn_by_tag when mod URL is configured
            despawn_tag_mock = AsyncMock()
            with (
                override_settings(MOD_SERVER_API_URL="http://127.0.0.1:9999"),
                patch.object(MODULE, "despawn_by_tag", despawn_tag_mock),
            ):
                off_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{own_car.pk}/rental",
                        json={"rental": False, "character_guid": char.guid},
                        headers=_headers(token),
                    ),
                )
            assert off_resp.status_code == 200
            assert off_resp.json()["rental"] is False
            despawn_tag_mock.assert_awaited_once()
            assert despawn_tag_mock.call_args.args[1] == f"rental-{own_car.pk}"

            await own_car.arefresh_from_db()
            assert own_car.rental is False
            assert own_car.spawn_on_restart is False

        audits = await DashboardAuditLog.objects.filter(
            actor_player=player, action="vehicle.rental_toggle", outcome="ok"
        ).acount()
        assert audits == 2
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rent_vehicle_enforces_online_gate_and_spawns_vehicle():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    try:
        renter = await fixtures.make_member(character_names=["RenterOne"])
        renter_char = await renter.characters.afirst()
        assert renter_char is not None

        host = await fixtures.make_other_player(character_names=["HostOne"])
        host_char = await host.characters.afirst()
        assert host_char is not None

        rental_car = await CharacterVehicle.objects.acreate(
            character=host_char,
            vehicle_id=701,
            rental=True,
            config={
                "VehicleName": "Vista",
                "AssetPath": "/Game/Cars/Models/Vista/Vista.Vista_C",
                "Parts": [],
                "Customization": None,
                "Decal": None,
                "Location": {"X": 1.0, "Y": 2.0, "Z": 3.0},
            },
        )
        vehicle_ids.append(rental_car.pk)

        non_rental = await CharacterVehicle.objects.acreate(
            character=host_char,
            vehicle_id=702,
            rental=False,
            config={"VehicleName": "Vista", "Parts": []},
        )
        vehicle_ids.append(non_rental.pk)

        token = signed_token(renter, member=True)
        spawn_mock = AsyncMock()

        # 1. Offline character -> 409 offline BEFORE any mod call
        with (
            patch.object(
                MODULE,
                "require_online_character",
                AsyncMock(return_value=(None, (409, {"error": "offline"}))),
            ),
            patch.object(MODULE, "spawn_registered_vehicle", spawn_mock),
        ):
            with _client() as client:
                off_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{rental_car.pk}/rent",
                        json={"character_guid": renter_char.guid},
                        headers=_headers(token),
                    ),
                )
        assert off_resp.status_code == 409
        assert off_resp.json() == {"error": "offline"}
        spawn_mock.assert_not_awaited()

        # 2. Online character + non-rental -> 409 not_for_rental
        with (
            override_settings(MOD_SERVER_API_URL="http://127.0.0.1:9999"),
            patch.object(
                MODULE,
                "require_online_character",
                AsyncMock(return_value=(renter_char, None)),
            ),
            patch.object(MODULE, "spawn_registered_vehicle", spawn_mock),
        ):
            with _client() as client:
                not_rent_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{non_rental.pk}/rent",
                        json={"character_guid": renter_char.guid},
                        headers=_headers(token),
                    ),
                )
        assert not_rent_resp.status_code == 409
        assert not_rent_resp.json() == {"error": "not_for_rental"}
        spawn_mock.assert_not_awaited()

        # 3. Online character + valid rental -> spawns at player location
        with (
            override_settings(MOD_SERVER_API_URL="http://127.0.0.1:9999"),
            patch.object(
                MODULE,
                "require_online_character",
                AsyncMock(return_value=(renter_char, None)),
            ),
            patch.object(
                MODULE,
                "get_player_mod",
                AsyncMock(return_value={"Location": {"X": 100.0, "Y": 200.0, "Z": 300.0}}),
            ),
            patch.object(MODULE, "spawn_registered_vehicle", spawn_mock),
        ):
            with _client() as client:
                ok_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{rental_car.pk}/rent",
                        json={"character_guid": renter_char.guid},
                        headers=_headers(token),
                    ),
                )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "rented"
        spawn_mock.assert_awaited_once()
        assert spawn_mock.call_args.args[2] == {"X": 100.0, "Y": 200.0, "Z": 200.0}
        assert spawn_mock.call_args.kwargs["driver_guid"] == renter_char.guid
        assert f"rental-{rental_car.pk}" in spawn_mock.call_args.kwargs["tags"]

        ok_audit = await DashboardAuditLog.objects.filter(
            actor_player=renter, action="vehicle.rent", outcome="ok"
        ).afirst()
        assert ok_audit is not None
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_despawn_vehicle_enforces_online_gate_and_calls_mod_api():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Despawner"])
        char = await player.characters.afirst()
        assert char is not None

        vehicle = await CharacterVehicle.objects.acreate(
            character=char,
            vehicle_id=801,
            rental=True,
            config={"VehicleName": "Nimo", "Parts": []},
        )
        vehicle_ids.append(vehicle.pk)

        token = signed_token(player, member=True)
        despawn_mock = AsyncMock()
        despawn_tag_mock = AsyncMock()

        # 1. Offline -> 409 offline BEFORE any mod call
        with (
            patch.object(
                MODULE,
                "require_online_character",
                AsyncMock(return_value=(None, (409, {"error": "offline"}))),
            ),
            patch.object(MODULE, "despawn_player_vehicle", despawn_mock),
        ):
            with _client() as client:
                off_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{vehicle.pk}/despawn",
                        json={"character_guid": char.guid},
                        headers=_headers(token),
                    ),
                )
        assert off_resp.status_code == 409
        assert off_resp.json() == {"error": "offline"}
        despawn_mock.assert_not_awaited()

        # 2. Online -> despawns player vehicle and rental tag
        with (
            override_settings(MOD_SERVER_API_URL="http://127.0.0.1:9999"),
            patch.object(
                MODULE,
                "require_online_character",
                AsyncMock(return_value=(char, None)),
            ),
            patch.object(MODULE, "despawn_player_vehicle", despawn_mock),
            patch.object(MODULE, "despawn_by_tag", despawn_tag_mock),
        ):
            with _client() as client:
                ok_resp = await cast(
                    Any,
                    client.post(
                        f"/vehicles/{vehicle.pk}/despawn",
                        json={"character_guid": char.guid},
                        headers=_headers(token),
                    ),
                )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "despawned"
        despawn_mock.assert_awaited_once()
        assert despawn_mock.call_args.args[1] == str(char.guid)
        despawn_tag_mock.assert_awaited_once()
        assert despawn_tag_mock.call_args.args[1] == f"rental-{vehicle.pk}"

        audit = await DashboardAuditLog.objects.filter(
            actor_player=player, action="vehicle.despawn", outcome="ok"
        ).afirst()
        assert audit is not None
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids)


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_vehicle_alias_validates_length_and_audits():
    fixtures = DashboardFixtures()
    vehicle_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Namer"])
        char = await player.characters.afirst()
        assert char is not None

        vehicle = await CharacterVehicle.objects.acreate(
            character=char,
            vehicle_id=901,
            alias="Old Alias",
            config={"VehicleName": "Muhan", "Parts": []},
        )
        vehicle_ids.append(vehicle.pk)

        token = signed_token(player, member=True)
        with _client() as client:
            # Too long (> 32 chars) -> 422
            too_long = await cast(
                Any,
                client.patch(
                    f"/vehicles/{vehicle.pk}",
                    json={"alias": "X" * 33, "character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert too_long.status_code == 422
            assert too_long.json() == {"error": "alias_too_long"}

            # Valid update
            ok_resp = await cast(
                Any,
                client.patch(
                    f"/vehicles/{vehicle.pk}",
                    json={"alias": "  Track Spec  ", "character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["alias"] == "Track Spec"
            await vehicle.arefresh_from_db()
            assert vehicle.alias == "Track Spec"

            # Blank clears alias to None
            clear_resp = await cast(
                Any,
                client.patch(
                    f"/vehicles/{vehicle.pk}",
                    json={"alias": "   ", "character_guid": char.guid},
                    headers=_headers(token),
                ),
            )
            assert clear_resp.status_code == 200
            assert clear_resp.json()["alias"] is None
            await vehicle.arefresh_from_db()
            assert vehicle.alias is None

        audits = await DashboardAuditLog.objects.filter(
            actor_player=player, action="vehicle.alias_update", outcome="ok"
        ).acount()
        assert audits == 2
    finally:
        await _cleanup(fixtures, vehicle_ids=vehicle_ids)
