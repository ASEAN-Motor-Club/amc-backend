"""Tests for ``PATCH /api/dashboard/settings/language`` (EP-61).

Plain async pytest functions rather than Django TestCase wrappers: async ORM
writes commit outside TestCase rollback, so the fixture rows are deleted
explicitly in ``finally`` blocks.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, cast

import pytest
from ninja.testing import TestAsyncClient

from amc.api import dashboard_settings_routes
from amc.models import Player
from amc.test_dashboard_helpers import DashboardFixtures, signed_token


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
