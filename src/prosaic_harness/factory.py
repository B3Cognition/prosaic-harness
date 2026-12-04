"""Owned native workflow construction and mandatory resolved admission.

ALWAYS keep authority in host policy and bindings. NEVER execute proposal code,
resolve client paths, or treat a supplied fingerprint as admission evidence.
"""
from collections.abc import Mapping
from dataclasses import dataclass, fields
import json
import re
import unicodedata
from types import MappingProxyType

from prosaic import validate_artifact_definition
from prosaic_runtime import (CliSandboxConfig, CustomTool, EndpointConfig, ProsaicArtifact,
                             ProsaicRuntime, RunLimits, RuntimeConfig,
                             custom_descriptors, validate_custom_tools,
                             validate_execution_artifact, InvocationScope,
                             tool_journal_descriptor, RuntimeAdapter)
from prosaic_runtime.policy import BUILTIN_TOOLS, requested_tools

from .workflow_rules import RuleBindings, material as rule_material, check_runtime as check_rule_runtime, CAPS
from .admission_data import parse_bounded_json, snapshot_json
from .errors import WorkflowAdmissionError, GraphAdmissionError, logical_alias, logical_location
from .graph_admission import validate_resolved_workflow
from .schema_validation import admit_schema
from .validation import Validator
from .conversation_rules import requires_rule_support
from .guarded_recovery import RecoveryOptions, check_budgeted_retries
from .workflow import Workflow, digest, runtime_identity


_STORAGE_BYTES = 8_388_608
_HOST_DEPTH = 512
_HOST_NODES = 1_048_576
_ALIAS = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
_INVOCATION_CAPS = frozenset({'max_provider_requests_per_invocation',
                             'max_tool_calls_per_invocation'})


def _fail(code, location='$'):
    raise WorkflowAdmissionError(code, location) from None


def _encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _host_snapshot(value):
    return snapshot_json(value, maximum_bytes=_STORAGE_BYTES,
                         maximum_depth=_HOST_DEPTH, maximum_nodes=_HOST_NODES)


def _alias(value, location='$'):
    if type(value) is not str or not _ALIAS.fullmatch(value):
        _fail('invalid_definition', location)


def _operation_bindings(namespace, journal):
    """Static declarations only; the host owns the actual durable ledger domain."""
    try:
        InvocationScope('admission', operation_namespace=namespace)
        descriptor = tool_journal_descriptor(journal) if journal is not None else {}
        if journal is not None and namespace is None:
            _fail('binding_mismatch')
        return ({'operation_namespace': namespace} if namespace is not None else {}) | (
            {'tool_journal': descriptor} if descriptor else {})
    except WorkflowAdmissionError:
        raise
    except Exception:
        _fail('binding_mismatch')


def _config_payload(config, *, native=False):
    """Inspect bounded standard configuration before any recursive conversion."""
    if (type(config) is not RuntimeConfig or type(config.profiles) is not dict
            or type(config.routes) is not dict or type(config.limits) is not RunLimits
            or type(config.cli_sandbox) is not CliSandboxConfig
            or type(config.allowed_tools) is not frozenset
            or any(type(name) is not str or not name for name in config.allowed_tools)
            or type(config.tool_directories) is not tuple
            or any(type(path) is not str or not path for path in config.tool_directories)
            or type(config.cli_sandbox.runtime_roots) is not tuple):
        _fail('binding_mismatch')
    profiles = {}
    for name, endpoint in config.profiles.items():
        if (type(name) is not str or not name or type(endpoint) is not EndpointConfig
                or type(endpoint.features) is not dict):
            _fail('binding_mismatch')
        profiles[name] = {item.name: getattr(endpoint, item.name) for item in fields(EndpointConfig)}
        if profiles[name].get('supported_efforts') is None:
            profiles[name].pop('supported_efforts', None)
        else:
            profiles[name]['supported_efforts'] = list(endpoint.supported_efforts)
    value = {'profiles': profiles, 'routes': config.routes,
             'default_profile': config.default_profile,
             'allowed_tools': sorted(config.allowed_tools),
             'limits': {item.name: getattr(config.limits, item.name) for item in fields(RunLimits)},
             'tool_directories': [] if native else list(config.tool_directories),
             'cli_sandbox': {'mode': config.cli_sandbox.mode,
                             'runtime_roots': list(config.cli_sandbox.runtime_roots)}}
    if getattr(config.cli_sandbox, 'mode_is_default', False):
        value['cli_sandbox']['mode_is_default'] = True
    if getattr(config, 'required_guards', None):
        value['required_guards'] = config.required_guards
    try:
        owned = _host_snapshot(value)
        # Constructors recheck shallowly frozen dataclasses after caller mutation.
        _config_from_json(_encode(owned))
        return owned
    except Exception:
        _fail('binding_mismatch')


def _config_from_json(config_json):
    """Reconstruct a fresh execution config from the owned immutable record."""
    value = json.loads(config_json)
    sandbox = value['cli_sandbox']
    return RuntimeConfig(
        profiles={name: EndpointConfig(**endpoint) for name, endpoint in value['profiles'].items()},
        routes=value['routes'], default_profile=value['default_profile'],
        allowed_tools=frozenset(value['allowed_tools']), limits=RunLimits(**value['limits']),
        tool_directories=tuple(value['tool_directories']),
        cli_sandbox=CliSandboxConfig(runtime_roots=tuple(sandbox['runtime_roots']),
                                    **({} if sandbox.get('mode_is_default') else {'mode': sandbox['mode']})),
        **({'required_guards': value['required_guards']} if 'required_guards' in value else {}))


