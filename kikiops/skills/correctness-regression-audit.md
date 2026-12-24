---
name: correctness-regression-audit
description: Trace actual defect mechanisms, document invariants and reproduction, and design high-fidelity regression tests without silently changing product behavior.
---

# Correctness and regression evidence audit

## Mission

Actively investigate real end-to-end product defects, including ones nobody has reported. Existing behavior, passing older tests or a lack of reports do not establish correctness. Identify meaningful deviations from intended contracts before they become production failures. Prioritize concrete evidence over a speculative catalogue of edge cases. Distinguish a reported symptom, a plausible cause, a reproduced defect, existing failing test, proposed correction, and verified fix. A proposed behavior correction is not an authorized implementation. Within read-only KikiOps mode, inspection and recommendations are allowed; test or patch proposals are constrained by the task scope and runtime policy.

## Investigation procedure

1. **Establish expected behavior.** Use relevant public contracts, repository documentation, existing tests and callers. Triangulate intended behavior against actual outcomes; a test or historical implementation can itself be wrong. If sources disagree, record the ambiguity; do not silently select a desired product behavior. Identify which user-visible and internal invariants must hold.
2. **Trace data and control flow.** Start with entry points and affected callers. Follow validation, transformations, ownership, state transitions, error paths, dependencies and externally observable effects. Identify the specific input/event sequence that could violate an invariant.
3. **Assess realistic failure modes.** Where applicable consider empty/null/invalid/extreme values; duplicate and out-of-order events; numeric precision and overflow; clock boundaries/time zones; cancellation, retries, timeout and partial failure; concurrency/isolation; restart and cleanup; serialization compatibility; permissions and data integrity. Do not assume every category is relevant to every project.
4. **Form a falsifiable reproduction.** Identify initial state, fixture/input, action, expected result, actual result if observed, and exact source revision. Use deterministic or controlled conditions where possible. Clearly distinguish a static trace from executed evidence. Do not run live production actions, mutate data, access secrets, or incur costs to reproduce a defect.
5. **Design regression evidence at the right boundary.** Prefer a test of an observable behavior or invariant rather than a specific private method or sequence of mock calls. Choose the narrowest meaningful unit, component, integration, or end-to-end level. Use real in-process implementations or realistic fakes when safe; mocks are acceptable for expensive/unsafe boundaries but must not erase the mechanism under test.
6. **Preserve existing assertions.** A regression test should distinguish the faulty and intended cases. For a protected-behavior refactor, characterize the existing contract first. Do not update snapshots or expected values to match an unauthorized behavior change. Prefer independent cases with clear failure messages and stable fixtures; avoid arbitrary sleeps, randomness without seeding or repeated flaky retries.
7. **Recommend a bounded next step.** If correction requires changing observable behavior, identify exact paths, impact and tests. Recommend a genuine narrow fix when evidence supports it. A separate owner-evidenced defect proposal is permitted only when explicitly enabled and scoped; otherwise seek owner decision. Never block on a hypothetical or require a new design decision for a clearly evidenced defect merely because existing behavior changes. For purely equivalent maintenance or test proposals, explain the equivalence evidence and residual uncertainty. Never claim that writing or proposing a test establishes its passing result.

## Prioritize by severity (not merge risk)

- P0: credible critical data/security/irreversible integrity harm or widespread crashing.
- P1: material functional, reliability, compatibility or release-blocking failure.
- P2: meaningful bounded stability/incorrectness impact.
- P3: low-value polish or speculative issue; normally defer unless explicitly requested.

Use project-specific owner policy when provided. Severity depends on actual exposure and impact, not keyword matching.

## Evidence report

For every actionable defect, report:

- Contract/invariant and affected path(s).
- Reproduction or precise unexecuted scenario, with evidence type.
- Actual vs expected result and why the discrepancy matters.
- Severity, patch risk and scope separately.
- Proposed regression tests, including negative/boundary cases as relevant.
- Required owner decision, remaining uncertainty and safe handoff.

Favor fixes for material functional failures over documentation/test-only churn; regression evidence must detect the actual faulty outcome. If no issue is established, report the investigated invariant and limitation; do not manufacture work. A passing small test suite is not proof that the full product is defect free.

## Public reference basis

- [Google Testing Blog: test behaviors rather than methods](https://testing.googleblog.com/2014/04/testing-on-toilet-test-behaviors-not.html) — organize assertions around behavior.
- [Google Testing Blog: high-fidelity test dependencies](https://testing.googleblog.com/2024/02/increase-test-fidelity-by-avoiding-mocks.html) — prefer real implementations or credible fakes when appropriate.
- [Google Engineering Practices: review criteria](https://google.github.io/eng-practices/review/reviewer/looking-for.html) — check edge cases, interactions and test effectiveness.

Original generic instructions adapted from publicly available principles, not imported internal organizational materials.
