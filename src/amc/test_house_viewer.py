"""Tests for the 3D house viewer API (`/api/houses/{housingKey}`).

The endpoint is the backend of amc-web's `/house/[housingKey]` page: plot geometry plus every
building placed on the plot, each with a GLB URL. Fast tests: the world save is patched, so no
database and no save file are needed for the response tests.
"""

import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from ninja.testing import TestClient

from amc.api import house_routes
from amc.api.house_routes import house_router


def _world(
    housing_key: str = "FirstHouse",
    owner: str | None = "freeman",
    with_buildings: bool = True,
):
    return {
        "housings": {
            housing_key.lower(): {
                "housingKey": housing_key,
                "ownerUniqueNetId": "76561198378447512",
                "ownerName": owner,
                "rentLeftTimeSeconds": 1000.0,
            }
        }
        if owner
        else {},
        "buildings": []
        if not with_buildings
        else [
            {
                "guid": "AAAA",
                "buildingKey": "SmallHouse_01",
                "housingKey": housing_key,
                "buildingStep": 0,
                "location": {"x": -54095.906, "y": 152545.518, "z": -20989.915},
                "rotation": {"pitch": 0, "yaw": 91.4501953125, "roll": 0},
            },
            {
                "guid": "BBBB",
                "buildingKey": "Furniture_Sofa_01A",
                "housingKey": housing_key,
                "buildingStep": 2,
                "location": {"x": -54100.0, "y": 152500.0, "z": -20990.0},
                "rotation": {"pitch": 0, "yaw": 0.0, "roll": 0},
            },
            # Another plot's building must never leak into this house.
            {
                "guid": "CCCC",
                "buildingKey": "SmallHouse_01",
                "housingKey": "Aewol_01",
                "buildingStep": 0,
                "location": {"x": 0, "y": 0, "z": 0},
                "rotation": {"pitch": 0, "yaw": 0, "roll": 0},
            },
        ],
    }


class HouseViewerAPITest(TestCase):
    def setUp(self):
        self.client = TestClient(house_router)

    @patch("amc.api.house_routes.load_world")
    def test_returns_owner_and_buildings(self, mock_world):
        mock_world.return_value = _world()

        response = self.client.get("/FirstHouse")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["housingKey"], "FirstHouse")
        self.assertEqual(data["ownerName"], "freeman")
        # Plot geometry belongs to the client's own out_house.json, not this payload.
        self.assertEqual(set(data), {"housingKey", "ownerName", "buildings"})

        self.assertEqual(len(data["buildings"]), 2)
        house, sofa = data["buildings"]
        self.assertEqual(house["buildingKey"], "SmallHouse_01")
        self.assertEqual(house["buildingStep"], 0)
        self.assertEqual(house["rotation"]["yaw"], 91.4501953125)
        self.assertEqual(
            house["modelUrl"], "/api/houses/models/SmallHouse_01/0.glb?v=5"
        )
        # A non-zero building step is part of the model identity.
        self.assertEqual(sofa["buildingStep"], 2)
        self.assertEqual(
            sofa["modelUrl"], "/api/houses/models/Furniture_Sofa_01A/2.glb?v=5"
        )

    @patch("amc.api.house_routes.load_world")
    def test_ground_textures_are_not_per_plot(self, mock_world):
        # Both PNGs are identical for every plot, so the client builds their paths itself and
        # the payload stays ownership + placement only.
        mock_world.return_value = _world()

        data = self.client.get("/FirstHouse").json()

        self.assertNotIn("groundTextures", data)

    @patch("amc.api.house_routes.load_world")
    def test_housing_key_is_case_insensitive(self, mock_world):
        mock_world.return_value = _world()

        data = self.client.get("/firsthouse").json()

        self.assertEqual(data["housingKey"], "FirstHouse")
        self.assertEqual(len(data["buildings"]), 2)

    @patch("amc.api.house_routes.load_world")
    def test_vacant_plot_has_no_owner_and_no_buildings(self, mock_world):
        mock_world.return_value = _world(
            housing_key="Dongsan_01", owner=None, with_buildings=False
        )

        data = self.client.get("/Dongsan_01").json()

        self.assertEqual(data["housingKey"], "Dongsan_01")
        self.assertIsNone(data["ownerName"])
        self.assertEqual(data["buildings"], [])

    @patch("amc.api.house_routes.load_world")
    def test_unknown_housing_key_is_an_empty_plot(self, mock_world):
        """The client owns the plot table, so a stray key must not error the viewer."""
        mock_world.return_value = _world()

        response = self.client.get("/NotAPlot")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["housingKey"], "NotAPlot")
        self.assertIsNone(data["ownerName"])
        self.assertEqual(data["buildings"], [])

    @patch("amc.api.house_routes.load_world")
    def test_building_without_a_key_is_skipped(self, mock_world):
        world = _world()
        world["buildings"].append(
            {"guid": "DDDD", "housingKey": "FirstHouse", "location": {}}
        )
        mock_world.return_value = world

        data = self.client.get("/FirstHouse").json()

        self.assertEqual([b["guid"] for b in data["buildings"]], ["AAAA", "BBBB"])


