import json
from pathlib import Path
import unittest

from fabric_sentry import Fabric, Link, Sample
from traffic_plan import Flow, Planner


class PlannerTest(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).parent / "scenarios" / "checkpoint-matrix.json"
        self.data = json.loads(path.read_text())
        self.links = [Link(**row) for row in self.data["links"]]
        self.samples = [Sample(**row) for row in self.data["samples"]]
        self.flows = [Flow(**row) for row in self.data["flows"]]

    def test_shared_downlink_bottleneck_changes_drain_selection(self):
        planner = Planner(Fabric(self.links), self.samples, self.flows)
        report = planner.plan(self.data["candidates"])
        self.assertEqual("spine-d", report["recommended_spine"])
        candidate = next(row for row in report["candidates"] if row["spine"] == "spine-b")
        self.assertTrue(candidate["post_drain"]["passes"])
        self.assertFalse(candidate["allowed"])
        failure = next(row for row in candidate["contingencies"] if row["failure_domain"] == "domain-a")
        self.assertIn({
            "rack": "storage", "spine": "spine-c", "direction": "downlink",
            "demand_gbps": 330, "budget_gbps": 320,
        }, failure["overloaded_links"])

    def test_snapshot_order_does_not_change_report(self):
        original = Planner(Fabric(self.links), self.samples, self.flows)
        shuffled = Planner(Fabric(self.links[::-1]), self.samples[::-1], self.flows[::-1])
        candidates = self.data["candidates"]
        self.assertEqual(original.plan(candidates), shuffled.plan(candidates[::-1]))

    def test_hash_remaps_only_flows_that_used_excluded_spine(self):
        planner = Planner(Fabric(self.links), self.samples, self.flows)
        _, before = planner.replay(set())
        _, after = planner.replay({"spine-d"})
        self.assertEqual(
            {flow for flow, spine in before.items() if spine == "spine-d"},
            {flow for flow, spine in before.items() if spine != after[flow]},
        )

    def test_no_shared_spine_means_unrouted_even_with_healthy_links(self):
        links = [Link("one", "a", "power-a", 400), Link("two", "b", "power-b", 400)]
        samples = [Sample(link.rack, link.spine, 2, True, True, 0) for link in links]
        report = Planner(Fabric(links), samples, [Flow("f", "one", "two", 10)]).plan(["a"])
        self.assertEqual(["f"], report["baseline"]["unrouted_flows"])
        self.assertIsNone(report["recommended_spine"])

    def test_stale_surviving_telemetry_blocks_change(self):
        samples = [s for s in self.samples if (s.rack, s.spine) != ("trainer-a", "spine-a")]
        planner = Planner(Fabric(self.links), samples, self.flows)
        candidate = planner.plan(["spine-d"])["candidates"][0]
        self.assertIn("incomplete_telemetry", candidate["blockers"])
        self.assertFalse(candidate["allowed"])

    def test_failure_domain_removes_all_member_spines(self):
        links = [
            Link(rack, spine, domain, 400)
            for rack in ("one", "two")
            for spine, domain in (("a", "shared"), ("b", "shared"), ("c", "other"))
        ]
        samples = [Sample(link.rack, link.spine, 2, True, True, 0) for link in links]
        report = Planner(Fabric(links), samples, [Flow("f", "one", "two", 10)]).plan(["c"])
        self.assertIsNone(report["recommended_spine"])
        outage, = report["candidates"][0]["contingencies"]
        self.assertEqual("shared", outage["failure_domain"])
        self.assertEqual(["f"], outage["unrouted_flows"])


if __name__ == "__main__":
    unittest.main()
