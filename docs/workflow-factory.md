# Workflows assembled in memory

`WorkflowFactory` validates and seals graphs assembled by trusted application code
or proposed by a client. A proposal references host-approved agents and schemas
by logical aliases. The host supplies Runtime configuration, native tools,
validators and a mandatory policy separately.

The factory returns the existing runnable workflow interface. It creates no
workspace, discovers no CLI manifests, and invokes no models, callbacks or
validators during construction. Native execution needs Python and the installed
packages; neither Node nor the Prosaic executable is required.

## Host construction

This synthetic example uses one approved specialist, a registered native lookup,
and an explicit confirmation pause. `endpoint_url` comes from host configuration;
the offline smoke script supplies its own loopback fixture.

```python
from prosaic_runtime import CustomTool, EndpointConfig, ProsaicArtifact, RuntimeConfig
from prosaic_harness import (
    WorkflowBindings, WorkflowCatalog, WorkflowFactory, WorkflowPolicy, Validator,
)

agent = ProsaicArtifact("subagents/finder.md", "subagent", {
    "name": "finder", "description": "Find a synthetic entity",
    "model_tier": "fast", "tools": ["lookup_item"],
}, "ALWAYS use lookup_item to obtain the requested entity.\n"
   "NEVER invent an entity or claim a tool was used without using it.\n"
   "ALWAYS return one JSON object with entity_id and label.\n"
   "NEVER include prose outside the JSON object.")

entity_schema = {
    "type": "object", "properties": {
        "entity_id": {"type": "string", "maxLength": 64},
        "label": {"type": "string", "maxLength": 128},
    }, "required": ["entity_id", "label"], "additionalProperties": False,
}
confirmation_schema = {
    "type": "object", "properties": {
        "entity_id": {"type": "string", "maxLength": 64},
    }, "required": ["entity_id"], "additionalProperties": False,
}

def lookup(arguments):
    return {"entity_id": "sample-1", "label": "Synthetic item"}

def selection(value, context):
    return ([] if value["response"]["entity_id"] == context.artifacts["find"]["entity_id"]
            else ["Confirm the entity displayed by this run"])

tool = CustomTool("lookup_item", "Find a synthetic entity", {
    "type": "object", "properties": {"query": {"type": "string", "maxLength": 128}},
    "required": ["query"], "additionalProperties": False,
}, lookup, "v1")
config = RuntimeConfig({
    "local": EndpointConfig(endpoint_url, "synthetic-model", features={"streaming": False}),
}, {"fast": "local"}, "local", allowed_tools=frozenset({"lookup_item"}))

factory = WorkflowFactory(
    catalog=WorkflowCatalog(agents={"finder": agent}, schemas={
        "entity": entity_schema, "confirmation": confirmation_schema,
    }),
    bindings=WorkflowBindings(config=config, custom_tools={"lookup_item": tool},
                              validators={"selection": Validator("v1", selection)}),
    policy=WorkflowPolicy(
        allowed_agents=frozenset({"finder"}),
        allowed_schemas=frozenset({"entity", "confirmation"}),
        allowed_tools=frozenset({"lookup_item"}),
        allowed_validators=frozenset({"selection"}),
        allowed_model_tiers=frozenset({"fast"}),
        max_calls=2, max_tokens=128, max_run_s=60,
    ),
)
```

Registration provides an implementation. The effective tool grant also requires
the agent prose, step, host configuration and policy to allow it. Consequential
handlers must enforce the caller's domain authorization themselves. Change tool
and validator versions when their behavior or captured fixed data changes.
Creating catalogue, bindings and factory objects, and building a graph, never
calls registered tool handlers, authorizers or validators. These callbacks run
only during execution when required by the workflow.

## Proposal and execution

