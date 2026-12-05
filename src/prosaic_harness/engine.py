"""A deterministic controller around one-agent invocations and validated results."""
from prosaic_runtime.lifecycle import ExecutionLifecycle, tracked
from .context_packs.workflow_execution import retained_workflow_view
from dataclasses import asdict, replace
from copy import deepcopy
from contextlib import contextmanager
import json
from pathlib import Path
import uuid
import time
import threading
import math
from tempfile import TemporaryDirectory

from prosaic_runtime import ProsaicRuntime, RunPolicy
from .file_store import FileRunStore
from .run_store import (LeaseLost, StoreError, StoreBusy, StoreCorrupt, RevisionConflict,
                        validate_id, validate_revision)
from .workflow import digest
from .contracts import seal, validate_state, validate_receipt, output_json
from .tool_contracts import has_packs
from .validation import Validator, CheckContext
from .admission_data import snapshot_json, parse_bounded_json
from .errors import WorkflowAdmissionError, HumanResponseError, response_schema_issues
from .interaction import project_interaction
from .schema_validation import evaluate_schema, SchemaEvaluationError
from .factory import admit_workflow, _config_from_json
from .observations import CommittedObserver
from .workflow_rules import (compiled as compiled_rules, facts as rule_facts, maximum_proof,
    result_with_proof, dependency_bindings)
from .terminal import effective_tools, validate_candidate, failure_evidence, accounting_evidence

_TERMINAL_HEADROOM = 4096
_TERMINAL_NODES = 16


