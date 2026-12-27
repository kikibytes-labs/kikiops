# Agent-agnostic execution

The engineering orchestrator owns task intake, priority, exact revisions, role skills, scope, validation, durable usage reservations, and publication/merge decisions. Providers receive the same immutable task snapshot and structured output contract. A provider does not gain GitHub write authority or permission to change the project because it was assigned a role.

## Choose adapters per project and role

Codex is the backward-compatible default when no mapping is specified. Claude Code is a separate restricted adapter preview. In a private config, a project's `role_providers` object may assign different registered providers:

```json
"role_providers": {
  "correctness": "claude",
  "reviewer": "codex",
  "maintenance": "codex",
  "performance": "claude",
  "security": "codex"
}
```

Set policies separately at the top level. Safe example (disabled):

```json
"live_analysis": false,
"providers": {
  "codex": {
    "allow_existing_subscription": false,
    "paid_overage_disabled": false,
    "isolated_host_acknowledged": false
  },
  "claude": {
    "allow_existing_subscription": false,
    "paid_overage_disabled": false,
    "isolated_host_acknowledged": false,
    "max_turns": 12
  }
}
```

To pin a Claude version, add `"model": "claude-opus-5-6"` to its provider
policy. Use a full model ID; aliases such as `opus` can change versions. The
adapter passes the exact ID and rejects results whose model-usage metadata is
missing or names another model. This does not prove entitlement or refund a
failed call. Without a pin, the existing provider default remains in use.
Provider-plan shows the selected pin without calling a model.

