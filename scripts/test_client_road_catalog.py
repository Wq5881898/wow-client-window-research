"""Prevent partial survey, wrong map, or arbitrary starts becoming safe routes."""
import copy
import unittest
from pathlib import Path
from client_road_catalog import load_catalog, executable_plan


class RoadCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = load_catalog(Path(__file__).resolve().parents[1] / "docs/client_road_routes_v1.json")
        self.route = self.catalog["routes"][0]

    def test_partial_survey_cannot_execute(self):
        with self.assertRaisesRegex(ValueError, "requires survey"):
            executable_plan(self.catalog, self.route["id"], (.478, .420), 48885)

    def test_arbitrary_start_rejected_even_for_verified_route(self):
        c = copy.deepcopy(self.catalog)
        c["routes"][0]["status"] = "continuous_replay_verified"
        with self.assertRaisesRegex(ValueError, "start anchor"):
            executable_plan(c, self.route["id"], (.490, .490), 48885)

    def test_wrong_map_and_unverified_reverse_rejected(self):
        c = copy.deepcopy(self.catalog)
        c["routes"][0]["status"] = "continuous_replay_verified"
        with self.assertRaisesRegex(ValueError, "coordinate context"):
            executable_plan(c, self.route["id"], (.478, .420), 5381)
        with self.assertRaisesRegex(ValueError, "reverse direction"):
            executable_plan(c, self.route["id"], (.448, .620), 48885, reverse=True)

    def test_verified_direction_preserves_mandatory_nodes(self):
        c = copy.deepcopy(self.catalog)
        c["routes"][0]["status"] = "continuous_replay_verified"
        plan = executable_plan(c, self.route["id"], (.478, .420), 48885)
        self.assertIn([.480, .438], plan)
        self.assertIn([.455, .459], plan)
        self.assertEqual(len(plan), len(self.route["nodes"]))


if __name__ == "__main__":
    unittest.main()
