# Provider recovery

Runtime 0.9.32 adds two opt-in recovery options for conversation turns. Harness binds them the same way as
`rule_retries` and `correct_malformed_tool_calls` ([guarded-turn recovery](release-0.9.19.md)).

| Option | Values | Runtime behaviour |
|---|---|---|
| `provider_retries` | 0 to 3, default 0 | Re-sends the one provider request that failed, when Runtime classifies the failure as retryable (HTTP 429, 503 or 529, or a connection refused before sending) and the request delivered no output. Tools that already ran are not run again. Each re-send counts against the provider request limit, the token budget and the deadline. |
| `close_at_round_limit` | boolean, default false | At `max_tool_rounds`, sends one more request with `tool_choice` set to `none`, asking for an answer from the tool results already gathered. Bound rules and guards check that answer. |

Pass them to `WorkflowBindings`, `Workflow.load` or `ConversationBindings`:

```python
bindings = WorkflowBindings(config=config, guards=guards, provider_retries=2, close_at_round_limit=True)
```

In workflows they apply to role-aware turns: guarded steps, context packs and tool-contract steps. Other agent steps
use Runtime's single-run path, which has neither option.

## Identity

Non-default values enter workflow, bundle and conversation identity, so a run or session resumes only with the same
settings. Omitted and explicit default values keep the identity of earlier releases. An injected `ProsaicRuntime` must
have the same values. A Runtime with an option the workflow does not declare is refused, because it would change
behaviour without changing the sealed identity.

## Receipts

Harness records an outcome only when it happened. Workflow invocation metadata uses `guarded_recovery_v1`;
conversation receipts use `guardedRecoveryV1`.

- A turn without a provider re-send or a closing request keeps the version 1 receipt, byte for byte, or no receipt.
- Otherwise the receipt is version 2. It adds `providerRetriesUsed`, `providerRetryCauses` and `closedAtRoundLimit`
  to the version 1 fields:

```json
{"version": 2, "ruleRetriesUsed": 0, "rulesDeclined": [], "rulesRetried": [], "toolRequestCorrections": [],
 "providerRetriesUsed": 1, "providerRetryCauses": ["httpStatus"], "closedAtRoundLimit": false}
```

A cause is Runtime's `TurnFailure.cause` for the request it re-sent: `httpStatus` or `connectionRefused`. Status codes,
bodies and headers are not stored.

A re-send is receipted only when its request was dispatched. If the turn is cancelled, or otherwise ends, after Runtime
decides to re-send but before the request leaves the host, the receipt does not count it. Harness takes the turn's
recorded provider attempts as the evidence: a version 2 receipt never names more rule retries, corrections, re-sends
and closing requests than the attempts after the first.

Harness checks the same limits whenever it reads recovery evidence back:

- there is one cause per re-send;
- the counts stay within the bound options. A conversation controller checks a receipt against its own binding on
  adoption and recovery, as well as when the receipt is written;
- a version 2 receipt fits the recorded provider attempts. For workflows this is the step's `providerAttempts`
  evidence or, for ordinary steps, `invocation_budgets_v1.provider_requests`. Version 1 receipts keep their original
  bound, so receipts already stored stay readable.

Readers of version 2 receipts need this release or later.

## What is not stored

Runtime does not persist `TurnResult.failure` (`cause`, `transient`, `retryable`, `retry_after_s`), and neither does
Harness. Conversation receipts keep the closed `failureCode`, and workflow block reasons are unchanged. From Runtime
0.9.32 a turn that reaches the tool-round cap stores `budgetExceeded` instead of `providerFailure`; Harness already
accepts that code.

## Token budgets

A provider rejection reports no token usage. Runtime counts a re-sent rejection as zero tokens only when the
provider never bills it: HTTP 429 or 529, or a connection refused before sending. Runtimes that do this list
`provider_retry_unbilled_usage_v1` in `ProsaicRuntime.capabilities`. Every other failed attempt has unknown usage,
and a token budget stops the turn on unknown usage. So Harness admits `provider_retries` only where a budget cannot
make the re-send useless:

- **Workflows built with `WorkflowFactory`** always give Runtime a reported-token budget. They need a Runtime with
  `provider_retry_unbilled_usage_v1`; otherwise `WorkflowBindings` refuses the option. With it, a re-sent 429 or 529
  stays within the budget. A 503, which a gateway can return after its upstream billed the request, is not re-sent
  under the budget, and the step ends as `usage_unknown`.
- **Conversations** whose `run_policy` sets `max_reported_tokens` need the same Runtime support, or
  `ConversationBindings` refuses the option. Without a token budget, Runtime re-sends as described above.
- **YAML workflows with `max_tokens`** refuse the option. Harness checks that budget after the turn, so it cannot
  keep Runtime from paying for a re-send with unknown usage and then blocking the step. YAML workflows without
  `max_tokens` accept it.

`close_at_round_limit` has no such restriction: the closing request reports its own usage.