class HouseViewerAssetsTest(TestCase):
    """`HOUSE_MODELS_PATH` is the published model set: it is both what is served and the filter
    on which save rows can be drawn."""

    def setUp(self):
        self.client = TestClient(house_router)
        self.models_dir = tempfile.mkdtemp(prefix="house-models-")
        self.addCleanup(shutil.rmtree, self.models_dir, True)
        house_routes._models_cache = None
        self.addCleanup(setattr, house_routes, "_models_cache", None)
        override = override_settings(HOUSE_MODELS_PATH=self.models_dir)
        override.enable()
        self.addCleanup(override.disable)

    def _publish(self, name, data=b"glTF"):
        Path(self.models_dir, name).write_bytes(data)

    def test_serves_a_published_model(self):
        self._publish("SmallHouse_01_0.glb", b"glTF-payload")

        response = self.client.get("/models/SmallHouse_01/0.glb")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "model/gltf-binary")
        self.assertEqual(
            response["Cache-Control"], "public, max-age=31536000, immutable"
        )
        # Streaming bodies are already consumed by the test client; read the handler's own.
        self.assertEqual(
            b"".join(
                house_routes.get_model(None, "SmallHouse_01", 0).streaming_content
            ),
            b"glTF-payload",
        )

    def test_model_step_is_part_of_the_lookup(self):
        self._publish("SmallHouse_01_0.glb")

        self.assertEqual(
            self.client.get("/models/SmallHouse_01/1.glb").status_code, 404
        )

    def test_unknown_or_unsafe_model_names_are_404(self):
        self._publish("SmallHouse_01_0.glb")

        self.assertEqual(self.client.get("/models/NotARow/0.glb").status_code, 404)
        self.assertEqual(
            self.client.get("/models/..%2F..%2Fsecret/0.glb").status_code, 404
        )

    def test_serves_a_shared_texture(self):
        self._publish("tex-0123456789abcdef.webp", b"RIFF-webp")

        response = self.client.get("/textures/tex-0123456789abcdef.webp")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertEqual(
            response["Cache-Control"], "public, max-age=31536000, immutable"
        )
        self.assertEqual(
            b"".join(
                house_routes.get_texture(None, "tex-0123456789abcdef.webp").streaming_content
            ),
            b"RIFF-webp",
        )

    def test_unknown_or_unsafe_texture_names_are_404(self):
        self._publish("tex-0123456789abcdef.webp")

        self.assertEqual(self.client.get("/textures/tex-ffffffffffffffff.webp").status_code, 404)
        self.assertEqual(self.client.get("/textures/not-a-texture.webp").status_code, 404)
        self.assertEqual(self.client.get("/textures/..%2Fsecret.webp").status_code, 404)
        self.assertEqual(self.client.get("/textures/tex-0123456789ABCDEF.webp").status_code, 404)

    def test_serves_the_ground_textures(self):
        self._publish("ground_color.webp", b"webp")

        response = self.client.get("/ground/color.webp")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertEqual(
            b"".join(house_routes.get_ground(None, "color").streaming_content), b"webp"
        )
        self.assertEqual(
            self.client.get("/ground/color.webp")["Cache-Control"],
            "public, max-age=31536000, immutable",
        )
        self.assertEqual(self.client.get("/ground/normal.webp").status_code, 404)
        self.assertEqual(self.client.get("/ground/nope.webp").status_code, 404)

    @patch("amc.api.house_routes.load_world")
    def test_buildings_without_a_published_model_are_dropped(self, mock_world):
        mock_world.return_value = _world()
        self._publish("Furniture_Sofa_01A_2.glb")

        data = self.client.get("/FirstHouse").json()

        self.assertEqual([b["guid"] for b in data["buildings"]], ["BBBB"])

    @patch("amc.api.house_routes.load_world")
    def test_unpublished_set_keeps_every_save_row(self, mock_world):
        """An empty models dir must not blank out every house (fresh install / dev)."""
        mock_world.return_value = _world()

        data = self.client.get("/FirstHouse").json()

        self.assertEqual(len(data["buildings"]), 2)


class HouseViewerWorldCacheTest(TestCase):
    """The save is a ~7 MB encrypted JSON; parse it once per save revision, not per request."""

    def setUp(self):
        house_routes._world_cache = None
        self.addCleanup(setattr, house_routes, "_world_cache", None)

    @patch("amc.api.house_routes.get_world")
    @patch("amc.api.house_routes.get_world_last_modified")
    def test_reparses_only_when_the_save_changes(self, mock_mtime, mock_get_world):
        mock_get_world.return_value = _world()
        mock_mtime.return_value = 1000.0

        self.assertIs(house_routes.load_world(), house_routes.load_world())
        mock_get_world.assert_called_once()

        mock_mtime.return_value = 2000.0
        house_routes.load_world()
        self.assertEqual(mock_get_world.call_count, 2)