```python
definition = {"version": 1, "name": "synthetic-selection", "start": "find", "steps": {
    "find": {"kind": "agent", "agent": "finder", "schema": "entity",
             "tools": ["lookup_item"], "require_tools": ["lookup_item"], "next": "review"},
    "review": {"kind": "pause", "question": "Confirm the displayed entity?",
               "choices": {"accept": "done", "reject": "rejected"}, "requires": ["find"],
               "response_schema": "confirmation", "validators": ["selection"]},
    "done": {"kind": "finish", "requires": ["find"]},
    "rejected": {"kind": "finish", "outcome": "rejected"},
}}
workflow = factory.build(definition)

from pathlib import Path
import uuid
from prosaic_harness import FileRunStore, Harness

store = FileRunStore(Path("private-runs").resolve(), namespace="application")
run_id = uuid.uuid4().hex
harness = Harness(workflow, store=store, run_id=run_id)
state = harness.run({"query": "sample"})
snapshot = harness.status()
assert snapshot.state["status"] == "waiting"
state = harness.resume(choice="accept", response={"entity_id": "sample-1"},
                       expected_revision=snapshot.revision)
assert state["status"] == "completed"
store.close()
```

Use the revision returned by `status()` for human actions with `store`/`run_id`.
An undeclared choice, invalid response or stale revision cannot authorize graph
advancement. `status()` verifies saved state and receipts without modifying them.

For another worker or process, rebuild the workflow from the same versioned
proposal, approved assets, host bindings and policy, then construct a new Harness
with the same store and run ID. Changes to used content, configuration, policy,
evaluation profile or required callback versions reject resume. A saved receipt
is adopted without another invocation. A request interrupted before its receipt
was committed remains ambiguous and requires an explicit interrupted retry.

## Client or LLM-generated proposals

The authenticated application chooses the factory and its host policy before
admitting a proposal. A client or LLM supplies only JSON graph data and logical
aliases from the permitted catalogue. It cannot supply policy, registrations,
Runtime configuration or credentials. Application-generated definitions use the
same admission boundary.

The application constructs a tenant-specific factory using that tenant's trusted
policy and registrations. `factory.describe()` returns a fresh public JSON
document (`version=1`) with the permitted **and bound** `agents`, `schemas`,
`tools` and `validators`, supported `stepKinds`, `allowInlineAgents`,
`allowAgentComposition`, `modelTiers`, `defaultModelTierAllowed` and effective
camelCase `limits`. Tool aliases also intersect Runtime's allowed tools; named
tiers must be both policy-approved and configured. Omitted `model_tier` continues
to select the host default, including when no named tier is approved.

Descriptions are absent unless the host explicitly opts them into the catalogue:

```python
public_catalog = WorkflowCatalog(
    agents={"finder": agent}, schemas={"entity": entity_schema},
    public_metadata={
        "agents": {"finder": {"description": "Find an approved entity"}},
        "schemas": {"entity": {"description": "Entity result"}},
        "tools": {"lookup_item": {"description": "Look up an approved entity"}},
    },
)
```

The optional categories are `agents`, `schemas`, `tools` and `validators`;
entries contain exactly one string `description`, at most 4096 UTF-8 bytes.
Unknown categories, fields, aliases, cycles and aggregate host-bound overflow
are rejected. Agent/schema aliases are checked when the catalogue is constructed;
tool/validator aliases are checked against registrations when the factory is
constructed. Metadata is owned and excluded from execution identity, so changing
a public description does not change a workflow fingerprint.

Agent `requestedCapabilities.tools` includes only effective public tool aliases.
Tools expose declared semantic versions, byte caps and `authorizationRequired`;
validators expose their declared versions. These fields are host-approved public
metadata. Discovery reads captured JSON and invokes no callbacks, descriptor or
version properties, CLI discovery, endpoint probes or models. Private agent bodies,
frontmatter, artifact IDs, resource content and physical Runtime bindings never
appear. `describe(include_schemas=True)` adds catalogue `schema` bodies and native
tool `parameters`; use this host-only opt-in only for schemas approved for disclosure.

```python
public_capabilities = factory.describe()
authoring_schema = factory.proposal_schema()
```

`proposal_schema()` returns a Draft 2020-12 structural schema with versioned ID
`urn:prosaic-harness:proposal:v1`. It closes the envelope, definition and each of
the five step variants, bounds graph sizes and numeric limits, and projects
schema/tool/validator references. Denied inline instructions permit an omitted
or explicitly empty `inline_agents` mapping. Authorized inline entries retain the
existing required `type`, `frontmatter`, `body` and optional embedded `resources`
shape; canonical subagent metadata and configured permitted model tiers are
reflected. Frontmatter extensions remain prompt metadata.
Inline `frontmatter.tools` is a request declaration: it accepts `""`, `"none"`,
`"read"`, `"write"` or a list of strings, with registration checks retained in
factory admission. Requests confer no step grant. Step `tools` and `require_tools`
stay restricted to effective permitted native aliases; denied registration names
are never enumerated in the public schema.

