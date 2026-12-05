# Changelog

## Unreleased

- Bind Runtime's `provider_retries` (0 to 3, default 0) and `close_at_round_limit` (default false) like
  `rule_retries`. `WorkflowBindings`, `Workflow.load` and `ConversationBindings` accept them. Non-default values enter
  workflow, bundle and conversation identity, and an injected `ProsaicRuntime` must agree. Defaults keep existing
  identities.
- Recovery receipts become version 2 only when a provider request was re-sent or a closing request was sent, adding
  `providerRetriesUsed`, `providerRetryCauses` and `closedAtRoundLimit`. Other receipts are unchanged.
  A re-send counts only when its request was dispatched, so a turn cancelled before the re-send leaves the provider
  receipts none. On readback, conversation controllers hold receipts to their bound options, and a version 2 receipt
  must fit the recorded provider requests on conversation and workflow paths.
- Admit `provider_retries` only where a token budget cannot make a re-send useless. Under a Runtime token budget
  (every `WorkflowFactory` step, or a conversation `run_policy` with `max_reported_tokens`), it needs a Runtime
  that lists `provider_retry_unbilled_usage_v1`. YAML workflows with `max_tokens` refuse it.
- Require Runtime 0.9.32.
- See [provider recovery](docs/provider-recovery.md).

## 0.9.23

- Opt-in `schema_feedback: declared_paths` on agent steps, in YAML and native workflows, names object keys declared in
  the output schema's `properties` in retry feedback (`$.summary: maxLength validation failed`). Keys matched by
  `additionalProperties`, `patternProperties` or no keyword, and declared keys longer than 64 bytes or outside
  `[A-Za-z0-9_-]`, stay `.*`. `evaluate_schema` gains `paths='opaque' | 'declared'`. The default output, and the
  fingerprint and seal of workflows that do not set the option, are unchanged.
- See [schema feedback paths](docs/schema-feedback.md).
- Include version-matched documentation and runnable examples in the wheel,
  and the complete test sources and fixtures in the source distribution.
- See the [0.9.23 release notes](docs/release-0.9.23.md).

- Add test-only `prosaic_harness.testing.stable_identity` and `stable_fingerprint`. They normalise the explicit port
  of loopback `base_url` values to `0` so fingerprint snapshots survive ephemeral test endpoints. Production sealing
  and admission are unchanged, and the engine never imports the testing module.