def _artifact_data(artifact):
    if isinstance(artifact, ProsaicArtifact):
        data = {'id': artifact.id, 'type': artifact.type, 'frontmatter': artifact.frontmatter,
                'body': artifact.body, 'resources': list(artifact.resources)}
        if getattr(artifact, 'rules', None) is not None or getattr(artifact, 'rule_issues', None) is not None:
            data.update(rules=list(artifact.rules or ()), ruleIssues=list(artifact.rule_issues or ()))
        return data
    if type(artifact) is dict:
        return artifact
    _fail('invalid_artifact')


def _artifact_snapshot(artifact, *, maximum_bytes=_STORAGE_BYTES, maximum_depth=_HOST_DEPTH,
                       maximum_nodes=_HOST_NODES, inline_id=None):
    try:
        if isinstance(artifact, ProsaicArtifact):
            if type(artifact.resources) not in (tuple, list):
                _fail('invalid_artifact')
            if len(artifact.resources) > maximum_nodes:
                _fail('limit_exceeded')
        data = _artifact_data(artifact)
        if inline_id is not None:
            if set(data) - {'type', 'frontmatter', 'body', 'resources'}:
                _fail('invalid_artifact')
            data = {'id': inline_id, **data}
        owned = snapshot_json(data, maximum_bytes=maximum_bytes, maximum_depth=maximum_depth,
                              maximum_nodes=maximum_nodes)
        if 'rule_admission_v1' not in ProsaicRuntime.capabilities and requires_rule_support(owned):
            _fail('policy_denied')
        result = ProsaicArtifact.from_inspection(owned)
        if not validate_artifact_definition(result.type, result.frontmatter)['ok']:
            _fail('invalid_artifact')
        return result
    except WorkflowAdmissionError:
        raise
    except Exception:
        _fail('invalid_artifact')


class WorkflowCatalog:
    """Host-approved content, captured independently of caller-owned containers."""
    def __init__(self, *, agents=None, schemas=None, public_metadata=None, ontology=None):
        agents = {} if agents is None else agents
        schemas = {} if schemas is None else schemas
        if not isinstance(agents, Mapping) or not isinstance(schemas, Mapping):
            _fail('invalid_definition')
        agent_values, schema_values = {}, {}
        for alias, artifact in agents.items():
            _alias(alias)
            agent_values[alias] = _encode(_artifact_data(_artifact_snapshot(artifact)))
        for alias, schema in schemas.items():
            _alias(alias)
            schema_values[alias] = _encode(_host_snapshot(schema))
        self._agents = MappingProxyType(agent_values)
        self._schemas = MappingProxyType(schema_values)
        from .discovery import ontology_metadata, public_metadata as snapshot_public_metadata
        self._public_metadata_json = snapshot_public_metadata(public_metadata,
                                                             agents=agent_values, schemas=schema_values)
        self._ontology_json = ontology_metadata(ontology, agents=agent_values)


class WorkflowBindings:
    """Native effective configuration and trusted registrations, without probes."""
    def __init__(self, *, config, custom_tools=None, validators=None,
                 operation_namespace=None, tool_journal=None, runtime_adapter=None,
                 guards=(), rule_project=None, rule_project_identity=None,
                 context_packs=None,feedback_catalog=None,repeatable_validators=None,tool_contracts=None,sub_agents=None,
                 rule_retries=1, correct_malformed_tool_calls=False,
                 provider_retries=0, close_at_round_limit=False):
        from .context_packs.bindings import ContextPackBindings,admit_options
        from .tool_contracts import ToolContracts
        if tool_contracts is not None and type(tool_contracts) is not ToolContracts: _fail('binding_mismatch')
        self._tool_contracts=tool_contracts.frozen_copy() if tool_contracts is not None else None
        self._sub_agents = sub_agents
        if sub_agents is not None:
            from .sub_agents import SubAgentBindingsV1
            if type(sub_agents) is not SubAgentBindingsV1 or runtime_adapter is not None:
                _fail('binding_mismatch')
            custom_tools = sub_agents.bind_tools(custom_tools)
        if context_packs is not None and type(context_packs) is not ContextPackBindings: _fail('binding_mismatch')
        self._context_packs=context_packs.frozen_copy() if context_packs is not None else None
        self._feedback_catalog,self._repeatable_validators=admit_options(feedback_catalog,repeatable_validators)
        recovery = RecoveryOptions(rule_retries, correct_malformed_tool_calls, provider_retries, close_at_round_limit)
        check_budgeted_retries(recovery, runtime_cap=True)  # Native steps always carry a reported-token budget.
        self._rule_bindings = RuleBindings.create(guards, rule_project, rule_project_identity, recovery=recovery)
        self._config_json = _encode(_config_payload(config, native=True))
        if runtime_adapter is not None:
            if type(runtime_adapter) is not RuntimeAdapter:
                _fail('binding_mismatch')
            recovery.check_runtime(runtime_adapter)
            runtime_adapter.validate_binding()
            if _encode(_config_payload(runtime_adapter.config)) != self._config_json:
                _fail('binding_mismatch')
        self._runtime_adapter = runtime_adapter
        operation = _operation_bindings(operation_namespace, tool_journal)
        self._operation_namespace = operation_namespace
        self._tool_journal = tool_journal
        self._operation_json = _encode(operation)
        try:
            self._tools = MappingProxyType(validate_custom_tools(custom_tools))
            values = dict(validators or {})
            for name, validator in values.items():
                _alias(name)
                if type(validator) is not Validator:
                    _fail('binding_mismatch')
            _host_snapshot({name: validator.version for name, validator in values.items()})
            self._validators = MappingProxyType(values)
            self._discovery_json = _encode(_host_snapshot({
                'tools': {name: {'version': tool.version, 'maxArgumentBytes': tool.max_argument_bytes,
                    'maxResultBytes': tool.max_result_bytes, 'authorizationRequired': tool.authorize is not None,
                    'parameters': json.loads(tool._schema_json)} for name, tool in self._tools.items()},
                'validators': {name: {'version': validator.version} for name, validator in values.items()},
            }))
        except WorkflowAdmissionError:
            raise
        except Exception:
            _fail('binding_mismatch')


