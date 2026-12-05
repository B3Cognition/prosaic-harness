"""Load a small declarative graph; Python owns interpretation and authority."""
from dataclasses import asdict, dataclass, field, replace
from copy import deepcopy
from types import MappingProxyType
import hashlib
import json
from pathlib import Path
import re

from jsonschema.exceptions import SchemaError
import yaml
from prosaic_runtime import RuntimeConfig, ProsaicRuntime, RunPolicy
from prosaic_runtime.artifacts import inspect_artifact
from prosaic_runtime.policy import READ_TOOLS, BUILTIN_TOOLS, requested_tools
from .store import parse_json, read_bytes
from .errors import WorkflowAdmissionError
from .admission_data import snapshot_json
from .graph_admission import validate_resolved_workflow, validate_initial_tool
from .workflow_rules import RuleBindings, material as rule_material, CAPS


def digest(value):
    """SHA-256 hex digest of the canonical (sorted-key, finite) JSON form of ``value``."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def runtime_identity(config):
    """JSON identity of a Runtime config as sealed into workflow fingerprints.

    Every profile ``base_url`` is included verbatim, so a different endpoint
    always yields a different fingerprint.
    """
    value = asdict(config) | {'allowed_tools': sorted(config.allowed_tools)}
    for endpoint in value.get('profiles', {}).values():
        if endpoint.get('supported_efforts') is None:
            endpoint.pop('supported_efforts', None)
    if not value.get('tool_directories'):
        value.pop('tool_directories', None)
    if not value.get('required_guards'):
        value.pop('required_guards', None)
    # An omitted CLI policy used off before Runtime 0.9.27. Keep its seal when
    # there are no CLI manifests, including in native bundles.
    sandbox = value.get('cli_sandbox')
    if sandbox and not config.tool_directories and getattr(config.cli_sandbox, 'mode_is_default', False):
        sandbox['mode'] = 'off'
    if sandbox == {'mode': 'off', 'runtime_roots': ()}:
        value.pop('cli_sandbox')
    return value


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if key in result:
            raise ValueError(f'duplicate workflow key: {key}')
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def positive(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f'{name} must be a positive integer')


def local(root, value):
    if not isinstance(value, str):
        raise ValueError('file paths must be strings')
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError('workflow file path escapes its directory')
    return path


@dataclass
class Workflow:
    path: Path
    definition: dict
    config: RuntimeConfig
    artifacts: dict
    schemas: dict
    fingerprint: str
    acquisitions: dict = field(default_factory=dict)
    custom_tools: dict = field(default_factory=dict)
    _tool_descriptors: dict = field(default_factory=dict, repr=False)
    allowed_direct_tools: frozenset = frozenset()
    _rule_bindings: RuleBindings = field(default_factory=RuleBindings, repr=False)

    def prepare_inputs(self, inputs):
        """Own and bound native input data before the host reserves a run.

        ALWAYS repeat workflow admission without executing host bindings.
        NEVER reserve storage or invoke a Runtime, validator or probe here.
        """
        from .factory import admit_workflow
        admission = admit_workflow(self)
        if admission is None:
            raise WorkflowAdmissionError('binding_mismatch') from None
        return snapshot_json(inputs, maximum_bytes=admission.policy.max_run_input_bytes,
                             maximum_depth=admission.policy.max_json_depth,
                             maximum_nodes=admission.policy.max_json_nodes)

    @property
    def tool_descriptors(self):
        return deepcopy(self._tool_descriptors)

    @property
    def _registered_descriptors(self):
        """Owned preparation metadata; reads cannot mutate the loader snapshot."""
        return json.loads(getattr(self, '_registered_descriptors_json', '{}'))

    def current_fingerprint(self):
        return digest(self._fingerprint_payload())

    def _fingerprint_payload(self, identity=None):
        """Material sealed as ``fingerprint``; ``identity`` exists only for test helpers."""
        # Resolved at call time so a patched module-level runtime_identity still applies.
        identity = runtime_identity if identity is None else identity
        from .context_packs.bindings import material as context_material
        from .tool_contracts import material as tool_contract_material
        from .parallel_tools import parallel_material
        from .mcp_tools import yaml_operation_material
        return {'workflow': self.definition, 'runtime': identity(self.config),
                       **rule_material(self), **yaml_operation_material(self), **context_material(self), **tool_contract_material(self), **parallel_material(self), 'schemas': self.schemas, 'prose': {name: a.digest for name, a in self.artifacts.items()},
                       **({'acquisitions': {name: a.digest for name, a in self.acquisitions.items()}} if self.acquisitions else {}),
                       **({'custom_tools': self.tool_descriptors} if self._tool_descriptors else {}),
                       **({'allowed_direct_tools': sorted(self.allowed_direct_tools)} if self.allowed_direct_tools else {})}

    def snapshot(self):
        evidence = {}
        for name in self.definition.get('evidence', []):
            content = read_bytes(self.path.parent / name, maximum=65_536)
            evidence[name] = {'sha256': hashlib.sha256(content).hexdigest(), 'text': content.decode('utf-8')}
        if sum(len(v['text'].encode()) for v in evidence.values()) > 131_072:
            raise ValueError('declared evidence exceeds total size limit')
        return evidence

    @classmethod
    def load(cls, path, *, executable='prosaic', custom_tools=None, allowed_direct_tools=frozenset(), guards=(),
             context_packs=None,feedback_catalog=None,repeatable_validators=None,tool_contracts=None,parallel_tools=None,
             operation_namespace=None,tool_journal=None,sub_agents=None,
             rule_retries=1, correct_malformed_tool_calls=False,
             provider_retries=0, close_at_round_limit=False):
        try:
            return cls._load(path, executable=executable, custom_tools=custom_tools, allowed_direct_tools=allowed_direct_tools, guards=guards,
                context_packs=context_packs,feedback_catalog=feedback_catalog,repeatable_validators=repeatable_validators,tool_contracts=tool_contracts,parallel_tools=parallel_tools,
                operation_namespace=operation_namespace,tool_journal=tool_journal,sub_agents=sub_agents,
                rule_retries=rule_retries,correct_malformed_tool_calls=correct_malformed_tool_calls,
                provider_retries=provider_retries,close_at_round_limit=close_at_round_limit)
        except WorkflowAdmissionError as exc:
            if exc.code == 'invalid_schema':
                raise ValueError('invalid workflow definition: schema must be valid and support internal references only') from None
            raise
        except (yaml.YAMLError, SchemaError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f'invalid workflow definition: {type(exc).__name__}') from exc

    @classmethod
    def _load(cls, path, *, executable, custom_tools, allowed_direct_tools, guards,
              context_packs=None,feedback_catalog=None,repeatable_validators=None,tool_contracts=None,parallel_tools=None,
             operation_namespace=None,tool_journal=None,sub_agents=None,
             rule_retries=1, correct_malformed_tool_calls=False,
             provider_retries=0, close_at_round_limit=False):
        path = Path(path).resolve()
        if path.suffix not in {'.yml', '.yaml'}:
            raise ValueError('workflow must use YAML/YML')
        raw = yaml.load(path.read_text(), Loader=UniqueLoader)
        if not isinstance(raw, dict) or set(raw) - {'version', 'name', 'source', 'runtime', 'start', 'limits', 'steps', 'evidence', 'contextPacks', 'agentContextPacks'}:
            raise ValueError('invalid workflow keys')
        if type(raw.get('version')) is not int or raw['version'] != 1:
            raise ValueError('workflow version must be 1')
        steps = raw.get('steps')
        if not isinstance(steps, dict) or not steps or raw.get('start') not in steps:
            raise ValueError('workflow needs steps and a valid start')
        if not all(isinstance(step, dict) for step in steps.values()):
            raise ValueError('every step must be a mapping')
        limits = raw.setdefault('limits', {})
        if not isinstance(limits, dict) or set(limits) - {'max_calls', 'max_visits', 'timeout_s', 'max_tokens', 'max_run_s', *CAPS}:
            raise ValueError('invalid workflow limits')
        limits.setdefault('max_calls', 12)
        limits.setdefault('max_visits', 4)
        limits.setdefault('timeout_s', 180)
        for key in limits:
            if key in CAPS:
                if type(limits[key]) is not int or limits[key] < 0:
                    raise ValueError('invalid invocation cap')
            else:
                positive(limits[key], key)
        root = path.parent
        config = RuntimeConfig.load(local(root, raw['runtime']))
        if type(allowed_direct_tools) not in (set, frozenset, list, tuple) or any(type(n) is not str for n in allowed_direct_tools):
            raise ValueError('allowed_direct_tools must be host names')
        allowed_direct_tools = frozenset(allowed_direct_tools)
        if allowed_direct_tools - config.allowed_tools:
            raise ValueError('direct permission must be a subset of allowed tools')
        registry = dict(custom_tools or {})
        if sub_agents is not None:
            from .sub_agents import SubAgentBindingsV1
            if type(sub_agents) is not SubAgentBindingsV1:
                raise ValueError('invalid delegation registration')
            registry = sub_agents.bind_tools(registry)
        # Preserve compatibility with the released Runtime for no-custom flows.
        from .guarded_recovery import RecoveryOptions, check_budgeted_retries
        recovery = RecoveryOptions(rule_retries, correct_malformed_tool_calls, provider_retries, close_at_round_limit)
        check_budgeted_retries(recovery, harness_cap='max_tokens' in limits)
        adapter = ProsaicRuntime(config, **({"custom_tools": registry} if registry else {}),
                                 **recovery.runtime_options())
        registered = dict(getattr(adapter, 'tool_descriptors', {}))
        source = local(root, raw.get('source', '.prosaic'))
        evidence = raw.get('evidence', [])
        if not isinstance(evidence, list) or not all(isinstance(v, str) for v in evidence) or len(evidence) > 64 or len(set(evidence)) != len(evidence):
            raise ValueError('evidence must list at most 64 unique local files')
        for value in evidence:
            if Path(value).is_absolute() or '..' in Path(value).parts:
                raise ValueError('evidence must use confined relative file paths')
            local(root, value)
        artifacts, schemas, acquisitions = {}, {}, {}
        for name, step in steps.items():
            if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]*', name):
                raise ValueError('step identifiers must be simple names')
            if not isinstance(step, dict):
                raise ValueError(f'invalid step: {name}')
            kind = step.get('kind')
            allowed = {
                'agent': {'kind', 'agent', 'acquisition', 'schema', 'inputs', 'optional_inputs', 'next', 'max_attempts', 'max_visits', 'tools', 'read_roots', 'require_tools', 'require_reads', 'validators', 'initial_tool', 'contextPack', 'parallel_tools', 'schema_feedback'},
                'tool': {'kind', 'tool', 'arguments', 'schema', 'next', 'inputs', 'optional_inputs', 'validators', 'max_visits'},
                'gate': {'kind', 'from', 'field', 'equals', 'pass', 'fail', 'max_visits'},
                'check': {'kind', 'from', 'validators', 'pass', 'fail', 'max_visits'},
                'pause': {'kind', 'question', 'choices', 'max_visits', 'requires', 'response_schema', 'validators'},
                'finish': {'kind', 'outcome', 'max_visits', 'requires'},
            }
            if kind not in allowed or set(step) - allowed[kind]:
                raise ValueError(f'unsupported step or keys: {name}')
            positive(step.get('max_visits', limits['max_visits']), 'max_visits')
            validators = step.get('validators', [])
            if not isinstance(validators, list) or any(not isinstance(v, str) or not v for v in validators) or len(set(validators)) != len(validators):
                raise ValueError('validators must be unique host-registered names')
            requires = step.get('requires', [])
            if not isinstance(requires, list) or any(ref not in steps or steps[ref].get('kind') not in {'agent', 'tool'} for ref in requires):
                raise ValueError('requires must reference agent steps')
            targets = []
            if kind == 'agent':
                positive(step.get('max_attempts', 2), 'max_attempts')
                targets = [step['next']]
                tools = step.get('tools', [])
                roots = step.get('read_roots', [])
                if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools) or set(tools) - READ_TOOLS - registered.keys():
                    raise ValueError('agent steps support builtin read tools or host-registered custom tools only')
                if set(tools) - config.allowed_tools:
                    raise ValueError('step requests tools missing from runtime allowed_tools')
                required = step.get('require_tools', [])
                if not isinstance(required, list) or not all(isinstance(t, str) for t in required) or set(required) - set(tools):
                    raise ValueError('require_tools must be a subset of granted step tools')
                validate_initial_tool(step)
                if not isinstance(roots, list) or (set(tools) & READ_TOOLS and not roots):
                    raise ValueError('read tools require explicit read_roots')
                for value in roots:
                    local(root, value)
                reads = step.get('require_reads', [])
                if not isinstance(reads, list) or any(r not in evidence for r in reads):
                    raise ValueError('require_reads must reference declared evidence files')
                if reads and ('read_file' not in tools or any(not any(local(root, r).is_relative_to(local(root, base)) for base in roots) for r in reads)):
                    raise ValueError('require_reads needs read_file granted within read_roots')
                for field in ('inputs', 'optional_inputs'):
                    refs = step.get(field, [])
                    if not isinstance(refs, list) or any(ref not in steps or steps[ref].get('kind') not in {'agent', 'tool'} for ref in refs):
                        raise ValueError('agent inputs must reference agent steps')
                artifact = inspect_artifact(step['agent'], source, executable=executable)
                requested = requested_tools(artifact.frontmatter.get('tools'))
                if requested - BUILTIN_TOOLS - registered.keys():
                    raise ValueError('prose requests unsupported runtime tools')
                cli_requested = requested & getattr(adapter, 'cli_tool_names', frozenset())
                if cli_requested:
                    selected = replace(artifact, frontmatter={**artifact.frontmatter, 'tools': sorted(cli_requested)})
                    report = adapter.preflight(selected, cwd=root, policy=RunPolicy(
                        allowed_tools=frozenset(tools), read_roots=tuple(roots), timeout_s=limits['timeout_s']))
                    if not report['ok']:
                        failed = {tool: check['message'] for tool, check in report['checks'].items() if check['status'] != 'ok'}
                        raise ValueError(f'CLI tool preflight failed in step {name}: {failed}')
                if set(required) - requested_tools(artifact.frontmatter.get('tools')):
                    raise ValueError('prose does not request required tools')
                if reads and 'read_file' not in requested_tools(artifact.frontmatter.get('tools')):
                    raise ValueError('prose does not request required read_file')
                tier = artifact.frontmatter.get('model_tier')
                if tier is not None and tier not in config.routes:
                    raise ValueError(f'no runtime route for tier: {tier}')
                artifacts[name] = artifact
                if 'acquisition' in step:
                    if not reads:
                        raise ValueError('acquisition requires require_reads and scoped read_file access')
                    acquisition = inspect_artifact(step['acquisition'], source, executable=executable)
                    acquisition_tools = requested_tools(acquisition.frontmatter.get('tools'))
                    if 'read_file' not in acquisition_tools or acquisition_tools - requested_tools(artifact.frontmatter.get('tools')):
                        raise ValueError('acquisition tools must include read_file and cannot broaden final prose tools')
                    for key in ('model_tier', 'effort'):
                        if key in acquisition.frontmatter and acquisition.frontmatter[key] != artifact.frontmatter.get(key):
                            raise ValueError(f'acquisition {key} must match final prose or be omitted')
                    acquisitions[name] = acquisition
                schema = parse_json(read_bytes(local(root, step['schema'])).decode())
                schemas[name] = schema
            elif kind == 'tool':
                targets = [step.get('next')]
                schemas[name] = parse_json(read_bytes(local(root, step['schema'])).decode())
            elif kind in {'gate', 'check'}:
                if step.get('from') not in steps or steps[step['from']].get('kind') not in {'agent', 'tool'}:
                    raise ValueError('gate must reference an agent step')
                if kind == 'gate':
                    if not isinstance(step.get('field'), list) or not step['field'] or not all(isinstance(f, str) for f in step['field']):
                        raise ValueError('gate field must be a nonempty list of keys')
                    if 'equals' not in step:
                        raise ValueError('gate requires equals')
                elif not validators:
                    raise ValueError('check steps need validators')
                targets = [step['pass'], step['fail']]
            elif kind == 'pause':
                if 'response_schema' in step:
                    schema = parse_json(read_bytes(local(root, step['response_schema'])).decode())
                    schemas[name] = schema
                elif validators:
                    raise ValueError('pause validators require response_schema')
                if not isinstance(step.get('question'), str) or not step['question']:
                    raise ValueError('pause needs a question')
                if not isinstance(step.get('choices'), dict) or not step['choices'] or not all(isinstance(k, str) and k for k in step['choices']):
                    raise ValueError('pause needs named choices')
                targets = list(step['choices'].values())
            elif step.get('outcome', 'completed') not in {'completed', 'rejected'}:
                raise ValueError('finish outcome must be completed or rejected')
            if any(not isinstance(t, str) or t not in steps for t in targets):
                raise ValueError(f'unknown transition target in {name}')
        # The YAML adapter resolves trusted paths and prepares CLI availability;
        # the same pure graph/artifact/schema admission also serves native graphs
        # and manually assembled execution objects. No native limits are applied.
        workflow = cls(path, raw, config, artifacts, schemas, '', acquisitions,
                       MappingProxyType(registry), {}, allowed_direct_tools)
        workflow._rule_bindings = RuleBindings.create(guards, root, 'workflow-directory-v1', recovery=recovery)
        from .tool_contracts import ToolContracts,material as tool_contract_material
        if tool_contracts is not None and type(tool_contracts) is not ToolContracts: raise ValueError('invalid tool contracts')
        workflow._parallel_tool_policy=parallel_tools
        workflow._sub_agents=sub_agents
        workflow._tool_contracts=tool_contracts.frozen_copy() if tool_contracts is not None else None
        from .context_packs.bindings import attach,material as context_material
        attach(workflow,context_packs,feedback_catalog=feedback_catalog,repeatable_validators=repeatable_validators)
        workflow._registered_descriptors_json = json.dumps(registered, sort_keys=True, allow_nan=False)
        descriptors = validate_resolved_workflow(workflow, descriptors=registered,
                                                 profile=None, native=False)
        workflow._tool_descriptors = deepcopy(descriptors)
        from .mcp_tools import selected_mcp, yaml_operation_material
        delegates_selected = sub_agents is not None and bool(descriptors.keys() & sub_agents._tools.keys())
        if not delegates_selected:
            workflow._sub_agents = None
        if selected_mcp(registry, descriptors) or delegates_selected:
            if operation_namespace is None or tool_journal is None:
                raise ValueError('selected tools require an owned scope and tool journal')
            workflow._mcp_operation = (operation_namespace, tool_journal)
        elif operation_namespace is not None or tool_journal is not None:
            raise ValueError('workflow operation bindings require selected remote tools or delegates')
        fingerprint = digest({**rule_material(workflow), **yaml_operation_material(workflow), **context_material(workflow), **tool_contract_material(workflow), **__import__('prosaic_harness.parallel_tools',fromlist=['parallel_material']).parallel_material(workflow), 'workflow': raw, 'runtime': runtime_identity(config),
                              'schemas': schemas, 'prose': {name: a.digest for name, a in artifacts.items()},
                              **({'acquisitions': {name: a.digest for name, a in acquisitions.items()}} if acquisitions else {}),
                              **({'custom_tools': descriptors} if descriptors else {}),
                              **({'allowed_direct_tools': sorted(allowed_direct_tools)} if allowed_direct_tools else {})})
        workflow.fingerprint = fingerprint
        workflow._tool_descriptors = deepcopy(descriptors)
        workflow.snapshot()
        return workflow

    def context_pack_for(self,node):
        from .context_packs.bindings import validate_workflow
        return validate_workflow(self).get(node)
