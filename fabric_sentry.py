"""Read-only incident and maintenance analysis for a two-tier Ethernet fabric."""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import statistics
from time import perf_counter


@dataclass(frozen=True)
class Link:
    rack: str
    spine: str
    domain: str
    gbps: int


@dataclass(frozen=True)
class Sample:
    rack: str
    spine: str
    age_seconds: int
    bgp_up: bool
    probe_ok: bool
    ecn_percent: float


class Fabric:
    def __init__(self, links: list[Link]):
        self.links = tuple(links)
        self.by_rack: dict[str, list[Link]] = defaultdict(list)
        self.by_spine: dict[str, set[str]] = defaultdict(set)
        domains: dict[str, str] = {}
        seen: set[tuple[str, str]] = set()
        for link in links:
            key = (link.rack, link.spine)
            if not all((link.rack, link.spine, link.domain)) or link.gbps <= 0:
                raise ValueError(f"Invalid link {link}")
            if key in seen or domains.setdefault(link.spine, link.domain) != link.domain:
                raise ValueError(f"Duplicate link or conflicting spine domain: {link}")
            seen.add(key)
            self.by_rack[link.rack].append(link)
            self.by_spine[link.spine].add(link.rack)
        self.keys = frozenset(seen)

    def affected_racks(self, drain: str) -> list[str]:
        return sorted(self.by_spine.get(drain, ()))

    def assess(self, drain: str, demand: dict[str, int], samples: list[Sample]) -> dict:
        if drain not in self.by_spine:
            raise ValueError(f"Unknown spine {drain}")
        telemetry = {}
        for sample in samples:
            key = (sample.rack, sample.spine)
            if key not in self.keys or key in telemetry:
                raise ValueError(f"Unexpected or duplicate telemetry for {key}")
            if sample.age_seconds < 0 or not 0 <= sample.ecn_percent <= 100:
                raise ValueError(f"Invalid telemetry for {key}")
            telemetry[key] = sample

        rows = []
        for rack in self.affected_racks(drain):
            healthy = []
            discarded = {}
            for link in self.by_rack[rack]:
                if link.spine == drain:
                    continue
                reason = classify(telemetry.get((rack, link.spine)))
                if reason == "healthy":
                    healthy.append(link)
                else:
                    discarded[link.spine] = reason

            required = demand.get(rack)
            if type(required) is not int or required <= 0:
                raise ValueError(f"Positive integer demand required for {rack}")
            domains = len({link.domain for link in healthy})
            # Equal-cost paths use an equal-share envelope constrained by the
            # slowest member. Reserve 20% capacity for variance and recovery.
            capacity = min((link.gbps for link in healthy), default=0) * len(healthy)
            budget = capacity * 80 // 100
            blockers = []
            if domains < 2:
                blockers.append("fewer_than_two_healthy_failure_domains")
            if required > budget:
                blockers.append("insufficient_ecmp_headroom")
            if any(reason == "telemetry_unknown" for reason in discarded.values()):
                blockers.append("incomplete_telemetry")
            rows.append({
                "rack": rack, "demand_gbps": required, "budget_gbps": budget,
                "healthy_paths": len(healthy), "failure_domains": domains,
                "suspect_paths": discarded, "blockers": blockers,
            })
        return {"drain": drain, "allowed": not any(r["blockers"] for r in rows), "racks": rows}


def classify(sample: Sample | None) -> str:
    if sample is None or sample.age_seconds > 30:
        return "telemetry_unknown"
    if not sample.bgp_up:
        return "bgp_session_down"
    if not sample.probe_ok:
        return "forwarding_failure"
    if sample.ecn_percent >= 5:
        return "congestion_signal"
    return "healthy"


def metrics(report: dict) -> str:
    lines = [
        "# TYPE fabric_change_allowed gauge",
        f"fabric_change_allowed {int(report['allowed'])}",
        "# TYPE fabric_change_blocked_racks gauge",
        f"fabric_change_blocked_racks {sum(bool(r['blockers']) for r in report['racks'])}",
        "# TYPE fabric_change_min_headroom_gbps gauge",
        f"fabric_change_min_headroom_gbps {min(r['budget_gbps'] - r['demand_gbps'] for r in report['racks'])}",
    ]
    return "\n".join(lines) + "\n"


def benchmark() -> dict:
    links = [
        Link(f"rack-{rack:05d}", f"spine-{(rack + offset) % 64}", "demo", 400)
        for rack in range(10_000) for offset in range(8)
    ]
    started = perf_counter()
    fabric = Fabric(links)
    build_ms = (perf_counter() - started) * 1000

    queries = [f"spine-{query % 64}" for query in range(256)]
    expected = [sorted({link.rack for link in links if link.spine == spine}) for spine in queries]
    if expected != [fabric.affected_racks(spine) for spine in queries]:
        raise RuntimeError("Indexed results differ from full scan")

    def measure(lookup):
        durations = []
        for _ in range(5):
            start = perf_counter()
            for spine in queries:
                lookup(spine)
            durations.append((perf_counter() - start) * 1000)
        return statistics.median(durations)

    scan_ms = measure(lambda spine: sorted({link.rack for link in links if link.spine == spine}))
    indexed_ms = measure(fabric.affected_racks)
    return {
        "links": len(links), "queries_per_trial": len(queries), "trials": 5,
        "index_build_ms": round(build_ms, 2), "scan_median_ms": round(scan_ms, 2),
        "index_median_ms": round(indexed_ms, 2), "speedup": round(scan_ms / indexed_ms, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    assess = commands.add_parser("assess", help="Analyze an offline topology and telemetry snapshot")
    assess.add_argument("scenario", type=Path)
    assess.add_argument("--metrics", action="store_true", help="Print Prometheus exposition text")
    commands.add_parser("benchmark", help="Compare indexed and full-scan blast radius lookup")
    args = parser.parse_args()
    if args.command == "benchmark":
        print(json.dumps(benchmark(), indent=2))
        return 0
    try:
        data = json.loads(args.scenario.read_text())
        fabric = Fabric([Link(**row) for row in data["links"]])
        report = fabric.assess(data["drain"], data["demand_gbps"], [Sample(**row) for row in data["samples"]])
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as error:
        parser.error(str(error))
    print(metrics(report) if args.metrics else json.dumps(report, indent=2), end="\n" if not args.metrics else "")
    return 0 if report["allowed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
