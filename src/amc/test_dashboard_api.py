"""Integration and structural security tests for the dashboard router.

DB fixtures are created inside the coroutine and their PKs are tracked: async
ORM writes commit outside TestCase rollback, so leaving rows behind corrupts
unrelated global-count tests elsewhere in the suite.
"""

import ast
import asyncio
import importlib
from pathlib import Path
from typing import Any, cast

from django.test import TestCase
from ninja.testing import TestAsyncClient

from amc.test_dashboard_helpers import DashboardFixtures, signed_token

ROUTER_PATH = Path(__file__).parent / "api" / "dashboard_routes.py"
AUTH_PATH = Path(__file__).parent / "api" / "auth_routes.py"


class DashboardApiTests(TestCase):
    """AUTH-I-02..05: shared guard and player-scoped /me payload."""

    def setUp(self):
        module = importlib.import_module("amc.api.dashboard_routes")
        self.api_client = TestAsyncClient(module.dashboard_router)
        self.fixtures = DashboardFixtures()

    def tearDown(self):
        asyncio.run(self.fixtures.cleanup())

    def test_no_token_returns_401(self):
        """AUTH-I-02: the JWT bearer rejects an unauthenticated request."""
        response = asyncio.run(cast(Any, self.api_client.get("/me")))
        self.assertEqual(response.status_code, 401)

    def test_unlinked_player_returns_403(self):
        """AUTH-I-03: a valid token with no linked Player is not_linked."""
        token = signed_token(None, member=True)
        response = asyncio.run(
            cast(
                Any,
                self.api_client.get(
                    "/me", headers={"Authorization": f"Bearer {token}"}
                ),
            )
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "not_linked"})

    def test_non_member_returns_403(self):
        """AUTH-I-04: a linked non-member token is not_member."""
        response = asyncio.run(self._non_member())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "not_member"})

    async def _non_member(self):
        player = await self.fixtures.make_member()
        token = signed_token(player, member=False)
        return await cast(
            Any,
            self.api_client.get(
                "/me", headers={"Authorization": f"Bearer {token}"}
            ),
        )

    def test_member_sees_only_own_characters(self):
        """AUTH-I-05: /me returns this player's identity and characters only."""
        response, player = asyncio.run(self._member_payload())
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["player_id"], player.unique_id)
        self.assertTrue(data["verified"])
        self.assertTrue(data["member"])
        names = [character["name"] for character in data["characters"]]
        self.assertEqual(names, ["Alpha", "Beta"])
        self.assertNotIn("Canary", names)
        self.assertEqual(set(data["characters"][0]), {"id", "name", "guid", "last_online"})

    async def _member_payload(self):
        player = await self.fixtures.make_member(
            character_names=["Alpha", "Beta"], discord_name="Dashboard Tester"
        )
        other = await self.fixtures.make_other_player(character_names=["Canary"])
        self.assertNotEqual(other.unique_id, player.unique_id)
        token = signed_token(
            player,
            member=True,
            discord_user={
                "id": str(player.discord_user_id),
                "username": "dashboard_tester",
            },
        )
        response = await cast(
            Any,
            self.api_client.get(
                "/me", headers={"Authorization": f"Bearer {token}"}
            ),
        )
        return response, player


def _router_methods() -> set[str]:
    tree = ast.parse(ROUTER_PATH.read_text())
    methods = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "dashboard_router"
    }
    return methods


def _router_handlers() -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(ROUTER_PATH.read_text())
    return [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "dashboard_router"
            for decorator in node.decorator_list
        )
    ]


def test_dashboard_router_has_no_write_routes():
    """SEC-S-01: the registration site exposes GET handlers only."""
    methods = _router_methods()
    assert methods
    assert methods <= {"get"}
    module = importlib.import_module("amc.api.dashboard_routes")
    # django-ninja 1.4.x keeps operations under Router.path_operations, each
    # PathView holding its operations list; Router.operations does not exist.
    for path_view in module.dashboard_router.path_operations.values():
        for operation in path_view.operations:
            assert set(operation.methods) <= {"GET"}


def test_every_dashboard_handler_calls_shared_guard():
    """SEC-S-02: no handler may bypass the membership check."""
    handlers = _router_handlers()
    assert handlers
    for handler in handlers:
        calls_guard = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_require_member"
            for node in ast.walk(handler)
        )
        assert calls_guard, f"{handler.name} does not call _require_member"


def test_no_request_schema_accepts_player_or_discord_ids():
    """SEC-S-03: identity is JWT-derived, never a request parameter."""
    forbidden = {"player_id", "discord_id", "discord_user_id", "unique_id"}
    request_schemas: set[str] = set()
    for path in (ROUTER_PATH, AUTH_PATH):
        tree = ast.parse(path.read_text())
        schema_fields = {}
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and any(
                isinstance(base, ast.Name) and base.id == "Schema"
                for base in node.bases
            ):
                schema_fields[node.name] = {
                    statement.target.id
                    for statement in node.body
                    if isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for argument in node.args.args + node.args.kwonlyargs:
                assert argument.arg not in forbidden, f"{node.name}.{argument.arg}"
                annotation = argument.annotation
                if (
                    isinstance(annotation, ast.Name)
                    and annotation.id in schema_fields
                ):
                    request_schemas.add(annotation.id)
    assert request_schemas
    for name in request_schemas:
        assert not (
            _schema_fields_for(name) & forbidden
        ), f"{name} accepts an identity field"


def _schema_fields_for(name: str) -> set[str]:
    for path in (AUTH_PATH, ROUTER_PATH):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == name:
                return {
                    statement.target.id
                    for statement in node.body
                    if isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                }
    raise AssertionError(f"schema {name} not found")