@dataclass(frozen=True)
class WorkflowPolicy:
    allowed_agents: frozenset = frozenset()
    allowed_schemas: frozenset = frozenset()
    allowed_tools: frozenset = frozenset()
    allowed_validators: frozenset = frozenset()
    allowed_guards: frozenset = frozenset()
    allowed_model_tiers: frozenset = frozenset()
    allow_agent_composition: bool = False
    allow_inline_agents: bool = False
    max_steps: int = 64
    max_agent_steps: int = 32
    max_proposal_bytes: int = 262144
    max_json_depth: int = 64
    max_json_nodes: int = 65536
    max_artifact_bytes: int = 524288
    max_schema_bytes: int = 65536
    max_total_schema_bytes: int = 524288
    max_calls: int = 12
    max_visits: int = 4
    max_attempts: int = 2
    timeout_s: int = 180
    max_tokens: int = 32768
    max_run_s: int = 1800
    max_run_input_bytes: int = 65536
    max_human_response_bytes: int = 65536
    max_invocation_bytes: int = 262144
    max_output_bytes: int = 100000
    max_event_bytes: int = 65536
    max_metadata_bytes: int = 65536
    max_receipt_bytes: int = 1048576
    max_state_bytes: int = 4194304
    max_provider_requests_per_invocation: int | None = None
    max_tool_calls_per_invocation: int | None = None
    bounded_tool_recovery: bool = False
    allowed_direct_tools: frozenset = frozenset()
    allowed_terminal_tools: frozenset = frozenset()
    parallel_tools: object = None

    def __post_init__(self):
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name == 'parallel_tools':
                if value is not None:
                    from prosaic_runtime import ParallelToolPolicyV1
                    if type(value) is not ParallelToolPolicyV1:_fail('invalid_definition')
                    value.__post_init__()
                continue
            if item.name in _INVOCATION_CAPS:
                if value is not None and (type(value) is not int or value < 0):
                    _fail('invalid_definition')
                continue
            if item.name.startswith('allowed_'):
                if type(value) not in (frozenset, set, tuple, list):
                    _fail('invalid_definition')
                for name in value:
                    if item.name == 'allowed_model_tiers':
                        # Runtime routes are host names, not catalogue aliases.
                        if (type(name) is not str or not 1 <= len(name) <= 64
                                or any(unicodedata.category(char) in {'Cc', 'Cf', 'Cs'} for char in name)):
                            _fail('invalid_definition')
                    else:
                        _alias(name)
                object.__setattr__(self, item.name, frozenset(value))
            elif item.name.startswith('allow_') or item.name == 'bounded_tool_recovery':
                if type(value) is not bool:
                    _fail('invalid_definition')
            elif type(value) is not int or value <= 0:
                _fail('invalid_definition')
            elif item.name.endswith('_bytes') and value > _STORAGE_BYTES:
                _fail('limit_exceeded')
        if self.allowed_direct_tools - self.allowed_tools:
            _fail('policy_denied')
        if self.allowed_terminal_tools - self.allowed_tools:
            _fail('policy_denied')
        if self.max_output_bytes > 100000:
            _fail('limit_exceeded')

    def _identity(self):
        return {item.name: sorted(getattr(self, item.name)) if item.name.startswith('allowed_')
                else (getattr(self,item.name).to_dict() if item.name=='parallel_tools' else getattr(self, item.name)) for item in fields(self)
                if (item.name!='parallel_tools' or self.parallel_tools is not None)
                and (item.name not in _INVOCATION_CAPS or getattr(self, item.name) is not None)
                and (item.name != 'bounded_tool_recovery' or getattr(self, item.name))
                and (item.name not in {'allowed_direct_tools', 'allowed_terminal_tools', 'allowed_guards'} or getattr(self, item.name))}

    def schema_profile(self, human=False):
        return {'version': 1, 'dialect': '2020-12', 'refs': 'acyclic-local-static',
                'maximum_depth': self.max_json_depth, 'maximum_nodes': self.max_json_nodes,
                'maximum_schema_bytes': self.max_schema_bytes,
                'maximum_instance_bytes': self.max_human_response_bytes if human else self.max_output_bytes}


@dataclass(frozen=True)
class _AdmissionRecord:
    original_seal: str
    config_json: str
    policy: WorkflowPolicy
    tools: Mapping
    validators: Mapping
    validator_versions: Mapping
    content_json: str
    operation_namespace: str | None = None
    tool_journal: object = None
    operation_json: str = '{}'
    runtime_adapter: object = None