Claude calls disable fast mode and request no access fallback, flag-triggered
model switching, configured fallback chain, or CLI self-update. Managed policy
must still be checked on the intended host. A model mismatch pauses work with
its reservation retained. See [Claude model configuration](https://code.claude.com/docs/en/model-config)
and [fast-mode settings](https://code.claude.com/docs/en/settings-reference#fastmode).

The CLI can display private mappings and opt-in state without model invocation:

```sh
python3 -m kikiops provider-plan
python3 -m kikiops doctor
python3 -m kikiops doctor --check-login
python3 -m kikiops doctor --check-claude-login
```

The last two commands explicitly check login modes, not billing eligibility. If a provider is unavailable or not approved, KikiOps stops rather than switch providers. The one exception is a standing autonomy policy, which may use the other authorized provider when a plan is nearly used up. See [usage limits](standing-autonomy.md#usage-limits). KikiOps reserves one dispatch per selected task before execution, applies the same rolling and session caps to all providers, and pauses on quota/authentication/timeout failures without retry. A user may explicitly change the mapping for future dispatches and inspect/retry an interrupted task, not to evade limits.

The old `allow_existing_chatgpt_usage` flag remains sufficient for existing Codex-only configs without an explicit Codex policy. It never enables Claude. For a configured provider policy, all three acknowledgments must be true and live analysis enabled before dispatch. Explicit provider policies take precedence over the legacy flag. Claude's `max_turns` is 1–30 and does not establish a monetary or token cap. Codex has its existing wall-time and dispatch limits; a Claude-style turn count is not accepted for Codex.

## Built-in adapters and evidence

Both adapters require private snapshot directories and available writable snapshot/state storage before provider work. Codex additionally runs a bounded, model-free sandbox canary before login or inference: controller-owned Python must read synthetic files and be denied modification/creation inside and outside the snapshot. The helper uses `codex sandbox --permission-profile :read-only --include-managed-config` with a disposable empty Codex home, no credentials or repository commands, a 15-second deadline and bounded output. Temporary canaries are removed before the model sees the snapshot. Missing/incompatible helpers, sandbox startup failures, unexpected permissions/output or cleanup errors pause dispatch; there is no fallback, automatic retry or change to the actual model's read-only/no-approval flags. Existing durable reservations are not refunded.

This requires a CLI supporting the documented [sandbox helper](https://learn.chatgpt.com/docs/developer-commands?surface=cli) and built-in [read-only permission profile](https://learn.chatgpt.com/docs/permissions). The canary tests startup and basic filesystem enforcement, not network isolation, every provider tool, managed policy equivalence, billing or resistance to sandbox escapes. A successful health check does not authorize model use. Claude retains its own restricted-tool capability/authentication checks; it does not use a Codex OS-sandbox probe and must not be described as having passed one. Validate the intended host separately; no live inference is needed for the Codex canary.

| Adapter | Isolation intent | Authentication | Validation |
|---|---|---|---|
| Codex | Existing read-only sandbox, no approvals, committed snapshot | ChatGPT login mode only | Offline subprocess integration; actual host/entitlement unverified |
| Claude | Restricted CLI, read-only Read/Glob/Grep tools, strict empty MCP configuration, connector and command tools denied, no Chrome/skills/hooks/session persistence | First-party Claude subscription login only; known subscription type required | Offline subprocess integration; actual CLI, host/entitlement unverified |

Claude Code must support the documented restricted-mode flags; KikiOps intentionally refuses ordinary or bare mode fallback. Bare mode does not use a subscription login. Verify that unattended print-mode calls are within your existing plan and that paid extra usage is disabled. Managed settings and provider-side usage policy can differ even with the expected auth metadata. Verify the actual isolated host has no unsafe managed hooks, plugins, MCP or credential overrides. No provider-internal billing or isolation guarantee is inferred from config or role assignment. Provider-internal retry settings are requested but require host/provider validation. No model calls were made to develop these adapters.

Public provider documentation: [Claude Code CLI options](https://code.claude.com/docs/en/cli-reference), [programmatic and structured output](https://code.claude.com/docs/en/headless), [subscription versus API credit billing](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans).

Provider calls, authentication probes, capability checks and the Codex sandbox
canary share bounded transport and process-group cleanup. An exited leader with
remaining children is rejected, even when its output looks successful. Cleanup
allows three seconds for TERM, then sends KILL to the original group and waits
up to three more seconds for it to disappear. Unknown or failed cleanup pauses
dispatch; the durable usage reservation stays spent. No unbounded subprocess
context-manager wait follows a cleanup failure.

This verifies the original process group, not descendants that deliberately
create another session, external services, containers or processes left after
an abrupt controller kill. Those still require isolated-host validation and
explicit recovery inspection. Synthetic child-heartbeat and queue-restart
tests exercise cleanup without a model, credential or network request.

## Extending to another agent

Add a reviewed adapter implementing the `(config, root, tree, schema, prompt) -> dict` contract in the provider module and register its stable name in the provider catalog and adapter registry. The orchestration, queue, role guidance, patch validation and release decisions do not require rewriting. An adapter must:

- Use the immutable disposable working snapshot, not a real writable checkout or credential store.
- Implement explicit separate existing-allowance authorization and verified local auth mode, strict tool and configuration restrictions, a bounded time and output transport, and no automatic retry/fallback.
- Pass source/role prompt privately, validate the provider's structured result envelope, discard raw output/account metadata and return only the common report/patch schema. Never interpret a model's output as authority.
- Fail closed if provider capabilities or usage mode are ambiguous; no arbitrary configured executable, shell command, key, remote endpoint or plugin auto-discovery.
- Test selection, failed auth, missing capabilities, quota, malformed results, bounded output, private snapshot isolation, scope enforcement and shared usage accounting using synthetic local fixtures. Verify actual installed agent behavior on a dedicated authorized host before enabling.

Unsupported agents require adapters; a generic shell command is not a secure universal interface. A separate agent or provider name is not proof of independent authenticated authority. Existing exact-review and owner permission gates still apply.

## Dependency maintenance

The generic maintenance role can assess dependency work when a project permits it, including existing update PRs, advisories, exact manifests/lockfile diffs, migration needs, SDK constraints, source usage and regression evidence. Keep the independent reviewer separate and deduplicate competing upgrade work. The current scoped source proposal adapter deliberately denies package manifests and lockfiles; dependency assessment does not install packages, edit manifests, create competing PRs, trigger CI, or authorize dependency merges. A future dedicated dependency-update workflow must provide separate approved scope, lockfile provenance, restricted package-manager execution and independent compatibility evidence.