- See [Snapshot-testing fingerprints](docs/workflow-factory.md#snapshot-testing-fingerprints).

## 0.9.22

- Context-pack records and conversation bindings read back the canonical bytes they encoded themselves without
  admitting them again on every read. Each read still returns a fresh, caller-owned copy. A record attribute access
  and a binding property no longer walk the whole document, which a conversation did tens of thousands of times a turn.
- See the [0.9.22 release notes](docs/release-0.9.22.md).

## 0.9.21

- Reuse full session verification for identical canonical bytes in a process-local
  cache bounded to 64 MiB of session content. Each lookup returns an owned copy.
  New snapshots still pass full validation, and a forked worker starts with an
  empty cache and a fresh lock.
- See the [0.9.21 release notes](docs/release-0.9.21.md).

## PostgreSQL 0.4.6

- Check each pooled connection with one bounded round trip before handing it out. An idle connection whose network
  path died without a reset is replaced, instead of hanging the next operation until its deadline.
- See the [store notes](docs/release-postgres-0.4.6.md).

## 0.9.20

- Qualify Runtime 0.9.27 and retain historical CLI-free workflow and conversation identities.
- Preserve prior explicit sandbox modes in saved CLI-free workflows, sessions and native bundles.
- Require fresh approval when an existing CLI workflow switches sandbox policy.
- See the [0.9.20 release notes](docs/release-0.9.20.md).

## 0.9.19

- Bind Runtime recovery options to workflow and conversation identity. Store bounded recovery outcomes in invocation receipts.
- See the [0.9.19 release notes](docs/release-0.9.19.md).

## 0.9.18

- Add opt-in v1 catalogue ontology discovery for registered agents and tools.
- Require Core 0.5.1 for an attachment and retain Core 0.5.0 support for ordinary
  use. Preserve workflow identity and existing PostgreSQL 0.4.5 storage.
- See the [0.9.18 release notes](docs/release-0.9.18.md).

## 0.9.17 / PostgreSQL 0.4.5 — 2026-11-12

- Add host-bound specialist aliases, per-specialist context packs and shared execution limits.
- Recover parent receipts offline and apply current grants to retained results.
- Add owner-managed workflow and conversation storage markers for delegation.
- See [Harness release notes](docs/release-0.9.17.md) and [store notes](docs/release-postgres-0.4.5.md).

## 0.9.16 — 2026-11-11

- Admit host-approved MCP aliases in workflow nodes and conversations.
- Preserve binding identity and adopt saved MCP receipts offline.
- See [release notes](docs/release-0.9.16.md).

## 0.9.15 / PostgreSQL 0.4.4 — 2026-11-11

- Enable opt-in bounded parallel reads per workflow node or conversation using Runtime 0.9.21.
- Add owner-managed storage support for parallel policies, ordered evidence, and receipt recovery.
- See [Harness notes](docs/release-0.9.15.md) and [store notes](docs/release-postgres-0.4.4.md).

## 0.9.14 / PostgreSQL 0.4.3 — 2026-11-10

- Add host-bound safe tool events, captured evidence and citations across workflows/conversations.
- Persist proof with accepted answers; adopt receipts without repeating completed work.
- Recheck current source/history grants and keep private guard facts independent.
- Add explicit capable storage markers with owner-only migration; preserve disabled records.
- See [release notes](docs/release-0.9.14.md) and [store notes](docs/release-postgres-0.4.3.md).

## 0.9.13 / PostgreSQL 0.4.2 — 2026-11-09

- Add host-bound named context packs, agent defaults and per-node overrides for Markdown and accepted records.
- Keep selected model context separate from complete frozen guard and controller validation facts; seal safe feedback.
- Add invocation-scoped deferred reading, current-use authorization, provenance and frozen workflow/conversation recovery.
- Add explicit local and PostgreSQL migrations; old records remain readable and old writers are fenced after opt-in.
- Prevent false PostgreSQL lease loss when renewal waits behind the same owner's bounded record write; retain expiry/generation fencing and sticky failure.
- Require Runtime >=0.9.19; PostgreSQL adapter 0.4.2 requires this Harness. See [release notes](docs/release-0.9.13.md) and [adapter migration notes](docs/release-postgres-0.4.2.md).

See [published release notes and compatibility](docs/releases.md), including backfilled historical release notes. Documentation refreshed on 2026-11-07; package versions and release archives are unchanged.

## 0.9.12

- Bind host Guards to workflow enforcement tags with declared fresh accepted dependency facts.
- Seal used declarations, require finite invocation caps and retain bounded rule proof across recovery; keep untagged identities and Validator V1 intact.
- Ship a separate YAML/native V2 review blueprint and version-specific identity/compatibility notes. Runtime floor advances to0.9.16; Core/adapters unchanged.
- Refuse unsupported guarded acquisition, terminal, args interpolation and required-read proof before effects. See [release notes](docs/release-0.9.12.md).

## 0.9.11

- Ship a copyable, versioned first-review/revision/review blueprint through existing Validator and CheckContext APIs.
- Refuse unrelated findings, malformed or duplicate IDs, stale dependencies and changed validator versions; retain bounded feedback, human acceptance and explicit recovery.
- No engine API or existing identity changes. Runtime enforcement tags inside workflows remain deferred. Qualify the release against actual published Runtime0.9.16 and Core0.5.0.
- Track the remaining Cerebro requests and publish version-specific release notes.

## Unreleased

## 0.9.10 — 2026-11-06

- Expose read-only effective input byte caps for ordinary conversation requests
  and their separately configured interpreters, without changing sealed binding
  declarations, existing defaults, explicit tighter run caps or errors.
- Document both input caps, a shared-value configuration recipe for new sessions,
  and explicit overflow handling. Existing sessions retain their original policy;
  session policy migration remains separate.

## 0.9.9 — 2026-11-06

- Preserve host rule floors and composed inspection rules in owned snapshots.
- Register conversation guards explicitly with `ConversationBindings(guards=...)`;
  re-admit declarations and include their versions/settings contracts in identity.
- Persist `ruleViolation` failures and bounded rule IDs/fingerprints in private
  receipts, including context receipts, without replaying provider/tool effects.
- Require Runtime's `rule_admission_v1` capability for guarded conversations.
  Requires the released Runtime 0.9.14 rule-admission contract.
- Keep unguarded conversation and workflow identities unchanged with the new SDK.

## 0.9.8 — 2026-11-05

- Require Prosaic >=0.5.0,<0.6 directly and Runtime >=0.9.13,<0.10.
- Update installation and exact-artifact qualification pins for the published
  Core 0.5.0 train; retain existing workflow identities and recovery contracts.
- Keep PostgreSQL store 0.4.1 as a compatibility witness without republishing it.

## 0.9.7 — 2026-11-03

- ALWAYS allow terminal-step first-tool repair only with an explicit recovery
  grant, remaining attempts and complete zero-dispatch first-turn evidence.
  NEVER use this exception for terminal rejection, interrupted or uncertain work.
- ALWAYS preserve failed and accepted receipts and actual usage across repair
  and fresh-process adoption. NEVER increase budgets or replay completed tools.
- Runtime minimum remains 0.9.11; Core and PostgreSQL adapters are unchanged.

## 0.9.6 — 2026-11-02

- Admit explicit host terminal-tool policy and preserve the inline artifact in a
  durable receipt before schema, tool-evidence and product semantic acceptance.
- Expose owned terminal evidence to validators and recover saved completion
  without replay; rejected candidates never automatically retry successful tools.
- Retain bounded completion/usage breadcrumbs on receipt limits and preserve
  legacy workflow identities with absent optional Runtime effort metadata.
- Require Runtime 0.9.11; Core and PostgreSQL adapters are unchanged.

## 0.8.2 — 2026-10-13

- Add deterministic structured conversation choices and terminal workflow detachment.
- Reconcile interrupted decisions using stable command identities; expose explicit bounded command retry.
- Expose owned recovery evidence for host reconstruction without dispatching effects.
- Require Runtime 0.9.2; PostgreSQL adapters remain 0.3.0.

## 0.8.1 — 2026-10-13

- Bind the public Runtime adapter explicitly in native workflow bindings, seal
  its descriptor into workflow identity and readmit real configuration/tools.
- Preserve existing workflow fingerprints when no adapter is declared; reject
  undeclared, changed or unsafe adapters before execution.
- Require Runtime 0.9.1; publish only the SDK distribution and retain existing
  adapter compatibility qualification without republishing PostgreSQL.

## Unreleased historical candidates

- Prepare Harness 0.7.1 and PostgreSQL store 0.2.1 hardening candidates. Lease
  setup failures and interruptions release registration capacity; queued renewals
  are closed or cancelled on their owning loop and drained before ownership release.

- Prepare `b3-prosaic-harness` 0.7.0 and `b3-prosaic-harness-postgres` 0.2.0
  candidate metadata. Harness selects Runtime 0.8.x through an index requirement;
  the adapter selects Harness 0.7.x. Imports, CLI names and persisted formats
  retain compatibility. Final release qualification and publication are pending.
- Include Apache-2.0 SPDX metadata, LICENSE and NOTICE in both distributions,
  export consistent source versions, and audit clean Git archive wheel metadata.
- Document migration into fresh environments, avoiding shared import paths with
  legacy distributions. Preserve historical release assets and verification.

## 0.6.2 — 2026-10-10

- Add public WorkflowCatalog, WorkflowBindings, WorkflowPolicy and WorkflowFactory
  for validated native in-memory assembly and admitted client-generated graphs.
- Snapshot approved artifacts/configuration, seal graph/policy identity, and
  verify actual runtime/tool/validator bindings at each execution boundary.
- Bound JSON/schema work and durable documents, use private temporary execution
  directories, and preserve returned-invocation receipts on limit failures.
- Preserve YAML identities/defaults, explicit human choices, interrupted retry,
  and checkpoint/receipt versions. Pin Runtime 0.7.1 / Prosaic 0.3.2.

## 0.6.1 — 2026-10-09

- Ship PostgreSQL store 0.1.1 with atomic lease-registration admission, preventing
  one acquiring execution from consuming two capacity slots.
- Pin Runtime 0.7.0 for bounded native Anthropic execution and recorder readiness.
- Wire the registration regression into the upstream owned database fixture and
  refresh clean-wheel and crash/standby verification for these distributions.
- Owned test networks use free explicit subnets and bounded inventory rereads
  when concurrent fixture teardown removes an inspected network. They never
  prune unrelated resources or mask stable engine failures.

## 0.6.0 — 2026-10-08

- Add optional customer accounting context with backward-compatible `default`
  attribution, frozen identity and recorder scope across workflow retry and resume,
  and validated per-invocation lineage.
- Pin immutable Runtime 0.6.0 for per-provider-call token metering and optional
  durable accounting. Unknown historical usage remains unknown; this release
  does not implement invoice charges or billing-platform export.
- Add RunStore and the separately distributed PostgreSQL adapter 0.1.0 for
  leased, cross-worker durable workflow execution, recovery and explicit
  database setup. Filesystem storage and database-free core remain supported.

## 0.5.0 — 2026-10-07

- Add schema-validated human responses at durable workflow pauses, trusted
  validators and retained feedback for downstream agents and checks.
- Pin Runtime 0.5.3 and Python Prosaic 0.3.1.

## 0.4.2 — 2026-10-07

- Pin the immutable Runtime 0.5.2 release, combining structured JSON tool
  transport and optional CLI OS sandboxing without a sibling dependency override.
- Bind non-default CLI sandbox configuration to workflow identity and verify
  exact adapter policy/capability before execution and resume. Default-off
  fingerprints remain compatible; policy changes invalidate approvals.
- Offline CLI sandbox preflight, complete sandboxed analyzer blueprint,
  installation/grant guidance and matching-version native tool admission.
- Workflow routing, validators, checkpoint format and explicit human choices
  remain unchanged; no automatic native-to-structured transport fallback.

## 0.4.1 — 2026-10-01

- Pin Runtime 0.5.1 and Python Prosaic 0.3.0; remove Node/npm installation needs.

## 0.4.0 — 2026-10-01

- Pin the immutable Runtime v0.5.0 release for host callbacks and manifest-defined
  CLI tools; no sibling Runtime override is needed after normal installation.
- Workflow load checks declared CLI availability and permissions offline. Required
  tool events retain matching-version admission and descriptor-bound resume identity.
- Runnable CLI-analysis workflow: install executable → discover → preflight → native
  execution → closed-schema report → explicit human choice, with synthetic evidence.
- Staged tool-acquisition walkthrough and executable example verification.
- Release verification: 107 tests pass, including the installed CLI workflow's
  native execution, report admission and no-inference human-choice resume.

- Python-embedded host custom-tool registry, versioned required-tool admission,
  capability/descriptor preflight and optional descriptor-bound workflow identity.
  No-custom fingerprints and checkpoint v2 are unchanged; builtin writes stay denied.
- Self-contained synthetic catalogue example: native lookup → closed-schema and
  deterministic record checks → bound human choice → finish without external effects.

## 0.3.0 — 2026-10-01

- Pin the immutable Runtime v0.4.0 release: acquisition, strict initial-tool
  enforcement, accurate unknown usage, input bounds, redirect rejection and
  bounded inspection timeouts work without a sibling development override.

- Larger synthetic three-document incident blueprints: staged independent
  file fragments or no-tool preloading, synthesis, independent review, bounded
  repair and human approval. Embedding example accepts an explicit Runtime
  config override and preserves its fingerprint on resume.

- Recheck usage budgets, cancellation and deadlines before admitting a result,
  not only before executing the next graph step.

- Optional acquisition prose on agent steps, sealed in workflow fingerprints;
  requires read requirements and Runtime `acquisition_v1` before dispatch.
  Failed acquisition is a durable block without repair/fallback. Shared Runtime
  invocation retains the existing budgets and final output admission checks.
- Staged native reading and explicit tool-free preloaded evidence blueprints,
  step-by-step setup, and an opt-in all-profile HTTP/SSE live comparison program.

- Preserve `tool_choice_not_honored` as a durable block reason when supplied by
  an updated Runtime. No model output is admitted and no automatic retry occurs.

## 0.2.0 — 2026-09-30

- Artifact-bound approval, immutable declared evidence, final-output model review
  and deterministic checks; generic trusted validation registry and CLI opt-in.
- Source/quote/calculation example checks and adversarial reviewer probe.
- Checkpoint v2 contracts, sealed receipts, ledger checks, bounded strict JSON,
  symlink-safe descriptor-pinned storage and timestamped controller history.
- Cumulative token budgets, persisted whole-run deadlines and cancellation.
- Strong required reads use the immutable Prosaic Runtime 0.3.0 pin for path,
  byte-hash and complete-file coverage receipts plus initial-tool requests.
- Breaking change: checkpoint format is version 2; start old runs afresh.
- All-model live checks distinguish tool transport from schema/source admission;
  tool success alone does not establish answer correctness.

## 0.1.0

- Generic YAML agent, gate, pause, and finish workflows around Prosaic Runtime v0.2.0.
- JSON Schema admission, bounded validation retries, explicit input artifacts,
  deterministic branching, and bounded review/repair loops.
- Optional successful-tool evidence requirements before admitting an agent result.
- Local atomic checkpoints, process locking, invocation receipts, explicit
  interrupted-call retry, and immutable-definition checks on resume.
- CLI validation/run/resume/status, streaming JSONL and stderr progress, Python API.
- Single-agent, four-tier review, read-only evidence, and embedding examples.
- Apache-2.0; Python 3.11+ on Linux and macOS (Windows through WSL).
