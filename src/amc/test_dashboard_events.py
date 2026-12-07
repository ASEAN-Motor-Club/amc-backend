"""Tests for dashboard events endpoints (EP-79..EP-82, EP-102).

Plain async pytest functions rather than Django TestCase wrappers: async ORM
writes commit outside TestCase rollback, so all created rows are deleted in
``finally`` blocks.
"""

from __future__ import annotations

import asyncio
import json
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
    ChampionshipPoint,
    DashboardAuditLog,
    GameEvent,
    GameEventCharacter,
    Player,
    RaceSetup,
    RescueRequest,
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
        time_trial: bool = False,
        description: str = "",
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
            time_trial=time_trial,
            description=description,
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

                # live_only=true skips upcoming, scheduled, past, and championships
                resp_live_only = await cast(
                    Any, client.get("/events?live_only=true", headers=headers)
                )
                assert resp_live_only.status_code == 200
                data_live_only = resp_live_only.json()
                assert live_event.id in {item["id"] for item in data_live_only["live"]}
                assert data_live_only["upcoming"] == []
                assert data_live_only["active_scheduled"] == []
                assert data_live_only["past_scheduled"] == []
                assert data_live_only["past"] == []
                assert data_live_only["championships"] == []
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


def _parse_sse_frames(raw_chunks: list[str]) -> list[dict[str, Any]]:
    joined = "".join(raw_chunks)
    frames: list[dict[str, Any]] = []
    for block in joined.strip().split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("id:"):
                frame["id"] = line.split(":", 1)[1].strip()
            elif line.startswith("event:"):
                frame["event"] = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                frame["data"] = json.loads(line.split(":", 1)[1].strip())
        frames.append(frame)
    return frames


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_control_event_auth_capability_and_ownership_gates():
    tracker = _EventTestTracker()
    try:
        owner_player = await tracker.fixtures.make_member(character_names=["HostDriver"])
        plain_player = await tracker.fixtures.make_member(character_names=["PlainDriver"])
        staff_player = await tracker.fixtures.make_other_player(
            character_names=["OtherHost"]
        )
        owner_char = await owner_player.characters.afirst()
        staff_char = await staff_player.characters.afirst()
        assert owner_char is not None and staff_char is not None

        event = await tracker.make_game_event(
            name="Controlled Heat", state=1, owner=owner_char
        )
        # staff_player owns a DIFFERENT active event, so they have event_staff capability
        await tracker.make_game_event(name="Other Heat", state=1, owner=staff_char)

        with _client() as client:
            unauth = await cast(
                Any, client.post(f"/events/{event.id}/control/countdown", json={})
            )
            assert unauth.status_code == 401

            non_member = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/countdown",
                    json={},
                    headers=_headers(signed_token(plain_player, member=False)),
                ),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}

            no_cap = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/countdown",
                    json={},
                    headers=_headers(signed_token(plain_player, member=True)),
                ),
            )
            assert no_cap.status_code == 403
            assert no_cap.json() == {"error": "forbidden"}

            bad_action = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/bogus",
                    json={},
                    headers=_headers(signed_token(owner_player, member=True)),
                ),
            )
            assert bad_action.status_code == 422
            assert bad_action.json() == {"error": "invalid_action"}

            missing_event = await cast(
                Any,
                client.post(
                    "/events/999999999/control/countdown",
                    json={},
                    headers=_headers(signed_token(owner_player, member=True)),
                ),
            )
            assert missing_event.status_code == 404

            foreign_char = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/countdown",
                    json={"character_guid": owner_char.guid},
                    headers=_headers(signed_token(staff_player, member=True)),
                ),
            )
            assert foreign_char.status_code == 403
            assert foreign_char.json() == {"error": "invalid_character"}

            foreign_owner = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/countdown",
                    json={"character_guid": staff_char.guid},
                    headers=_headers(signed_token(staff_player, member=True)),
                ),
            )
            assert foreign_owner.status_code == 403
            assert foreign_owner.json() == {"error": "forbidden"}

            forbidden_audit = await DashboardAuditLog.objects.filter(
                actor_player=staff_player,
                action="event.control.countdown",
                target_id=str(event.id),
                outcome="forbidden",
            ).afirst()
            assert forbidden_audit is not None
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_control_event_parameter_validation_and_unavailable_degradation():
    tracker = _EventTestTracker()
    try:
        owner_player = await tracker.fixtures.make_member(character_names=["HostVal"])
        owner_char = await owner_player.characters.afirst()
        assert owner_char is not None

        event = await tracker.make_game_event(
            name="Validation Heat", state=1, owner=owner_char
        )
        headers = _headers(signed_token(owner_player, member=True))

        with _client() as client:
            for bad_cd in (2, 31, True, "nope", 5.5):
                resp = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/countdown",
                        json={"countdown_seconds": bad_cd},
                        headers=headers,
                    ),
                )
                assert resp.status_code == 422
                assert resp.json() == {"error": "invalid_countdown_seconds"}

            for bad_delay in (0.5, 61, False, "bad"):
                resp = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/staggered",
                        json={"stagger_delay_seconds": bad_delay},
                        headers=headers,
                    ),
                )
                assert resp.status_code == 422
                assert resp.json() == {"error": "invalid_stagger_delay"}

            no_setup_grid = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/grid",
                    json={},
                    headers=headers,
                ),
            )
            assert no_setup_grid.status_code == 422
            assert no_setup_grid.json() == {"error": "missing_race_setup"}

            no_setup_init = await cast(
                Any,
                client.post(
                    f"/events/{event.id}/control/setup",
                    json={},
                    headers=headers,
                ),
            )
            assert no_setup_init.status_code == 422
            assert no_setup_init.json() == {"error": "missing_race_setup"}

            with override_settings(MOD_SERVER_API_URL=""):
                mod_down = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/countdown",
                        json={"countdown_seconds": 5},
                        headers=headers,
                    ),
                )
                assert mod_down.status_code == 503
                assert mod_down.json() == {"error": "mod_unavailable"}

            with override_settings(
                MOD_SERVER_API_URL="http://127.0.0.1:5001", GAME_SERVER_API_URL=""
            ):
                game_down = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/staggered",
                        json={"stagger_delay_seconds": 10},
                        headers=headers,
                    ),
                )
                assert game_down.status_code == 503
                assert game_down.json() == {"error": "game_server_unavailable"}

            rs = await tracker.make_race_setup()
            event_with_rs = await tracker.make_game_event(
                name="Erroring Heat", state=1, owner=owner_char, race_setup=rs
            )
            with (
                override_settings(MOD_SERVER_API_URL="http://127.0.0.1:5001"),
                patch(
                    "amc.api.dashboard_events_routes.auto_starting_grid",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("mod timeout"),
                ),
            ):
                mod_err = await cast(
                    Any,
                    client.post(
                        f"/events/{event_with_rs.id}/control/grid",
                        json={},
                        headers=headers,
                    ),
                )
                assert mod_err.status_code == 502
                assert mod_err.json() == {"error": "mod_request_failed"}
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_control_event_happy_paths_audit_and_cache_invalidation():
    tracker = _EventTestTracker()
    try:
        owner_player = await tracker.fixtures.make_member(character_names=["HostRun"])
        admin_player = await tracker.fixtures.make_other_player(
            character_names=["RaceDirector"]
        )
        await Player.objects.filter(pk=admin_player.pk).aupdate(adminstrator=True)

        owner_char = await owner_player.characters.afirst()
        assert owner_char is not None

        rs = await tracker.make_race_setup(route_name="Harbor Loop", num_laps=3)
        se = await tracker.make_scheduled_event(
            name="Night Sprint",
            race_setup=rs,
        )
        prev_event = await tracker.make_game_event(
            name="Previous Heat", state=3, owner=owner_char, race_setup=rs
        )
        await GameEventCharacter.objects.acreate(
            game_event=prev_event,
            character=owner_char,
            rank=1,
            laps=3,
            finished=True,
            first_section_total_time_seconds=5.0,
            last_section_total_time_seconds=95.0,
        )

        event = await tracker.make_game_event(
            name="Main Heat",
            state=1,
            owner=owner_char,
            race_setup=rs,
            scheduled_event=se,
        )
        adhoc_event = await tracker.make_game_event(
            name="Adhoc Heat",
            state=1,
            owner=owner_char,
            race_setup=rs,
        )

        owner_headers = _headers(signed_token(owner_player, member=True))
        admin_headers = _headers(signed_token(admin_player, member=True))
        deleted_keys: list[str] = []

        async def _fake_adelete(key: str):
            deleted_keys.append(key)

        with (
            override_settings(
                MOD_SERVER_API_URL="http://127.0.0.1:5001",
                GAME_SERVER_API_URL="http://127.0.0.1:8080",
            ),
            patch.object(
                dashboard_events_routes.cache, "adelete", side_effect=_fake_adelete
            ),
            _client() as client,
        ):
            # 1. Setup via scheduled_event
            with patch(
                "amc.api.dashboard_events_routes.setup_event",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_setup:
                resp_setup = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/setup",
                        json={},
                        headers=owner_headers,
                    ),
                )
            assert resp_setup.status_code == 200
            assert resp_setup.json() == {
                "status": "ok",
                "action": "setup",
                "event_id": event.id,
                "event_guid": event.guid,
                "detail": {"mode": "scheduled_event", "scheduled_event_id": se.id},
            }
            mock_setup.assert_awaited_once()

            # 2. Setup via ad-hoc race_setup (admin acting on owner's event)
            with patch(
                "amc.api.dashboard_events_routes.create_event",
                new_callable=AsyncMock,
                return_value=adhoc_event.guid,
            ) as mock_create:
                resp_adhoc = await cast(
                    Any,
                    client.post(
                        f"/events/{adhoc_event.id}/control/setup",
                        json={},
                        headers=admin_headers,
                    ),
                )
            assert resp_adhoc.status_code == 200
            assert resp_adhoc.json()["detail"]["mode"] == "race_setup"
            mock_create.assert_awaited_once()

            # 3. Auto grid with previous event order
            with patch(
                "amc.api.dashboard_events_routes.auto_starting_grid",
                new_callable=AsyncMock,
                return_value=1,
            ) as mock_grid:
                resp_grid = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/grid",
                        json={"grid_event_id": str(prev_event.id)},
                        headers=owner_headers,
                    ),
                )
            assert resp_grid.status_code == 200
            assert resp_grid.json()["detail"] == {
                "placed": 1,
                "grid_event_id": prev_event.id,
            }
            mock_grid.assert_awaited_once()
            _, grid_kwargs = mock_grid.call_args
            assert grid_kwargs["grid_order"] == [owner_player.unique_id]

            # 4. Countdown (background task)
            with patch(
                "amc.api.dashboard_events_routes.countdown",
                new_callable=AsyncMock,
            ) as mock_countdown:
                resp_cd = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/countdown",
                        json={"countdown_seconds": 10},
                        headers=owner_headers,
                    ),
                )
                assert resp_cd.status_code == 200
                assert resp_cd.json()["status"] == "started"
                assert resp_cd.json()["detail"] == {"countdown_seconds": 10}
                if dashboard_events_routes._background_tasks:
                    await asyncio.gather(*list(dashboard_events_routes._background_tasks))
            mock_countdown.assert_awaited_once()
            _, cd_kwargs = mock_countdown.call_args
            assert cd_kwargs == {"start": 10, "delay": 1.0}

            # 5. Staggered start (background task)
            with patch(
                "amc.api.dashboard_events_routes.staggered_start",
                new_callable=AsyncMock,
            ) as mock_stagger:
                resp_stagger = await cast(
                    Any,
                    client.post(
                        f"/events/{event.id}/control/staggered",
                        json={"stagger_delay_seconds": 15},
                        headers=owner_headers,
                    ),
                )
                assert resp_stagger.status_code == 200
                assert resp_stagger.json()["status"] == "started"
                assert resp_stagger.json()["detail"] == {"stagger_delay_seconds": 15.0}
                if dashboard_events_routes._background_tasks:
                    await asyncio.gather(*list(dashboard_events_routes._background_tasks))
            mock_stagger.assert_awaited_once()
            _, stagger_kwargs = mock_stagger.call_args
            assert stagger_kwargs["delay"] == 15.0

            assert deleted_keys.count(f"dashboard:event:standings:{event.id}") == 4

            for action_name in ("setup", "grid", "countdown", "staggered"):
                audit = await DashboardAuditLog.objects.filter(
                    actor_player=owner_player,
                    action=f"event.control.{action_name}",
                    target_id=str(event.id),
                    outcome="ok",
                ).afirst()
                assert audit is not None
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_dashboard_stream_auth_snapshot_and_redis_fallback():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["StreamDriver"])
        other = await tracker.fixtures.make_other_player(character_names=["OtherStream"])
        char = await player.characters.afirst()
        other_char = await other.characters.afirst()
        assert char is not None and other_char is not None

        await RescueRequest.objects.acreate(character=char, message="Stuck in ditch")
        await tracker.make_game_event(name="Live Stream Heat", state=2, owner=char)

        with _client() as client:
            unauth = await cast(Any, client.get("/stream?once=true"))
            assert unauth.status_code == 401

            non_member = await cast(
                Any,
                client.get(
                    "/stream?once=true",
                    headers=_headers(signed_token(player, member=False)),
                ),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}

            bad_char = await cast(
                Any,
                client.get(
                    f"/stream?once=true&character_guid={other_char.guid}",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            assert bad_char.status_code == 403
            assert bad_char.json() == {"error": "invalid_character"}

            headers = {
                **_headers(signed_token(player, member=True)),
                "Last-Event-ID": "7",
            }
            resp = await cast(
                Any,
                client.get(
                    f"/stream?once=true&character_guid={char.guid}",
                    headers=headers,
                ),
            )
            assert resp.status_code == 200
            assert resp["Content-Type"].startswith("text/event-stream")
            assert resp["Cache-Control"] == "no-cache"
            assert resp["X-Accel-Buffering"] == "no"

            raw_body = (
                resp.content.decode()
                if isinstance(resp.content, bytes)
                else str(resp.content)
            )
            frames = _parse_sse_frames([raw_body])
            assert len(frames) == 1
            assert frames[0]["id"] == "8"
            assert frames[0]["event"] == "snapshot"
            snap = frames[0]["data"]
            assert snap["active_rescue_count"] >= 1
            assert snap["active_event_count"] >= 1
            assert snap["character_name"] == "StreamDriver"
            assert snap["character_guid"] == char.guid
            assert "timestamp" in snap

            # Graceful Redis failure degradation: still emits snapshot + keepalive
            from types import SimpleNamespace

            from amc_backend.dashboard_auth import DashboardUser

            req = SimpleNamespace(
                auth=DashboardUser(player=player, provider="discord", member=True),
                headers={"Last-Event-ID": "10"},
            )
            with (
                patch.object(dashboard_events_routes, "_STREAM_POLL_INTERVAL_S", 0.01),
                patch(
                    "amc.api.dashboard_events_routes.aioredis.from_url",
                    side_effect=ConnectionError("redis down"),
                ),
            ):
                degraded_resp = await dashboard_events_routes.dashboard_stream(
                    req, character_guid=char.guid, once=False
                )
                assert degraded_resp.status_code == 200
                agen = degraded_resp.streaming_content
                first_chunk = await agen.__anext__()
                second_chunk = await agen.__anext__()
                await agen.aclose()

            first_text = first_chunk.decode() if isinstance(first_chunk, bytes) else first_chunk
            second_text = second_chunk.decode() if isinstance(second_chunk, bytes) else second_chunk
            degraded_frames = _parse_sse_frames([first_text, second_text])
            assert [f["event"] for f in degraded_frames] == ["snapshot", "keepalive"]
            assert degraded_frames[0]["id"] == "11"
            assert degraded_frames[1]["id"] == "12"

            # Non-ASCII Last-Event-ID safely resets to 0 instead of raising 500
            unicode_req = SimpleNamespace(
                auth=DashboardUser(player=player, provider="discord", member=True),
                headers={"Last-Event-ID": "²³"},
            )
            unicode_resp = await dashboard_events_routes.dashboard_stream(
                unicode_req, character_guid=char.guid, once=True
            )
            assert unicode_resp.status_code == 200
            unicode_frames = _parse_sse_frames(
                [
                    b.decode() if isinstance(b, bytes) else b
                    for b in unicode_resp.streaming_content
                ]
            )
            assert unicode_frames[0]["id"] == "1"

            # Stream sanitizer drops private chat, slash commands, and player PII keys
            assert (
                dashboard_events_routes._sanitize_stream_event(
                    {"chat_type": "Company", "message": "secret", "player_id": 123}
                )
                is None
            )
            assert (
                dashboard_events_routes._sanitize_stream_event(
                    {"chat_type": "normal", "message": "/withdraw 5000"}
                )
                is None
            )
            assert dashboard_events_routes._sanitize_stream_event(
                {
                    "type": "event_update",
                    "title": "Touge Heat Started",
                    "player_id": 76561198000000000,
                    "discord_id": 999,
                    "character_guid": "abc",
                }
            ) == {"type": "event_update", "title": "Touge Heat Started"}
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_list_events_separates_active_upcoming_and_past_scheduled_events():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["SchedDriver"])
        other = await tracker.fixtures.make_other_player(
            character_names=["SchedRival"]
        )
        driver = await player.characters.afirst()
        rival = await other.characters.afirst()
        assert driver is not None and rival is not None

        rs = await tracker.make_race_setup(route_name="Harbor Loop", num_laps=3)
        champ = await tracker.make_championship("Weekly Series")
        now = timezone.now()

        upcoming_se = await tracker.make_scheduled_event(
            name="Next Sunday Cup",
            start_time=now + timedelta(days=2),
            race_setup=rs,
            championship=champ,
        )
        active_se = await tracker.make_scheduled_event(
            name="Tonight Live Club Event",
            start_time=now - timedelta(minutes=30),
            end_time=now + timedelta(hours=2),
            race_setup=rs,
            championship=champ,
        )
        past_se = await tracker.make_scheduled_event(
            name="Last Week Classic",
            start_time=now - timedelta(days=7),
            end_time=now - timedelta(days=7) + timedelta(hours=2),
            race_setup=rs,
            championship=champ,
        )

        # Standalone pickup GameEvent (scheduled_event=None) + club runs
        standalone_live = await tracker.make_game_event(
            name="Pickup Touge", state=2, owner=driver, race_setup=rs
        )
        heat_1 = await tracker.make_game_event(
            name="Last Week Heat 1",
            state=3,
            owner=driver,
            race_setup=rs,
            scheduled_event=past_se,
            start_time=now - timedelta(days=7),
        )
        heat_2 = await tracker.make_game_event(
            name="Last Week Heat 2",
            state=3,
            owner=rival,
            race_setup=rs,
            scheduled_event=past_se,
            start_time=now - timedelta(days=7, minutes=-20),
        )
        await GameEventCharacter.objects.acreate(
            game_event=heat_1,
            character=driver,
            rank=2,
            finished=True,
            laps=3,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=220.5,
            best_lap_time=68.2,
        )
        await GameEventCharacter.objects.acreate(
            game_event=heat_1,
            character=rival,
            rank=1,
            finished=True,
            laps=3,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=215.0,
            best_lap_time=67.0,
        )
        await GameEventCharacter.objects.acreate(
            game_event=heat_2,
            character=driver,
            rank=1,
            finished=True,
            laps=3,
            first_section_total_time_seconds=10.0,
            last_section_total_time_seconds=208.4,
            best_lap_time=65.1,
        )

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    "/events",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            assert resp.status_code == 200
            data = resp.json()

            assert any(item["id"] == upcoming_se.id for item in data["upcoming"])
            active_match = next(
                (item for item in data["active_scheduled"] if item["id"] == active_se.id),
                None,
            )
            assert active_match is not None
            assert active_match["status"] == "active"

            past_match = next(
                (item for item in data["past_scheduled"] if item["id"] == past_se.id),
                None,
            )
            assert past_match is not None
            assert past_match["status"] == "completed"
            assert past_match["run_count"] == 2
            assert past_match["participant_count"] == 2
            assert past_match["winner_name"] == "SchedDriver"
            assert past_match["best_time"] == pytest.approx(198.4)
            assert [p["character_name"] for p in past_match["podium"]] == [
                "SchedDriver",
                "SchedRival",
            ]

            pickup = next(
                (item for item in data["live"] if item["id"] == standalone_live.id),
                None,
            )
            assert pickup is not None
            assert pickup["scheduled_event_id"] is None
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_scheduled_event_aggregates_multiple_game_events_and_points():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["PointsP2"])
        other = await tracker.fixtures.make_other_player(
            character_names=["PointsLeader"]
        )
        p2 = await player.characters.afirst()
        leader = await other.characters.afirst()
        assert p2 is not None and leader is not None

        rs = await tracker.make_race_setup(route_name="Gyeongju GP", num_laps=4)
        champ = await tracker.make_championship("Points Championship")
        now = timezone.now()
        se = await tracker.make_scheduled_event(
            name="Gyeongju Twin Heats",
            start_time=now - timedelta(hours=3),
            end_time=now - timedelta(hours=1),
            race_setup=rs,
            championship=champ,
            description="Two-heat championship round.",
        )

        heat1 = await tracker.make_game_event(
            name="Heat 1",
            state=3,
            race_setup=rs,
            scheduled_event=se,
            start_time=now - timedelta(hours=3),
        )
        heat2 = await tracker.make_game_event(
            name="Heat 2",
            state=3,
            race_setup=rs,
            scheduled_event=se,
            start_time=now - timedelta(hours=2),
        )

        # Leader scores more ChampionshipPoints overall (10+8=18 vs 8+6=14),
        # even though P2 sets the fastest single-heat total & best lap in Heat 2.
        h1_leader = await GameEventCharacter.objects.acreate(
            game_event=heat1,
            character=leader,
            rank=1,
            finished=True,
            laps=4,
            first_section_total_time_seconds=0.0,
            last_section_total_time_seconds=250.0,
            best_lap_time=61.5,
        )
        h2_leader = await GameEventCharacter.objects.acreate(
            game_event=heat2,
            character=leader,
            rank=2,
            finished=True,
            laps=4,
            first_section_total_time_seconds=0.0,
            last_section_total_time_seconds=252.0,
            best_lap_time=62.0,
        )
        h1_p2 = await GameEventCharacter.objects.acreate(
            game_event=heat1,
            character=p2,
            rank=2,
            finished=True,
            laps=4,
            first_section_total_time_seconds=0.0,
            last_section_total_time_seconds=255.0,
            best_lap_time=62.5,
        )
        h2_p2 = await GameEventCharacter.objects.acreate(
            game_event=heat2,
            character=p2,
            rank=1,
            finished=True,
            laps=4,
            first_section_total_time_seconds=0.0,
            last_section_total_time_seconds=244.0,
            best_lap_time=59.8,
        )

        await ChampionshipPoint.objects.acreate(
            championship=champ, participant=h1_leader, points=10
        )
        await ChampionshipPoint.objects.acreate(
            championship=champ, participant=h2_leader, points=8
        )
        await ChampionshipPoint.objects.acreate(
            championship=champ, participant=h1_p2, points=8
        )
        await ChampionshipPoint.objects.acreate(
            championship=champ, participant=h2_p2, points=6
        )

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/events/scheduled/{se.id}",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == se.id
            assert body["status"] == "completed"
            assert body["run_count"] == 2
            assert body["participant_count"] == 2
            assert body["fastest_lap"]["character_name"] == "PointsP2"
            assert body["fastest_lap"]["best_lap"] == pytest.approx(59.8)

            rankings = body["rankings"]
            assert [r["character_name"] for r in rankings] == [
                "PointsLeader",
                "PointsP2",
            ]
            assert rankings[0]["points"] == 18
            assert rankings[0]["attempts_count"] == 2
            assert rankings[0]["runs_count"] == 2
            assert rankings[1]["points"] == 14
            assert rankings[1]["best_lap"] == pytest.approx(59.8)
            assert rankings[1]["game_event_id"] == heat2.id
            assert len(body["runs"]) == 2
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_scheduled_event_time_trial_null_end_time_or_race_setup_safe():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["TTDriver"])
        driver = await player.characters.afirst()
        assert driver is not None

        now = timezone.now()
        unrelated_rs = await tracker.make_race_setup(route_name="Unrelated Route")
        unrelated_ge = await tracker.make_game_event(
            name="Unrelated Race",
            state=3,
            race_setup=unrelated_rs,
            start_time=now - timedelta(hours=1),
        )
        await GameEventCharacter.objects.acreate(
            game_event=unrelated_ge,
            character=driver,
            rank=1,
            finished=True,
            laps=2,
            first_section_total_time_seconds=0.0,
            last_section_total_time_seconds=120.0,
        )

        se = await tracker.make_scheduled_event(
            name="Open Window TT",
            start_time=now - timedelta(hours=2),
            end_time=None,
            race_setup=None,
            time_trial=True,
        )

        with _client() as client:
            resp = await cast(
                Any,
                client.get(
                    f"/events/scheduled/{se.id}",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == se.id
            assert body["run_count"] == 0
            assert body["rankings"] == []
            assert body["runs"] == []
    finally:
        await tracker.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_get_scheduled_event_not_found_and_unauthorized():
    tracker = _EventTestTracker()
    try:
        player = await tracker.fixtures.make_member(character_names=["AuthCheck"])
        with _client() as client:
            unauth = await cast(Any, client.get("/events/scheduled/999999"))
            assert unauth.status_code == 401

            non_member = await cast(
                Any,
                client.get(
                    "/events/scheduled/999999",
                    headers=_headers(signed_token(player, member=False)),
                ),
            )
            assert non_member.status_code == 403
            assert non_member.json() == {"error": "not_member"}

            not_found = await cast(
                Any,
                client.get(
                    "/events/scheduled/999999",
                    headers=_headers(signed_token(player, member=True)),
                ),
            )
            assert not_found.status_code == 404
    finally:
        await tracker.cleanup()
