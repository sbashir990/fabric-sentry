import json
from pathlib import Path
import unittest

from fabric_sentry import Fabric, Link, Sample, classify, metrics


class FabricTest(unittest.TestCase):
    def assess(self, name, omit=None):
        data = json.loads((Path(__file__).parent / "scenarios" / f"{name}.json").read_text())
        fabric = Fabric([Link(**row) for row in data["links"]])
        samples = [
            Sample(**row) for row in data["samples"]
            if (row["rack"], row["spine"]) != omit
        ]
        return fabric.assess(data["drain"], data["demand_gbps"], samples)

    def test_equal_share_capacity(self):
        result = self.assess("healthy")
        self.assertTrue(result["allowed"])
        self.assertEqual([320, 320], [rack["budget_gbps"] for rack in result["racks"]])

    def test_live_bgp_does_not_mask_forwarding_failure(self):
        result = self.assess("incident")
        self.assertFalse(result["allowed"])
        rack, neighbor = result["racks"]
        self.assertEqual({"spine-02": "forwarding_failure"}, rack["suspect_paths"])
        self.assertEqual(160, rack["budget_gbps"])
        self.assertEqual(2, len(rack["blockers"]))
        self.assertEqual([], neighbor["blockers"])
        self.assertIn("fabric_change_min_headroom_gbps -120", metrics(result))

    def test_missing_telemetry_is_a_blocker(self):
        result = self.assess("healthy", omit=("gpu-leaf-01", "spine-02"))
        self.assertIn("incomplete_telemetry", result["racks"][0]["blockers"])

    def test_telemetry_classification(self):
        self.assertEqual("telemetry_unknown", classify(Sample("a", "b", 31, True, True, 0)))
        self.assertEqual("bgp_session_down", classify(Sample("a", "b", 0, False, True, 0)))
        self.assertEqual("congestion_signal", classify(Sample("a", "b", 0, True, True, 5)))

    def test_duplicate_topology_rejected(self):
        link = Link("leaf", "spine", "power", 400)
        with self.assertRaises(ValueError):
            Fabric([link, link])

    def test_spine_index_excludes_unaffected_racks(self):
        fabric = Fabric([Link("one", "a", "power-a", 400), Link("two", "b", "power-b", 400)])
        self.assertEqual(["one"], fabric.affected_racks("a"))


if __name__ == "__main__":
    unittest.main()
