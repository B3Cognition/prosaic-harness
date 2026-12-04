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
bodies and headers are not stored. Harness checks that there is one cause per re-send, that the counts stay within the
bound options, and that rule retries, corrections, re-sends and the closing request together do not exceed the
recorded provider attempts. Readers of version 2 receipts need this release or later.

## What is not stored

Runtime does not persist `TurnResult.failure` (`cause`, `transient`, `retryable`, `retry_after_s`), and neither does
Harness. Conversation receipts keep the closed `failureCode`, and workflow block reasons are unchanged. From Runtime
0.9.32 a turn that reaches the tool-round cap stores `budgetExceeded` instead of `providerFailure`; Harness already
accepts that code.

## Token budgets

A rejected request reports no token usage, so the invocation's usage becomes incomplete:

- Workflows built with `WorkflowFactory` always give Runtime a reported-token budget. Runtime ends the invocation as
  `usage_unknown` before it can re-send, so `provider_retries` has no effect in those steps.
- A YAML workflow with `max_tokens` re-sends, but its own token check then blocks the step as `usage_unknown`.
- YAML workflows without `max_tokens`, and conversations without a reported-token budget, re-send as described above.

`tests/test_provider_recovery.py` pins this behaviour, so a Runtime change to how rejected requests count is noticed.
