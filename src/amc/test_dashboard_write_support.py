"""Unit tests for ``amc.api.dashboard_write_support``."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone

from amc.api import dashboard_write_support as support
from amc.models import DashboardAuditLog, DashboardIdempotencyKey
from amc.test_dashboard_helpers import DashboardFixtures


def test_confirm_token_roundtrip_tamper_and_expiry():
    token = support.sign_confirm_token(
        player_id=42,
        character_guid="CHAR-GUID-1",
        action="burn",
        amount=50000,
        ttl_s=300,
    )
    assert support.verify_confirm_token(
        token, player_id=42, character_guid="CHAR-GUID-1", action="burn", amount=50000
    )

    # Mismatched context fields fail
    assert not support.verify_confirm_token(
        token, player_id=99, character_guid="CHAR-GUID-1", action="burn", amount=50000
    )
    assert not support.verify_confirm_token(
        token, player_id=42, character_guid="CHAR-GUID-2", action="burn", amount=50000
    )
    assert not support.verify_confirm_token(
        token, player_id=42, character_guid="CHAR-GUID-1", action="donate", amount=50000
    )
    assert not support.verify_confirm_token(
        token, player_id=42, character_guid="CHAR-GUID-1", action="burn", amount=100
    )

    # Tampered signature or malformed tokens fail
    encoded, sig = token.rsplit(".", 1)
    bad_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
    assert not support.verify_confirm_token(
        f"{encoded}.{bad_sig}",
        player_id=42,
        character_guid="CHAR-GUID-1",
        action="burn",
        amount=50000,
    )
    assert not support.verify_confirm_token(
        "not-a-valid-token",
        player_id=42,
        character_guid="CHAR-GUID-1",
        action="burn",
        amount=50000,
    )
    assert not support.verify_confirm_token(
        None, player_id=42, character_guid="CHAR-GUID-1", action="burn", amount=50000
    )

    # Expired token fails
    expired = support.sign_confirm_token(
        player_id=42,
        character_guid="CHAR-GUID-1",
        action="burn",
        amount=50000,
        ttl_s=-1,
    )
    assert not support.verify_confirm_token(
        expired,
        player_id=42,
        character_guid="CHAR-GUID-1",
        action="burn",
        amount=50000,
    )


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_claim_and_complete_idempotency_lifecycle():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["IdemChar"])
        other = await fixtures.make_other_player(character_names=["OtherChar"])

        h1 = support.hash_payload({"amount": 1000})
        h2 = support.hash_payload({"amount": 2000})

        # Missing or oversized keys are rejected cleanly
        row_empty, err_empty = await support.claim_idempotency(
            player, "/bank/donate", "   ", h1
        )
        assert row_empty is None
        assert err_empty == (400, {"error": "idempotency_key_required"})

        row_long, err_long = await support.claim_idempotency(
            player, "/bank/donate", "x" * 256, h1
        )
        assert row_long is None
        assert err_long == (400, {"error": "invalid_idempotency_key"})

        # Fresh claim succeeds
        row, err = await support.claim_idempotency(player, "/bank/donate", "key-1", h1)
        assert err is None
        assert row is not None
        assert row.response_code == 0

        # Same key while in-progress -> 409 idempotency_in_progress
        dup_row, dup_err = await support.claim_idempotency(
            player, "/bank/donate", "key-1", h1
        )
        assert dup_row is None
        assert dup_err == (409, {"error": "idempotency_in_progress"})

        # Different payload hash or endpoint while in-progress -> 409 idempotency_conflict
        conf_row, conf_err = await support.claim_idempotency(
            player, "/bank/donate", "key-1", h2
        )
        assert conf_row is None
        assert conf_err == (409, {"error": "idempotency_conflict"})

        ep_row, ep_err = await support.claim_idempotency(
            player, "/bank/burn", "key-1", h1
        )
        assert ep_row is None
        assert ep_err == (409, {"error": "idempotency_conflict"})

        # Complete and replay
        await support.complete_idempotency(row, 200, {"status": "ok", "amount": 1000})
        replay_row, replay_err = await support.claim_idempotency(
            player, "/bank/donate", "key-1", h1
        )
        assert replay_row is None
        assert replay_err == (200, {"status": "ok", "amount": 1000})

        # Completed key with different hash still returns conflict
        after_conf_row, after_conf_err = await support.claim_idempotency(
            player, "/bank/donate", "key-1", h2
        )
        assert after_conf_row is None
        assert after_conf_err == (409, {"error": "idempotency_conflict"})

        # Another player can independently use the same key string
        other_row, other_err = await support.claim_idempotency(
            other, "/bank/donate", "key-1", h2
        )
        assert other_err is None
        assert other_row is not None
    finally:
        await DashboardIdempotencyKey.objects.filter(
            key="key-1"
        ).adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_record_audit_creates_row_and_fails_safely():
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["AuditChar"])
        character = await player.characters.afirst()
        assert character is not None

        fake_request = SimpleNamespace(
            headers={
                "X-Request-Id": "req-abc-123",
                "X-Forwarded-For": "203.0.113.5, 10.0.0.1",
            },
            META={},
        )
        row = await support.record_audit(
            player,
            character,
            "bank_donate",
            target_kind="character",
            target_id=str(character.guid),
            outcome="ok",
            detail={"amount": 500},
            idempotency_key="idem-audit-1",
            request=fake_request,
        )
        assert row is not None
        assert row.actor_player_id == player.pk
        assert row.actor_character_id == character.pk
        assert row.action == "bank_donate"
        assert row.target_kind == "character"
        assert row.target_id == character.guid
        assert row.outcome == "ok"
        assert row.detail == {"amount": 500}
        assert row.idempotency_key == "idem-audit-1"
        assert row.request_id == "req-abc-123"
        expected_ip_hash = hashlib.sha256(b"203.0.113.5").hexdigest()
        assert row.ip_hash == expected_ip_hash

        # DB failure inside record_audit is swallowed safely and returns None
        with patch.object(
            DashboardAuditLog.objects,
            "acreate",
            AsyncMock(side_effect=RuntimeError("db down")),
        ):
            failed = await support.record_audit(player, character, "bank_donate")
        assert failed is None
    finally:
        await DashboardAuditLog.objects.filter(action="bank_donate").adelete()
        await fixtures.cleanup()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_is_character_online_roster_and_last_online_fallback(settings):
    fixtures = DashboardFixtures()
    try:
        player = await fixtures.make_member(character_names=["OnlineChar", "OfflineChar"])
        online_char = await player.characters.aget(name="OnlineChar")
        offline_char = await player.characters.aget(name="OfflineChar")

        now = timezone.now()
        online_char.last_online = now - timedelta(minutes=10)
        offline_char.last_online = now - timedelta(seconds=10)
        await online_char.asave(update_fields=["last_online"])
        await offline_char.asave(update_fields=["last_online"])

        settings.MOD_SERVER_API_URL = "http://127.0.0.1:59999"

        # 1. Healthy roster is authoritative even when last_online says otherwise
        roster_mock = AsyncMock(
            return_value=[{"CharacterGuid": online_char.guid.lower()}]
        )
        with patch.object(support, "get_players_mod", roster_mock):
            assert await support.is_character_online(online_char) is True
            assert await support.is_character_online(offline_char) is False

        # 2. Roster failure falls back to 60s last_online window
        with patch.object(
            support, "get_players_mod", AsyncMock(side_effect=RuntimeError("timeout"))
        ):
            assert await support.is_character_online(offline_char) is True
            assert await support.is_character_online(online_char) is False

        # 3. require_online_character enforces ownership before online check
        foreign, foreign_err = await support.require_online_character(
            player, "NO-SUCH-GUID"
        )
        assert foreign is None
        assert foreign_err == (403, {"error": "invalid_character"})

        with patch.object(
            support, "get_players_mod", AsyncMock(return_value=[])
        ):
            off_char, off_err = await support.require_online_character(
                player, offline_char.guid
            )
        assert off_char is None
        assert off_err == (409, {"error": "offline"})

        with patch.object(
            support,
            "get_players_mod",
            AsyncMock(return_value=[{"CharacterGuid": online_char.guid}]),
        ):
            ok_char, ok_err = await support.require_online_character(
                player, online_char.guid
            )
        assert ok_err is None
        assert ok_char is not None
        assert ok_char.pk == online_char.pk
    finally:
        await fixtures.cleanup()


@pytest.mark.asyncio
async def test_check_rate_limit_counts_and_fails_open():
    counts: dict[str, int] = {}
    expirations: dict[str, int] = {}

    class FakeRedis:
        async def incr(self, key: str) -> int:
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

        async def expire(self, key: str, ttl: int) -> None:
            expirations[key] = ttl

        async def aclose(self) -> None:
            return None

    with patch.object(support.aioredis, "from_url", return_value=FakeRedis()):
        assert await support.check_rate_limit("donate", 123, limit=2, window_s=60) is False
        assert await support.check_rate_limit("donate", 123, limit=2, window_s=60) is False
        assert await support.check_rate_limit("donate", 123, limit=2, window_s=60) is True
        assert expirations["dashboard:rate:donate:123"] == 60

    # Fail-open when Redis raises
    with patch.object(
        support.aioredis, "from_url", side_effect=ConnectionError("redis down")
    ):
        assert await support.check_rate_limit("donate", 123, limit=2, window_s=60) is False