ALWAYS submit proposals to `build_json` after structural validation. NEVER treat
the authoring schema as admission or an execution grant. It cannot establish
transition targets, freshness, composition counts or whether a local inline alias
is supplied, used or collides with a private catalogue binding. Those checks stay
in mandatory factory admission; hidden aliases are never published to enumerate
collisions. A structurally valid graph with an unknown transition still fails
admission.

Both discovery methods accept `maximum_bytes` (default 262144; finite host ceiling
8388608). They reject oversized semantic documents with `limit_exceeded` rather
than truncating aliases or schemas. Every returned document is independently
owned; editing it cannot change later discovery or execution.

`build_json` accepts a strict JSON envelope with `definition` and optional
`inline_agents`. Send the JSON itself, without Markdown fences. For example,
this proposal uses the host's `finder`, `entity` schema and native lookup:

```python
proposal_text = '''{
  "definition": {
    "version": 1,
    "start": "find",
    "steps": {
      "find": {"kind": "agent", "agent": "finder", "schema": "entity",
               "tools": ["lookup_item"], "require_tools": ["lookup_item"],
               "next": "done"},
      "done": {"kind": "finish", "requires": ["find"]}
    }
  }
}'''

from prosaic_harness import WorkflowAdmissionError

try:
    proposed_workflow = factory.build_json(proposal_text)
except WorkflowAdmissionError as error:
    admission_response = {
        "accepted": False,
        "error": {"code": error.code, "location": error.location},
    }
else:
    admission_response = {"accepted": True}
```

The response contains only safe admission fields. Create the Harness and run
storage after successful admission, then use `run`/`resume` as above. Run inputs
are separate from the graph proposal. Keep raw workflow objects, configuration
and operator checkpoints inside the application. Codes such as `policy_denied`,
`unknown_reference`, `invalid_definition` and `limit_exceeded` let the service
explain rejected proposals without exposing parser exceptions or host data.

## Retaining frozen host bundles

Use `WorkflowBundle` when a proposal must survive a deployment or resume in a
fresh worker. Construction freezes the factory's complete private agent/schema
catalogue, policy, effective Runtime configuration and declared tool/validator
versions, including unused entries. Display-only public catalogue metadata is
excluded. The opaque `identity` is a versioned SHA-256 digest of that material;
changing execution material changes it even when the host version label stays
the same. Supported sandbox mode and every trusted runtime root remain private
identity material; preparing or reconstructing a bundle does not resolve or probe
those paths. A version label is a nonempty opaque string, limited to 128 UTF-8 bytes
with no Unicode control, format or surrogate characters.

```python
from prosaic_harness import WorkflowBundle, WorkflowReference

bundle = WorkflowBundle("service-v1", factory)
prepared = bundle.prepare_json(proposal_text)
# Persist prepared.proposal_json exactly and prepared.reference.to_dict().
workflow = prepared.workflow

# In a fresh worker, the application resolves its retained immutable bundle.
reference = WorkflowReference.from_dict(saved_reference_dict)
workflow = retained_bundle.reconstruct(saved_proposal_json, reference)
prepared_inputs = workflow.prepare_inputs({"query": "sample"})
```

`PreparedWorkflow` is frozen and contains `workflow`, `proposal_json` and
`reference`. The proposal text is the original admitted envelope, canonicalized
as `json-sort-keys-utf8-v1`: `json.dumps(envelope, ensure_ascii=False,
sort_keys=True, separators=(",", ":"), allow_nan=False)`. Object keys are sorted
recursively. Omitted `inline_agents`, graph limits and step defaults stay omitted;
host catalogue bodies are never expanded into the retained proposal. The
proposal digest hashes those exact UTF-8 bytes. Database JSON key ordering can
change if the host reproduces the same canonical bytes. Transport, JSON
depth/work and final canonical byte limits remain bounded; the historical ASCII
encoding of other Harness snapshots and fingerprints is unchanged.