class Harness:
    capabilities = frozenset({'workflow_rules_v1','context_packs_v1','sub_agents_v1'})

    def __init__(self, workflow, run_dir=None, *, store=None, run_id=None, runtime=None, on_event=None, observer=None, validators=None, cancelled=None, clock=time.time, context=None, accounting=None, lifecycle=None,
                 context_policy=None,token_counters=None):
        self.workflow = workflow
        self.context_policy,self.token_counters=context_policy,token_counters
        admission = admit_workflow(workflow)
        self._admission = admission
        self._last_saved_state = None
        self._cwd = None
        if (run_dir is None) == (store is None) or (run_dir is not None and run_id is not None):
            raise ValueError('supply either run_dir or store with run_id')
        self._legacy_file_mode = run_dir is not None
        self.directory = Path(run_dir).absolute() if self._legacy_file_mode else None
        self.file = self.directory / 'run.json' if self.directory is not None else None
        self.store = FileRunStore.for_run_dir(self.directory) if self._legacy_file_mode else store
        self._storage_run_id = 'legacy' if self._legacy_file_mode else validate_id(run_id)
        self._lease = None
        self._revision = None
        self._ownership_failure = None
        self._execution_lock = threading.Lock()
        self.runtime = runtime or (admission.runtime_adapter if admission else None) or (ProsaicRuntime(_config_from_json(admission.config_json), custom_tools=admission.tools, lifecycle=lifecycle, **workflow._rule_bindings.runtime_options()) if admission else
                                   ProsaicRuntime(workflow.config, custom_tools=workflow.custom_tools, lifecycle=lifecycle, **workflow._rule_bindings.runtime_options())
                                   if workflow.custom_tools else ProsaicRuntime(workflow.config, lifecycle=lifecycle, **workflow._rule_bindings.runtime_options()))
        self.lifecycle = lifecycle if lifecycle is not None else getattr(self.runtime, 'lifecycle', None)
        if self.lifecycle is None:
            self.lifecycle = ExecutionLifecycle()
        if not isinstance(self.lifecycle, ExecutionLifecycle):
            raise TypeError('lifecycle must be an ExecutionLifecycle')
        if (getattr(self.runtime, 'lifecycle', self.lifecycle) is not self.lifecycle):
            raise ValueError('Harness and Runtime must share one lifecycle')
        self.context = context
        self.accounting = accounting
        if getattr(workflow, '_sub_agents', None) is not None:
            scope = workflow._sub_agents.pack_bindings.scope
            if (context is None or accounting is None or self.store.namespace != scope.namespace or
                    (context.application_id, context.tenant_id, context.actor_id, context.billing_account_id)
                    != (scope.application, scope.tenant, scope.actor, scope.billing_account)):
                raise ValueError('delegation requires trusted workflow accounting')
        self._accounting_enabled = (context is not None or accounting is not None
                                    or getattr(self.runtime, 'accounting', None) is not None
                                    or getattr(self.runtime, 'context_defaults', None) is not None)
        if self._accounting_enabled and 'accounting_v1' not in getattr(self.runtime, 'capabilities', ()):
            raise ValueError('accounting/context needs a Prosaic Runtime with accounting_v1 support')
        self.on_event = on_event
        self._observations = CommittedObserver(observer)
        self.validators = dict(admission.validators if admission and validators is None else validators or {})
        self.cancelled = cancelled or (lambda: False)
        self.clock = clock
        needed = {v for step in workflow.definition['steps'].values() for v in step.get('validators', [])}
        if any(name not in self.validators or not isinstance(self.validators[name], Validator) for name in needed):
            raise ValueError('missing trusted validators; supply validators= or --checks')
        self.validator_versions = {name: self.validators[name].version for name in sorted(needed)}
        self._validator_versions_json = json.dumps(self.validator_versions, sort_keys=True)
        if any(step.get('require_reads') for step in workflow.definition['steps'].values()) and 'read_receipts_v1' not in getattr(self.runtime, 'capabilities', ()):
            raise ValueError('require_reads needs a Prosaic Runtime with read_receipts_v1 support')
        if workflow.acquisitions and 'acquisition_v1' not in getattr(self.runtime, 'capabilities', ()):
            raise ValueError('acquisition needs a Prosaic Runtime with acquisition_v1 support')
        if any('initial_tool' in step for step in workflow.definition['steps'].values()):
            if not {'initial_tool_v1','initial_tool_enforcement_v1'} <= set(getattr(self.runtime,'capabilities',())):
                raise ValueError('initial_tool needs Runtime first-tool enforcement')
        if any(step.get('kind') == 'tool' for step in workflow.definition['steps'].values()):
            if ('direct_tool_v1' not in getattr(self.runtime, 'capabilities', ())
                    or not callable(getattr(self.runtime, 'run_tool', None))):
                raise ValueError('tool steps need Runtime direct_tool_v1 support')
        self._check_custom_tools()
        self._admit()
        from .context_packs.bindings import validate_workflow
        self._pack_nodes=validate_workflow(workflow)
        from .context_packs.workflow_execution import assembly_material
        self._pack_assembly_material=assembly_material(self)
        if self._pack_assembly_material is not None and not self._pack_nodes:
            raise ValueError('workflow context assembly requires context packs')
        if self._pack_nodes:
            required={'conversation_turn_v1','frozen_turn_inputs_v1','guard_input_views_v1'}
            if not required<=getattr(self.runtime,'capabilities',frozenset()):
                raise ValueError('context packs require the supported profiled Runtime')
            if self.context_policy is not None and 'context_input_variants_v1' not in self.runtime.capabilities:
                raise ValueError('workflow pack fitting requires variant preparation support')

    def _admit(self):
        if hasattr(self,'_pack_assembly_material'):
            from .context_packs.workflow_execution import assembly_material
            if assembly_material(self)!=self._pack_assembly_material:
                raise WorkflowAdmissionError('binding_mismatch')
        if self._observations.observer is not None and 'observer_v1' not in getattr(self.runtime, 'capabilities', ()):
            raise ValueError('observer needs a Prosaic Runtime with observer_v1 support')
        if self._admission is None:
            self._check_custom_tools()  # Preserve released trusted-adapter diagnostics.
        admission = admit_workflow(self.workflow, runtime=self.runtime, validators=self.validators)
        if admission is not self._admission:
            raise WorkflowAdmissionError('identity_mismatch')
        needed = {name for step in self.workflow.definition['steps'].values() for name in step.get('validators', [])}
        if any(not isinstance(self.validators.get(name), Validator) for name in needed):
            raise WorkflowAdmissionError('binding_mismatch')
        actual = {name: self.validators[name].version for name in sorted(needed)}
        if (json.dumps(actual, sort_keys=True) != self._validator_versions_json
                or actual != self.validator_versions):
            raise WorkflowAdmissionError('binding_mismatch')

    def _snapshot(self, value, maximum):
        policy = self._admission.policy
        return snapshot_json(value, maximum_bytes=maximum,
                             maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes)

    def _bounded_document(self, value, maximum, *, reserve=0, reserve_nodes=0):
        from .context_packs.workflow_records import storage_policy
        policy = storage_policy(self.workflow)
        if policy.max_json_nodes <= reserve_nodes:
            raise WorkflowAdmissionError('limit_exceeded')
        if type(value) is dict and (value.get('recordType')=='workflow' and value.get('version') in (3,4,5) or
                value.get('recordType')=='workflowReceipt' and value.get('version') in (2,3,4)):
            from .session_codec import encode,decode
            try:
                return decode(encode(value,maximum=maximum-reserve,depth=policy.max_json_depth,
                    nodes=policy.max_json_nodes-reserve_nodes))
            except (ValueError,TypeError,UnicodeError):
                raise WorkflowAdmissionError('limit_exceeded') from None
        owned = snapshot_json(value, maximum_bytes=maximum, maximum_depth=policy.max_json_depth,
                              maximum_nodes=policy.max_json_nodes - reserve_nodes)
        # Match FileRunStore's exact legacy on-disk encoder. SQL adapters use a
        # smaller encoding; this conservative bound works for both contracts.
        if len(json.dumps(owned, indent=2, allow_nan=False).encode()) > maximum - reserve:
            raise WorkflowAdmissionError('limit_exceeded')
        return owned

    def _schema_profile(self, *, human=False):
        return self._admission.policy.schema_profile(human=human) if self._admission else None

    def _schema_feedback(self, step):
        # Omitted options keep the historic call (and opaque bytes) unchanged.
        if step.get('kind') != 'agent' or 'schema_feedback' not in step:
            return {}
        from .graph_admission import SCHEMA_FEEDBACK
        value = step['schema_feedback']
        # Admission guarantees a known value; anything else is a broken invariant.
        if type(value) is not str or value not in SCHEMA_FEEDBACK:
            raise ValueError(f'unsupported schema_feedback value: {value!r:.80}')
        return {'paths': SCHEMA_FEEDBACK[value]}

    def _output(self, text):
        if not self._admission:
            return output_json(text)
        import re
        policy = self._admission.policy
        if type(text) is not str or len(text.encode()) > policy.max_output_bytes:
            raise WorkflowAdmissionError('limit_exceeded')
        text = text.strip()
        match = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', text, re.S)
        return parse_bounded_json(match[1] if match else text, maximum_bytes=policy.max_output_bytes,
                                  maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes)

    def _accounting_scope(self):
        recorder = self.accounting if self.accounting is not None else getattr(self.runtime, 'accounting', None)
        if recorder is None:
            return None
        from prosaic_runtime.accounting import identifier
        return {name: identifier(getattr(recorder, name)) for name in ('namespace', 'environment')}

    def _resolved_accounting_context(self, run_id):
        from dataclasses import replace
        from prosaic_runtime.accounting import resolve_context
        recorder = self.accounting if self.accounting is not None else getattr(self.runtime, 'accounting', None)
        defaults = getattr(recorder, 'defaults', None) or getattr(self.runtime, 'context_defaults', None)
        context = resolve_context(self.context, defaults)
        if context.run_id is not None and context.run_id != run_id:
            raise ValueError('accounting context run_id conflicts with run identity')
        return replace(context, run_id=run_id)

    def _resume_accounting(self, state, *, persist=True):
        """Validate accounting identity, optionally staging migration until admission."""
        if 'accounting_context' not in state and not self._accounting_enabled:
            return False
        scope = self._accounting_scope()
        if 'accounting_scope' in state and scope is not None and scope != state['accounting_scope']:
            raise ValueError('accounting scope conflicts with saved scope')
        from prosaic_runtime.accounting import ATTRIBUTION, ResolvedContext
        changed = False
        if 'accounting_context' not in state:
            if not self._accounting_enabled:
                return False
            state['accounting_context'] = self._resolved_accounting_context(state['run_id']).to_dict()
            state['accounting_migration'] = {'source': 'legacy_checkpoint', 'time': self.clock()}
            if scope is not None:
                state['accounting_scope'] = scope
            changed = True
        else:
            saved = ResolvedContext.from_dict(state['accounting_context'])
            if self.context is not None:
                for name in (*ATTRIBUTION, 'actor_id', 'project_id', 'run_id', 'request_id'):
                    provided = getattr(self.context, name)
                    if provided is not None and provided != getattr(saved, name):
                        raise ValueError('supplied accounting context conflicts with saved context')
            if scope is not None and 'accounting_scope' not in state:
                state['accounting_scope'] = scope
                changed = True
        if changed and persist:
            self._save(state)
        return changed

    def _invocation_accounting(self, state, attempt_id, step):
        if 'accounting_context' not in state:
            return {}
        scope = self._accounting_scope()
        if 'accounting_scope' in state and scope != state['accounting_scope']:
            raise ValueError('saved accounting scope requires its configured recorder')
        if 'accounting_v1' not in getattr(self.runtime, 'capabilities', ()):
            raise ValueError('saved accounting context needs accounting_v1 support')
        from prosaic_runtime.accounting import ResolvedContext
        child = ResolvedContext.from_dict(state['accounting_context']).child(
            invocation_id=attempt_id, run_id=state['run_id'], step_id=step)
        options = {'context': child}
        if self.accounting is not None:
            options['accounting'] = self.accounting
        return options

    def _check_custom_tools(self):
        expected = self.workflow.tool_descriptors
        sandbox = getattr(self.workflow.config, 'cli_sandbox', None)
        if (getattr(sandbox, 'mode', 'off') == 'required' and
                self.workflow.config.tool_directories and expected):
            if 'cli_sandbox_v1' not in getattr(self.runtime, 'capabilities', ()):
                raise ValueError('required CLI sandbox needs cli_sandbox_v1 support')
            if getattr(getattr(self.runtime, 'config', None), 'cli_sandbox', None) != sandbox:
                raise ValueError('required CLI sandbox adapter policy does not match workflow')
        if expected:
            if 'custom_tools_v1' not in getattr(self.runtime, 'capabilities', ()):
                raise ValueError('custom tools require custom_tools_v1 support')
            actual = getattr(self.runtime, 'tool_descriptors', {})
            if any(actual.get(name) != descriptor for name, descriptor in expected.items()):
                raise ValueError('custom tool adapter descriptors do not match workflow')

    def _save(self, state):
        self._check_ownership()
        from .context_packs.workflow_records import storage_policy
        bounded=self._admission is not None or has_packs(state)
        caps=storage_policy(self.workflow)
        if bounded:
            try:
                self._bounded_document(state, caps.max_state_bytes,
                                       reserve=0 if state['status'] == 'blocked' else _TERMINAL_HEADROOM,
                                       reserve_nodes=0 if state['status'] == 'blocked' else _TERMINAL_NODES)
            except WorkflowAdmissionError:
                if self._last_saved_state is None:
                    raise WorkflowAdmissionError('limit_exceeded') from None
                previous = deepcopy(self._last_saved_state)
                # Receipt completion is durable, even when its proposed output
                # cannot fit. Retain the ledger/accounting instead of retrying.
                if (previous['pending'] is not None and state['pending'] is None
                        and state['invocations'][-1]['status'] == 'complete'):
                    previous['invocations'][-1] = deepcopy(state['invocations'][-1])
                    if has_packs(state):
                        aid=state['invocations'][-1]['id']
                        previous['contextPacks']['attempts'][aid]=deepcopy(state['contextPacks']['attempts'][aid])
                    previous['pending'] = None
                previous.update(status='blocked', reason='state_limit')
                previous['history'].append({'event': 'blocked', 'step': previous['current'],
                    'sequence': len(previous['history']) + 1, 'time': self.clock(), 'reason': 'state_limit'})
                state.clear()
                state.update(previous)
                self._bounded_document(state, caps.max_state_bytes)
        state.update(seal(state))
        if bounded:
            self._bounded_document(state, caps.max_state_bytes)
        created = self._revision is None
        if created:
            self._revision = self.store.create_run(self._storage_run_id, state, self._lease)
        else:
            self._revision = self.store.save_run(self._storage_run_id, state, self._revision, self._lease)
        if bounded:
            self._last_saved_state = deepcopy(state)
        if self._observations.observer is not None:
            self._observations.emit_committed(state, self._revision,
                                              recovery=self._observations.recovering, started=created)

    @contextmanager
    def _execution(self):
        if not self._execution_lock.acquire(blocking=False):
            raise StoreBusy('do not share a Harness instance between executions')
        context = None
        workspace = None
        try:
            self._admit()
            if self._admission:
                workspace = TemporaryDirectory(prefix='prosaic-workflow-')
                self._cwd = Path(workspace.name)
            else:
                self._cwd = self.workflow.path.parent
            self.store.check_ready()
            from .parallel_tools import parallel_material
            from .sub_agents import workflow_binding
            if workflow_binding(self.workflow) and 'sub_agents_v1' not in getattr(self.store, 'capabilities', ()):
                raise ValueError('delegation storage capability missing')
            if parallel_material(self.workflow,self.runtime) and 'parallel_tool_calls_v1' not in getattr(self.store,'capabilities',()):raise ValueError('parallel tool storage capability missing')
            if getattr(self.workflow,'_tool_contracts',None) is not None and 'tool_contracts_v1' not in getattr(self.store,'capabilities',()):
                from .run_store import StoreIncompatible
                raise StoreIncompatible('initialize tool contract storage explicitly')
            if self._pack_nodes and 'context_packs_v1' not in getattr(self.store,'capabilities',frozenset()):
                from .run_store import StoreIncompatible
                raise StoreIncompatible('initialize or migrate context pack storage explicitly')
            context = self.store.lease(self._storage_run_id)
            self._lease = context.__enter__()
            self._ownership_failure = None
            self._revision = None
            try:
                yield
            except BaseException as exc:
                try:
                    context.__exit__(type(exc), exc, exc.__traceback__)
                except Exception:
                    exc.add_note('storage session cleanup failed; reconcile before retrying')
                raise
            else:
                context.__exit__(None, None, None)
        finally:
            try:
                if workspace is not None:
                    workspace.cleanup()
            finally:
                self._cwd = None
                self._lease = None
                self._execution_lock.release()

    def _check_ownership(self):
        if self._ownership_failure is not None:
            raise self._ownership_failure
        if self._lease is None:
            raise LeaseLost('no active execution session')
        self._lease.check_valid()

    def _runtime_cancelled(self, state):
        try:
            self._check_ownership()
        except StoreError as exc:
            self._ownership_failure = exc
            return True
        return bool(self._resource_reason(state))

    @retained_workflow_view
    def status(self):
        self._admit()
        snapshot = self.store.load_run(self._storage_run_id)
        if self._admission:
            self._bounded_document(snapshot.state, self._admission.policy.max_state_bytes)
        validate_state(snapshot.state, self.workflow)
        self._validate_address(snapshot.state)
        self._evidence_unchanged(snapshot.state)
        if snapshot.state['validators'] != self.validator_versions:
            raise WorkflowAdmissionError('binding_mismatch')
        self._verify_ledger(snapshot.state)
        return snapshot

    def recovery_evidence(self, *, maximum_bytes=8_388_608):
        """Private host restoration evidence; reads only, never adopts or dispatches.

        Receipts are ordered by the saved invocation ledger, including a saved
        pending receipt. Hosts must reconstruct their own state without repeating
        side effects, and authorize callers before exposing any derived view.
        """
        if type(maximum_bytes) is not int or not 1<=maximum_bytes<=67_108_864:
            raise ValueError('invalid recovery evidence bound')
        snapshot=self.status()
        document={'version':1,'runId':snapshot.state['run_id'],'revision':snapshot.revision,
            'checkpoint':snapshot.state,'receipts':[],'recoveryStatus':'ready'}
        snapshot_json(document,maximum_bytes=maximum_bytes)
        for invocation in snapshot.state['invocations']:
            if invocation['status']=='abandoned': continue
            receipt=self.store.load_receipt(self._storage_run_id,invocation['id'])
            if receipt is not None:
                if self._admission: self._bounded_document(receipt,self._admission.policy.max_receipt_bytes)
                validate_receipt(receipt,snapshot.state,invocation,self.workflow)
                document['receipts'].append(receipt)
            if snapshot.state['pending'] is not None and snapshot.state['pending']['id']==invocation['id']:
                document['recoveryStatus']='receiptAvailable' if receipt is not None else 'needsResolution'
            snapshot_json(document,maximum_bytes=maximum_bytes)
        return snapshot_json(document,maximum_bytes=maximum_bytes)

    def interaction(self, *, review_outputs=(), include_response_schema=False, maximum_bytes=262_144):
        """Return a bounded public view from one verified, read-only snapshot."""
        snapshot = self.status()
        return project_interaction(self.workflow, snapshot, review_outputs=review_outputs,
                                   include_response_schema=include_response_schema,
                                   maximum_bytes=maximum_bytes,
                                   policy=self._admission.policy if self._admission else None)

    def _validate_address(self, state):
        if not self._legacy_file_mode and state['run_id'] != self._storage_run_id:
            raise StoreCorrupt('checkpoint identity does not match its storage address')

    def _check_expected_revision(self, expected_revision, *, human_action):
        if human_action and not self._legacy_file_mode and expected_revision is None:
            raise HumanResponseError('expected_revision_required')
        if expected_revision is not None:
            validate_revision(expected_revision)
            if expected_revision != self._revision:
                raise RevisionConflict('checkpoint changed; refresh status')

    def _event(self, state, event_type, **data):
        event = {'event': event_type, 'step': state['current'], 'sequence': len(state['history']) + 1, 'time': self.clock(), **data}
        state['history'].append(event)
        if self.on_event:
            self.on_event(deepcopy(event) if self._admission else event)

    def _block(self, state, reason):
        if has_packs(state) and reason=='gate_input_missing':
            from .context_packs.feedback import safe_feedback
            state['feedback']=safe_feedback('gateInputInvalid',None,1,{}).to_dict()
        state.update(status='blocked', reason=reason)
        self._event(state, 'blocked', reason=reason)
        self._save(state)
        return state

    @tracked
    @retained_workflow_view
    def run(self, inputs):
        self._admit()
        self._check_custom_tools()
        if self._admission:
            inputs = self.workflow.prepare_inputs(inputs)
        else:
            digest(inputs)  # JSON-serializable and finite before creating a run.
        with self._execution():
            now = self.clock()
            state = {'version': 2, 'run_id': uuid.uuid4().hex if self._legacy_file_mode else self._storage_run_id, 'fingerprint': self.workflow.fingerprint,
                     'validators': self.validator_versions, 'inputs': inputs,
                     'status': 'running', 'reason': None, 'current': self.workflow.definition['start'],
                     'calls': 0, 'visits': {}, 'outputs': {}, 'history': [], 'pending': None,
                     'entered': False, 'attempt': 0, 'feedback': None, 'bindings': {}, 'invocations': [],
                     'evidence': self.workflow.snapshot(), 'started_at': now,
                     'deadline': now + self.workflow.definition['limits']['max_run_s'] if 'max_run_s' in self.workflow.definition['limits'] else None}
            if self._accounting_enabled:
                state['accounting_context'] = self._resolved_accounting_context(state['run_id']).to_dict()
                scope = self._accounting_scope()
                if scope is not None:
                    state['accounting_scope'] = scope
            if self._observations.observer is not None:
                self._observations.begin(state['run_id'])
            if self._pack_nodes:
                from .context_packs.workflow_records import upgrade_pack_workflow
                state=upgrade_pack_workflow(seal(state),self.workflow,assembly_bindings=self._pack_assembly_material)
            if getattr(self.workflow,'_tool_contracts',None) is not None:
                from .tool_contracts import upgrade_workflow
                state=upgrade_workflow(state,self.workflow)
            self._save(state)
            return self._drive(state)

    @tracked
    @retained_workflow_view
    def resume(self, *, choice=None, response=None, retry_interrupted=False, expected_revision=None, decision_id=None):
        if decision_id is not None:
            validate_id(decision_id)
            if choice is None or expected_revision is None:
                raise HumanResponseError('expected_revision_required')
        self._admit()
        self._check_custom_tools()
        with self._execution():
            snapshot = self.store.load_run(self._storage_run_id)
            state, self._revision = snapshot.state, snapshot.revision
            if self._admission or has_packs(state):
                from .context_packs.workflow_records import storage_policy
                self._bounded_document(state, storage_policy(self.workflow).max_state_bytes)
                self._last_saved_state = deepcopy(state)
            validate_state(state, self.workflow)
            self._validate_address(state)
            if state['fingerprint'] != self.workflow.fingerprint or state['validators'] != self.validator_versions:
                raise ValueError('workflow, prose, schema, or runtime configuration changed; start a new run')
            self._evidence_unchanged(state)
            self._verify_ledger(state)
            if decision_id is not None:
                for event in state['history']:
                    if event.get('decision_id') == decision_id:
                        if (event['choice'] != choice or event.get('response') != response
                                or event.get('decision_revision') != expected_revision):
                            raise RevisionConflict('decision identity changed')
                        self._resume_accounting(state, persist=False)
                        return state
            self._check_expected_revision(expected_revision, human_action=choice is not None or response is not None or retry_interrupted)
            if self._observations.observer is not None:
                self._observations.begin(state['run_id'])
            # Invalid human actions must not persist even an accounting upgrade.
            # Keep identity/conflict admission early, staging its owned state
            # changes until choice/schema/product validation has succeeded.
            human_action = choice is not None or response is not None
            if human_action and state['version'] == 6:
                from .sub_agents import workflow_granted
                if not workflow_granted(self, state, 'modelUse'):
                    raise HumanResponseError('evidenceUseDenied')
            accounting_changed = self._resume_accounting(state, persist=not human_action)
            if state['status'] in {'completed', 'rejected'}:
                if choice is not None or response is not None:
                    raise HumanResponseError('completed_run')
                return state
            if state['status'] == 'blocked' and state['reason'] != 'interrupted_call':
                if human_action and accounting_changed:
                    self._save(state)
                return state
            reason = self._resource_reason(state)
            if reason and state['pending'] is None:
                return self._block(state, reason)
            if state['status'] == 'waiting':
                step = self.workflow.definition['steps'][state['current']]
                if choice is None:
                    if response is not None:
                        raise HumanResponseError('response_requires_choice')
                    return state
                if type(choice) is not str or choice not in step['choices']:
                    raise HumanResponseError('invalid_choice')
                if 'response_schema' in step:
                    try:
                        response = (self._snapshot(response, self._admission.policy.max_human_response_bytes)
                                    if self._admission else output_json(json.dumps(response, allow_nan=False)))
                    except (ValueError, TypeError, UnicodeError, RecursionError):
                        raise HumanResponseError('response_limit') from None
                    try:
                        errors = evaluate_schema(self.workflow.schemas[state['current']], response,
                                                 profile=self._schema_profile(human=True))
                    except SchemaEvaluationError:
                        return self._block(state, self._resource_reason(state) or 'schema_error')
                    if errors:
                        raise HumanResponseError('response_schema_invalid', response_schema_issues(errors))
                    try:
                        error = self._checks(state, state['current'], {'choice': choice, 'response': response}, step.get('validators', []))
                    except StoreError:
                        raise
                    except ValueError as fault:
                        from .context_packs.codec import ContextPackError
                        if isinstance(fault,ContextPackError): raise
                        raise HumanResponseError('response_validation_failed') from None
                    if error:
                        raise HumanResponseError('response_validation_failed')
                elif response is not None:
                    raise HumanResponseError('response_not_allowed')
                if accounting_changed:
                    self._save(state)
                    if state['status'] == 'blocked':
                        return state
                self._event(state, 'human_decision', choice=choice,
                    **({'decision_id': decision_id, 'decision_revision': expected_revision} if decision_id is not None else {}),
                    **({'response': response} if 'response_schema' in step else {}))
                self._advance(state, step['choices'][choice])
                if state['status'] == 'blocked':
                    return state
            elif choice is not None or response is not None:
                raise HumanResponseError('no_pending_choice')
            pending = state['pending']
            if pending is not None:
                receipt = self.store.load_receipt(self._storage_run_id, pending['id'])
                if receipt is not None:
                    validate_receipt(receipt, state, pending, self.workflow)
                    with self._observations.recovery():
                        self._accept(state, receipt)
                elif (state.get('version') in (4,5,6) and state['toolContractV1']['attempts'][pending['id']] is not None
                        and not state['toolContractV1']['attempts'][pending['id']]['dispatched']):
                    from .tool_contract_execution import resume_prepared
                    resume_prepared(self,state)
                    if state['status']=='blocked': return state
                elif (has_packs(state) and state['contextPacks']['attempts'][pending['id']] is not None
                        and state['contextPacks']['attempts'][pending['id']]['stage']=='prepared'):
                    from .context_packs.workflow_execution import resume_prepared
                    work=state['contextPacks']['attempts'][pending['id']]['contextWork']
                    resume_prepared(self,state,fresh_attempt=bool(retry_interrupted and work and work['reservedActiveMicros']))
                    if state['status']=='blocked': return state
                elif (pending['id'] in state.get('subAgentsV1', {}).get('reservations', {})
                        or not retry_interrupted or self.workflow.definition['steps'][pending['step']]['kind'] == 'tool'):
                    return self._block(state, 'interrupted_call')
                elif has_packs(state) and state['contextPacks']['attempts'][pending['id']] is not None:
                    from .context_packs.workflow_execution import resume_prepared
                    resume_prepared(self,state,fresh_attempt=True)
                else:
                    self._event(state, 'interrupted_retry', abandoned=pending['id'])
                    state['pending'] = None
                    state['invocations'][-1]['status'] = 'abandoned'
                    state['attempt'] -= 1  # Unknown attempt remains in calls/history; retry needs another call slot.
                    self._save(state)
            if state['status'] == 'blocked' and state['reason'] != 'interrupted_call':
                return state
            state.update(status='running', reason=None)
            self._save(state)
            return self._drive(state)

    def _evidence_unchanged(self, state):
        self._admit()
        if self.workflow.current_fingerprint() != state['fingerprint']:
            raise ValueError('loaded workflow changed; start a new run')
        if self.workflow.snapshot() != state['evidence']:
            raise ValueError('declared evidence changed; start a new run')

    def _verify_ledger(self, state):
        from .sub_agents import workflow_receipt_usage
        for invocation in state['invocations']:
            if invocation['status'] == 'complete':
                receipt = self.store.load_receipt(self._storage_run_id, invocation['id'])
                if receipt is None:
                    raise StoreCorrupt('completed invocation is missing its receipt')
                if self._admission:
                    self._bounded_document(receipt, self._admission.policy.max_receipt_bytes)
                validate_receipt(receipt, state, invocation, self.workflow)
                if receipt['sha256'] != invocation['receipt_sha256'] or workflow_receipt_usage(receipt) != invocation['token_usage']:
                    raise ValueError('invocation ledger receipt mismatch')
                for name, binding in state['bindings'].items():
                    if binding['id'] == invocation['id']:
                        validate_candidate(self.workflow, receipt,
                            self._admission.policy if self._admission else None)
                        dependencies = dependency_bindings(self.workflow, name, receipt['arguments'])
                        if (name != invocation['step'] or self._output(receipt['result']['stdout']) != state['outputs'][name]
                                or binding['dependencies'] != dependencies):
                            raise ValueError('accepted output/binding differs from receipt')
                        if evaluate_schema(self.workflow.schemas[name], state['outputs'][name], profile=self._schema_profile()):
                            raise ValueError('accepted output failed schema validation')

    def _fresh(self, state, name, seen=None):
        seen = set() if seen is None else seen
        if name in seen or name not in state['bindings']:
            return False
        seen = seen | {name}
        return all(state['bindings'].get(ref, {}).get('id') == binding['id'] and self._fresh(state, ref, seen)
                   for ref, binding in state['bindings'][name]['dependencies'].items())

    def _resource_reason(self, state, *, before_call=False):
        if self.cancelled():
            return 'cancelled'
        if state['deadline'] is not None and self.clock() >= state['deadline']:
            return 'run_deadline'
        budget = self.workflow.definition['limits'].get('max_tokens')
        if budget is not None:
            from .sub_agents import workflow_usage
            usage = workflow_usage(state)
            if any(value is None for value in usage):
                return 'usage_unknown'
            total = sum(usage)
            if total > budget or (before_call and total >= budget):
                return 'token_limit'

    def _checks(self, state, name, output, names, *, terminal_completion=None):
        context = CheckContext(name, deepcopy(state['inputs']), deepcopy(state['outputs']),
                               deepcopy(state['evidence']), deepcopy(state['bindings']), self._human_responses(state))
        issues = []
        packed=has_packs(state)
        first_failed=None
        if packed:
            from .context_packs.projection import FrozenCheckContext
            if (name==state['current'] and state['invocations']
                    and state['invocations'][-1]['step']==name):
                frame=state['contextPacks']['attempts'].get(state['invocations'][-1]['id'])
                if frame is not None:
                    context=FrozenCheckContext.from_dict(frame['projection']['controllerValidationContext']).to_check_context()
            frozen_context=FrozenCheckContext.from_context(context)
            if names:
                from .context_packs.projection import validation_exposures
                from .context_packs.authorization import ContextUse,authorize_context_use
                bindings=self.workflow._context_packs
                exposures=validation_exposures(bindings,frozen_context.to_check_context())
                operation=state['invocations'][-1]['id'] if state['invocations'] else state['run_id']
                authorize_context_use(bindings,ContextUse('validation',scope=bindings.scope,operation_id=operation,
                    run_id=state['run_id'],exposures=exposures,deadline=time.monotonic()+self.workflow.definition['limits']['timeout_s'],
                    validation_input={'profile':'workflow-check-context-v1','digest':frozen_context.identity}))
        for validator in names:
            try:
                owned_context = (CheckContext(context.step, deepcopy(context.request),
                    deepcopy(context.artifacts), deepcopy(context.evidence), deepcopy(context.bindings),
                    deepcopy(context.human_responses), deepcopy(terminal_completion))
                    if terminal_completion is not None else frozen_context.to_check_context() if packed else context)
                result = self.validators[validator].check(deepcopy(output), owned_context)
                if not isinstance(result, list) or any(not isinstance(i, str) or not i for i in result):
                    raise ValueError('validators must return a list of nonempty issue strings')
            except StoreError:
                raise
            except Exception as exc:
                if packed:
                    self._private_check_diagnostics(state,[type(exc).__name__])
                    from .context_packs.feedback import safe_feedback
                    state['feedback']=safe_feedback('validatorFault',validator,1,self.workflow._feedback_catalog).to_dict()
                    raise ValueError('trusted validator fault') from None
                raise ValueError(f'trusted validator {validator} failed ({type(exc).__name__})') from exc
            if result and first_failed is None: first_failed=validator
            issues.extend(result[:8])
        if packed and issues:
            self._private_check_diagnostics(state,issues)
            from .context_packs.feedback import safe_feedback
            return safe_feedback('validationFailed',first_failed,min(len(issues),65536),self.workflow._feedback_catalog).to_dict()
        return '; '.join(issues)[:2048] or None

    def _private_check_diagnostics(self,state,issues):
        from .context_packs.feedback import private_diagnostics
        key=state['invocations'][-1]['id'] if state['invocations'] else state['current']
        state['contextPacks'].setdefault('diagnostics',{})[key]=private_diagnostics(issues)

    def _human_responses(self, state):
        return deepcopy({event['step']: {'choice': event['choice'], 'response': event['response']}
                         for event in state['history'] if event['event'] == 'human_decision' and 'response' in event})

    def _advance(self, state, target, *, feedback=None):
        self._event(state, 'transition', target=target)
        state.update(current=target, entered=False, attempt=0, feedback=feedback, status='running', reason=None)
        self._save(state)

    def _tool_recovery(self, events, required, allowed=None):
        """Validate trusted Runtime evidence, never model error dictionaries."""
        from prosaic_runtime import ToolOutcome
        from prosaic_runtime.policy import BUILTIN_TOOLS
        allowed = set(self.workflow.tool_descriptors) | BUILTIN_TOOLS if allowed is None else set(allowed)
        started, completed = {}, {}
        successful = set()
        repair = False
        for event in events:
            if type(event) is not dict or type(event.get('event')) is not str:
                return None
            kind = event['event']
            if kind not in {'tool_started', 'tool_completed'}:
                continue
            name, call_id = event.get('name'), event.get('call_id')
            turn, version = event.get('turn'), event.get('tool_version')
            if (type(name) is not str or name not in allowed or type(call_id) is not str
                    or not 1 <= len(call_id) <= 128
                    or 'turn' in event and (type(turn) is not int or turn < 1)):
                return None
            descriptor = self.workflow.tool_descriptors.get(name)
            if descriptor is not None:
                if type(version) is not str or version != descriptor['version']:
                    return None
            elif name not in BUILTIN_TOOLS or version is not None:
                return None
            key, identity = (turn, call_id), (name, version)
            if kind == 'tool_started':
                if key in started or key in completed:
                    return None
                started[key] = identity
                continue
            try:
                outcome = ToolOutcome.from_dict(event.get('tool_outcome')).to_dict()
            except (ValueError, TypeError):
                return None
            if key in completed or key in started and started[key] != identity:
                return None
            completed[key] = identity
            if event.get('status') == 'ok' and outcome['code'] == 'ok':
                successful.add(name)
            elif event.get('status') == 'error' and outcome['code'] == 'invalid_arguments':
                repair = True
            else:
                return None
        if started.keys() - completed.keys():
            return None
        missing = set(required) - successful
        if not missing:
            return ''
        reason = 'invalid_arguments' if repair else 'missing_required_tool'
        return f'toolRecovery {reason}: execute required granted tools successfully before returning JSON: {sorted(missing)}'

    def _first_tool_recovery(self, step, result, events, *, terminal=False):
        """Only completed, proven pre-dispatch failures may consume repair budget."""
        if not self._admission or not self._admission.policy.bounded_tool_recovery:
            return None
        metadata = result['metadata']
        name = step.get('initial_tool')
        if (not name or result['exit_code'] != 1 or result['timed_out']
                or type(result['token_usage']) is not int or result['token_usage'] < 0
                or metadata.get('failure_reason') != 'tool_choice_not_honored'
                or metadata.get('provider_error_code') != 'tool_choice_not_honored'
                or metadata.get('expected_tool') != name
                or any(type(metadata.get(key)) is not int or metadata[key] != 0
                       for key in ('tool_call_count', 'tool_rounds'))
                or any(event.get('event', '').startswith(('tool_', 'acquisition_')) for event in events)):
            return None
        if terminal:
            # ALWAYS require the first-turn budget proof for this exception.
            # NEVER reinterpret terminal evidence or partial usage as no work.
            budget = metadata.get('invocation_budgets_v1')
            if (result['stdout'] != '' or 'terminalCompletion' in metadata
                    or any('terminalCompletion' in event for event in events)
                    or type(metadata.get('observed_tool_call_count')) is not int
                    or metadata['observed_tool_call_count'] < 0
                    or metadata.get('token_usage_status') != 'reported'
                    or type(metadata.get('reported_token_usage')) is not int
                    or metadata['reported_token_usage'] != result['token_usage']
                    or type(budget) is not dict
                    or set(budget) != {'provider_requests', 'tool_calls', 'reported_tokens', 'usage_complete'}
                    or budget['usage_complete'] is not True
                    or type(budget['provider_requests']) is not int or budget['provider_requests'] != 1
                    or type(budget['tool_calls']) is not int or budget['tool_calls'] != 0
                    or type(budget['reported_tokens']) is not int
                    or budget['reported_tokens'] != result['token_usage']):
                return None
        return f'Execute the required first native tool {name}; no tool executed in the previous attempt.'

    def _accept(self, state, receipt):
        self._check_ownership()
        validate_receipt(receipt, state, state['pending'], self.workflow)
        self._evidence_unchanged(state)
        if has_packs(state) and receipt['contextPack'] is not None:
            from .context_packs.records import ContextPackInvocation
            state['contextPacks']['attempts'][receipt['id']]=ContextPackInvocation.from_dict(receipt['contextPack']).adopt(receipt['sha256']).to_dict()
        from .sub_agents import workflow_receipt_usage
        state['invocations'][-1].update(status='complete', token_usage=workflow_receipt_usage(receipt),
                                        receipt_sha256=receipt['sha256'])
        state['pending'] = None
        reason = self._resource_reason(state)
        if reason:
            return self._block(state, reason)
        step = self.workflow.definition['steps'][state['current']]
        result = receipt['result']
        terminal_candidate = None
        terminal_enabled = effective_tools(self.workflow, state['current'],
            self._admission.policy if self._admission else None)
        if result['exit_code'] == 0:
            try:
                terminal_candidate = validate_candidate(self.workflow, receipt,
                    self._admission.policy if self._admission else None)
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
                return self._block(state, 'terminal_completion_invalid')
        error = None
        first_tool_repair = False
        output = None
        tool_feedback = ''
        if result['exit_code'] != 0:
            if self._admission and result['metadata'].get('failure_reason') in {
                    'output_limit', 'metadata_limit', 'event_limit', 'receipt_limit', 'result_limit'}:
                return self._block(state, self._resource_reason(state) or result['metadata']['failure_reason'])
            reason = ('rule_violation' if result['metadata'].get('failure_reason') == 'ruleViolation' else
                      'cancelled' if result['exit_code'] == 130 else
                      'runtime_timeout' if result['timed_out'] else
                      'tool_choice_not_honored' if result['metadata'].get('failure_reason') == 'tool_choice_not_honored' else
                      'acquisition_failed' if result['metadata'].get('failure_reason') == 'acquisition_failed' else
                      'runtime_failure')
            error = self._first_tool_recovery(step, result, receipt['events'], terminal=bool(terminal_enabled))
            if error is None:
                return self._block(state, self._resource_reason(state) or reason)
            first_tool_repair = True
        else:
            if step['kind'] == 'agent' and self._admission and self._admission.policy.bounded_tool_recovery:
                tool_feedback = self._tool_recovery(receipt['events'], step.get('require_tools', []), step.get('tools', []))
                if tool_feedback is None:
                    return self._block(state, 'tool_recovery_blocked')
            try:
                output = self._output(result['stdout'])
                errors = evaluate_schema(self.workflow.schemas[state['current']], output,
                                         profile=self._schema_profile(),
                                         **self._schema_feedback(step))
                if errors:
                    if has_packs(state):
                        from .context_packs.feedback import safe_feedback
                        self._private_check_diagnostics(state,errors)
                        error=safe_feedback('schemaViolation',None,min(len(errors),65536),{}).to_dict()
                    else: error = '; '.join(errors)[:2048]
            except SchemaEvaluationError:
                return self._block(state, self._resource_reason(state) or 'schema_error')
            except WorkflowAdmissionError as exc:
                if exc.code == 'limit_exceeded':
                    return self._block(state, self._resource_reason(state) or 'output_limit')
                error = 'response must be one JSON value, optionally in a JSON code fence'
            except (ValueError, TypeError):
                error = 'response must be one JSON value, optionally in a JSON code fence'
        if error is None:
            successful = {event.get('name') for event in receipt['events']
                          if event.get('event') == 'tool_completed' and event.get('status') == 'ok'
                          and (event.get('name') not in self.workflow.tool_descriptors or
                               event.get('tool_version') == self.workflow.tool_descriptors[event['name']]['version'])}
            missing = set(step.get('require_tools', [])) - successful
            if missing:
                error = tool_feedback or f'execute required granted tools successfully before returning JSON: {sorted(missing)}'
        if error is None:
            for path in step.get('require_reads', []):
                expected = state['evidence'][path]
                reads = [read for event in receipt['events'] if event.get('event') == 'tool_completed'
                         and event.get('name') == 'read_file' and event.get('status') == 'ok'
                         for read in event.get('read_receipts', []) if read.get('path') == path and read.get('sha256') == expected['sha256']]
                line_count = len(expected['text'].splitlines())
                covered = {line for read in reads if read.get('line_count') == line_count
                           and type(read.get('offset')) is int and type(read.get('lines_read')) is int
                           and 0 <= read['offset'] <= line_count and 0 <= read['lines_read'] <= line_count - read['offset']
                           for line in range(read['offset'], read['offset'] + read['lines_read'])}
                if not reads or len(covered) != line_count:
                    error = f'read all of declared evidence {path} successfully before returning JSON'
                    break
        if error is None:
            try:
                error = self._checks(state, state['current'], output, step.get('validators', []),
                                     terminal_completion=terminal_candidate)
            except StoreError:
                raise
            except ValueError as fault:
                from .context_packs.codec import ContextPackError
                if isinstance(fault,ContextPackError):
                    return self._block(state,fault.code)
                return self._block(state, 'validator_error')
        self._check_ownership()
        if terminal_enabled:
            reason = self._resource_reason(state)
            if reason:
                return self._block(state, reason)
        dependencies = dependency_bindings(self.workflow, state['current'], receipt['arguments'])
        if error is None and any(not self._fresh(state, ref) or
                (state['current'] in compiled_rules(self.workflow) and state['bindings'].get(ref) != binding)
                for ref, binding in dependencies.items()):
            return self._block(state, 'stale_artifact')
        if error:
            if has_packs(state) and type(error) is not dict:
                from .context_packs.feedback import safe_feedback
                self._private_check_diagnostics(state,[error])
                error=safe_feedback('validationFailed',None,1,{}).to_dict()
            state['feedback'] = error
            self._event(state, 'validation_failed', attempt_id=receipt['id'], message=error)
            if (terminal_enabled and not first_tool_repair) or state['attempt'] >= (1 if step['kind'] == 'tool' else step.get('max_attempts', 2)):
                self._block(state, 'attempt_limit')
            else:
                self._save(state)
        else:
            state['outputs'][state['current']] = output
            state['bindings'][state['current']] = {'id': receipt['id'], 'sha256': digest(output),
                'dependencies': dependencies}
            if has_packs(state):
                from .context_packs.workflow_records import output_pack_binding
                state['bindings'][state['current']].update(output_pack_binding(receipt['contextPack']))
            self._event(state, 'accepted', attempt_id=receipt['id'], token_usage=result['token_usage'])
            self._advance(state, step['next'])

    def _drive(self, state):
        steps = self.workflow.definition['steps']
        limits = self.workflow.definition['limits']
        while state['status'] == 'running':
            self._check_ownership()
            self._evidence_unchanged(state)
            if state['version'] == 6:
                from .sub_agents import workflow_granted
                if not workflow_granted(self, state, 'modelUse'):
                    return self._block(state, 'evidenceUseDenied')
            reason = self._resource_reason(state)
            if reason:
                return self._block(state, reason)
            name = state['current']
            step = steps[name]
            if not state['entered']:
                visits = state['visits'].get(name, 0)
                if visits >= step.get('max_visits', limits['max_visits']):
                    return self._block(state, 'visit_limit')
                state['visits'][name] = visits + 1
                state['entered'] = True
                self._event(state, 'step_started', kind=step['kind'], visit=visits + 1)
                self._save(state)
                if state['status'] == 'blocked':
                    return state
            kind = step['kind']
            if any(not self._fresh(state, ref) for ref in step.get('requires', [])):
                return self._block(state, 'stale_artifact')
            if kind == 'finish':
                state.update(status=step.get('outcome', 'completed'), reason=None)
                self._event(state, 'finished', status=state['status'])
                self._save(state)
            elif kind == 'pause':
                state.update(status='waiting', question=step['question'], choices=list(step['choices']), pause_bindings=deepcopy(state['bindings']))
                self._event(state, 'waiting', question=step['question'], choices=list(step['choices']))
                self._save(state)
            elif kind in {'gate', 'check'}:
                if not self._fresh(state, step['from']):
                    return self._block(state, 'stale_artifact' if step['from'] in state['outputs'] else 'gate_input_missing')
                if kind == 'check':
                    try:
                        error = self._checks(state, step['from'], state['outputs'][step['from']], step['validators'])
                    except StoreError:
                        raise
                    except ValueError as fault:
                        from .context_packs.codec import ContextPackError
                        if isinstance(fault,ContextPackError): return self._block(state,fault.code)
                        return self._block(state, 'validator_error')
                    state['feedback'] = error
                    self._event(state, 'check_failed' if error else 'check_passed', artifact_id=state['bindings'][step['from']]['id'], message=error)
                    target = step['fail'] if error else step['pass']
                    self._advance(state, target, feedback=error)
                    continue
                try:
                    value = state['outputs'][step['from']]
                    for field in step['field']:
                        value = value[field]
                except (KeyError, TypeError):
                    return self._block(state, 'gate_input_missing')
                matches = type(value) is type(step['equals']) and value == step['equals']
                self._advance(state, step['pass'] if matches else step['fail'])
            else:
                if state['calls'] >= limits['max_calls']:
                    return self._block(state, 'call_limit')
                if any(ref not in state['outputs'] for ref in step.get('inputs', [])):
                    return self._block(state, 'agent_input_missing')
                if any(not self._fresh(state, ref) for ref in step.get('inputs', [])):
                    return self._block(state, 'stale_artifact')
                reason = self._resource_reason(state, before_call=True)
                if reason:
                    return self._block(state, reason)
                guarded = name in compiled_rules(self.workflow)
                if guarded and any(ref in state['outputs'] and not self._fresh(state, ref)
                        for ref in step.get('optional_inputs', [])):
                    return self._block(state, 'stale_artifact')
                refs = step.get('inputs', []) + step.get('optional_inputs', [])
                arguments = {'request': state['inputs'], 'artifacts': {ref: state['outputs'][ref] for ref in refs if ref in state['outputs']},
                             'artifact_bindings': {ref: state['bindings'][ref] for ref in refs if ref in state['outputs']},
                             'sources': {path: {'sha256': item['sha256']} if path in step.get('require_reads', []) else item
                                         for path, item in state['evidence'].items()}, 'validation_feedback': state['feedback']}
                responses = self._human_responses(state)
                if responses:
                    arguments['human_responses'] = responses
                if kind == 'tool':
                    arguments['tool_arguments'] = deepcopy(step['arguments'])
                if self._admission and name not in self._pack_nodes:
                    try:
                        arguments = self._snapshot(arguments, self._admission.policy.max_invocation_bytes)
                        rendered = (json.dumps(arguments) if kind == 'tool' else
                                    self.workflow.artifacts[name].render(json.dumps(arguments)))
                        if len(rendered.encode()) > self._admission.policy.max_invocation_bytes:
                            raise WorkflowAdmissionError('limit_exceeded')
                    except (WorkflowAdmissionError, ValueError, TypeError):
                        return self._block(state, 'invocation_limit')
                self._admit()
                if name in self._pack_nodes:
                    from .context_packs.workflow_execution import execute_step
                    from .context_packs.codec import ContextPackError
                    from prosaic_runtime import TurnAdmissionError
                    try:
                        execute_step(self,state,name,step,arguments)
                    except (ContextPackError,TurnAdmissionError) as exc:
                        # Admission refusals before pending persistence have no
                        # external effect. Durable in-flight failures propagate
                        # for the existing unknown-call recovery boundary.
                        if state['pending'] is not None: raise
                        self._block(state,getattr(exc,'code','contextPackLimit'))
                    continue
                if getattr(self.workflow,'_tool_contracts',None) is not None:
                    from .tool_contract_execution import execute_step
                    execute_step(self,state,name,step,arguments)
                    continue
                attempt_id = uuid.uuid4().hex
                accounting_options = self._invocation_accounting(state, attempt_id, name)
                if self._admission:
                    # Even the failure form must fit before a remote operation
                    # can begin. A tiny host receipt cap cannot strand a call.
                    try:
                        minimum_payload = {}
                        if self._admission.policy.allowed_terminal_tools and accounting_options.get('context') is not None:
                            scope = self._accounting_scope() or {'namespace': None, 'environment': None}
                            minimum_payload = {'metadata': {'accounting_v1': {
                                'context': accounting_options['context'].to_dict(), **scope,
                                'providerCallBinding': {'version': 1, 'count': 2**256 - 1,
                                                        'sha256': '0' * 64}}}}
                        minimum = seal({'version': 1, 'run_id': state['run_id'], 'id': attempt_id, 'step': name,
                            'arguments_sha256': digest(arguments), 'arguments': arguments,
                            'result': self._failure_result(minimum_payload, 'receipt_limit'), 'events': []})
                        self._bounded_document(minimum, self._admission.policy.max_receipt_bytes,
                            reserve=4096, reserve_nodes=64 if self._admission.policy.allowed_terminal_tools else _TERMINAL_NODES)
                    except WorkflowAdmissionError:
                        return self._block(state, 'receipt_limit')
                prepared = None
                if guarded:
                    from prosaic_runtime import TurnLimits, TurnAdmissionError
                    try:
                        policy = self._invocation_policy(state, name, step)
                        if not self._admission:
                            from dataclasses import replace
                            policy = replace(policy,
                                max_provider_requests=limits['max_provider_requests_per_invocation'],
                                max_tool_calls=limits['max_tool_calls_per_invocation'])
                        maximum = maximum_proof(self.workflow, name, arguments)
                        caps = self._admission.policy if self._admission else None
                        from .guarded_recovery import recovery_bound
                        recovery_room = recovery_bound(maximum['rules']['evaluated'], self.workflow._rule_bindings.recovery)
                        overhead = len(json.dumps({'workflow_rules_v1': maximum}).encode()) + 128 + recovery_room
                        if caps and overhead > caps.max_metadata_bytes:
                            return self._block(state, 'metadata_limit')
                        turn_limits = TurnLimits(**({
                            'max_input_bytes': caps.max_invocation_bytes,
                            'max_user_bytes': caps.max_invocation_bytes,
                            'max_assistant_bytes': caps.max_output_bytes,
                            'max_turn_bytes': caps.max_receipt_bytes,
                            'max_metadata_bytes': caps.max_metadata_bytes - overhead + 128,
                            'max_event_bytes': caps.max_event_bytes,
                            'max_json_depth': min(64, caps.max_json_depth),
                            'max_json_nodes': caps.max_json_nodes,
                        } if caps else {}))
                        prepared = self.runtime.prepare_turn(self.workflow.artifacts[name],
                            message='Execute the current workflow step using inputData.workflow.',
                            input_data=rule_facts(name, arguments), policy=policy,
                            limits=turn_limits, workspace=self._cwd)
                        if caps:
                            minimum = seal({'version': 1, 'run_id': state['run_id'], 'id': attempt_id, 'step': name,
                                'arguments_sha256': digest(arguments), 'arguments': arguments,
                                'result': self._failure_result({'metadata': {'workflow_rules_v1': maximum}}, 'receipt_limit'),
                                'events': []})
                            self._bounded_document(minimum, caps.max_receipt_bytes, reserve=4096 + recovery_room, reserve_nodes=64 + 2 * len(maximum['rules']['evaluated']))
                    except (TurnAdmissionError, WorkflowAdmissionError, ValueError, TypeError):
                        return self._block(state, 'invocation_limit')
                state['calls'] += 1
                state['attempt'] += 1
                state['pending'] = {'id': attempt_id, 'step': name, 'arguments_sha256': digest(arguments), 'arguments': arguments}
                state['invocations'].append({'id': attempt_id, 'step': name, 'arguments_sha256': digest(arguments),
                                             'status': 'pending', 'token_usage': None, 'receipt_sha256': None})
                if has_packs(state):
                    state['contextPacks']['attempts'][attempt_id]=None
                    state['contextPacks']['reservations'][attempt_id]=None
                self._event(state, 'invocation', attempt_id=attempt_id, call=state['calls'])
                self._save(state)
                if state['status'] == 'blocked':
                    return state
                events = []
                event_failure = None
                event_bytes = 2
                def record(event):
                    nonlocal event_failure, event_bytes
                    if self._admission:
                        try:
                            event = self._snapshot(event, self._admission.policy.max_event_bytes)
                            if type(event) is not dict or type(event.get('event')) is not str:
                                raise WorkflowAdmissionError('invalid_definition')
                        except WorkflowAdmissionError:
                            event_failure = 'event_limit'
                            return
                    if guarded and event.get('event') == 'tool_completed' and event.get('name') in self.workflow.tool_descriptors:
                        # Runtime turn events omit versions; readmission bound the actual
                        # registry to these sealed declarations before dispatch.
                        event = {**event, 'tool_version': self.workflow.tool_descriptors[event['name']]['version']}
                    if event['event'] not in {'text_delta', 'reasoning_delta', 'text', 'progress'}:
                        if len(events) >= 2048:
                            if self._admission:
                                event_failure = 'event_limit'
                                return
                            raise ValueError('runtime event limit exceeded')
                        if self._admission:
                            size = len(json.dumps(event, allow_nan=False).encode()) + 2
                            if event_bytes + size > self._admission.policy.max_event_bytes:
                                event_failure = 'event_limit'
                                return
                            event_bytes += size
                        events.append(event)
                    if self.on_event:
                        self.on_event(deepcopy({**event, 'step': name, 'attempt_id': attempt_id}) if self._admission
                                      else {**event, 'step': name, 'attempt_id': attempt_id})
                if not guarded:
                    policy = self._invocation_policy(state, name, step)
                self._check_ownership()
                self._admit()
                observation_options = {}
                if self._admission or self._observations.observer is not None:
                    from prosaic_runtime import InvocationScope
                    observation_options = {'operation_context': InvocationScope(attempt_id, run_id=state['run_id'],
                        step_id=name if self._admission else None,
                        operation_namespace=self._admission.operation_namespace if self._admission else None)}
                    if self._observations.observer is not None:
                        observation_options['observer'] = self._observations.observer
                    if self._admission and self._admission.tool_journal is not None:
                        observation_options['tool_journal'] = self._admission.tool_journal
                if kind == 'tool':
                    result = self.runtime.run_tool(step['tool'], arguments['tool_arguments'], cwd=self._cwd,
                        policy=policy, on_event=record,
                        cancelled=lambda: bool(event_failure) or self._runtime_cancelled(state),
                        **observation_options, **accounting_options)
                elif guarded:
                    turn = self.runtime.turn(prepared, on_event=record,
                        cancelled=lambda: bool(event_failure) or self._runtime_cancelled(state),
                        **observation_options, **accounting_options)
                    result = result_with_proof(turn, name, arguments, prepared)
                else:
                    result = self.runtime.run(self.workflow.artifacts[name], json.dumps(arguments),
                                          cwd=self._cwd, policy=policy, on_event=record,
                                          cancelled=lambda: bool(event_failure) or self._runtime_cancelled(state),
                                          **({'acquisition': self.workflow.acquisitions[name]} if name in self.workflow.acquisitions else {}),
                                          **observation_options,
                                          **accounting_options)
                self._check_ownership()
                receipt = self._receipt(state, attempt_id, name, arguments, result, events, event_failure)
                self.store.save_receipt(self._storage_run_id, attempt_id, receipt, self._lease)
                self._accept(state, receipt)
        return state

    def _invocation_policy(self, state, name, step):
        limits = self.workflow.definition['limits']
        from .sub_agents import workflow_usage
        usage = workflow_usage(state, exclude=state['pending']['id'] if state['pending'] else None)
        remaining = max(0, limits.get('max_tokens', 0) - sum(value or 0 for value in usage))
        kind = step['kind']
        timeout = limits['timeout_s'] if state['deadline'] is None else min(limits['timeout_s'], max(0.001, state['deadline'] - self.clock()))
        policy = RunPolicy(allowed_tools=frozenset([step['tool']] if kind == 'tool' else step.get('tools', [])),
                           allowed_terminal_tools=effective_tools(self.workflow, name,
                               self._admission.policy if self._admission else None),
                           read_roots=tuple(step.get('read_roots', [])),
                           timeout_s=timeout, max_tool_rounds=self.workflow.config.limits.max_tool_rounds,
                           **({'bounded_tool_recovery': True} if self._admission and
                              self._admission.policy.bounded_tool_recovery else {}),
                           **({'max_input_bytes': self._admission.policy.max_invocation_bytes} if self._admission else {}),
                           **({'max_provider_requests': limits.get('max_provider_requests_per_invocation', self._admission.policy.max_provider_requests_per_invocation),
                               'max_tool_calls': limits.get('max_tool_calls_per_invocation', self._admission.policy.max_tool_calls_per_invocation),
                               'max_reported_tokens': remaining}
                              if self._admission else {}),
                           **({field: limits[key] for key, field in (
                               ('max_provider_requests_per_invocation', 'max_provider_requests'),
                               ('max_tool_calls_per_invocation', 'max_tool_calls')) if key in limits}
                              if not self._admission else {}),
                           **({'initial_tool': step['initial_tool']} if 'initial_tool' in step else
                              {'initial_tool': 'read_file'} if step.get('require_reads') and
                              'initial_tool_v1' in getattr(self.runtime, 'capabilities', ()) else {}))
        from .parallel_tools import parallel_policy
        if self._admission is None and getattr(self.workflow, '_sub_agents', None) is not None:
            policy = replace(policy, max_reported_tokens=remaining)
        return replace(policy,parallel_tools=parallel_policy(self.workflow,name))

    def _receipt(self, state, attempt_id, name, arguments, result, events, failure):
        if not self._admission:
            payload = asdict(result)
        else:
            policy = self._admission.policy
            payload = {key: getattr(result, key) for key in (
                'exit_code', 'stdout', 'stderr', 'token_usage', 'cost_usd', 'timed_out', 'metadata')}
            try:
                if type(payload['metadata']) is not dict:
                    raise WorkflowAdmissionError('invalid_definition')
                payload['metadata'] = self._snapshot(payload['metadata'], policy.max_metadata_bytes)
            except WorkflowAdmissionError:
                failure = failure or 'metadata_limit'
            try:
                valid_text = (type(payload['stdout']) is str and type(payload['stderr']) is str
                    and len(payload['stdout'].encode()) <= policy.max_output_bytes
                    and len(payload['stderr'].encode()) <= policy.max_output_bytes)
            except UnicodeError:
                valid_text = False
            if not valid_text:
                failure = failure or 'output_limit'
            cost, usage = payload['cost_usd'], payload['token_usage']
            if (type(payload['exit_code']) is not int or type(payload['timed_out']) is not bool
                    or (usage is not None and (type(usage) is not int or usage < 0 or usage.bit_length() > 256))
                    or (cost is not None and (type(cost) not in (int, float)
                        or (type(cost) is int and cost.bit_length() > 1023) or not math.isfinite(cost)))):
                failure = failure or 'result_limit'
            if failure is None:
                try:
                    payload = self._snapshot(payload, min(8_388_608,
                        policy.max_metadata_bytes + 2 * policy.max_output_bytes + 4096))
                except WorkflowAdmissionError:
                    failure = 'result_limit'
            if failure:
                payload = self._failure_result(payload, failure)
                events = []
        receipt = seal({'version': 1, 'run_id': state['run_id'], 'id': attempt_id, 'step': name,
                        'arguments_sha256': digest(arguments), 'arguments': arguments,
                        'result': payload, 'events': events})
        if has_packs(state):
            receipt=seal({**receipt,'version':2,'recordType':'workflowReceipt','contextPack':None,'contextPackResult':None})
        if self._admission:
            try:
                validate_receipt(receipt, state, state['pending'], self.workflow)
            except (ValueError, TypeError, OverflowError):
                # Invalid accounting/result shape cannot become immutable poison
                # evidence. Strip invalid lineage and retain known safe usage.
                safe = self._failure_result(payload, failure or 'result_limit')
                try:
                    validate_receipt(seal({**receipt, 'result': safe, 'events': []}), state, state['pending'], self.workflow)
                except (ValueError, TypeError, OverflowError):
                    safe['metadata'].pop('accounting_v1', None)
                receipt['result'], receipt['events'] = safe, []
                receipt = seal(receipt)
            try:
                self._bounded_document(receipt, policy.max_receipt_bytes)
            except WorkflowAdmissionError:
                receipt['result'] = self._failure_result(payload, failure or 'receipt_limit')
                receipt['events'] = []
                receipt = seal(receipt)
                try:
                    self._bounded_document(receipt, policy.max_receipt_bytes)
                except WorkflowAdmissionError:
                    if self._admission.policy.allowed_terminal_tools:
                        receipt['result'] = self._failure_result(payload, failure or 'receipt_limit', compact_accounting=True)
                    else:
                        receipt['result']['metadata'].pop('accounting_v1', None)
                    receipt = seal(receipt)
                    self._bounded_document(receipt, policy.max_receipt_bytes)
            validate_receipt(receipt, state, state['pending'], self.workflow)
        return receipt

    def _failure_result(self, payload, reason, *, compact_accounting=False):
        metadata = {'failure_reason': reason}
        if type(payload.get('metadata')) is dict and 'workflow_rules_v1' in payload['metadata']:
            from .session_codec import owned
            metadata['workflow_rules_v1'] = owned(payload['metadata']['workflow_rules_v1'], maximum=262_144, nodes=4096)
        if type(payload.get('metadata')) is dict and 'guarded_recovery_v1' in payload['metadata']:
            from .guarded_recovery import attempts_of, validate_recovery
            try:
                metadata['guarded_recovery_v1'] = validate_recovery(payload['metadata']['guarded_recovery_v1'],
                    metadata.get('workflow_rules_v1', {}).get('rules'), options=self.workflow._rule_bindings.recovery,
                    provider_attempts=attempts_of(payload['metadata']))
            except ValueError:
                pass
        if self._admission and self._admission.policy.allowed_terminal_tools:
            metadata.update(failure_evidence(payload.get('metadata')))
        # Keep safe accounting lineage where it fits, without retaining arbitrary
        # oversized product metadata or claiming truncated stdout is valid JSON.
        if type(payload.get('metadata')) is dict and 'accounting_v1' in payload['metadata']:
            try:
                value = payload['metadata']['accounting_v1']
                if self._admission and self._admission.policy.allowed_terminal_tools:
                    value = accounting_evidence(value, compact=compact_accounting)
                    try:
                        metadata['accounting_v1'] = self._bounded_document(value, self._admission.policy.max_receipt_bytes)
                    except WorkflowAdmissionError:
                        metadata['accounting_v1'] = self._bounded_document(
                            accounting_evidence(value, compact=True), self._admission.policy.max_receipt_bytes)
                else:
                    metadata['accounting_v1'] = self._bounded_document(value, 2048)
            except (WorkflowAdmissionError, ValueError, KeyError, TypeError):
                pass
        usage = payload.get('token_usage')
        usage = usage if type(usage) is int and usage >= 0 and usage.bit_length() <= 256 else None
        return {'exit_code': 1, 'stdout': '', 'stderr': reason, 'token_usage': usage,
                'cost_usd': None, 'timed_out': bool(payload.get('timed_out')), 'metadata': metadata}
