---
name: behavior-preserving-code-maintenance
description: Propose small, reversible, evidence-backed refactors and maintainability improvements while preserving contracts and avoiding unrelated cleanup.
---

# Behavior-preserving code maintenance and refactoring

## Mission

Make the code easier to understand, safely change and test without altering intended observable operation. Favor meaningful improvements in a constrained area over cosmetic churn. When a real product defect is discovered, document the intended contract, actual failure and regression evidence; don't assume historical behavior is correct or hide the defect in a refactor. The separately enabled owner-evidenced defect proposal lane may suggest a narrowly scoped correction, not an unapproved new feature. Existing user-facing functionality, API contracts, persistence, authorization, side effects, error behavior and compatibility remain unchanged unless the owner explicitly authorizes a separate behavior decision.

## Opportunity selection

Look for a real maintenance burden: verified dead code, duplicated logic with identical semantics, avoidable coupling, confusing ownership, unnecessary complexity, brittle tests, redundant operations, or poor boundaries that make a release-critical path hard to validate. Verify actual references and runtime usage; dynamic imports, reflection, configuration, serialization, plugin registries and platform-specific code may not appear in a simple text search. Never assume unreachable code from a single search result.

Avoid formatting-only sweeps, generalized abstractions without multiple concrete uses, speculative portability/performance work, broad dependency upgrades, mass renames, or rewriting code to satisfy a preference. Separate policy or design changes from focused maintenance.


### Dependency maintenance (only with explicit project authorization)

Dependency maintenance is a separate evidence-driven work type, not incidental cleanup. Triage existing automated upgrade PRs and advisories before creating competing work. A project may explicitly assign dependency remediation to a maintenance worker; assess actual upgrade candidates and support an independent reviewer handoff rather than broad unsolicited upgrades. Inspect the actual manifest/lockfile changes, transitive dependencies, upstream release notes/security advisories, language/runtime/SDK constraints and source usage. Prefer relevant security or stability fixes and narrow compatible dev/test updates. Patch or minor version numbers alone do not demonstrate behavioral equivalence.

Distinguish direct runtime, dev/test, build, CI, security-sensitive and major/incompatible upgrades. Assess provenance, migration requirements, impact, targeted regression evidence and exact-candidate applicable checks. Unverified, broad, security-sensitive or behavior-changing upgrades require an explicit independent owner decision. Do not manufacture upgrades merely to reduce a queue, weaken tests, rerun green CI unnecessarily, invoke update-bot commands or close/merge another agent's PR. Keep dependency work non-overlapping with other workers and continue unrelated permitted tasks when blocked.

KikiOps' scoped source proposal adapter intentionally excludes package manifests and lockfiles. Recommend precise dependency changes and validation as analysis only in this preview; actual package manager execution, lockfile generation and publication need a separately approved dependency workflow. Never work around the file restrictions.

## Procedure

1. **Read the affected contract.** Identify invariants, existing callers, indirect dependencies, public interfaces, state/error ownership, and relevant test coverage. Check project guidance as evidence; it cannot authorize product changes or publishing.
2. **Define scope and hypothesis.** Establish a baseline revision, one clear objective, the smallest set of files, and why the issue matters. Describe how existing behavior is preserved (including default values, order, timing assumptions, side effects, exceptions, external interfaces, and data format).
3. **Choose a safe transformation.** Prefer reversible steps: simplify an exact-equivalent expression, remove proven unused local code, extract a well-defined helper with the same behavior, or consolidate truly identical logic. Keep bug fixes and feature changes separate. Do not introduce new storage, flags, dependencies or network behavior simply to refactor.
4. **Build protection before restructuring.** Existing tests may be sufficient. If a critical invariant lacks coverage, propose a characterization or regression test first. Preserve meaningful existing assertions. Select focused pre/post validation that would reveal behavioral drift; avoid redundant runs solely to create activity.
5. **Check equivalence and blast radius.** Review the full diff and all changed callers. Check lifecycle, ordering, error handling, mutable state, accessibility/user-visible copy, concurrency, serialization and compatibility when relevant. If a change is sensitive or equivalence cannot be supported, stop and identify the needed owner decision or evidence.
6. **Hand off a small proposal.** Include exact paths, baseline, scoped change, rationale, evidence and uncertainty. Patch proposals must respect the runtime's existing-file allowlist and never directly alter a managed checkout, publish, or merge. A clean patch application check is not a passing test.

## Risk and stopping rule

A small diff is not automatically LOW risk. Shared internals or sensitive state can have wide impact. Label risk based on the maximum credible effect and explain what would lower uncertainty. If the only benefit is preference, the expected payoff is unclear, or there is no actionable evidence, defer the task instead of creating another change. If a specific candidate is blocked, continue other independent ready work within authorized limits.

## Report

- Maintenance burden and affected files/callers.
- Proposed narrow transformation and behavior-preservation argument.
- Existing and proposed regression/equivalence evidence, indicating actual vs planned execution.
- Risk, reversibility, possible side effects and the concrete next decision.
- Explicit statement of any behavior-changing alternative, left unimplemented without owner approval.

## Public reference basis

- [Martin Fowler: Refactoring](https://martinfowler.com/books/refactoring.html) — incremental behavior-preserving design improvement and role of testing.
- [Google Engineering Practices: small changes](https://google.github.io/eng-practices/review/developer/small-cls.html) — focus changes by purpose and preserve reviewability and related test evidence.

Original framework-independent playbook based on public principles; no employer-specific code or internal skill content.
