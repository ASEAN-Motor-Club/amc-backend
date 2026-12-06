"""Tests for dashboard events endpoints (EP-79..EP-82, EP-102).

Plain async pytest functions rather than Django TestCase wrappers: async ORM
writes commit outside TestCase rollback, so all created rows are deleted in
``finally`` blocks.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.test import override_settings
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_events_routes
from amc.models import (
    Championship,
    DashboardAuditLog,
    GameEvent,
    GameEventCharacter,
    Player,
    RaceSetup,
    ScheduledEvent,
    TTClass,
)
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


@contextmanager
def _client():
    """Restore ``router.api`` after TestAsyncClient attaches a throwaway API."""
    router = dashboard_events_routes.dashboard_events_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


class _EventTestTracker:
    def __init__(self) -> None:
        self.fixtures = DashboardFixtures()
        self.game_event_ids: list[int] = []
        self.scheduled_event_ids: list[int] = []
        self.race_setup_ids: list[int] = []
        self.championship_ids: list[int] = []
        self.tt_class_ids: list[int] = []

    async def make_race_setup(
        self,
        route_name: str = "Jeju Circuit",
        num_laps: int = 3,
        vehicles: list[str] | None = None,
        engines: list[str] | None = None,
    ) -> RaceSetup:
        config = {
            "Route": {
                "RouteName": route_name,
                "Waypoints": [
                    {"Location": {"X": 0, "Y": 0, "Z": 0}, "Rotation": {}, "Scale3D": {}},
                    {"Location": {"X": 100, "Y": 0, "Z": 0}, "Rotation": {}, "Scale3D": {}},
                ],
            },
            "NumLaps": num_laps,
            "VehicleKeys": vehicles or [],
            "EngineKeys": engines or [],
        }
        rs = await RaceSetup.objects.acreate(
            hash=f"test-{uuid.uuid4().hex}",
            name=route_name,
            config=config,
        )
        self.race_setup_ids.append(rs.pk)
        return rs

    async def make_championship(self, name: str = "Club Cup") -> Championship:
        champ = await Championship.objects.acreate(
            name=name,
            description="Championship test series",
        )
        self.championship_ids.append(champ.pk)
        return champ

    async def make_tt_class(
        self,
        name: str | None = None,
        max_hp: int = 350,
        allowed_vehicle_types: list[str] | None = None,
    ) -> TTClass:
        tt = await TTClass.objects.acreate(
            name=name or f"TT-Test-{uuid.uuid4().hex[:6]}",
            max_hp=max_hp,
            allowed_vehicle_types=allowed_vehicle_types or ["Small", "Pickup"],
        )
        self.tt_class_ids.append(tt.pk)
        return tt

    async def make_scheduled_event(
        self,
        *,
        name: str = "Scheduled Race",
        start_time=None,
        end_time=None,
        race_setup: RaceSetup | None = None,
        championship: Championship | None = None,
        tt_class: TTClass | None = None,
        discord_event_id: str | None = None,
        allowed_vehicle_types: list[str] | None = None,
    ) -> ScheduledEvent:
        now = timezone.now()
        se = await ScheduledEvent.objects.acreate(
            name=name,
            start_time=start_time or (now + timedelta(hours=2)),
            end_time=end_time,
            race_setup=race_setup,
            championship=championship,
            tt_class=tt_class,
            discord_event_id=discord_event_id,
            allowed_vehicle_types=allowed_vehicle_types or ["Small", "Pickup"],
        )
        self.scheduled_event_ids.append(se.pk)
        return se

    async def make_game_event(
        self,
        *,
        name: str = "Live Race",
        state: int = 2,
        owner=None,
        race_setup: RaceSetup | None = None,
        scheduled_event: ScheduledEvent | None = None,
        tt_class: TTClass | None = None,
        race_legality: str = "legal",
        start_time=None,
    ) -> GameEvent:
        ge = await GameEvent.objects.acreate(
            name=name,
            guid=uuid.uuid4().hex[:32].upper(),
            state=state,
            owner=owner,
            race_setup=race_setup,
            scheduled_event=scheduled_event,
            tt_class=tt_class,
            race_legality=race_legality,
        )
        if start_time is not None:
            await GameEvent.objects.filter(pk=ge.pk).aupdate(start_time=start_time)
            ge.start_time = start_time
        self.game_event_ids.append(ge.pk)
        return ge

    async def cleanup(self) -> None:
        if self.fixtures.tracked_players:
            await DashboardAuditLog.objects.filter(
                actor_player_id__in=self.fixtures.tracked_players
            ).adelete()
        if self.game_event_ids:
            await GameEventCharacter.objects.filter(
                game_event_id__in=self.game_event_ids
            ).adelete()
            await GameEvent.objects.filter(pk__in=self.game_event_ids).adelete()
        if self.scheduled_event_ids:
            await ScheduledEvent.objects.filter(
                pk__in=self.scheduled_event_ids
            ).adelete()
        if self.race_setup_ids:
            await RaceSetup.objects.filter(pk__in=self.race_setup_ids).adelete()
        if self.championship_ids:
            await Championship.objects.filter(pk__in=self.championship_ids).adelete()
        if self.tt_class_ids:
            await TTClass.objects.filter(pk__in=self.tt_class_ids).adelete()
        await self.fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/events"),
        ("get", "/events/1"),
        ("get", "/events/1/results"),
        ("post", "/events/1/legality"),
        ("get", "/events/1/standings"),
    ],
)
async def test_events_endpoints_require_auth_and_membership(method, path):
    tracker = _EventTestTracker()
    try:
        with _client() as client:
            unauth = await cast(Any, getattr(client, method)(path))
            assert unauth.status_code == 401

            player = await tracker.fixtures.make_member(character_names=["MemberA"])
            non_member = await cast(
                Any,
                getattr(client, method)(
                    path, headers=_headers(signed_token(player, member=False))
                ),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_list_events_partitions_live_upcoming_past_and_championships():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["Alpha", "Beta"])
        other = await tracker.fixtures.make_other_player(
            character_names=["RivalOne", "RivalTwo", "RivalThree"]
        )
        alpha = await player.characters.filter(name="Alpha").afirst()
        beta = await player.characters.filter(name="Beta").afirst()
        r1 = await other.characters.filter(name="RivalOne").afirst()
        r2 = await other.characters.filter(name="RivalTwo").afirst()
        r3 = await other.characters.filter(name="RivalThree").afirst()
        assert alpha and beta and r1 and r2 and r3

        rs_live = await tracker.make_race_setup(route_name="Harbor Sprint", num_laps=4)
        rs_past = await tracker.make_race_setup(route_name="Mountain Pass", num_laps=2)
        champ = await tracker.make_championship("2026 Jeju Cup")
        tt = await tracker.make_tt_class(max_hp=420)

        now = timezone.now()
        with override_settings(DASHBOARD_GUILD_ID="1341775494026231859"):
            upcoming_early = await tracker.make_scheduled_event(
                name="Evening Heat",
                start_time=now + timedelta(hours=1),
                race_setup=rs_live,
                championship=champ,
                tt_class=tt,
                discord_event_id="9988776655",
            )
            upcoming_late = await tracker.make_scheduled_event(
                name="Weekend Finale",
                start_time=now + timedelta(days=2),
                race_setup=rs_past,
            )
            expired_se = await tracker.make_scheduled_event(
                name="Yesterday Heat",
                start_time=now - timedelta(hours=5),
                race_setup=rs_past,
            )

            live_event = await tracker.make_game_event(
                name="Harbor Live",
                state=2,
                owner=beta,
                race_setup=rs_live,
                tt_class=tt,
                race_legality="illegal",
            )
            await GameEventCharacter.objects.acreate(
                game_event=live_event,
                character=r1,
                rank=1,
                laps=3,
                section_index=4,
                finished=False,
                first_section_total_time_seconds=10.0,
                last_section_total_time_seconds=110.0,
                best_lap_time=32.5,
            )
            await GameEventCharacter.objects.acreate(
                game_event=live_event,
                character=beta,
                rank=2,
                laps=3,
                section_index=2,
                finished=False,
                first_section_total_time_seconds=10.0,
                last_section_total_time_seconds=115.0,
                best_lap_time=34.0,
            )
            await GameEventCharacter.objects.acreate(
                game_event=live_event,
                character=r2,
                rank=3,
                laps=2,
                section_index=5,
                finished=False,
            )
            await GameEventCharacter.objects.acreate(
                game_event=live_event,
                character=r3,
                rank=4,
                laps=1,
                section_index=1,
                finished=False,
            )

            # Create 31 past events to verify cap of 30 and descending order
            past_events = []
            for idx in range(31):
                pe = await tracker.make_game_event(
                    name=f"Archive Run {idx}",
                    state=3,
                    race_setup=rs_past,
                    start_time=now - timedelta(hours=40 - idx),
                )
                past_events.append(pe)
            newest_past = past_events[-1]
            oldest_past = past_events[0]
            await GameEventCharacter.objects.acreate(
                game_event=newest_past,
                character=r1,
                rank=1,
                laps=2,
                section_index=0,
                finished=True,
                first_section_total_time_seconds=5.0,
                last_section_total_time_seconds=95.0,
                best_lap_time=44.2,
            )

            headers = _headers(signed_token(player, member=True))
            with _client() as client:
                # Default character (Alpha) is neither owner nor participating
                resp_alpha = await cast(
                    Any, client.get("/events", headers=headers)
                )
                assert resp_alpha.status_code == 200
                data_alpha = resp_alpha.json()

                live_map = {item["id"]: item for item in data_alpha["live"]}
                assert live_event.id in live_map
                live_entry = live_map[live_event.id]
                assert live_entry["track_name"] == "Harbor Sprint"
                assert live_entry["num_laps"] == 4
                assert live_entry["race_legality"] == "illegal"
                assert live_entry["participant_count"] == 4
                assert live_entry["is_owner"] is False
                assert live_entry["is_participating"] is False
                assert len(live_entry["top_standings"]) == 3
                assert live_entry["top_standings"][0]["character_name"] == "RivalOne"

                # Scoped to Beta: Beta is both owner and participating
                resp_beta = await cast(
                    Any,
                    client.get(
                        f"/events?character_guid={beta.guid}", headers=headers
                    ),
                )
                assert resp_beta.status_code == 200
                data_beta = resp_beta.json()
                beta_live = {item["id"]: item for item in data_beta["live"]}[
                    live_event.id
                ]
                assert beta_live["is_owner"] is True
                assert beta_live["is_participating"] is True

                # Foreign character GUID rejected
                resp_foreign = await cast(
                    Any,
                    client.get(
                        f"/events?character_guid={r1.guid}", headers=headers
                    ),
                )
                assert resp_foreign.status_code == 403
                assert resp_foreign.json() == {"error": "invalid_character"}

                # Upcoming sorted ascending and excludes expired SE
                upcoming_ids = [item["id"] for item in data_alpha["upcoming"]]
                assert upcoming_early.id in upcoming_ids
                assert upcoming_late.id in upcoming_ids
                assert expired_se.id not in upcoming_ids
                assert upcoming_ids.index(upcoming_early.id) < upcoming_ids.index(
                    upcoming_late.id
                )
                early_item = next(
                    item
                    for item in data_alpha["upcoming"]
                    if item["id"] == upcoming_early.id
                )
                assert (
                    early_item["discord_url"]
                    == "https://discord.com/events/1341775494026231859/9988776655"
                )

                # Past capped at 30, descending, includes winner & best_time
                assert len(data_alpha["past"]) <= 30
                past_ids = [item["id"] for item in data_alpha["past"]]
                assert newest_past.id in past_ids
                assert oldest_past.id not in past_ids
                newest_item = next(
                    item for item in data_alpha["past"] if item["id"] == newest_past.id
                )
                assert newest_item["winner_name"] == "RivalOne"
                assert newest_item["participant_count"] == 1
                assert newest_item["best_time"] == pytest.approx(90.0)
                assert newest_item["track_name"] == "Mountain Pass"
                assert newest_item["num_laps"] == 2

                # Championships present
                champ_ids = [c["id"] for c in data_alpha["championships"]]
                assert champ.id in champ_ids
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_event_detail_404_and_flags():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["DriverA"])
        other = await tracker.fixtures.make_other_player(character_names=["HostChar"])
        driver = await player.characters.afirst()
        host = await other.characters.afirst()
        assert driver and host

        rs = await tracker.make_race_setup(
            route_name="Coastal Loop",
            num_laps=5,
            vehicles=["Tuscan"],
            engines=["V8"],
        )
        tt = await tracker.make_tt_class(max_hp=500, allowed_vehicle_types=["Small"])
        se = await tracker.make_scheduled_event(
            name="Coastal Cup",
            race_setup=rs,
            tt_class=tt,
            allowed_vehicle_types=["Small", "Racecar"],
        )
        live_event = await tracker.make_game_event(
            name="Coastal Heat 1",
            state=1,
            owner=host,
            race_setup=rs,
            scheduled_event=se,
            tt_class=tt,
        )
        await GameEventCharacter.objects.acreate(
            game_event=live_event,
            character=driver,
            rank=1,
            laps=0,
            finished=False,
        )

        finished_event = await tracker.make_game_event(
            name="Coastal Finished",
            state=3,
            owner=driver,
            race_setup=rs,
        )
        await GameEventCharacter.objects.acreate(
            game_event=finished_event,
            character=driver,
            rank=1,
            laps=5,
            finished=True,
        )

        headers = _headers(signed_token(player, member=True))
        with _client() as client:
            not_found = await cast(
                Any, client.get("/events/999999999", headers=headers)
            )
            assert not_found.status_code == 404
            assert not_found.json() == {"error": "not_found"}

            resp = await cast(
                Any,
                client.get(
                    f"/events/{live_event.id}?character_guid={driver.guid}",
                    headers=headers,
                ),
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == live_event.id
            assert body["state"] == 1
            assert body["race_legality"] == "legal"
            assert body["can_control"] is False
            assert body["is_owner"] is False
            assert body["is_participating"] is True
            assert body["race_setup"]["track_name"] == "Coastal Loop"
            assert body["race_setup"]["num_laps"] == 5
            assert body["race_setup"]["max_hp"] == 500
            assert body["race_setup"]["vehicles"] == ["Tuscan"]
            assert body["race_setup"]["engines"] == ["V8"]
            assert body["race_setup"]["allowed_vehicle_types"] == ["Small", "Racecar"]
            assert len(body["participants"]) == 1

            # Finished event: participant row exists, so is_participating must be False
            resp_finished = await cast(
                Any,
                client.get(
                    f"/events/{finished_event.id}?character_guid={driver.guid}",
                    headers=headers,
                ),
            )
            assert resp_finished.status_code == 200
            fin_body = resp_finished.json()
            assert fin_body["is_participating"] is False
            assert fin_body["can_control"] is True

            # Admin can control any event
            await Player.objects.filter(pk=player.pk).aupdate(adminstrator=True)
            resp_admin = await cast(
                Any,
                client.get(f"/events/{live_event.id}", headers=headers),
            )
            assert resp_admin.status_code == 200
            assert resp_admin.json()["can_control"] is True
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_event_results_ordering_gaps_dnf_and_fastest_lap():
    tracker = _EventTestTracker()
    try:
        p1_player = await tracker.fixtures.make_member(character_names=["P1Driver", "P2Driver"])
        p3_player = await tracker.fixtures.make_other_player(
            character_names=["DNFDriver", "DQDriver"]
        )
        c1 = await p1_player.characters.filter(name="P1Driver").afirst()
        c2 = await p1_player.characters.filter(name="P2Driver").afirst()
        c_dnf = await p3_player.characters.filter(name="DNFDriver").afirst()
        c_dq = await p3_player.characters.filter(name="DQDriver").afirst()
        assert c1 and c2 and c_dnf and c_dq

        c1.last_vehicle_key = "Tuscan"
        await c1.asave(update_fields=["last_vehicle_key"])
        c2.last_vehicle_key = "2"
        await c2.asave(update_fields=["last_vehicle_key"])

        ge = await tracker.make_game_event(name="Results Cup", state=3)
        await GameEventCharacter.objects.acreate(
            game_event=ge,
            character=c1,
            rank=1,
            laps=3,
            finished=True,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=130.0,
            best_lap_time=38.5,
            lap_times=[40.0, 38.5, 41.5],
        )
        await GameEventCharacter.objects.acreate(
            game_event=ge,
            character=c2,
            rank=2,
            laps=3,
            finished=True,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=132.25,
            best_lap_time=37.9,
            lap_times=[41.0, 37.9, 43.35],
        )
        await GameEventCharacter.objects.acreate(
            game_event=ge,
            character=c_dnf,
            rank=3,
            laps=1,
            section_index=2,
            finished=False,
        )
        await GameEventCharacter.objects.acreate(
            game_event=ge,
            character=c_dq,
            rank=4,
            laps=3,
            finished=True,
            disqualified=True,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=125.0,
            best_lap_time=35.0,
        )

        headers = _headers(signed_token(p1_player, member=True))
        with _client() as client:
            not_found = await cast(
                Any, client.get("/events/999999999/results", headers=headers)
            )
            assert not_found.status_code == 404

            resp = await cast(
                Any, client.get(f"/events/{ge.id}/results", headers=headers)
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["event_id"] == ge.id
            rows = data["results"]
            assert [r["character_name"] for r in rows] == [
                "P1Driver",
                "P2Driver",
                "DNFDriver",
                "DQDriver",
            ]
            assert rows[0]["position"] == 1
            assert rows[0]["vehicle_key"] == "Tuscan"
            assert rows[0]["net_time"] == pytest.approx(120.0)
            assert rows[0]["total_time"] == pytest.approx(120.0)
            assert rows[0]["gap_ms"] == 0
            assert rows[0]["dnf"] is False

            assert rows[1]["position"] == 2
            assert rows[1]["vehicle_key"] == "2"
            assert rows[1]["gap_ms"] == 2250
            assert rows[1]["best_lap"] == pytest.approx(37.9)

            assert rows[2]["dnf"] is True
            assert rows[2]["gap_ms"] is None

            assert rows[3]["disqualified"] is True
            assert rows[3]["gap_ms"] is None

            # Fastest lap excludes disqualified driver (35.0) and selects P2Driver (37.9)
            assert data["fastest_lap"]["character_name"] == "P2Driver"
            assert data["fastest_lap"]["best_lap"] == pytest.approx(37.9)
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_legality_toggle_permissions_audit_and_announcement():
    tracker = _EventTestTracker()
    try:
        owner_player = await tracker.fixtures.make_member(character_names=["HostOwner"])
        other_player = await tracker.fixtures.make_other_player(
            character_names=["RandomParticipant"]
        )
        owner_char = await owner_player.characters.afirst()
        other_char = await other_player.characters.afirst()
        assert owner_char and other_char

        # Other player owns a DIFFERENT event, so their global event_staff is True,
        # yet they still must NOT be able to mutate owner_char's event.
        other_event = await tracker.make_game_event(
            name="Other Event", state=1, owner=other_char
        )
        assert other_event.pk is not None

        event = await tracker.make_game_event(
            name="Owner Street Race",
            state=1,
            owner=owner_char,
            race_legality="legal",
        )
        await GameEventCharacter.objects.acreate(
            game_event=event,
            character=other_char,
            rank=1,
            laps=0,
            finished=False,
        )

        with _client() as client:
            # 404 unknown event
            resp_404 = await cast(
                Any,
                client.post(
                    "/events/999999999/legality",
                    json={"legality": "illegal"},
                    headers=_headers(signed_token(owner_player, member=True)),
                ),
            )
            assert resp_404.status_code == 404

            # Non-owner gets 403 forbidden (even as a participant & owner of another event)
            resp_403 = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/legality",
                    json={"legality": "illegal", "character_guid": other_char.guid},
                    headers=_headers(signed_token(other_player, member=True)),
                ),
            )
            assert resp_403.status_code == 403
            assert resp_403.json() == {"error": "forbidden"}
            await event.arefresh_from_db()
            assert event.race_legality == "legal"

            # Owner gets 200 and toggles legal -> illegal + writes audit row
            with (
                override_settings(GAME_SERVER_API_URL="http://127.0.0.1:8080"),
                patch(
                    "amc.api.dashboard_events_routes.broadcast_server_message",
                    new_callable=AsyncMock,
                ) as mock_announce,
            ):
                resp_200 = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/legality",
                        json={"announce": True},
                        headers=_headers(signed_token(owner_player, member=True)),
                    ),
                )
            assert resp_200.status_code == 200
            body = resp_200.json()
            assert body == {
                "status": "ok",
                "event_id": event.id,
                "race_legality": "illegal",
                "announced": True,
            }
            mock_announce.assert_awaited_once()
            await event.arefresh_from_db()
            assert event.race_legality == "illegal"

            audit = await DashboardAuditLog.objects.filter(
                actor_player=owner_player,
                action="event.legality",
                target_id=str(event.id),
            ).afirst()
            assert audit is not None
            assert audit.target_kind == "game_event"
            assert audit.outcome == "ok"
            assert audit.detail["previous_legality"] == "legal"
            assert audit.detail["race_legality"] == "illegal"

            # Invalid legality value -> 422
            resp_422 = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/legality",
                    json={"legality": "bogus"},
                    headers=_headers(signed_token(owner_player, member=True)),
                ),
            )
            assert resp_422.status_code == 422
            assert resp_422.json() == {"error": "invalid_legality"}

            # Admin can update any event even when not owner
            await Player.objects.filter(pk=other_player.pk).aupdate(adminstrator=True)
            resp_admin = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/legality",
                    json={"legality": "legal"},
                    headers=_headers(signed_token(other_player, member=True)),
                ),
            )
            assert resp_admin.status_code == 200
            assert resp_admin.json()["race_legality"] == "legal"
            await event.arefresh_from_db()
            assert event.race_legality == "legal"
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_standings_poll_uses_2s_cache_and_404_when_missing():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["PollDriver"])
        char = await player.characters.afirst()
        assert char is not None

        ge = await tracker.make_game_event(name="Cached Heat", state=2, owner=char)
        await GameEventCharacter.objects.acreate(
            game_event=ge,
            character=char,
            rank=1,
            laps=2,
            section_index=3,
            finished=False,
        )

        headers = _headers(signed_token(player, member=True))
        fake_store: dict[str, Any] = {}

        async def _aget(key):
            return fake_store.get(key)

        async def _aset(key, val, timeout=None):
            assert timeout == 2
            fake_store[key] = val

        async def _adelete(key):
            fake_store.pop(key, None)

        with (
            patch.object(dashboard_events_routes.cache, "aget", side_effect=_aget),
            patch.object(dashboard_events_routes.cache, "aset", side_effect=_aset),
            patch.object(dashboard_events_routes.cache, "adelete", side_effect=_adelete),
            _client() as client,
        ):
            missing = await cast(
                Any, client.get("/events/999999999/standings", headers=headers)
            )
            assert missing.status_code == 404

            first = await cast(
                Any, client.get(f"/events/{ge.id}/standings", headers=headers)
            )
            assert first.status_code == 200
            assert len(first.json()["standings"]) == 1

            # Modify DB row; cached second call still serves cached payload
            await GameEventCharacter.objects.filter(game_event=ge).aupdate(laps=9)
            second = await cast(
                Any, client.get(f"/events/{ge.id}/standings", headers=headers)
            )
            assert second.status_code == 200
            assert second.json()["standings"][0]["laps"] == 2

            # Legality toggle clears the cache so the next poll sees fresh DB data
            await cast(
                Any,
                client.post(
                    f"/events/{ge.id}/legality",
                    json={"legality": "illegal"},
                    headers=headers,
                ),
            )
            third = await cast(
                Any, client.get(f"/events/{ge.id}/standings", headers=headers)
            )
            assert third.status_code == 200
            assert third.json()["race_legality"] == "illegal"
            assert third.json()["standings"][0]["laps"] == 9
    finally:
        await tracker.cleanup()
