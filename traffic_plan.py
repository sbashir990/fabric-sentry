"""Evaluate candidate spine drains against a directional GPU traffic matrix."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import blake2b
import json
from pathlib import Path

from fabric_sentry import Fabric, Link, Sample, classify


@dataclass(frozen=True)
class Flow:
    id: str
    source: str
    destination: str
    gbps: int


class Planner:
    """Replay modeled ECMP placement across maintenance and failure states."""

    def __init__(self, fabric: Fabric, samples: list[Sample], flows: list[Flow]):
        self.fabric = fabric
        self.flows = sorted(flows, key=lambda flow: flow.id)
        if not flows:
            raise ValueError("At least one traffic flow is required")
        self.links = {(link.rack, link.spine): link for link in fabric.links}
        observations: dict[tuple[str, str], Sample] = {}
        for sample in samples:
            key = (sample.rack, sample.spine)
            if key not in self.links or key in observations:
                raise ValueError(f"Unexpected or duplicate telemetry for {key}")
            if sample.age_seconds < 0 or not 0 <= sample.ecn_percent <= 100:
                raise ValueError(f"Invalid telemetry for {key}")
            observations[key] = sample

        healthy: dict[str, set[str]] = defaultdict(set)
        traffic_racks = {rack for flow in flows for rack in (flow.source, flow.destination)}
        self.unknown = []
        for key, link in sorted(self.links.items()):
            state = classify(observations.get(key))
            if state == "healthy":
                healthy[link.rack].add(link.spine)
            elif state == "telemetry_unknown" and link.rack in traffic_racks:
                self.unknown.append(key)

        self.rankings: dict[str, list[str]] = {}
        paths_by_pair: dict[tuple[str, str], set[str]] = {}
        for flow in self.flows:
            if (
                not flow.id or flow.id in self.rankings or type(flow.gbps) is not int
                or flow.gbps <= 0 or flow.source == flow.destination
                or flow.source not in fabric.by_rack or flow.destination not in fabric.by_rack
            ):
                raise ValueError(f"Invalid or duplicate flow {flow}")
            pair = (flow.source, flow.destination)
            if pair not in paths_by_pair:
                paths_by_pair[pair] = healthy[flow.source] & healthy[flow.destination]
            # Precompute highest-random-weight order once. Removing a spine
            # changes only the assignments that were using that spine.
            self.rankings[flow.id] = sorted(
                paths_by_pair[pair], key=lambda spine: (flow_score(flow.id, spine), spine), reverse=True
            )

        self.domains: dict[str, set[str]] = defaultdict(set)
        for link in fabric.links:
            self.domains[link.domain].add(link.spine)

    def replay(self, excluded: set[str]) -> tuple[dict, dict[str, str | None]]:
        loads: Counter[tuple[str, str, str]] = Counter()
        unrouted = []
        assignments = {}
        for flow in self.flows:
            spine = next((path for path in self.rankings[flow.id] if path not in excluded), None)
            assignments[flow.id] = spine
            if spine is None:
                unrouted.append(flow.id)
                continue
            loads[(flow.source, spine, "uplink")] += flow.gbps
            loads[(flow.destination, spine, "downlink")] += flow.gbps

        overloaded = []
        peak = 0.0
        for (rack, spine, direction), demand in sorted(loads.items()):
            capacity = self.links[(rack, spine)].gbps
            utilization = 100 * demand / capacity
            peak = max(peak, utilization)
            if demand * 100 > capacity * 80:
                overloaded.append({
                    "rack": rack, "spine": spine, "direction": direction,
                    "demand_gbps": demand, "budget_gbps": capacity * 80 // 100,
                })
        return {
            "passes": not unrouted and not overloaded,
            "peak_link_utilization_percent": round(peak, 2),
            "unrouted_flows": unrouted,
            "overloaded_links": overloaded,
        }, assignments

    def plan(self, candidates: list[str]) -> dict:
        if not candidates or len(set(candidates)) != len(candidates):
            raise ValueError("Supply a nonempty list of distinct candidate spines")
        unknown = set(candidates) - self.fabric.by_spine.keys()
        if unknown:
            raise ValueError(f"Unknown candidate spines: {sorted(unknown)}")

        baseline, baseline_assignments = self.replay(set())
        results = []
        for candidate in sorted(candidates):
            post, assignments = self.replay({candidate})
            contingencies = []
            for domain, spines in sorted(self.domains.items()):
                remaining_in_domain = spines - {candidate}
                if not remaining_in_domain:
                    continue
                result, _ = self.replay(spines | {candidate})
                contingencies.append({"failure_domain": domain, **result})

            moved = [flow for flow in self.flows if assignments[flow.id] != baseline_assignments[flow.id]]
            stale = [key for key in self.unknown if key[1] != candidate]
            blockers = []
            if not baseline["passes"]:
                blockers.append("baseline_degraded")
            if stale:
                blockers.append("incomplete_telemetry")
            if not post["passes"]:
                blockers.append("post_drain_traffic_failed")
            if any(not result["passes"] for result in contingencies):
                blockers.append("failure_domain_contingency_failed")
            results.append({
                "spine": candidate, "allowed": not blockers, "blockers": blockers,
                "post_drain": post, "contingencies": contingencies,
                "telemetry_unknown": stale,
                "changed_flow_assignments": len(moved),
                "changed_flow_demand_gbps": sum(flow.gbps for flow in moved),
                "worst_utilization_percent": max(
                    [post["peak_link_utilization_percent"]]
                    + [result["peak_link_utilization_percent"] for result in contingencies]
                ),
            })
        results.sort(key=lambda result: (
            not result["allowed"], result["worst_utilization_percent"],
            result["changed_flow_demand_gbps"], result["spine"],
        ))
        return {
            "baseline": baseline,
            "recommended_spine": next((result["spine"] for result in results if result["allowed"]), None),
            "candidates": results,
        }


def flow_score(flow_id: str, spine: str) -> bytes:
    key = json.dumps([flow_id, spine], separators=(",", ":")).encode()
    return blake2b(key, digest_size=16).digest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.scenario.read_text())
        fabric = Fabric([Link(**row) for row in data["links"]])
        samples = [Sample(**row) for row in data["samples"]]
        flows = [Flow(**row) for row in data["flows"]]
        report = Planner(fabric, samples, flows).plan(data["candidates"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))
    return 0 if report["recommended_spine"] is not None else 3


if __name__ == "__main__":
    raise SystemExit(main())
