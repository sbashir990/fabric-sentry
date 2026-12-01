# Fabric Sentry

**Would taking a spine out of service strand a GPU rack?**

Fabric Sentry is a read-only network reliability lab for a two-tier Ethernet GPU fabric. It combines topology, BGP state, forwarding probes, ECN marks, and rack demand to explain whether a planned spine drain passes capacity and redundancy checks.

## Reproduce the incident

Requires Python 3.10+ with no third-party dependencies.

```bash
python3 fabric_sentry.py assess scenarios/healthy.json
python3 fabric_sentry.py assess scenarios/incident.json
python3 fabric_sentry.py assess scenarios/incident.json --metrics
python3 -m unittest -v
python3 fabric_sentry.py benchmark
```

The CLI exits **0** for an allowed change, **3** for a blocked change, and **2** for invalid input. The incident and metrics commands intentionally exit 3.

In both snapshots, the change would drain `spine-01`. In the incident snapshot, BGP to `spine-02` stays up on `gpu-leaf-01`, but an active forwarding probe fails. Taking `spine-01` out would then leave that rack with a single healthy path and 160 Gbps of modeled capacity after reserve, against 280 Gbps of demand.

| Snapshot | Rack | Healthy paths and domains | Budget | Demand | Change result |
| --- | --- | ---: | ---: | ---: | --- |
| Healthy | gpu-leaf-01 | 2 | 320 Gbps | 280 Gbps | Allowed |
| Incident | gpu-leaf-01 | 1 | 160 Gbps | 280 Gbps | Blocked |
| Incident | gpu-leaf-02 | 2 | 320 Gbps | 240 Gbps | Passes its rack checks |

## How a drain is evaluated

```mermaid
flowchart LR
    A["Topology and proposed drain"] --> B["Indexed rack lookup"]
    B --> D["Post-drain capacity and redundancy"]
    C["BGP, probes, ECN and rack demand"] --> D
    D --> E["JSON decision and Prometheus metrics"]
```

- A reverse index maps a spine to attached racks. A forward index limits capacity evaluation to links on those racks.
- Missing or older-than-30-second observations produce an explicit blocker. BGP down, probe failure, and elevated ECN carry different reasons so an operator can triage them independently.
- A change requires at least two healthy failure domains and enough modeled capacity for the affected rack. Under the equal-share ECMP assumption, mixed-speed links are bounded by the slowest surviving link times the number of usable paths. A 400 + 200 Gbps pair yields a 400 Gbps envelope and a 320 Gbps budget after the 20% reserve.
- The Prometheus exposition uses three aggregate gauges for the last evaluation. A scheduled wrapper can atomically replace a textfile collector artifact and alert separately on stale publication. Rack-path identifiers stay in the JSON evidence to keep metrics cardinality bounded.

## Traffic-aware maintenance planning

Two training racks can each have spare uplink capacity while their checkpoint flows converge on the same storage downlink. The traffic planner models both directions of every leaf–spine link, replays each candidate drain, then removes each remaining failure domain in turn.

```bash
python3 traffic_plan.py scenarios/checkpoint-matrix.json
```

All four candidates pass immediately after the drain in the example. After a second failure, only **spine-d** keeps every flow routed and below the 80% link utilization ceiling. Draining **spine-b** and then losing **domain-a** sends 330 Gbps to a storage downlink with a 320 Gbps budget. Trainers and storage use synthetic, directional flow demands.

| Candidate spine | Drain alone | Worst peak utilization after drain or contingency | Recommendation |
| --- | --- | ---: | --- |
| spine-d | Pass | 55% | Preferred |
| spine-b | Pass | 82.5% | Blocked |
| spine-a | Pass | 110% | Blocked |
| spine-c | Pass | 110% | Blocked |

- **Destination-aware paths.** A flow can use a spine only if both endpoints have healthy links to it. Source uplinks and destination downlinks have independent load ledgers, so incast is visible even when the senders have capacity.
- **Deterministic ECMP replay.** Highest-random-weight hashing precomputes each flow’s eligible spine order. Candidate and outage checks reuse that ranking and select the first surviving spine. Stable flow identifiers give deterministic results, and unaffected flows retain their path when a spine is removed.
- **Change selection.** A degraded baseline, stale surviving telemetry, unrouted traffic, or overload blocks admission. Candidates that pass rank by worst modeled utilization, then by displaced traffic demand. The report shows each contingency and returns exit 3 if no candidate passes.
- **Model boundaries.** Hashing approximates resilient ECMP and does not reproduce a vendor ASIC’s bucket table. Flow demand is fixed during replay. A 110% load represents offered demand above capacity, rather than measured line-rate throughput.

## Incident runbook

1. **Hold the change.** Attach the JSON decision to the change ticket and record the affected racks, surviving domains, and capacity shortfall.
2. **Verify the forwarding failure.** Compare BGP neighbor state, installed next hops, and bidirectional probe results across the suspect and healthy paths. On FRR, start with `show bgp summary` and `show ip route <destination-prefix>`. Check interface errors, discards, optics, and ECN/PFC counters before assigning a cause.
3. **Validate recovery.** Refresh the snapshot after remediation. Require healthy probes across both surviving domains, rerun the drain assessment, and compare observed link utilization with the modeled budget during the change window. Revert the drain if probes regress or headroom disappears.

## Optimization benchmark

Local Python 3.12 run with **80,000 links**, **10,000 racks**, **64 spines**, and **256 queries per trial**. Median of five trials. Both lookup methods return the same sorted rack lists, verified before timing.

| Method | Median per 256 queries |
| --- | ---: |
| Full scan | 406.76 ms |
| Reverse index | 45.61 ms |
| Speedup | **8.92×** |

Building both indexes took 46.77 ms. The benchmark measures in-memory lookup and sorting. It excludes telemetry ingestion and end-to-end change assessment. Indexing adds memory and rebuild work when topology changes. For a single lookup on a fresh topology, a scan can be cheaper.

## Scope

This is an independent lab with synthetic snapshots. BGP, forwarding probes, and ECN are modeled as input signals. The model estimates rack uplink capacity for an Ethernet fabric. Production admission would also need actual ASIC next-hop mappings, measured flow distribution, bottlenecks beyond modeled leaf–spine links, time-correlated telemetry, and validation on real devices. RoCE behavior, InfiniBand, and GPU collective throughput are outside this model.
