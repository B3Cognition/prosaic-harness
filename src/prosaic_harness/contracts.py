"""Admission for controller-owned checkpoints and invocation receipts."""
import re
from .store import parse_json
from .workflow import digest
from .schema_validation import evaluate_schema
from .tool_contracts import has_packs

IDENTIFIER = re.compile(r'^[0-9a-f]{32}$')
HASH = re.compile(r'^[0-9a-f]{64}$')


def seal(value):
    value = dict(value)
    value.pop('sha256', None)
    return {**value, 'sha256': digest(value)}


def verify_seal(value):
    if not isinstance(value, dict) or value.get('sha256') != seal(value)['sha256']:
        raise ValueError('checkpoint/receipt digest mismatch')


def output_json(text):
    if not isinstance(text, str) or len(text.encode()) > 100_000:
        raise ValueError('response exceeds JSON size limit')
    text = text.strip()
    match = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', text, re.S)
    return parse_json(match[1] if match else text)


def validate_receipt(receipt, state, pending, workflow=None):
    verify_seal(receipt)
    required = {'version', 'run_id', 'id', 'step', 'arguments_sha256', 'arguments', 'result', 'events', 'sha256'}
    enabled=state.get('version') in (4,5,6)
    packed=has_packs(state)
    if packed or enabled: required |= {'recordType','contextPack','contextPackResult'}
    if enabled: required.add('toolContractV1')
    if 'parallelToolsV1' in state: required.add('parallelToolsV1')
    if state.get('version') == 6: required.add('subAgentsV1')
    if set(receipt) != required or type(receipt['version']) is not int or receipt['version'] != (state["version"] - 1 if enabled else 2 if packed else 1):
        raise ValueError('invalid invocation receipt schema')
    if 'parallelToolsV1' in state:
        from .parallel_tools import parallel_material
        if state.get('parallelToolsV1')!=parallel_material(workflow).get('parallelToolsV1') or receipt['parallelToolsV1']!=state['parallelToolsV1']:raise ValueError('parallel receipt binding mismatch')
    if enabled:
        from .tool_contracts import validate_tool_contract_receipt
        validate_tool_contract_receipt(receipt,state,pending,workflow)
    if state['version'] == 6:
        from .sub_agents import validate_proof
        from .tool_contracts import receipt_contract_material
        frozen, evidence = receipt_contract_material(receipt)
        validate_proof(frozen, receipt['subAgentsV1'], evidence)
    if packed:
        from .context_packs.workflow_records import validate_workflow_pack_receipt
        validate_workflow_pack_receipt(receipt,state,pending,workflow)
    if (receipt['run_id'] != state['run_id'] or receipt['id'] != pending['id']
            or receipt['step'] != pending['step'] or receipt['arguments_sha256'] != pending['arguments_sha256']
            or digest(receipt['arguments']) != pending['arguments_sha256']):
        raise ValueError('receipt does not match pending invocation')
    result = receipt['result']
    if (not isinstance(result, dict) or set(result) != {'exit_code', 'stdout', 'stderr', 'token_usage', 'cost_usd', 'timed_out', 'metadata'}
            or type(result['exit_code']) is not int or type(result['timed_out']) is not bool
            or not isinstance(result['stdout'], str) or not isinstance(result['stderr'], str)
            or not isinstance(result['metadata'], dict)
            or (result['token_usage'] is not None and (type(result['token_usage']) is not int or result['token_usage'] < 0))
            or not isinstance(receipt['events'], list) or len(receipt['events']) > 2048
            or any(not isinstance(e, dict) for e in receipt['events'])):
        raise ValueError('invalid invocation result schema')
    if workflow is not None:
        from .workflow_rules import compiled, validate_proof
        if pending['step'] in compiled(workflow) and (not packed or receipt['contextPack'] is None):
            validate_proof(result['metadata'].get('workflow_rules_v1'), workflow, pending['step'],
                receipt['arguments'], success=result['exit_code'] == 0)
    if 'guarded_recovery_v1' in result['metadata']:
        from .guarded_recovery import attempts_of, validate_recovery
        pack_result = receipt.get('contextPackResult') or {}
        tool_contract = receipt.get('toolContractV1') or {}
        evidence = pack_result.get('evidence') or tool_contract.get('evidence') or {}
        attempts = evidence.get('providerAttempts')
        if attempts is None:
            attempts = attempts_of(result['metadata'])
        rule_proof = result['metadata'].get('workflow_rules_v1')
        rules = pack_result.get('rules')
        if rules is None and type(rule_proof) is dict:
            rules = rule_proof.get('rules')
        validate_recovery(result['metadata']['guarded_recovery_v1'], rules,
            provider_attempts=attempts,
            options=workflow._rule_bindings.recovery if workflow is not None else None)
    accounting = result['metadata'].get('accounting_v1')
    if 'accounting_v1' in result['metadata']:
        from prosaic_runtime.accounting import ResolvedContext
        if type(accounting) is not dict or 'context' not in accounting or 'accounting_context' not in state:
            raise ValueError('invalid receipt accounting metadata')
        actual = ResolvedContext.from_dict(accounting['context'])
        expected = ResolvedContext.from_dict(state['accounting_context']).child(
            invocation_id=pending['id'], run_id=state['run_id'], step_id=pending['step'])
        if actual != expected:
            raise ValueError('receipt accounting context mismatch')
        if ('accounting_scope' in state and (accounting.get('namespace') is not None or accounting.get('environment') is not None)
                and any(accounting.get(name) != value for name, value in state['accounting_scope'].items())):
            raise ValueError('receipt accounting scope mismatch')