def _identity_payload(workflow, policy, *, operation=None, adapter=None, identity=None):
    """Material sealed by native admission; ``identity`` exists only for test helpers."""
    # Resolved at call time so a patched module-level runtime_identity still applies.
    identity = runtime_identity if identity is None else identity
    # ALWAYS bound mutable execution objects before digest/asdict consumers.
    definition = snapshot_json(workflow.definition,
        # Original UTF-8 proposals may expand under the historic ASCII seal
        # encoding; normalized graph defaults also consume bounded overhead.
        maximum_bytes=min(_STORAGE_BYTES, policy.max_proposal_bytes * 6 + 4096),
        maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes)
    expected_schemas = {name for name, step in definition.get('steps', {}).items()
                        if type(step) is dict and (step.get('kind') in {'agent', 'tool'}
                            or step.get('kind') == 'pause' and 'response_schema' in step)}
    if (type(workflow.schemas) is not dict or len(workflow.schemas) > policy.max_steps
            or set(workflow.schemas) != expected_schemas):
        _fail('identity_mismatch')
    for name in workflow.schemas:
        _alias(name)
    # Depth and node budgets apply per resolved root. The internal map has only
    # bounded, normalized step keys; the aggregate byte budget counts bodies.
    schemas = {}
    total_schema_bytes = 0
    for name, schema in workflow.schemas.items():
        remaining = policy.max_total_schema_bytes - total_schema_bytes
        if remaining <= 0:
            _fail('limit_exceeded')
        owned = snapshot_json(schema, maximum_bytes=min(policy.max_schema_bytes, remaining),
                              maximum_depth=policy.max_json_depth,
                              maximum_nodes=policy.max_json_nodes)
        total_schema_bytes += len(_encode(owned).encode())
        schemas[name] = owned
    artifacts = {}
    total = 0
    for name, artifact in workflow.artifacts.items():
        owned = _artifact_snapshot(artifact, maximum_bytes=policy.max_artifact_bytes,
                                  maximum_depth=policy.max_json_depth,
                                  maximum_nodes=policy.max_json_nodes)
        total += len(_encode(_artifact_data(owned)).encode())
        if total > policy.max_artifact_bytes:
            _fail('limit_exceeded')
        artifacts[name] = owned.digest
    config = _config_from_json(_encode(_config_payload(workflow.config)))
    descriptors = snapshot_json(workflow.tool_descriptors, maximum_bytes=_STORAGE_BYTES,
                                maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes)
    if operation is None:
        record = getattr(workflow, '_admission', None)
        operation = (_operation_bindings(record.operation_namespace, record.tool_journal)
                     if type(record) is _AdmissionRecord else {})
    if adapter is None:
        record = getattr(workflow, '_admission', None)
        declared = record.runtime_adapter if type(record) is _AdmissionRecord else None
        adapter = declared.descriptor if declared is not None else None
    from .context_packs.bindings import material as context_material
    from .tool_contracts import material as tool_contract_material
    from .parallel_tools import parallel_material
    return {**rule_material(workflow), **context_material(workflow), **tool_contract_material(workflow), **parallel_material(workflow), 'workflow': definition,
            'runtime': identity(config),
            'schemas': schemas, 'prose': artifacts,
            **({'custom_tools': descriptors} if descriptors else {}),
            **({'operation_bindings': operation} if operation else {}),
            **({'runtime_adapter': adapter} if adapter is not None else {}),
            'admission': {'version': 1, 'profile': 1, 'policy': policy._identity()}}


class _NativeWorkflow(Workflow):
    """Fixed native origin survives missing records and caller path mutation."""
    @property
    def tool_descriptors(self):
        record = getattr(self, '_admission', None)
        policy = record.policy if type(record) is _AdmissionRecord else None
        return snapshot_json(self._tool_descriptors, maximum_bytes=_STORAGE_BYTES,
                             maximum_depth=policy.max_json_depth if policy else 64,
                             maximum_nodes=policy.max_json_nodes if policy else 65536)

    def current_fingerprint(self):
        return digest(self._fingerprint_payload())

    def _fingerprint_payload(self, identity=None):
        record = getattr(self, '_admission', None)
        if type(record) is not _AdmissionRecord:
            _fail('identity_mismatch')
        return _identity_payload(self, record.policy, identity=identity)

    def snapshot(self):
        return {}


def _policy_graph(workflow, policy, *, inline_names=frozenset()):
    from prosaic_runtime.terminal import admit_terminal_tools
    steps = workflow.definition['steps']
    if len(steps) > policy.max_steps:
        _fail('limit_exceeded')
    count = sum(step.get('kind') == 'agent' for step in steps.values())
    if count > policy.max_agent_steps:
        _fail('limit_exceeded')
    if count > 1 and not policy.allow_agent_composition:
        _fail('policy_denied')
    for name, step in steps.items():
        try:
            names = set(step.get('tools', ())) if step.get('kind') == 'agent' else (
                {step['tool']} if step.get('kind') == 'tool' else set())
            if step.get('kind') == 'agent':
                names &= requested_tools(workflow.artifacts[name].frontmatter.get('tools'))
            admit_terminal_tools(workflow.custom_tools, names & workflow.config.allowed_tools,
                policy.allowed_terminal_tools, supported=step.get('kind') == 'agent')
        except ValueError:
            _fail('policy_denied')
        location = lambda field: logical_location('definition', 'steps', logical_alias(name), field)
        _alias(name)
        if step.get('max_visits', workflow.definition['limits']['max_visits']) > policy.max_visits:
            _fail('limit_exceeded', location('max_visits'))
        for index, validator in enumerate(step.get('validators', [])):
            if validator not in policy.allowed_validators:
                _fail('policy_denied', logical_location('definition', 'steps', logical_alias(name), 'validators', index))
        if step.get('kind') == 'agent':
            if step['agent'] not in policy.allowed_agents and step['agent'] not in inline_names:
                _fail('policy_denied', location('agent'))
            if step['schema'] not in policy.allowed_schemas:
                _fail('policy_denied', location('schema'))
            if set(step.get('tools', [])) - policy.allowed_tools:
                _fail('policy_denied', location('tools'))
            if step.get('max_attempts', policy.max_attempts) > policy.max_attempts:
                _fail('limit_exceeded', location('max_attempts'))
            tier = workflow.artifacts[name].frontmatter.get('model_tier')
            if tier is not None and tier not in policy.allowed_model_tiers:
                _fail('policy_denied', location('agent'))
        elif step.get('kind') == 'tool':
            if step['tool'] not in policy.allowed_direct_tools or step['schema'] not in policy.allowed_schemas:
                _fail('policy_denied', location('tool'))
        elif 'response_schema' in step and step['response_schema'] not in policy.allowed_schemas:
            _fail('policy_denied', location('response_schema'))