`WorkflowReference` is a frozen validated scalar record. `to_dict()` uses
`version=1`, `bundleVersion`, `bundleIdentity`,
`canonicalization="json-sort-keys-utf8-v1"`, `proposalSha256`,
`workflowFingerprint`, `admissionVersion=1` and `schemaProfile=1`. Digests are
64-character lowercase hexadecimal strings. `from_dict()` admits exactly those
keys and supported bounded scalar values, without hydrating host configuration,
callbacks or endpoint data. Reconstruction verifies the format/profile, bundle
version and identity, canonical proposal digest, then freshly admits the native
workflow and checks its fingerprint. Malformed records/envelopes use
`invalid_definition`; unsupported format/profile or identity mismatches use
`identity_mismatch`; missing or invalid declared execution bindings use
`binding_mismatch`. Existing graph, policy and resource admission errors retain
their safe codes. No callbacks or model calls occur during this preparation.

ALWAYS retain immutable historical bundle registrations and check current
authorization/revocation before reconstructing or dispatching an old proposal.
NEVER silently substitute the newest bundle for a retained reference. Bundle
registries, missing-registration operator handling and persistence belong to the
application. Callback implementation/version correspondence remains a trusted
host obligation; hashes cannot establish that correspondence. References and
bundle hashes are identity evidence, never authorization grants.

## Composing approved agents

Approve each specialist and its output schema in the host catalogue, then enable
`allow_agent_composition=True`. This example extends the same trusted finder
with a reviewer. Inline instruction permission remains disabled.

```python
reviewer = ProsaicArtifact("subagents/reviewer.md", "subagent", {
    "name": "reviewer", "description": "Review the supplied synthetic entity",
}, "ALWAYS review artifacts.find from the invocation arguments.\n"
   "ALWAYS preserve its entity_id and return entity_id plus approved as JSON.\n"
   "NEVER invent an entity or emit prose outside the JSON object.")
review_schema = {
    "type": "object", "properties": {
        "entity_id": {"type": "string", "maxLength": 64},
        "approved": {"type": "boolean"},
    }, "required": ["entity_id", "approved"], "additionalProperties": False,
}
composition_factory = WorkflowFactory(
    catalog=WorkflowCatalog(agents={"finder": agent, "reviewer": reviewer},
                           schemas={"entity": entity_schema, "review": review_schema}),
    bindings=WorkflowBindings(config=config, custom_tools={"lookup_item": tool}),
    policy=WorkflowPolicy(
        allowed_agents=frozenset({"finder", "reviewer"}),
        allowed_schemas=frozenset({"entity", "review"}),
        allowed_tools=frozenset({"lookup_item"}),
        allowed_model_tiers=frozenset({"fast"}),
        allow_agent_composition=True, max_calls=2, max_tokens=128, max_run_s=60,
    ),
)
composition_definition = {"version": 1, "start": "find", "steps": {
    "find": {"kind": "agent", "agent": "finder", "schema": "entity",
             "tools": ["lookup_item"], "require_tools": ["lookup_item"], "next": "review"},
    "review": {"kind": "agent", "agent": "reviewer", "schema": "review",
               "inputs": ["find"], "next": "approved"},
    "approved": {"kind": "gate", "from": "review", "field": ["approved"],
                 "equals": True, "pass": "done", "fail": "rejected"},
    "done": {"kind": "finish", "requires": ["find", "review"]},
    "rejected": {"kind": "finish", "outcome": "rejected"},
}}
composed_workflow = composition_factory.build(composition_definition)
```

`inputs` names graph **step IDs**, such as `find`, rather than catalogue aliases
or canonical Markdown IDs. The second agent receives the first accepted output
in `artifacts.find` and its provenance in `artifact_bindings.find`, alongside
the original `request`. Required inputs must be present and fresh; a later
revisit that changes `find` makes the old dependent review stale. Use
`optional_inputs` for feedback that may be absent on a first pass. Optional
inputs may contain stale feedback and cannot establish a fresh approval.
Agent instructions are separate; the factory does not concatenate their prose.

## Optional inline instructions

Enable `allow_inline_agents=True` only for a host policy that permits new
instructions. This permission is independent of composition: one inline agent
needs inline permission, while a graph with multiple agent steps also needs
composition permission. Tools, model tiers, schemas and resource bounds still
follow the host policy.

Each `inline_agents` entry has `type`, `frontmatter` and `body`, with optional
embedded `resources`. Supported execution types are `command` and `subagent`;
a subagent's canonical frontmatter requires `name` and `description`.
This single-agent example reuses the host-approved `entity` schema:

```python
inline_factory = WorkflowFactory(
    catalog=WorkflowCatalog(schemas={"entity": entity_schema}),
    bindings=WorkflowBindings(config=config),
    policy=WorkflowPolicy(allowed_schemas=frozenset({"entity"}), allow_inline_agents=True),
)
inline_agents = {
    "custom_reply": {
        "type": "command",
        "frontmatter": {},
        "body": "ALWAYS return entity_id and label from request as one JSON object.\n"
                "NEVER invent fields or emit prose outside that object.",
        "resources": [{
            "relPath": "output-notes.md",
            "content": "ALWAYS preserve the supplied identifiers.\nNEVER invent identifiers.",
        }],
    },
}
inline_definition = {"version": 1, "start": "reply", "steps": {
    "reply": {"kind": "agent", "agent": "custom_reply", "schema": "entity", "next": "done"},
    "done": {"kind": "finish", "requires": ["reply"]},
}}
inline_workflow = inline_factory.build(inline_definition, inline_agents=inline_agents)

# The same data may arrive as a raw client/LLM JSON envelope.
import json
inline_workflow_from_json = inline_factory.build_json(json.dumps({
    "definition": inline_definition, "inline_agents": inline_agents,
}))
```

For this inline example, supply `{"entity_id": "sample-1", "label": "Synthetic item"}`
as the run input, using a new run ID and the same Harness execution pattern.
The factory assigns the artifact's logical ID from the inline alias
(`custom_reply` here); clients do not provide an `id` field. Inline aliases
must not collide with host catalogue aliases, and every supplied inline entry
must be referenced. `allowed_agents` selects approved catalogue agents;
inline content is authorized separately by `allow_inline_agents`.
Schemas remain host catalogue entries. Embedded resource names and string
content are prompt data, never host file lookups or filesystem grants.

## Admission and trust limits

Catalogue aliases are simple identifiers of at most 64 characters. Their names
can differ from canonical artifact IDs. Catalogue, binding and policy inputs are
snapshotted; later caller mutation cannot change an admitted workflow. Returned
workflow mutation is rejected at execution boundaries.

Graphs support `agent`, `gate`, `check`, `pause` and `finish`, with bounded visits
and attempts. Composing more than one agent step requires
`allow_agent_composition=True`. Caller-authored inline agents independently
require `allow_inline_agents=True`; both permissions default to false. Schemas
must come from the host catalogue; client inline schemas are unavailable.

An agent that omits `model_tier` selects the host's `default_profile`, including
when `allowed_model_tiers` is empty or contains only named tiers. An explicit
tier must appear in both the Runtime configuration's `routes` and the policy's
`allowed_model_tiers`. Tier names are Runtime route names, such as `tenant/fast`,
and may contain Unicode; they must be nonempty, at most 64 characters, and contain
no Unicode control, format or surrogate characters.

The native factory accepts no client paths, workspaces, Runtime endpoints,
credentials, filesystem grants, acquisitions or CLI registrations. Each
run/resume operation uses a private temporary execution directory and removes it
on exit. Existing trusted YAML workflows retain their filesystem, CLI and
checkpoint compatibility contracts.

New schema admission supports Draft 2020-12 object/boolean schemas and acyclic
static references to schema resources inside the same document. It rejects
retrieval, dynamic references, reference/evaluation cycles, duplicate resource
IDs/anchors and unsupported nested dialects. Approved regex/combinator schemas
and native tool parameter schemas are a host-vetted trust choice. Trusted
callbacks, validators and in-process schema CPU cannot be forcibly stopped by a
whole-run deadline.

Finite depth, expanded work, bytes, calls and visits are enforced. Tokens are a
reported-usage budget evaluated after invocation: one invocation can overshoot,
and missing usage preserves fail-closed behavior. Whole-run time includes human
waiting. Oversized returned data becomes a bounded failure receipt; it is never
truncated into an accepted artifact. Schema-evaluation failures block without a
model correction retry. Normal invalid model JSON retains bounded correction
attempts.

