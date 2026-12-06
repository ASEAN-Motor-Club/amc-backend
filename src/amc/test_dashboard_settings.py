"""Tests for ``PATCH /api/dashboard/settings/language`` (EP-61).

Plain async pytest functions rather than Django TestCase wrappers: async ORM
writes commit outside TestCase rollback, so the fixture rows are deleted
explicitly in ``finally`` blocks.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from django.contrib.gis.geos import Point, Polygon
from django.test import override_settings
from django.utils import timezone
from ninja.testing import TestAsyncClient
from psycopg.types.range import Range

from amc.api import dashboard_routes, dashboard_settings_routes
from amc.enums import CargoKey
from amc.models import (
    Character,
    CharacterLocation,
    DashboardAuditLog,
    Delivery,
    DeliveryJob,
    DeliveryJobTemplate,
    DeliveryPoint,
    Player,
    PlayerStatusLog,
    PoliceSession,
    SubsidyArea,
    SubsidyRule,
    Wanted,
)
from amc.test_dashboard_helpers import (
    DashboardFixtures,
    isolated_finance_state,
    signed_token,
)
from amc_finance.models import Account


@contextmanager
def _client():
    """Restore ``router.api`` after TestAsyncClient attaches a throwaway API.

    Without it a later import of ``amc_backend.urls`` fails with
    ``Router has already been attached to API``.
    """
    router = dashboard_settings_routes.dashboard_settings_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _stored_language(player_id: int) -> str | None:
    return (
        await Player.objects.filter(pk=player_id)
        .values_list("language", flat=True)
        .aget()
    )


# alias -> stored locale, mirroring amc.commands.language.cmd_language.
ALIASES = [
    ("en", "en-gb"),
    ("en-gb", "en-gb"),
    ("id", "id"),
    ("indonesia", "id"),
    ("indonesian", "id"),
    ("zh", "zh-hans"),
    ("zh-hans", "zh-hans"),
    ("cn", "zh-hans"),
    ("chinese", "zh-hans"),
]


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("alias,stored", ALIASES)
async def test_patch_language_aliases_normalise_and_persist(alias, stored):
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        with _client() as client:
            response = await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={"language": alias},
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert response.status_code == 200
        body = response.json()
        assert body["language"] == stored
        assert body["label"]
        # The mutation landed on the player row, not just the response.
        assert await _stored_language(player.pk) == stored
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_language_is_case_insensitive():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        with _client() as client:
            response = await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={"language": "INDONESIAN"},
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert response.status_code == 200
        assert response.json()["language"] == "id"
        assert await _stored_language(player.pk) == "id"
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_language_junk_returns_422_and_does_not_write():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        before = await _stored_language(player.pk)
        with _client() as client:
            response = await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={"language": "klingon"},
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert response.status_code == 422
        assert response.json() == {"error": "invalid_language"}
        assert await _stored_language(player.pk) == before
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_language_non_member_returns_403():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        with _client() as client:
            response = await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={"language": "id"},
                    headers=_headers(signed_token(player, member=False)),
                ),
            )
        assert response.status_code == 403
        assert response.json() == {"error": "not_member"}
        assert await _stored_language(player.pk) != "id"
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_language_unauthenticated_returns_401():
    with _client() as client:
        response = await cast(
            Any, client.patch("/settings/language", json={"language": "id"})
        )
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_patch_language_mutates_only_the_jwt_player():
    """A body-supplied player id must be ignored: identity is JWT-only."""
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member()
        victim = await fixtures.make_other_player()
        victim_before = await _stored_language(victim.pk)
        assert victim_before != "zh-hans"

        with _client() as client:
            response = await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={
                        "language": "zh",
                        "player_id": victim.unique_id,
                        "unique_id": victim.unique_id,
                    },
                    headers=_headers(signed_token(caller, member=True)),
                ),
            )

        assert response.status_code == 200
        assert response.json()["language"] == "zh-hans"
        assert await _stored_language(caller.pk) == "zh-hans"
        # The other player's row is untouched.
        assert await _stored_language(victim.pk) == victim_before
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_settings_returns_the_stored_choice():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        with _client() as client:
            before = await cast(
                Any,
                client.get(
                    "/settings", headers=_headers(signed_token(player, member=True))
                ),
            )
            assert before.status_code == 200
            assert before.json()["language"] == "en-gb"
            assert before.json()["label"] == "English"

            await cast(
                Any,
                client.patch(
                    "/settings/language",
                    json={"language": "id"},
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            after = await cast(
                Any,
                client.get(
                    "/settings", headers=_headers(signed_token(player, member=True))
                ),
            )
        assert after.status_code == 200
        assert after.json() == {"language": "id", "label": "Bahasa Indonesia"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_settings_requires_membership():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member()
        with _client() as client:
            response = await cast(
                Any,
                client.get(
                    "/settings", headers=_headers(signed_token(player, member=False))
                ),
            )
        assert response.status_code == 403
        assert response.json() == {"error": "not_member"}
    finally:
        await fixtures.cleanup()



@contextmanager
def _main_client():
    router = dashboard_routes.dashboard_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/sessions"),
        ("get", "/character"),
        ("get", "/character/location"),
        ("get", "/deliveries/summary"),
        ("post", "/character/rename"),
        ("get", "/player"),
    ],
)
async def test_settings_endpoints_require_auth_and_membership(method, path):
    fixtures = DashboardFixtures()
    try:
        with _client() as client:
            unauth = await cast(Any, getattr(client, method))(path)
            assert unauth.status_code == 401

            player = await fixtures.make_member()
            non_member = await cast(Any, getattr(client, method))(
                path,
                headers=_headers(signed_token(player, member=False)),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_character_scoped_endpoints_reject_foreign_guid():
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member(character_names=["Alpha"])
        other = await fixtures.make_other_player(character_names=["Canary"])
        canary = await Character.objects.aget(player=other, name="Canary")
        headers = _headers(signed_token(caller, member=True))

        with _client() as client:
            for path in (
                f"/sessions?character_guid={canary.guid}",
                f"/character?character_guid={canary.guid}",
                f"/character/location?character_guid={canary.guid}",
                f"/deliveries/summary?character_guid={canary.guid}",
            ):
                resp = await cast(Any, client.get(path, headers=headers))
                assert resp.status_code == 403, path
                assert resp.json() == {"error": "invalid_character"}

            rename_resp = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": canary.guid, "name": "Hijack"},
                    headers=headers,
                ),
            )
            assert rename_resp.status_code == 403
            assert rename_resp.json() == {"error": "invalid_character"}
            await canary.arefresh_from_db()
            assert canary.name == "Canary"
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_sessions_returns_character_scoped_logs_and_total():
    fixtures = DashboardFixtures()
    session_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Alpha", "Beta"])
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        now = timezone.now()

        # Closed 90-minute session on Alpha
        s1 = await PlayerStatusLog.objects.acreate(
            character=alpha,
            host="main",
            timespan=Range(now - timedelta(hours=3), now - timedelta(minutes=90)),
        )
        # Active open session on Alpha
        s2 = await PlayerStatusLog.objects.acreate(
            character=alpha,
            host="main",
            timespan=Range(now - timedelta(minutes=20), None),
        )
        # Implausible 20-hour artifact on Alpha (excluded from total_seconds)
        s3 = await PlayerStatusLog.objects.acreate(
            character=alpha,
            host="main",
            timespan=Range(now - timedelta(days=2), now - timedelta(days=2) + timedelta(hours=20)),
        )
        # Closed session on Beta (must not leak into Alpha)
        s4 = await PlayerStatusLog.objects.acreate(
            character=beta,
            host="event",
            timespan=Range(now - timedelta(hours=5), now - timedelta(hours=4)),
        )
        session_ids.extend([s1.pk, s2.pk, s3.pk, s4.pk])

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/sessions?character_guid={alpha.guid}&days=30",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["character_guid"] == alpha.guid
        assert data["character_name"] == "Alpha"
        assert data["count"] == 3
        assert data["total_seconds"] == 5400
        assert len(data["sessions"]) == 3
        by_id = {row["id"]: row for row in data["sessions"]}
        assert by_id[s2.pk]["active"] is True
        assert by_id[s2.pk]["logout_at"] is None
        assert by_id[s1.pk]["duration_seconds"] == 5400
        assert by_id[s1.pk]["plausible"] is True
        assert by_id[s3.pk]["plausible"] is False
    finally:
        if session_ids:
            await PlayerStatusLog.objects.filter(pk__in=session_ids).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_character_sheet_returns_levels_flags_and_totals():
    fixtures = DashboardFixtures()
    police_id = None
    wanted_id = None
    delivery_ids: list[int] = []
    session_ids: list[int] = []
    try:
        async with isolated_finance_state():
            player = await fixtures.make_member(character_names=["Alpha"])
            alpha = await Character.objects.aget(player=player, name="Alpha")
            alpha.driver_level = 12
            alpha.truck_level = 8
            alpha.rp_mode = True
            alpha.reject_ubi = True
            alpha.gov_employee_until = timezone.now() + timedelta(hours=6)
            alpha.gov_employee_contributions = 1_000_000
            alpha.total_donations = 25_000
            alpha.saving_rate = Decimal("0.50")
            alpha.loan_repayment_rate = Decimal("0.20")
            alpha.credit_score = 145
            await alpha.asave()

            await Account.objects.acreate(
                character=alpha,
                book=Account.Book.BANK,
                account_type=Account.AccountType.LIABILITY,
                name="Checking Account",
                balance=Decimal("42000"),
            )
            police = await PoliceSession.objects.acreate(character=alpha)
            police_id = police.pk
            wanted = await Wanted.objects.acreate(
                character=alpha, wanted_remaining=250.0
            )
            wanted_id = wanted.pk
            delivery = await Delivery.objects.acreate(
                timestamp=timezone.now(),
                character=alpha,
                cargo_key=CargoKey.SmallBox,
                quantity=5,
                payment=1200,
                subsidy=300,
            )
            delivery_ids.append(delivery.pk)
            status_log = await PlayerStatusLog.objects.acreate(
                character=alpha,
                timespan=Range(
                    timezone.now() - timedelta(hours=2),
                    timezone.now() - timedelta(hours=1),
                ),
            )
            session_ids.append(status_log.pk)

            with _client() as client:
                resp = await cast(
                    Any,
                    client.get(
                        f"/character?character_guid={alpha.guid}",
                        headers=_headers(signed_token(player, member=True)),
                    ),
                )
            assert resp.status_code == 200
            data = resp.json()
            assert data["character_guid"] == alpha.guid
            assert data["name"] == "Alpha"
            assert data["levels"]["driver"] == 12
            assert data["levels"]["truck"] == 8
            assert data["levels"]["gov"] == 3
            assert data["flags"]["is_gov_employee"] is True
            assert data["flags"]["police_on_duty"] is True
            assert data["flags"]["rp_mode"] is True
            assert data["flags"]["reject_ubi"] is True
            assert data["flags"]["is_wanted"] is True
            assert data["flags"]["wanted_stars"] >= 1
            assert data["totals"]["bank_balance"] == 42000
            assert data["totals"]["total_donations"] == 25000
            assert data["totals"]["deliveries_count"] == 1
            assert data["totals"]["deliveries_payment"] == 1200
            assert data["totals"]["deliveries_subsidy"] == 300
            assert data["totals"]["total_session_seconds"] == 3600
            assert data["totals"]["saving_rate"] == pytest.approx(0.5)
            assert data["totals"]["loan_repayment_rate"] == pytest.approx(0.2)
            assert data["rename_policy"]["max_length"] == 20
            assert data["rename_policy"]["locked"] is False
    finally:
        if delivery_ids:
            await Delivery.objects.filter(pk__in=delivery_ids).adelete()
        if session_ids:
            await PlayerStatusLog.objects.filter(pk__in=session_ids).adelete()
        if wanted_id is not None:
            await Wanted.objects.filter(pk=wanted_id).adelete()
        if police_id is not None:
            await PoliceSession.objects.filter(pk=police_id).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_character_location_returns_zone_and_nearest_point():
    fixtures = DashboardFixtures()
    area_id = None
    point_guid = None
    loc_id = None
    try:
        player = await fixtures.make_member(character_names=["Alpha"])
        alpha = await Character.objects.aget(player=player, name="Alpha")

        area = await SubsidyArea.objects.acreate(
            name=f"Zone-{uuid4().hex[:6]}",
            polygon=Polygon(
                ((0, 0), (10000, 0), (10000, 10000), (0, 10000), (0, 0)),
                srid=3857,
            ),
        )
        area_id = area.pk

        point_guid = uuid4().hex[:16]
        dp = await DeliveryPoint.objects.acreate(
            guid=point_guid,
            name="Test Harbor Depot",
            coord=Point(5000, 5000, 100, srid=3857),
        )

        loc = await CharacterLocation.objects.acreate(
            character=alpha,
            location=Point(2500, 2500, 50, srid=0),
            vehicle_key="Towner",
        )
        loc_id = loc.pk

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/character/location?character_guid={alpha.guid}",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["character_guid"] == alpha.guid
        assert data["x"] == pytest.approx(2500.0)
        assert data["y"] == pytest.approx(2500.0)
        assert data["z"] == pytest.approx(50.0)
        assert data["zone"] == area.name
        assert data["region"] == area.name
        assert data["vehicle_key"] == "Towner"
        assert data["timestamp"] is not None
        assert dp.name is not None
        assert data["nearest_point"] is not None
    finally:
        if loc_id is not None:
            await CharacterLocation.objects.filter(pk=loc_id).adelete()
        if point_guid is not None:
            await DeliveryPoint.objects.filter(guid=point_guid).adelete()
        if area_id is not None:
            await SubsidyArea.objects.filter(pk=area_id).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_deliveries_summary_aggregates_by_cargo_and_day():
    fixtures = DashboardFixtures()
    delivery_ids: list[int] = []
    try:
        player = await fixtures.make_member(character_names=["Alpha", "Beta"])
        alpha = await Character.objects.aget(player=player, name="Alpha")
        beta = await Character.objects.aget(player=player, name="Beta")
        now = timezone.now()

        d1 = await Delivery.objects.acreate(
            timestamp=now,
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=2,
            payment=100,
            subsidy=25,
        )
        d2 = await Delivery.objects.acreate(
            timestamp=now - timedelta(days=1),
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=3,
            payment=200,
            subsidy=50,
        )
        d3 = await Delivery.objects.acreate(
            timestamp=now,
            character=alpha,
            cargo_key=CargoKey.CarrotBox,
            quantity=4,
            payment=400,
            subsidy=0,
        )
        # Outside 7-day window
        d_old = await Delivery.objects.acreate(
            timestamp=now - timedelta(days=20),
            character=alpha,
            cargo_key=CargoKey.SmallBox,
            quantity=99,
            payment=9999,
            subsidy=0,
        )
        # Different character
        d_beta = await Delivery.objects.acreate(
            timestamp=now,
            character=beta,
            cargo_key=CargoKey.CarrotBox,
            quantity=10,
            payment=1000,
            subsidy=0,
        )
        delivery_ids.extend([d1.pk, d2.pk, d3.pk, d_old.pk, d_beta.pk])

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/deliveries/summary?character_guid={alpha.guid}&days=7",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["totals"] == {
            "count": 3,
            "quantity": 9,
            "payment": 700,
            "subsidy": 75,
            "total_earnings": 775,
        }
        assert len(data["by_cargo"]) == 2
        assert all("cargo_key" not in row for row in data["by_cargo"])
        assert len(data["by_day"]) == 2
    finally:
        if delivery_ids:
            await Delivery.objects.filter(pk__in=delivery_ids).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_rename_character_policy_online_offline_and_cooldown():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["Alpha"])
        alpha = await Character.objects.aget(player=player, name="Alpha")
        headers = _headers(signed_token(player, member=True))

        with _client() as client:
            # 1. Policy rejections
            bad_len = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": alpha.guid, "name": "X" * 21},
                    headers=headers,
                ),
            )
            assert bad_len.status_code == 422
            assert bad_len.json() == {"error": "invalid_name"}

            bad_paren = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": alpha.guid, "name": "Bad(Name)"},
                    headers=headers,
                ),
            )
            assert bad_paren.status_code == 422
            assert bad_paren.json() == {"error": "invalid_name"}

            bad_gov = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": alpha.guid, "name": "[GOV1] Sneaky"},
                    headers=headers,
                ),
            )
            assert bad_gov.status_code == 422
            assert bad_gov.json() == {"error": "reserved_gov_tag"}

            # 2. Forced name lock blocks rename
            player.forced_name = "AdminLocked"
            await player.asave(update_fields=["forced_name"])
            locked_resp = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": alpha.guid, "name": "NewName"},
                    headers=headers,
                ),
            )
            assert locked_resp.status_code == 403
            assert locked_resp.json() == {"error": "forced_name_locked"}

            # Unlock and rename offline (strips benign tags)
            player.forced_name = None
            await player.asave(update_fields=["forced_name"])

            with patch.object(
                dashboard_settings_routes, "is_character_online", AsyncMock(return_value=False)
            ):
                offline_resp = await cast(
                    Any,
                    client.post(
                        "/character/rename",
                        json={"character_guid": alpha.guid, "name": "[M] RoadRunner"},
                        headers=headers,
                    ),
                )
            assert offline_resp.status_code == 200
            body = offline_resp.json()
            assert body["name"] == "RoadRunner"
            assert body["old_name"] == "Alpha"
            assert body["online"] is False
            assert body["mod_notified"] is False

            await alpha.arefresh_from_db()
            assert alpha.name == "RoadRunner"

            audit = await DashboardAuditLog.objects.filter(
                actor_player=player,
                actor_character=alpha,
                action="character_rename",
            ).afirst()
            assert audit is not None
            assert audit.detail["new_name"] == "RoadRunner"

            # 3. Immediate second rename hits cooldown (429)
            cooldown_resp = await cast(
                Any,
                client.post(
                    "/character/rename",
                    json={"character_guid": alpha.guid, "name": "TooSoon"},
                    headers=headers,
                ),
            )
            assert cooldown_resp.status_code == 429
            assert cooldown_resp.json()["error"] == "rename_cooldown"
            assert cooldown_resp.json()["retry_after_s"] > 0

            # 4. Online rename notifies mod when cooldown is clear
            await DashboardAuditLog.objects.filter(
                actor_player=player, action="character_rename"
            ).adelete()
            refresh_mock = AsyncMock()
            with (
                override_settings(MOD_SERVER_API_URL="http://mod.example.test"),
                patch.object(
                    dashboard_settings_routes,
                    "is_character_online",
                    AsyncMock(return_value=True),
                ),
                patch.object(
                    dashboard_settings_routes, "refresh_player_name", refresh_mock
                ),
            ):
                online_resp = await cast(
                    Any,
                    client.post(
                        "/character/rename",
                        json={"character_guid": alpha.guid, "name": "LiveDriver"},
                        headers=headers,
                    ),
                )
            assert online_resp.status_code == 200
            assert online_resp.json()["online"] is True
            assert online_resp.json()["mod_notified"] is True
            assert refresh_mock.await_count == 1
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_player_account_returns_language_discord_and_capabilities():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(
            character_names=["Alpha", "Beta"], discord_name="AceDriver"
        )
        player.language = "id"
        player.login_streak = 7
        player.job_streak = 3
        await player.asave(update_fields=["language", "login_streak", "job_streak"])

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    "/player",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["player_id"] == player.unique_id
        assert data["language"] == "id"
        assert data["language_label"] == "Bahasa Indonesia"
        assert data["discord_name"] == "AceDriver"
        assert data["discord_user_id"] == str(player.discord_user_id)
        assert data["verified"] is True
        assert data["member"] is True
        assert data["login_streak"] == 7
        assert data["job_streak"] == 3
        assert len(data["characters"]) == 2
        assert set(data["capabilities"]) == {
            "admin",
            "police_on_duty",
            "gov_employee",
            "event_staff",
        }
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_web_panel_badges_and_jobs_subsidies_endpoint():
    fixtures = DashboardFixtures()
    rule_id = None
    tpl_id = None
    job_id = None
    try:
        async with isolated_finance_state():
            # WEB_PANEL covers shipped routes without mutating commands
            assert dashboard_routes.WEB_PANEL["/rescue"] == "/assistance"
            assert dashboard_routes.WEB_PANEL["/respond"] == "/assistance"
            assert dashboard_routes.WEB_PANEL["/refuel"] == "/assistance"
            assert dashboard_routes.WEB_PANEL["/rp_mode"] == "/assistance"
            assert dashboard_routes.WEB_PANEL["/police"] == "/police"
            assert dashboard_routes.WEB_PANEL["/rename"] == "/character"
            assert dashboard_routes.WEB_PANEL["/language"] == "/settings"

            player = await fixtures.make_member(character_names=["Alpha"])
            rule = await SubsidyRule.objects.acreate(
                name="Test Timber Subsidy",
                active=True,
                priority=10,
                reward_type=SubsidyRule.RewardType.PERCENTAGE,
                reward_value=Decimal("0.35"),
            )
            rule_id = rule.pk
            tpl = await DeliveryJobTemplate.objects.acreate(
                name="Test Timber Template",
                default_quantity=25,
                bonus_multiplier=0.4,
                completion_bonus=75000,
                enabled=True,
            )
            tpl_id = tpl.pk
            job = await DeliveryJob.objects.acreate(
                name="Test Timber Job",
                quantity_requested=25,
                expired_at=timezone.now() + timedelta(hours=4),
                bonus_multiplier=0.4,
                completion_bonus=75000,
                created_from=tpl,
                rp_mode=True,
            )
            job_id = job.pk

            with _main_client() as client:
                resp = await cast(
                    Any,
                    client.get(
                        "/jobs",
                        headers=_headers(signed_token(player, member=True)),
                    ),
                )
            assert resp.status_code == 200
            data = resp.json()
            assert data["treasury_multiplier"] >= 0
            assert "convoy_bonus_enabled" in data
            active_names = {row["name"]: row for row in data["active"]}
            assert "Test Timber Job" in active_names
            assert active_names["Test Timber Job"]["rp_mode"] is True
            assert active_names["Test Timber Job"]["template_name"] == "Test Timber Template"
            assert any(s["name"] == "Test Timber Subsidy" for s in data["subsidies"])
            assert any(t["name"] == "Test Timber Template" for t in data["templates"])
    finally:
        if job_id is not None:
            await DeliveryJob.objects.filter(pk=job_id).adelete()
        if tpl_id is not None:
            await DeliveryJobTemplate.objects.filter(pk=tpl_id).adelete()
        if rule_id is not None:
            await SubsidyRule.objects.filter(pk=rule_id).adelete()
        await fixtures.cleanup()