class WorkflowFactory:
    def __init__(self, *, catalog, bindings, policy):
        if (type(catalog) is not WorkflowCatalog or type(bindings) is not WorkflowBindings
                or type(policy) is not WorkflowPolicy):
            _fail('binding_mismatch')
        self._agents = MappingProxyType(dict(catalog._agents))
        self._schemas = MappingProxyType(dict(catalog._schemas))
        self._rule_bindings = bindings._rule_bindings
        self._tool_contracts=bindings._tool_contracts
        self._sub_agents=bindings._sub_agents
        self._context_packs=bindings._context_packs
        self._feedback_catalog=dict(bindings._feedback_catalog)
        self._repeatable_validators=bindings._repeatable_validators
        self._runtime_adapter = bindings._runtime_adapter
        self._config_json = bindings._config_json
        self._tools = MappingProxyType(dict(bindings._tools))
        self._validators = MappingProxyType(dict(bindings._validators))
        self._discovery_json = bindings._discovery_json
        self._operation_namespace = bindings._operation_namespace
        self._tool_journal = bindings._tool_journal
        self._operation_json = bindings._operation_json
        self._check_operation_bindings()
        self._policy = policy
        self._public_metadata_json = catalog._public_metadata_json
        self._ontology_json = catalog._ontology_json
        if self._ontology_json is not None:
            annotated_tools = json.loads(self._ontology_json)['tools'].keys()
            if (annotated_tools - self._tools.keys()
                    or self._sub_agents is not None and annotated_tools & self._sub_agents._tools.keys()):
                _fail('unknown_reference')
        metadata = json.loads(self._public_metadata_json)
        public_packs=metadata.get('contextPacks',{})
        if public_packs and (self._context_packs is None or set(public_packs)-self._context_packs.specs.keys()):
            _fail('unknown_reference')
        for category, known in (('tools', self._tools), ('validators', self._validators)):
            if set(metadata.get(category, {})) - known.keys():
                _fail('unknown_reference')

    def _check_operation_bindings(self):
        current = _operation_bindings(self._operation_namespace, self._tool_journal)
        if _encode(current) != self._operation_json:
            _fail('binding_mismatch')
        return current

    def _frozen_copy(self):
        """Snapshot private execution bindings without invoking host callbacks."""
        try:
            self._check_operation_bindings()
            def decoded(text):
                return parse_bounded_json(text, maximum_bytes=_STORAGE_BYTES,
                    maximum_depth=_HOST_DEPTH, maximum_nodes=_HOST_NODES)
            catalog = WorkflowCatalog(
                agents={name: decoded(text) for name, text in self._agents.items()},
                schemas={name: decoded(text) for name, text in self._schemas.items()},
                public_metadata=({'contextPacks':{alias:{'description':''}
                    for alias in decoded(self._public_metadata_json).get('contextPacks',{})}}
                    if self._context_packs is not None else None))
            from .mcp_tools import selected_mcp
            tools = {}
            registered = validate_custom_tools(self._tools)
            preserve_contracts = bool(selected_mcp(registered, registered)) or self._sub_agents is not None
            for name, tool in registered.items():
                if self._sub_agents is not None and name in self._sub_agents._tools:
                    continue
                contracts = (dict(result_contract=tool.result_contract, event_policy=tool.event_policy,
                                  parallel_read=tool.parallel_read) if preserve_contracts else {})
                tools[name] = CustomTool(tool.name, tool.description, decoded(tool._schema_json),
                    tool.handler, tool.version, max_argument_bytes=tool.max_argument_bytes,
                    max_result_bytes=tool.max_result_bytes, authorize=tool.authorize,
                    with_context=tool.with_context, operation_key=tool.operation_key, terminal=tool.terminal,
                    **contracts)
            validators = {}
            for name, value in self._validators.items():
                if type(value) is not Validator:
                    _fail('binding_mismatch')
                validators[name] = Validator(value.version, value.check)
            if type(self._policy) is not WorkflowPolicy:
                _fail('binding_mismatch')
            policy = WorkflowPolicy(**self._policy._identity())
            bindings = WorkflowBindings(config=_config_from_json(_encode(decoded(self._config_json))),
                                        custom_tools=tools, validators=validators,
                                        guards=self._rule_bindings.guards, rule_project=self._rule_bindings.project,
                                        rule_project_identity=self._rule_bindings.identity,
                                        **self._rule_bindings.recovery.runtime_options(),
                                        tool_contracts=self._tool_contracts,sub_agents=self._sub_agents,
                                        context_packs=self._context_packs.frozen_copy() if self._context_packs is not None else None,
                                        feedback_catalog=self._feedback_catalog,repeatable_validators=self._repeatable_validators,
                                        operation_namespace=self._operation_namespace,
                                        tool_journal=self._tool_journal, runtime_adapter=self._runtime_adapter)
            return WorkflowFactory(catalog=catalog, bindings=bindings, policy=policy)
        except WorkflowAdmissionError:
            raise
        except Exception:
            _fail('binding_mismatch')

    def _bundle_material(self):
        """Complete private versioned material; public discovery is not identity."""
        if self._runtime_adapter is not None:
            _fail('binding_mismatch')  # Host callbacks cannot be serialized into a bundle.
        runtime = runtime_identity(_config_from_json(self._config_json))
        if 'cli_sandbox' in runtime:
            # The admitted config identity retains this supported tuple for
            # historic workflow seals. Bundle material must be plain JSON.
            runtime['cli_sandbox']['runtime_roots'] = list(runtime['cli_sandbox']['runtime_roots'])
        operation = self._check_operation_bindings()
        return _host_snapshot({'version': 1,
            **({'toolContractV1': self._tool_contracts.descriptor()} if self._tool_contracts is not None else {}),
            **({'subAgentsV1': self._sub_agents.descriptor()} if self._sub_agents is not None else {}),
            **({'context_pack_bindings':self._context_packs.readmit(),
                'context_feedback':self._feedback_catalog,'repeatable_validators':list(self._repeatable_validators),
                'public_context_packs':sorted(json.loads(self._public_metadata_json).get('contextPacks',{}))} if self._context_packs is not None else {}),
            **({'rule_bindings': self._rule_bindings.bundle_material()} if self._rule_bindings.bundle_material() else {}),
            **({'operation_bindings': operation} if operation else {}),
            'agents': {name: json.loads(text) for name, text in self._agents.items()},
            'schemas': {name: json.loads(text) for name, text in self._schemas.items()},
            'policy': self._policy._identity(),
            'runtime': runtime,
            'tools': custom_descriptors(self._tools),
            'validators': {name: value.version for name, value in self._validators.items()}})

    def _proposal_envelope(self, text):
        """Own the original UTF-8 envelope separately from normalized admission."""
        policy = self._policy
        # Default ASCII snapshots can expand valid compact UTF-8 by up to 6x.
        # Keep transport and canonical retention at the host's proposal cap.
        expanded_bytes = min(_STORAGE_BYTES, policy.max_proposal_bytes * 6)
        envelope = parse_bounded_json(text, maximum_bytes=policy.max_proposal_bytes,
            maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes,
            maximum_snapshot_bytes=expanded_bytes)
        if (type(envelope) is not dict or set(envelope) - {'definition', 'inline_agents'}
                or 'definition' not in envelope
                or 'inline_agents' in envelope and type(envelope['inline_agents']) is not dict):
            _fail('invalid_definition')
        return envelope

    def _admit_envelope(self, envelope):
        """Normalize a separately owned, already bounded original envelope."""
        policy = self._policy
        owned = snapshot_json(envelope, maximum_bytes=min(_STORAGE_BYTES, policy.max_proposal_bytes * 6),
            maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes)
        try:
            self._check_proposal_context(owned['definition'])
            workflow = self._build(owned['definition'], owned.get('inline_agents', {}))
        except WorkflowAdmissionError:
            raise
        except GraphAdmissionError as exc:
            _fail('invalid_definition', exc.location)
        except Exception:
            _fail('invalid_definition')
        return workflow

    def describe(self, *, include_schemas=False, include_ontology=False, maximum_bytes=262_144):
        """Return an owned policy projection with optional schemas and ontology."""
        from .discovery import describe
        return describe(self, include_schemas=include_schemas, include_ontology=include_ontology,
                        maximum_bytes=maximum_bytes)

    def proposal_schema(self, *, maximum_bytes=262_144):
        """Return structural authoring guidance; build_json remains authoritative."""
        from .discovery import proposal_schema
        return proposal_schema(self, maximum_bytes=maximum_bytes)

    def build_json(self, text):
        envelope = parse_bounded_json(text, maximum_bytes=self._policy.max_proposal_bytes,
            maximum_depth=self._policy.max_json_depth, maximum_nodes=self._policy.max_json_nodes)
        if type(envelope) is not dict or set(envelope) - {'definition', 'inline_agents'} or 'definition' not in envelope:
            _fail('invalid_definition')
        if 'inline_agents' in envelope and type(envelope['inline_agents']) is not dict:
            _fail('invalid_definition')
        self._check_proposal_context(envelope['definition'])
        return self.build(envelope['definition'], inline_agents=envelope.get('inline_agents'))

    def _check_proposal_context(self,definition):
        if type(definition) is not dict or {'contextPacks','agentContextPacks'} & definition.keys():
            _fail('invalid_definition')
        public=json.loads(self._public_metadata_json).get('contextPacks',{})
        steps=definition.get('steps',{})
        if type(steps) is not dict: _fail('invalid_definition')
        for name,step in steps.items():
            if type(step) is not dict: _fail('invalid_definition')
            if self._sub_agents is not None:
                aliases = self._sub_agents._tools.keys()
                if (set(step.get('tools', ())) & aliases or step.get('tool') in aliases
                        or step.get('initial_tool') in aliases):
                    _fail('unknown_reference')
            if 'contextPack' in step and (type(step['contextPack']) is not str or step['contextPack'] not in public):
                _fail('unknown_reference',logical_location('definition','steps',logical_alias(name),'contextPack'))

    def build(self, definition, *, inline_agents=None):
        policy = self._policy
        envelope = snapshot_json({'definition': definition,
                                  'inline_agents': {} if inline_agents is None else inline_agents},
            maximum_bytes=policy.max_proposal_bytes, maximum_depth=policy.max_json_depth,
            maximum_nodes=policy.max_json_nodes)
        try:
            return self._build(envelope['definition'], envelope['inline_agents'])
        except WorkflowAdmissionError:
            raise
        except GraphAdmissionError as exc:
            _fail('invalid_definition', exc.location)
        except Exception:
            _fail('invalid_definition')

    def _build(self, definition, inline_agents):
        policy = self._policy
        operation = self._check_operation_bindings()
        if type(definition) is not dict or type(inline_agents) is not dict:
            _fail('invalid_definition')
        if 'resources' in definition:
            _fail('resource_not_bound', logical_location('definition', 'resources'))
        if set(definition) - {'version', 'name', 'start', 'limits', 'steps', 'contextPacks', 'agentContextPacks'}:
            _fail('invalid_definition', logical_location('definition', '*'))
        if inline_agents and not policy.allow_inline_agents:
            _fail('policy_denied')
        if set(inline_agents) & self._agents.keys():
            _fail('invalid_artifact')
        for alias in inline_agents:
            _alias(alias)
        steps = definition.get('steps')
        if type(steps) is not dict or any(type(step) is not dict for step in steps.values()):
            _fail('invalid_definition')
        if len(steps) > policy.max_steps:
            _fail('limit_exceeded')
        count = sum(step.get('kind') == 'agent' for step in steps.values())
        if count > policy.max_agent_steps:
            _fail('limit_exceeded')
        if count > 1 and not policy.allow_agent_composition:
            _fail('policy_denied')
        limits = definition.setdefault('limits', {})
        if type(limits) is not dict:
            _fail('invalid_definition')
        for name in ('max_calls', 'max_visits', 'timeout_s', 'max_tokens', 'max_run_s'):
            cap = getattr(policy, name)
            value = limits.setdefault(name, cap)
            if type(value) is not int or value <= 0:
                _fail('invalid_definition', logical_location('definition', 'limits', name))
            if value > cap:
                _fail('limit_exceeded', logical_location('definition', 'limits', name))
        for name in CAPS:
            cap = getattr(policy, name)
            if name in limits:
                if cap is None or type(limits[name]) is not int or not 0 <= limits[name] <= cap:
                    _fail('limit_exceeded')
        config = _config_from_json(self._config_json)
        artifacts, schemas, used_inline = {}, {}, set()
        schema_total = artifact_total = 0
        for name, step in steps.items():
            location = lambda field: logical_location('definition', 'steps', logical_alias(name), field)
            if 'resources' in step:
                _fail('resource_not_bound', location('resources'))
            for forbidden in ('acquisition', 'read_roots', 'require_reads'):
                if forbidden in step:
                    _fail('resource_not_bound', location(forbidden))
            if step.get('kind') == 'agent':
                alias = step.get('agent')
                _alias(alias, location('agent'))
                if alias in inline_agents:
                    data = inline_agents[alias]
                    if type(data) is not dict:
                        _fail('invalid_artifact')
                    if artifact_total + len(_encode({'id': alias, **data})) > policy.max_artifact_bytes:
                        _fail('limit_exceeded')
                    artifact = _artifact_snapshot(data, maximum_bytes=policy.max_artifact_bytes,
                        maximum_depth=policy.max_json_depth, maximum_nodes=policy.max_json_nodes,
                        inline_id=alias)
                    used_inline.add(alias)
                elif alias in self._agents:
                    if artifact_total + len(self._agents[alias]) > policy.max_artifact_bytes:
                        _fail('limit_exceeded')
                    artifact = _artifact_snapshot(json.loads(self._agents[alias]),
                        maximum_bytes=policy.max_artifact_bytes, maximum_depth=policy.max_json_depth,
                        maximum_nodes=policy.max_json_nodes)
                else:
                    _fail('unknown_reference', location('agent'))
                artifact_total += len(_encode(_artifact_data(artifact)))
                if artifact_total > policy.max_artifact_bytes:
                    _fail('limit_exceeded')
                try:
                    validate_execution_artifact(artifact, config)
                    if requested_tools(artifact.frontmatter.get('tools')) - BUILTIN_TOOLS - self._tools.keys():
                        _fail('invalid_artifact')
                except WorkflowAdmissionError:
                    raise
                except Exception:
                    _fail('invalid_artifact')
                artifacts[name] = artifact
                step.setdefault('max_attempts', policy.max_attempts)
            schema_alias = step.get('schema') if step.get('kind') in {'agent', 'tool'} else step.get('response_schema')
            if schema_alias is not None:
                _alias(schema_alias, location('schema' if step.get('kind') in {'agent', 'tool'} else 'response_schema'))
                if schema_alias not in self._schemas:
                    _fail('unknown_reference', location('schema' if step.get('kind') in {'agent', 'tool'} else 'response_schema'))
                try:
                    schema = admit_schema(json.loads(self._schemas[schema_alias]), profile=policy.schema_profile())
                except WorkflowAdmissionError as exc:
                    _fail(exc.code, location('schema' if step.get('kind') in {'agent', 'tool'} else 'response_schema'))
                schema_total += len(_encode(schema).encode())
                if schema_total > policy.max_total_schema_bytes:
                    _fail('limit_exceeded')
                schemas[name] = schema
        if set(inline_agents) != used_inline:
            _fail('invalid_artifact')
        needed = {validator for step in steps.values() for validator in step.get('validators', [])}
        if needed - self._validators.keys():
            for name, step in steps.items():
                for index, validator in enumerate(step.get('validators', [])):
                    if validator not in self._validators:
                        _fail('binding_mismatch', logical_location('definition', 'steps',
                            logical_alias(name), 'validators', index))
        workflow = _NativeWorkflow(None, definition, config, artifacts, schemas, '',
                                   custom_tools=self._tools, allowed_direct_tools=policy.allowed_direct_tools)
        workflow._parallel_tool_policy=policy.parallel_tools
        workflow._tool_contracts=self._tool_contracts.frozen_copy() if self._tool_contracts is not None else None
        workflow._sub_agents = self._sub_agents
        workflow._rule_bindings = RuleBindings(self._rule_bindings.guards, self._rule_bindings.project,
            self._rule_bindings.identity, policy.allowed_guards, self._rule_bindings.recovery)
        # Only enforced-rule graphs gain explicit host defaults, preserving old seals.
        from prosaic_runtime.rules import artifact_rules
        parsed_rules = [artifact_rules(a) for a in artifacts.values()]
        if self._tool_contracts is not None or self._context_packs is not None or config.required_guards or any(issues or any(entry.get('kind') == 'enforce' for entry in entries)
                for entries, issues in parsed_rules):
            for name in CAPS:
                if name not in limits and getattr(policy, name) is not None:
                    limits[name] = getattr(policy, name)
        rule_material(workflow)
        from .context_packs.bindings import attach,validate_workflow as context_nodes
        attach(workflow,self._context_packs,feedback_catalog=self._feedback_catalog if self._context_packs is not None else None,
            repeatable_validators=self._repeatable_validators if self._context_packs is not None else None)
        if self._tool_contracts is not None and self._runtime_adapter is not None: _fail('binding_mismatch')
        if context_nodes(workflow) and self._runtime_adapter is not None: _fail('binding_mismatch')
        if rule_material(workflow) and self._runtime_adapter is not None:
            _fail('binding_mismatch')
        descriptors = custom_descriptors(self._tools)
        demanded = validate_resolved_workflow(workflow, descriptors=descriptors,
                                               profile=policy.schema_profile(), native=True)
        _policy_graph(workflow, policy, inline_names=frozenset(used_inline))
        workflow._tool_descriptors = demanded
        if self._sub_agents is not None and not demanded.keys() & self._sub_agents._tools.keys():
            workflow._sub_agents = None
        if any(item.get('journaled') for item in demanded.values()) and (
                self._tool_journal is None or self._operation_namespace is None):
            _fail('binding_mismatch')
        payload = _identity_payload(workflow, policy, operation=operation,
            adapter=self._runtime_adapter.descriptor if self._runtime_adapter is not None else None)
        seal = digest(payload)
        workflow.fingerprint = seal
        workflow._admission = _AdmissionRecord(seal, self._config_json, policy, self._tools,
            MappingProxyType({name: self._validators[name] for name in needed}),
            MappingProxyType({name: self._validators[name].version for name in sorted(needed)}),
            _encode(payload), self._operation_namespace, self._tool_journal, self._operation_json, self._runtime_adapter)
        return workflow