def validate_state(state, workflow):
    verify_seal(state)
    required = {'version', 'run_id', 'fingerprint', 'validators', 'inputs', 'status', 'reason', 'current',
                'calls', 'visits', 'outputs', 'bindings', 'history', 'pending', 'entered', 'attempt',
                'feedback', 'invocations', 'evidence', 'started_at', 'deadline', 'sha256'}
    enabled=state.get('version') in (4,5,6)
    packed=has_packs(state)
    if packed or enabled: required |= {'recordType','contextPacks'}
    if enabled: required.add('toolContractV1')
    if 'parallelToolsV1' in state: required.add('parallelToolsV1')
    if state.get('version') == 6: required.add('subAgentsV1')
    if set(state) - (required | {'question', 'choices', 'pause_bindings', 'accounting_context', 'accounting_migration', 'accounting_scope'}) or required - set(state) or type(state['version']) is not int or state['version'] != (state["version"] if enabled else 3 if packed else 2):
        raise ValueError('invalid checkpoint schema; start a new run')
    if 'accounting_context' in state:
        from prosaic_runtime.accounting import ResolvedContext
        context = ResolvedContext.from_dict(state['accounting_context'])
        if context.run_id != state['run_id']:
            raise ValueError('accounting context run identity mismatch')
    if 'accounting_scope' in state:
        from prosaic_runtime.accounting import identifier
        scope = state['accounting_scope']
        if 'accounting_context' not in state or type(scope) is not dict or set(scope) != {'namespace', 'environment'}:
            raise ValueError('invalid accounting scope')
        for value in scope.values():
            identifier(value)
    if 'accounting_migration' in state:
        migration = state['accounting_migration']
        if ('accounting_context' not in state or type(migration) is not dict
                or set(migration) != {'source', 'time'} or migration['source'] != 'legacy_checkpoint'
                or type(migration['time']) not in (int, float)):
            raise ValueError('invalid accounting migration provenance')
    if (not isinstance(state['run_id'], str) or not IDENTIFIER.fullmatch(state['run_id'])
            or state['current'] not in workflow.definition['steps']
            or state['status'] not in {'running', 'waiting', 'blocked', 'completed', 'rejected'}
            or type(state['entered']) is not bool or type(state['attempt']) is not int or state['attempt'] < 0
            or type(state['calls']) is not int or not isinstance(state['invocations'], list)
            or state['calls'] != len(state['invocations']) or not 0 <= state['calls'] <= workflow.definition['limits']['max_calls']
            or not isinstance(state['outputs'], dict) or not isinstance(state['bindings'], dict)
            or set(state['outputs']) != set(state['bindings'])
            or not isinstance(state['visits'], dict) or not isinstance(state['history'], list)):
        raise ValueError('invalid checkpoint invariants')
    for step, visits in state['visits'].items():
        if step not in workflow.definition['steps'] or type(visits) is not int or not 1 <= visits <= workflow.definition['steps'][step].get('max_visits', workflow.definition['limits']['max_visits']):
            raise ValueError('invalid step visit count')
    current = workflow.definition['steps'][state['current']]
    if (state['attempt'] > (1 if current['kind'] == 'tool' else current.get('max_attempts', 2))
            or (current['kind'] not in {'agent', 'tool'} and state['attempt'] != 0)
            or (state['status'] in {'completed', 'rejected'} and
                (current['kind'] != 'finish' or state['status'] != current.get('outcome', 'completed') or state['pending'] is not None))):
        raise ValueError('invalid checkpoint phase/attempt')
    decisions = set()
    for sequence, event in enumerate(state['history'], 1):
        if (not isinstance(event, dict) or event.get('sequence') != sequence
                or event.get('step') not in workflow.definition['steps'] or not isinstance(event.get('event'), str)
                or type(event.get('time')) not in (int, float)):
            raise ValueError('invalid checkpoint history')
        if 'decision_id' in event or 'decision_revision' in event:
            from .run_store import validate_revision
            if (event['event'] != 'human_decision' or type(event.get('decision_id')) is not str
                    or not IDENTIFIER.fullmatch(event['decision_id']) or event['decision_id'] in decisions):
                raise ValueError('invalid decision identity')
            validate_revision(event.get('decision_revision'))
            decisions.add(event['decision_id'])
        if event['event'] == 'human_decision':
            step = workflow.definition['steps'][event['step']]
            if step['kind'] != 'pause' or event.get('choice') not in step['choices']:
                raise ValueError('invalid human decision')
            if 'response_schema' in step:
                admission = getattr(workflow, '_admission', None)
                profile = admission.policy.schema_profile(human=True) if admission is not None else None
                if 'response' not in event or evaluate_schema(workflow.schemas[event['step']], event['response'], profile=profile):
                    raise ValueError('invalid human response')
            elif 'response' in event:
                raise ValueError('unexpected human response')
    output_steps = {name for name, step in workflow.definition['steps'].items()
                    if step['kind'] in {'agent', 'tool'}}
    ids = set()
    for invocation in state['invocations']:
        if (not isinstance(invocation, dict) or set(invocation) != {'id', 'step', 'arguments_sha256', 'status', 'token_usage', 'receipt_sha256'}
                or not isinstance(invocation['id'], str) or not IDENTIFIER.fullmatch(invocation['id'])
                or invocation['id'] in ids or invocation['step'] not in output_steps
                or not isinstance(invocation['arguments_sha256'], str) or not HASH.fullmatch(invocation['arguments_sha256'])
                or invocation['status'] not in {'pending', 'complete', 'abandoned'}
                or (invocation['token_usage'] is not None and (type(invocation['token_usage']) is not int or invocation['token_usage'] < 0))):
            raise ValueError('invalid invocation ledger')
        ids.add(invocation['id'])
    pending = state['pending']
    waiting_calls = [i for i in state['invocations'] if i['status'] == 'pending']
    if pending is not None:
        if (not isinstance(pending, dict) or set(pending) != {'id', 'step', 'arguments_sha256', 'arguments'}
                or not waiting_calls or len(waiting_calls) != 1 or pending['id'] != state['invocations'][-1]['id']
                or pending['step'] != state['current'] or digest(pending['arguments']) != pending['arguments_sha256']
                or any(pending[k] != waiting_calls[0][k] for k in ('id', 'step', 'arguments_sha256'))):
            raise ValueError('invalid pending invocation')
    elif waiting_calls:
        raise ValueError('pending invocation missing')
    for name, binding in state['bindings'].items():
        if (name not in output_steps or not isinstance(binding, dict)
                or set(binding) != {'id', 'sha256', 'dependencies',*({'contextPackIdentity','contextSourceRevisions'} if packed else ())} or binding['id'] not in ids
                or digest(state['outputs'][name]) != binding['sha256'] or not isinstance(binding['dependencies'], dict)):
            raise ValueError('invalid artifact binding')
    if state['status'] == 'waiting':
        step = workflow.definition['steps'][state['current']]
        if (step['kind'] != 'pause' or pending is not None or state.get('question') != step['question']
                or state.get('choices') != list(step['choices']) or state.get('pause_bindings') != state['bindings']):
            raise ValueError('invalid human pause binding')
    if 'parallelToolsV1' in state:
        from .parallel_tools import parallel_material
        if state['parallelToolsV1']!=parallel_material(workflow).get('parallelToolsV1'):raise ValueError('parallel workflow binding mismatch')
    if enabled:
        from .tool_contracts import validate_workflow_state
        validate_workflow_state(state,workflow)
    from .sub_agents import workflow_binding
    if enabled and (state['version']==6) != bool(workflow_binding(workflow)):
        raise ValueError('delegation workflow version mismatch')
    if state['version'] == 6:
        from .sub_agents import bound_frame
        side = state['subAgentsV1']
        if set(side) != {'binding', 'reservations'} or side['binding'] != workflow_binding(workflow).get('subAgentsV1'):
            raise ValueError('delegation workflow binding mismatch')
        reservations = {}
        for invocation in state['invocations']:
            aid = invocation['id']
            record = state['toolContractV1']['attempts'][aid]
            packed = state.get('contextPacks')
            frozen = record['frozenInput'] if record is not None else packed['attempts'][aid]['frozenInput']
            frame = bound_frame(frozen)
            if frame is not None:
                reservations[aid] = frame.policy.max_reported_tokens
        if reservations != side['reservations']:
            raise ValueError('delegation workflow reservation mismatch')
    if packed:
        from .context_packs.workflow_records import validate_workflow_pack_state
        validate_workflow_pack_state(state,workflow)
