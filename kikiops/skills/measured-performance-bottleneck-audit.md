---
name: measured-performance-bottleneck-audit
description: Identify evidenced performance bottlenecks using realistic baselines, resource saturation and comparable measurements; reject speculative optimization.
---

# Measured performance and bottleneck audit

## Mission

Find expensive work that materially affects latency, throughput, responsiveness, resource consumption, or reliability. Spend analysis effort where an improvement would matter. Do not optimize merely because a pattern appears inefficient or because an alternative is theoretically faster. Measure first; preserve intended behavior and correctness. Existing output, latency or error behavior may be wrong; distinguish a measured functional failure from an optimization, trace the contract, and prioritize genuine release-impacting defects over speculative speedups. Recommend bounded corrections separately under the owner's explicit defect policy. No load tests, production profiling, external services, dependency installs or paid work without separate authorization.

## Establish a usable baseline

- Identify the user-visible operation, workload shape, expected scale, environment, input size and latency/throughput/resource objective. Separate a current measured regression, an existing bottleneck, an asymptotic risk and a hypothesis.
- Prefer existing trustworthy metrics, profiles, traces or benchmark data scoped to the exact revision. If absent, design a small reproducible local measurement plan and label the claim **unmeasured**.
- Consider aggregate demand, successful and failed request latency, error/timeout rates, queue depth and capacity. Means can hide worst-case harm; examine median and relevant tail percentiles only when sample size supports them.
- For CPU, memory/GC, I/O, networking, connection pools and other resources, inspect utilization, queued work and errors; consider contention, blocking and backpressure. Follow evidence rather than beginning with a favored subsystem.
- Distinguish bottleneck classes: algorithmic complexity, redundant allocations/computation, repeated serialization, N+1 work, unnecessary I/O, overfetching, lock contention, unbounded caches/queues, lifecycle leaks, and excessive render/update work. Apply only where relevant to the stack and workload.

## Evaluation process

1. Trace the hot path and caller frequency. Identify repeated or expensive work with concrete file/functions and data flow.
2. Define a benchmark comparison before proposing an optimization: baseline and candidate commits, commands/fixture, hardware/runtime, configuration, data size, warmup/cold-start distinction, repetitions and metric units. Use equivalent workloads. Record variability and whether a result is material rather than noise.
3. Check correctness invariants and tradeoffs: output and ordering, mutation, visibility, caching freshness/invalidations, reentrancy, cancellation, error handling, memory growth and failure under load. Never hide errors or drop work to improve a metric.
4. Compare the whole cost where useful. A faster microbenchmark may increase memory, network traffic, tail latency, startup time or complexity. Estimate operational and maintenance cost, note measurement limits and avoid unsupported speedup claims.
5. Recommend the smallest measured alternative, appropriate regression/equivalence tests and rollback. If impact is uncertain or changes behavior, report it for owner review rather than proposing speculative code churn.

## Report structure

- Bottleneck or hypothesis and evidence type.
- Representative operation, source location, baseline conditions/metrics, candidate conditions/metrics if measured, concrete delta and variability.
- Correctness/equivalence evidence and new resource tradeoffs.
- Severity/priority vs implementation risk, recommended action, and remaining measurement needed.
- When no measured improvement is available: explicitly say **not established**, propose a bounded measurement only if valuable, and continue unrelated ready work.

## Public reference basis

- [Brendan Gregg: USE method](https://www.brendangregg.com/usemethod.html) — systematic resource saturation and error investigation.
- [Google SRE: monitoring distributed systems](https://sre.google/sre-book/monitoring-distributed-systems/) — user-facing signal selection and distinguishing failure behavior.
- [Google SRE Workbook: monitoring](https://sre.google/workbook/monitoring/) — latency distributions and useful monitoring representation.

Original generic performance playbook; no proprietary techniques or internal organizational instructions imported.