def _check_adapter(workflow, runtime, descriptors, *, native):
    check_rule_runtime(workflow, runtime)
    if runtime is not None:
        from .tool_contracts import material as tool_contract_material
        tool_contract_material(workflow, runtime)
        from .mcp_tools import selected_mcp, validate_workflow_mcp
        if validate_workflow_mcp(workflow, descriptors, runtime):
            if type(runtime) is not ProsaicRuntime or selected_mcp(
                    runtime._custom_tools, descriptors) != selected_mcp(workflow.custom_tools, descriptors):
                _fail('binding_mismatch')
        from .parallel_tools import parallel_material
        parallel_material(workflow,runtime)
    if runtime is None:
        return
    if any(step.get('kind') == 'tool' for step in workflow.definition['steps'].values()):
        if ('direct_tool_v1' not in getattr(runtime, 'capabilities', ())
                or not callable(getattr(runtime, 'run_tool', None))):
            _fail('binding_mismatch')
    if native:
        declared = workflow._admission.runtime_adapter
        if declared is not None:
            if type(runtime) is not RuntimeAdapter or runtime.descriptor != declared.descriptor:
                _fail('binding_mismatch')
            runtime.validate_binding()
        elif type(runtime) is not ProsaicRuntime:
            _fail('binding_mismatch')
        if runtime.cli_tool_names:
            _fail('binding_mismatch')
    if native:
        record = workflow._admission
        required = {'invocation_budgets_v1', 'tool_context_v1'}
        if record.policy.allowed_terminal_tools:
            required.add('terminal_tool_v1')
        if record.policy.bounded_tool_recovery:
            required.update({'tool_outcomes_v1', 'bounded_tool_recovery_v1'})
        if record.tool_journal is not None or any(d.get('journaled') for d in descriptors.values()):
            required.add('tool_journal_v1')
        if required - getattr(runtime, 'capabilities', frozenset()):
            _fail('binding_mismatch')
    actual_config = getattr(runtime, 'config', None)
    if native or isinstance(actual_config, RuntimeConfig):
        if _encode(_config_payload(actual_config)) != _encode(_config_payload(workflow.config)):
            _fail('binding_mismatch')
    if descriptors:
        if 'custom_tools_v1' not in getattr(runtime, 'capabilities', ()):
            _fail('binding_mismatch')
        actual = getattr(runtime, 'tool_descriptors', {})
        if any(actual.get(name) != expected for name, expected in descriptors.items()):
            _fail('binding_mismatch')


