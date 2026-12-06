"""Tests for dashboard social, community, criminals board, and credits endpoints.

Covers EP-41 (``GET /criminals``), EP-72 (``POST /social/thank``),
EP-73 (``GET /social/thanks``), plus ``GET /community`` and ``GET /credits``.
Async pytest functions commit outside Django's TestCase transaction, so every
created DB row is tracked and deleted in ``finally`` blocks.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from django.conf import settings
from django.utils import timezone
from ninja.testing import TestAsyncClient

from amc.api import dashboard_social_routes
from amc.models import (
    Character,
    DashboardAuditLog,
    NewsItem,
    PoliceSession,
    Thank,
    Wanted,
)
from amc.special_cargo import calculate_boss_cut_ratio, calculate_criminal_level, wanted_trigger_chance
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


@contextmanager
def _client():
    router = dashboard_social_routes.dashboard_social_router
    prev_api = getattr(router, "api", None)
    try:
        yield TestAsyncClient(router)
    finally:
        router.api = prev_api


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_social_endpoints_require_auth_and_membership():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["MemberSocial"])
        non_member_headers = _headers(signed_token(player, member=False))

        with _client() as client:
            for method, path in (
                ("get", "/criminals"),
                ("get", "/social/thanks"),
                ("get", "/community"),
                ("get", "/credits"),
            ):
                unauth = await cast(Any, getattr(client, method)(path))
                assert unauth.status_code == 401

                forbidden = await cast(
                    Any, getattr(client, method)(path, headers=non_member_headers)
                )
                assert forbidden.status_code == 403
                assert forbidden.json() == {"error": "not_member"}

            unauth_post = await cast(
                Any,
                client.post("/social/thank", json={"target_name": "Someone"}),
            )
            assert unauth_post.status_code == 401

            forbidden_post = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={"target_name": "Someone"},
                    headers=non_member_headers,
                ),
            )
            assert forbidden_post.status_code == 403
            assert forbidden_post.json() == {"error": "not_member"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_social_endpoints_reject_foreign_character_guid():
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member(character_names=["CallerOwn"])
        other = await fixtures.make_other_player(character_names=["OtherChar"])
        other_char = await Character.objects.aget(player=other, name="OtherChar")
        token = signed_token(caller, member=True)

        with _client() as client:
            for path in (
                f"/criminals?character_guid={other_char.guid}",
                f"/social/thanks?character_guid={other_char.guid}",
                f"/community?character_guid={other_char.guid}",
            ):
                resp = await cast(Any, client.get(path, headers=_headers(token)))
                assert resp.status_code == 403
                assert resp.json() == {"error": "invalid_character"}

            post_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": other_char.guid,
                        "target_name": "OtherChar",
                    },
                    headers=_headers(token),
                ),
            )
            assert post_resp.status_code == 403
            assert post_resp.json() == {"error": "invalid_character"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_criminals_board_bounties_boss_cut_and_risk_ladder():
    fixtures = DashboardFixtures()
    created_wanted_ids: list[int] = []
    created_police_ids: list[int] = []
    try:
        now = timezone.now()
        boss_player = await fixtures.make_other_player(
            character_names=["KingpinBoss"]
        )
        boss_char = await Character.objects.aget(
            player=boss_player, name="KingpinBoss"
        )
        boss_char.criminal_score = 1_500_000
        boss_char.last_online = now
        await boss_char.asave(update_fields=["criminal_score", "last_online"])

        caller = await fixtures.make_member(character_names=["RunnerCaller"])
        caller_char = await Character.objects.aget(
            player=caller, name="RunnerCaller"
        )
        caller_char.criminal_score = 200_000
        caller_char.last_online = now
        await caller_char.asave(update_fields=["criminal_score", "last_online"])

        cop_player = await fixtures.make_other_player(character_names=["DutyOfficer"])
        cop_char = await Character.objects.aget(
            player=cop_player, name="DutyOfficer"
        )
        cop_char.criminal_score = 50_000
        await cop_char.asave(update_fields=["criminal_score"])
        police_sess = await PoliceSession.objects.acreate(character=cop_char)
        created_police_ids.append(police_sess.pk)

        w_boss = await Wanted.objects.acreate(
            character=boss_char,
            wanted_remaining=360.0,
            amount=150_000,
        )
        w_caller = await Wanted.objects.acreate(
            character=caller_char,
            wanted_remaining=120.0,
            amount=25_000,
        )
        w_cop = await Wanted.objects.acreate(
            character=cop_char,
            wanted_remaining=240.0,
            amount=999_999,
        )
        created_wanted_ids.extend([w_boss.pk, w_caller.pk, w_cop.pk])

        token = signed_token(caller, member=True)
        with (
            patch.object(settings, "MOD_SERVER_API_URL", ""),
            patch.object(settings, "GAME_SERVER_API_URL", ""),
            _client() as client,
        ):
            resp = await cast(
                Any,
                client.get(
                    f"/criminals?character_guid={caller_char.guid}",
                    headers=_headers(token),
                ),
            )

        assert resp.status_code == 200
        data = resp.json()

        bounty_names = [b["name"] for b in data["active_bounties"]]
        assert "KingpinBoss" in bounty_names
        assert "RunnerCaller" in bounty_names
        assert "DutyOfficer" not in bounty_names

        caller_bounty = next(
            b for b in data["active_bounties"] if b["name"] == "RunnerCaller"
        )
        assert caller_bounty["is_self"] is True
        assert caller_bounty["online"] is True
        assert caller_bounty["bounty"] == 25_000

        assert data["boss"]["name"] == "KingpinBoss"
        expected_cut = calculate_boss_cut_ratio(
            calculate_criminal_level(200_000),
            calculate_criminal_level(1_500_000),
        )
        assert data["boss_cut_ratio"] == pytest.approx(expected_cut, abs=1e-4)
        assert data["caller"]["character_name"] == "RunnerCaller"
        assert data["caller"]["is_wanted"] is True
        assert data["caller"]["active_wanted"]["bounty"] == 25_000
        assert data["caller"]["is_boss"] is False

        assert len(data["risk_ladder"]) == 7
        first_tier = data["risk_ladder"][0]
        assert first_tier["label"] == "$10k"
        assert first_tier["chance"] == pytest.approx(
            wanted_trigger_chance(10_000, 200_000, None), abs=1e-4
        )
        last_tier = data["risk_ladder"][-1]
        assert last_tier["label"] == "$1M"
        assert last_tier["guaranteed"] is True
    finally:
        if created_wanted_ids:
            await Wanted.objects.filter(pk__in=created_wanted_ids).adelete()
        if created_police_ids:
            await PoliceSession.objects.filter(pk__in=created_police_ids).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_thank_happy_path_cooldown_self_and_offline():
    fixtures = DashboardFixtures()
    created_thank_ids: list[int] = []
    try:
        now = timezone.now()
        caller = await fixtures.make_member(character_names=["ThankSender", "SenderAlt"])
        sender_char = await Character.objects.aget(player=caller, name="ThankSender")
        alt_char = await Character.objects.aget(player=caller, name="SenderAlt")
        sender_char.last_online = now
        alt_char.last_online = now
        await sender_char.asave(update_fields=["last_online"])
        await alt_char.asave(update_fields=["last_online"])

        recipient_player = await fixtures.make_other_player(
            character_names=["[R] HelperDriver", "OfflinePal"]
        )
        helper_char = await Character.objects.aget(
            player=recipient_player, name="[R] HelperDriver"
        )
        offline_char = await Character.objects.aget(
            player=recipient_player, name="OfflinePal"
        )
        helper_char.last_online = now
        offline_char.last_online = now - timedelta(hours=2)
        await helper_char.asave(update_fields=["last_online"])
        await offline_char.asave(update_fields=["last_online"])
        initial_score = recipient_player.social_score

        token = signed_token(caller, member=True)

        with (
            patch.object(settings, "MOD_SERVER_API_URL", ""),
            patch.object(settings, "GAME_SERVER_API_URL", ""),
            patch(
                "amc.api.dashboard_social_routes.check_rate_limit",
                new=AsyncMock(return_value=False),
            ),
            _client() as client,
        ):
            # 1. Self-thank (same character) -> 400 self_thank
            self_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "ThankSender",
                    },
                    headers=_headers(token),
                ),
            )
            assert self_resp.status_code == 400
            assert self_resp.json() == {"error": "self_thank"}

            # 2. Self-thank (own alt character) -> 400 self_thank
            alt_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "SenderAlt",
                    },
                    headers=_headers(token),
                ),
            )
            assert alt_resp.status_code == 400
            assert alt_resp.json() == {"error": "self_thank"}

            # 3. Offline target -> 409 target_offline
            offline_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "OfflinePal",
                    },
                    headers=_headers(token),
                ),
            )
            assert offline_resp.status_code == 409
            assert offline_resp.json() == {"error": "target_offline"}

            # 4. Unknown target -> 404 target_not_found
            missing_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "NoSuchDriver99999",
                    },
                    headers=_headers(token),
                ),
            )
            assert missing_resp.status_code == 404
            assert missing_resp.json() == {"error": "target_not_found"}

            # 5. Happy path (tag-stripped prefix match) -> 200
            ok_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "Helper",
                        "reason": "Tow out of the ditch!",
                    },
                    headers=_headers(token),
                ),
            )
            assert ok_resp.status_code == 200
            ok_body = ok_resp.json()
            assert ok_body["status"] == "ok"
            assert ok_body["recipient_name"] == "[R] HelperDriver"
            assert ok_body["reason"] == "Tow out of the ditch!"
            created_thank_ids.append(ok_body["id"])

            await recipient_player.arefresh_from_db()
            assert recipient_player.social_score == initial_score + 1

            # Audit log written
            audit = await DashboardAuditLog.objects.filter(
                actor_player=caller,
                action="social.thank",
                target_id=str(helper_char.pk),
            ).afirst()
            assert audit is not None
            assert audit.detail["reason"] == "Tow out of the ditch!"

            # 6. Immediate duplicate thank -> 409 cooldown_active
            cd_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "HelperDriver",
                    },
                    headers=_headers(token),
                ),
            )
            assert cd_resp.status_code == 409
            assert cd_resp.json() == {"error": "cooldown_active"}

            # 7. Offline sender -> 409 offline
            sender_char.last_online = now - timedelta(minutes=10)
            await sender_char.asave(update_fields=["last_online"])
            sender_off_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": sender_char.guid,
                        "target_name": "Helper",
                    },
                    headers=_headers(token),
                ),
            )
            assert sender_off_resp.status_code == 409
            assert sender_off_resp.json() == {"error": "offline"}
    finally:
        await DashboardAuditLog.objects.filter(
            action="social.thank", actor_player_id__in=fixtures.tracked_players
        ).adelete()
        if created_thank_ids:
            await Thank.objects.filter(pk__in=created_thank_ids).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_send_thank_rate_limit():
    fixtures = DashboardFixtures()
    try:
        caller = await fixtures.make_member(character_names=["RateLimitedSender"])
        token = signed_token(caller, member=True)
        with (
            patch(
                "amc.api.dashboard_social_routes.check_rate_limit",
                new=AsyncMock(return_value=True),
            ),
            _client() as client,
        ):
            resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={"target_name": "Anyone"},
                    headers=_headers(token),
                ),
            )
        assert resp.status_code == 429
        assert resp.json() == {"error": "rate_limited"}
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_thanks_list_and_community_hub_and_credits():
    fixtures = DashboardFixtures()
    created_thank_ids: list[int] = []
    created_news_ids: list[int] = []
    try:
        now = timezone.now()
        caller = await fixtures.make_member(character_names=["MeDriver"])
        me_char = await Character.objects.aget(player=caller, name="MeDriver")
        me_char.last_online = now
        await me_char.asave(update_fields=["last_online"])

        other = await fixtures.make_other_player(character_names=["PeerDriver"])
        peer_char = await Character.objects.aget(player=other, name="PeerDriver")
        peer_char.last_online = now
        await peer_char.asave(update_fields=["last_online"])

        t_recent_given = await Thank.objects.acreate(
            sender_character=me_char,
            recipient_character=peer_char,
            timestamp=now - timedelta(minutes=10),
        )
        t_recent_received = await Thank.objects.acreate(
            sender_character=peer_char,
            recipient_character=me_char,
            timestamp=now - timedelta(days=2),
        )
        t_old = await Thank.objects.acreate(
            sender_character=peer_char,
            recipient_character=me_char,
            timestamp=now - timedelta(days=45),
        )
        created_thank_ids.extend([t_recent_given.pk, t_recent_received.pk, t_old.pk])

        news_active = await NewsItem.objects.acreate(
            title="Season 9 Launch",
            body="New mountain routes are live.",
            expires_at=now + timedelta(days=3),
        )
        news_expired = await NewsItem.objects.acreate(
            title="Old Expired News",
            body="Should not appear.",
            expires_at=now - timedelta(hours=1),
        )
        created_news_ids.extend([news_active.pk, news_expired.pk])

        token = signed_token(caller, member=True)
        with (
            patch.object(settings, "MOD_SERVER_API_URL", ""),
            patch.object(settings, "GAME_SERVER_API_URL", ""),
            _client() as client,
        ):
            thanks_resp = await cast(
                Any,
                client.get(
                    f"/social/thanks?character_guid={me_char.guid}",
                    headers=_headers(token),
                ),
            )
            assert thanks_resp.status_code == 200
            tdata = thanks_resp.json()
            assert tdata["received_30d"] == 1
            assert tdata["given_30d"] == 1
            assert len(tdata["recent"]) == 2
            assert tdata["recent"][0]["direction"] == "given"
            assert tdata["recent"][1]["direction"] == "received"

            peer_online = next(
                (r for r in tdata["online_recipients"] if r["name"] == "PeerDriver"),
                None,
            )
            assert peer_online is not None
            assert peer_online["cooldown_active"] is True
            assert peer_online["cooldown_remaining_seconds"] > 0
            assert all(r["name"] != "MeDriver" for r in tdata["online_recipients"])

            comm_resp = await cast(
                Any,
                client.get(
                    f"/community?character_guid={me_char.guid}",
                    headers=_headers(token),
                ),
            )
            assert comm_resp.status_code == 200
            cdata = comm_resp.json()
            news_titles = [n["title"] for n in cdata["news"]]
            assert "Season 9 Launch" in news_titles
            assert "Old Expired News" not in news_titles
            assert cdata["my_thanks"] == {"received_30d": 1, "given_30d": 1}
            assert "PeerDriver" in cdata["online_players"]
            assert "MeDriver" not in cdata["online_players"]

            credits_resp = await cast(
                Any, client.get("/credits", headers=_headers(token))
            )
            assert credits_resp.status_code == 200
            crdata = credits_resp.json()
            assert crdata["title"] == "Credits"
            assert crdata["intro"]
            section_titles = [s["title"] for s in crdata["sections"]]
            assert "Dev" in section_titles
            assert "Admins" in section_titles
            for line in crdata["raw_lines"]:
                assert "<" not in line and ">" not in line
    finally:
        if created_thank_ids:
            await Thank.objects.filter(pk__in=created_thank_ids).adelete()
        if created_news_ids:
            await NewsItem.objects.filter(pk__in=created_news_ids).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_criminals_boss_caller_and_thank_mod_resilience():
    fixtures = DashboardFixtures()
    created_thank_ids: list[int] = []
    try:
        now = timezone.now()
        boss_player = await fixtures.make_member(character_names=["TopBoss"])
        boss_char = await Character.objects.aget(player=boss_player, name="TopBoss")
        boss_char.criminal_score = 9_999_999
        boss_char.last_online = now
        await boss_char.asave(update_fields=["criminal_score", "last_online"])

        peer_player = await fixtures.make_other_player(character_names=["Sidekick"])
        peer_char = await Character.objects.aget(player=peer_player, name="Sidekick")
        peer_char.last_online = now
        await peer_char.asave(update_fields=["last_online"])

        # An expired thank (>1h ago) should NOT block a fresh thank.
        old_thank = await Thank.objects.acreate(
            sender_character=boss_char,
            recipient_character=peer_char,
            timestamp=now - timedelta(hours=2),
        )
        created_thank_ids.append(old_thank.pk)

        token = signed_token(boss_player, member=True)
        with (
            patch.object(settings, "MOD_SERVER_API_URL", ""),
            patch.object(settings, "GAME_SERVER_API_URL", ""),
            patch(
                "amc.api.dashboard_social_routes.check_rate_limit",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "amc.api.dashboard_social_routes._notify_thank_in_game",
                new=AsyncMock(return_value=None),
            ),
            _client() as client,
        ):
            crim_resp = await cast(
                Any,
                client.get(
                    f"/criminals?character_guid={boss_char.guid}",
                    headers=_headers(token),
                ),
            )
            assert crim_resp.status_code == 200
            cdata = crim_resp.json()
            assert cdata["caller"]["is_boss"] is True
            assert cdata["caller"]["boss_cut_ratio"] == 0.0
            assert cdata["caller"]["rank"] == 1

            empty_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={"character_guid": boss_char.guid, "target_name": "   "},
                    headers=_headers(token),
                ),
            )
            assert empty_resp.status_code == 400
            assert empty_resp.json() == {"error": "invalid_target"}

            ok_resp = await cast(
                Any,
                client.post(
                    "/social/thank",
                    json={
                        "character_guid": boss_char.guid,
                        "target_name": "Sidekick",
                    },
                    headers=_headers(token),
                ),
            )
            assert ok_resp.status_code == 200
            created_thank_ids.append(ok_resp.json()["id"])
    finally:
        await DashboardAuditLog.objects.filter(
            action="social.thank", actor_player_id__in=fixtures.tracked_players
        ).adelete()
        if created_thank_ids:
            await Thank.objects.filter(pk__in=created_thank_ids).adelete()
        await fixtures.cleanup()