The host chooses limits through `WorkflowPolicy` fields such as `max_steps`,
`max_proposal_bytes`, `max_json_depth`, `max_calls`, `max_tokens` and `max_run_s`.
See the versioned [default bounds and admission profile](superpowers/specs/2026-10-09-workflow-mvp-design.md#bounded-snapshots-and-admission-profile)
for the complete defaults. Missing graph limits inherit the policy; lower
requested limits are retained, and requests above the host caps fail admission.
Clients cannot change the host's policy by adding fields to the JSON envelope.

Admission raises `WorkflowAdmissionError`, with safe `code` and `location`
attributes. Services should project logical summaries and safe errors rather
than serialize workflow bindings, private configuration or raw checkpoints.
Consumer authentication and request-specific policy selection remain host duties.
Known native checks identify logical fields such as
`$.definition.steps.find.agent`; arbitrary property names become `*`, and numeric
list indices may appear. Locations are bounded at 256 characters and never derive
from parser messages, private paths or failed reference values. Existing error
codes and the single-failure behavior remain compatible.

## Preparing inputs and serving a human pause

Call `workflow.prepare_inputs(inputs)` for a native admitted workflow before the
application reserves a run. It returns owned, finite JSON bounded by
`max_run_input_bytes`, `max_json_depth` and `max_json_nodes`. Preparation readmits
the workflow without model calls, validators, storage, filesystem resolution or
CLI discovery. Mutating the original inputs cannot change the prepared value.
`harness.run(inputs=prepared_inputs)` repeats execution admission and input bounds.
Trusted YAML workflows retain their existing `run` input behavior.

Use `harness.interaction()` for the public waiting view. It reads `status()` once,
verifies the checkpoint and receipts, and returns an immutable `PendingInteraction`
or `None` for any nonwaiting state. `status()` remains the full operator view.
The projection includes the run ID, committed revision, pause step ID, question,
actual choice names and deadline. It excludes private inputs, bindings, evidence
and history. Outputs and schema bodies are omitted by default.

```python
prepared_inputs = workflow.prepare_inputs({"query": "sample"})
# Reserve the application run only after preparation succeeds.
harness.run(inputs=prepared_inputs)
interaction = harness.interaction(
    review_outputs=("find",), include_response_schema=True,
)
if interaction is not None:
    public_view = interaction.to_dict()
    state = harness.resume(choice="accept", response={"entity_id": "sample-1"},
                           expected_revision=interaction.revision)
```

The host authorizes access and selects which existing agent **step IDs** to expose
through `review_outputs`; unknown, nonagent or unavailable outputs are rejected.
ALWAYS select review content explicitly for the authorized human. NEVER interpret
the projection or its digest as authentication or an execution grant.
`include_response_schema=True` is a separate host disclosure choice. The schema
digest uses the existing Harness recipe: SHA-256 of UTF-8
`json.dumps(schema, sort_keys=True, allow_nan=False)` with its default separators
and ASCII escaping. It is present for typed pauses even when the body is omitted.

`to_dict()` uses camelCase keys: `version=1`, `runId`, `revision`, `stepId`,
`question`, `choices`, `deadline`, and optional `responseSchemaDigest`,
`responseSchema`, `reviewOutputs`. Scalar properties use snake_case; `choices`
is a tuple. Nested properties and every `to_dict()` result are independently owned.
`maximum_bytes` defaults to 262144, capped by the storage ceiling of 8388608 and
native `max_state_bytes`. Native depth/node bounds also apply to the final view.
Oversized views raise `WorkflowAdmissionError` with `limit_exceeded`; no question,
choice, schema or selected output is truncated.

Handle `HumanResponseError` as a `ValueError` with a stable `code` and at most five
structural `{code, location}` issues. `to_dict()` returns only those safe fields.
Codes are `expected_revision_required`, `invalid_choice`,
`response_requires_choice`, `response_not_allowed`, `response_limit`,
`response_schema_invalid`, `response_validation_failed`, `no_pending_choice` and
`completed_run`. Raw values, schema prose, product-validator messages and callback
exceptions never appear in that public error. `RevisionConflict` remains separate;
refresh the interaction before retrying a stale decision. Missing required
revisions, invalid choices and invalid responses do not commit human decisions.
When accounting is newly enabled or a recorder scope is attached, migration is
validated early and staged until human response admission succeeds. A rejected
response preserves the checkpoint bytes and revision even during that upgrade;
plain `resume()` continues to persist accounting migration normally.
The view performs no validator dry run: actual response admission evaluates the
schema and invokes each registered product validator once. Schema evaluator
failure still blocks with `schema_error`; an expired deadline takes precedence.

## Optional monitoring

Pass `observer=callback` to `Harness` for version-1, bounded monitoring records.
Harness emits `run_started`, `transition_committed`, `waiting_committed`,
`recovery_committed`, `blocked_committed` and `run_completed` after successful
store commits, including the actual committed revision and state outcome. When a
save falls back to `blocked/state_limit`, monitoring reports that blocked state.
Reading `harness.status()` inside the observer sees the committed revision.

Each public run/resume execution owns a fresh opaque scope and sequence. The same
observer receives Runtime observations correlated with the persisted invocation
attempt ID. Configured observation requires Runtime's `observer_v1` capability;
an incompatible adapter fails before execution. Observations exclude prompts,
inputs, outputs, private history, filesystem paths and exception messages.
Unsupported checkpoint reasons become the fixed `unknown` marker.

ALWAYS keep the callback fast and cooperative: delivery is synchronous and best
effort, and ordinary callback exceptions are isolated. NEVER use observations as
durable evidence, authorization or an outbox. `KeyboardInterrupt` and other
process-control exceptions propagate. The existing `on_event` callback remains a
critical, propagating hook, and Runtime receipt capture still uses that hook.

## Host Runtime controls

`WorkflowPolicy` accepts `max_provider_requests_per_invocation` and
`max_tool_calls_per_invocation`. Each is an exact nonnegative integer or `None`;
zero permits no dispatch of that unit. These are host controls. `describe()`
includes enabled controls in `limits` with `limitUnits` set to `perInvocation`.
The client proposal's graph `limits` cannot set either control. `max_calls`
continues to count Harness invocations. Omitted and explicit `None` controls
retain the historic workflow fingerprints and descriptors.

Before each native invocation Harness passes the remaining workflow reported
token allowance and remaining persisted run time to Runtime, alongside the host
provider/tool caps. Runtime counts actual outgoing provider requests and tool
dispatch attempts. A final response exactly at the token allowance may succeed;
unknown or over-cap terminal usage blocks further work. The completed receipt
and invocation ledger retain incurred/unknown usage even on failure.

Native adapters must advertise `invocation_budgets_v1` and `tool_context_v1`;
journal bindings additionally require `tool_journal_v1`. Admission checks these
before creating run state or calling the model. Ordinary trusted adapters keep
their existing call keywords when these native controls are disabled.

Contextual tools receive a dedicated `InvocationScope`, with the persisted
attempt ID as `invocation_id`, the run/step IDs, and an optional host namespace.
Configure operation bindings through the host:

```python
bindings = WorkflowBindings(config=config, custom_tools=tools,
    operation_namespace='owned-business-domain-v1', tool_journal=journal)
```

Journaled tools require both bindings. Harness reads Runtime's static journal
descriptor, rejecting property-backed declarations without evaluating them, and
seals the opaque identity, contract version and namespace in workflow/bundle
material. Fresh registrations with the same declarations reconstruct the same
identity. Status, resume and dispatch recheck bindings. Host ledger objects stay
private; checkpoint v2 and receipt v1 contain no operation binding extensions.

ALWAYS make the journal's declared identity refer to the same durable ledger
across replicas and deployments. NEVER derive a business idempotency key from a
Harness attempt ID, provider call ID or argument hash. Key resolution and
reconciliation belong to the trusted tool and its consuming application.

ALWAYS preserve an uncertain effect for explicit host resolution. NEVER use
`retry_interrupted=True`, a graph retry or a monitoring event to reconcile it.
Runtime uncertainty failures produce terminal invocation failure receipts;
Harness does not implement a business journal or automatic model retry.

## Snapshot-testing fingerprints

`workflow.fingerprint` seals the whole Runtime config, including every profile
`base_url`. A test suite that serves a stub endpoint on an ephemeral loopback
port therefore gets a new fingerprint on every run. Use the test-only helpers in
`prosaic_harness.testing` for snapshots instead of patching Harness internals:

```python
from prosaic_harness.testing import stable_fingerprint, stable_identity

def test_workflow_seal_snapshot(stub_endpoint, snapshot):
    workflow = make_factory(base_url=f'http://127.0.0.1:{stub_endpoint.port}/v1').build(graph)
    assert stable_fingerprint(workflow) == snapshot   # Same on every run.
    assert workflow.fingerprint != snapshot           # The real seal still names the port.
```

`stable_identity(config)` returns `runtime_identity(config)` with the explicit
port of every loopback `base_url` (`localhost`, `127.0.0.0/8`, `[::1]`) set to
`0`. Scheme, host spelling, path and every non-loopback URL are unchanged, so
those differences still change the stable fingerprint. Letter case is kept too:
`HTTP://LOCALHOST:50123/v1` becomes `HTTP://LOCALHOST:0/v1`, which differs from
`http://localhost:0/v1`.

These forms are left verbatim, port included, so a fixture that uses one still
gets a different stable fingerprint on every run:

- URLs with userinfo, such as `http://u:p@127.0.0.1:8080/` (Runtime also rejects
  credentials in `base_url`).
- `localhost.` with a trailing dot.
- `0.0.0.0`.
- IPv4-mapped `[::ffff:127.0.0.1]` and scoped IPv6 such as `[::1%lo0]`.
- Short IPv4 forms such as `127.1`.
- URLs without a port; an implicit port never equals an explicit one.
- Malformed ports, such as `:99999` or `:port`.
- URLs that `urlsplit` does not round-trip exactly: surrounding whitespace,
  embedded tabs or newlines, an empty `?` or `#`.

`stable_fingerprint(workflow)` first checks that the workflow's sealed material
still reproduces `workflow.fingerprint`, then digests that same material with
`stable_identity`. When no profile uses a loopback port the two fingerprints
are equal.

ALWAYS treat stable fingerprints as test snapshots only. NEVER compare them with
production seals, persist them as workflow identity or use them for admission;
the engine does not import `prosaic_harness.testing`. Production sealing is
unchanged, and a real endpoint change still changes `workflow.fingerprint`. Native bundle
identities (`WorkflowBundle.identity`) also include the Runtime config and are
not normalised by these helpers.

## Offline installed-wheel check

Use the exact candidate checkout for the smoke script and a fresh environment
with the manifest-selected b3 candidate wheelhouse. Runtime 0.8 and final
five-wheel qualification must complete before publication:

```sh
git clone https://github.com/B3Cognition/prosaic-harness.git
cd prosaic-harness
git checkout <exact-candidate-commit>
python3 -m venv .wheel-check
.wheel-check/bin/python -m pip install --find-links /absolute/path/to/curated-wheelhouse \
  b3-prosaic-harness==0.7.0
.wheel-check/bin/python -I scripts/workflow_factory_smoke.py
```

[The smoke script](../scripts/workflow_factory_smoke.py) checks installed module
ownership by the b3 distributions, absence of legacy packages and public
prerequisite APIs, clears Node/Prosaic executables from PATH,
and uses a disposable loopback endpoint with synthetic responses. It exercises
the native tool, confirmation schema/validator, read-only status, fresh-factory
reconstruction and resume, unchanged receipt identity and one completed Harness
invocation. No live model service is contacted.

## Versioned Runtime adapters (Harness 0.8.1 / Runtime 0.9.1)

For a host that projects graph arguments into a structured model protocol, bind
an explicit `prosaic_runtime.RuntimeAdapter` through
`WorkflowBindings(..., runtime_adapter=adapter)`. The adapter must wrap an
unmodified concrete Runtime whose configuration and actual tool descriptors match
workflow admission. `Harness(workflow, run_dir=...)` selects that declared adapter;
an explicit `runtime=` must match its descriptor. A workflow without this
binding cannot accept an adapter implicitly.

The adapter's contract version, host version and attempt limit participate in
workflow identity. Changing them invalidates the old workflow fingerprint.
Core Runtime grants, invocation limits, event/observer scope and cancellation
remain enforced across projected attempts. Host argument/result transformations
are trusted cooperative callbacks; adapter versioning is a host obligation,
not cryptographic attestation of callback code. Adapter callbacks are not
serialized into portable host bundles; such bundle export fails explicitly.
Reconstruct them through the same current host registrations instead.

The public adapter is described in Runtime's `docs/runtime-adapters.md`. Use
Harness 0.8.1 or later with Runtime 0.9.1 or later from the public package index. This adds no conversation
state, accounting configuration or database dependency.