def admit_workflow(workflow, *, runtime=None, validators=None):
    """Readmit current content without repairing identity or invoking callbacks."""
    try:
        if isinstance(workflow, _NativeWorkflow):
            record = getattr(workflow, '_admission', None)
            if type(record) is not _AdmissionRecord or workflow.path is not None or workflow.acquisitions:
                _fail('identity_mismatch')
            if _encode(_operation_bindings(record.operation_namespace, record.tool_journal)) != record.operation_json:
                _fail('binding_mismatch')
            if workflow.allowed_direct_tools != record.policy.allowed_direct_tools:
                _fail('identity_mismatch')
            current = _identity_payload(workflow, record.policy)
            if (workflow.fingerprint != record.original_seal or digest(current) != record.original_seal
                    or _encode(current) != record.content_json
                    or _encode(_config_payload(workflow.config)) != record.config_json):
                _fail('identity_mismatch')
            demanded = validate_resolved_workflow(workflow, descriptors=custom_descriptors(record.tools),
                profile=record.policy.schema_profile(), native=True)
            if demanded != workflow.tool_descriptors:
                _fail('binding_mismatch')
            _check_adapter(workflow, runtime, demanded, native=True)
            selected = record.validators if validators is None else validators
            if any(type(selected.get(name)) is not Validator or selected[name].version != version
                   for name, version in record.validator_versions.items()):
                _fail('binding_mismatch')
            return record
        if not isinstance(workflow, Workflow):
            _fail('invalid_definition')
        registered = custom_descriptors(validate_custom_tools(workflow.custom_tools))
        registered.update(getattr(workflow, '_registered_descriptors', {}))
        if runtime is not None:
            registered.update(getattr(runtime, 'tool_descriptors', {}))
        demanded = validate_resolved_workflow(workflow, descriptors=registered, profile=None, native=False)
        if demanded != workflow.tool_descriptors:
            _fail('binding_mismatch')
        if workflow.current_fingerprint() != workflow.fingerprint:
            _fail('identity_mismatch')
        _check_adapter(workflow, runtime, demanded, native=False)
        return None
    except WorkflowAdmissionError:
        raise
    except Exception:
        _fail('invalid_definition')
