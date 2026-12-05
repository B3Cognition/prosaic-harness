"""Runtime provider retries and the round-limit closing answer, bound to Harness identity and receipts."""
from dataclasses import replace
import json

import pytest

from prosaic_harness import Harness, WorkflowAdmissionError
from prosaic_harness.guarded_recovery import UNBILLED_RESEND, RecoveryOptions, recovery_bound, validate_recovery
from prosaic_runtime import CustomTool, ProsaicArtifact, ProsaicRuntime

from support.conversation_host import conversation_fixture  # noqa: F401
from test_workflow_rules_admission import SCHEMA, artifact, definition, factory, guard, load, yaml_project
from test_workflow_rules_execution import rule_endpoint, strict  # noqa: F401

V1 = {'version': 1, 'ruleRetriesUsed': 0, 'rulesDeclined': [], 'rulesRetried': [], 'toolRequestCorrections': []}


def provider(used=1, causes=None, closed=False):
    return {**V1, 'version': 2, 'providerRetriesUsed': used,
            'providerRetryCauses': ['httpStatus'] * used if causes is None else causes, 'closedAtRoundLimit': closed}


@pytest.fixture
def unbilled_runtime(monkeypatch):
    """Runtime support for re-sends under a token budget, for tests of Harness identity and admission only."""
    monkeypatch.setattr(ProsaicRuntime, 'capabilities', ProsaicRuntime.capabilities | {UNBILLED_RESEND})


@pytest.fixture
def no_unbilled_runtime(monkeypatch):
    monkeypatch.setattr(ProsaicRuntime, 'capabilities', ProsaicRuntime.capabilities - {UNBILLED_RESEND})


SUPPORTED = pytest.mark.skipif(UNBILLED_RESEND not in ProsaicRuntime.capabilities,
                               reason='needs a Runtime that counts an unbilled re-send as zero usage')


@pytest.fixture
def instant_retries(monkeypatch):
    """Runtime's documented seams: no real backoff wait in tests."""
    monkeypatch.setattr('prosaic_runtime.provider_retry.sleep', lambda seconds: None)
    monkeypatch.setattr('prosaic_runtime.provider_retry.jitter', lambda: 0.0)


def test_defaults_preserve_workflow_and_bundle_identity():
    ordinary = factory()
    explicit = factory(binding_options={'provider_retries': 0, 'close_at_round_limit': False})
    assert ordinary.build(definition()).fingerprint == explicit.build(definition()).fingerprint
    assert ordinary._bundle_material() == explicit._bundle_material()


def test_each_nondefault_option_seals_a_distinct_identity(tmp_path, unbilled_runtime):
    prints = {factory(binding_options=options).build(definition()).fingerprint for options in (
        {}, {'provider_retries': 1}, {'provider_retries': 2}, {'close_at_round_limit': True},
        {'provider_retries': 2, 'close_at_round_limit': True})}
    assert len(prints) == 5
    path = yaml_project(tmp_path)
    configured = load(path, guards=[guard()], provider_retries=2, close_at_round_limit=True)
    assert configured.fingerprint == configured.current_fingerprint()
    assert configured.fingerprint != load(path, guards=[guard()]).fingerprint


@pytest.mark.parametrize('options', [{'provider_retries': True}, {'provider_retries': 4}, {'provider_retries': -1},
    {'provider_retries': '1'}, {'close_at_round_limit': 1}, {'close_at_round_limit': None}])
def test_invalid_provider_options_fail_admission(options):
    with pytest.raises(ValueError):
        factory(binding_options=options)


def test_injected_runtime_must_match_bound_provider_options(tmp_path, unbilled_runtime):
    registered = [guard()]
    configured = factory(registered=registered,
                         binding_options={'provider_retries': 2, 'close_at_round_limit': True}).build(definition())
    for wrong in ({}, {'provider_retries': 2}, {'close_at_round_limit': True}):
        with pytest.raises((ValueError, WorkflowAdmissionError)):
            Harness(configured, tmp_path / 'wrong',
                    runtime=ProsaicRuntime(configured.config, guards=registered, **wrong))
    Harness(configured, tmp_path / 'right', runtime=ProsaicRuntime(configured.config, guards=registered,
                                                                    provider_retries=2, close_at_round_limit=True))
    # An undeclared Runtime option would change behaviour without changing the sealed identity.
    default = factory(registered=registered).build(definition())
    with pytest.raises((ValueError, WorkflowAdmissionError)):
        Harness(default, tmp_path / 'undeclared',
                runtime=ProsaicRuntime(default.config, guards=registered, provider_retries=1))


def yaml_flow(tmp_path, cfg):
    """A YAML workflow on the synthetic endpoint. YAML limits here set no token budget."""
    import yaml
    path = yaml_project(tmp_path)
    runtime = path.with_name('runtime.yml')
    config = yaml.safe_load(runtime.read_text())
    endpoint = cfg.profiles['local']
    config['profiles']['local'].update(base_url=endpoint.base_url, provider=endpoint.provider, max_tokens=128)
    runtime.write_text(yaml.safe_dump(config))
    assert 'max_tokens' not in yaml.safe_load(path.read_text())['limits']
    return lambda **options: load(path, guards=[guard(check=strict)], **options)


@pytest.mark.parametrize('status', [429, 503])
def test_guarded_step_resends_a_rejected_request_and_receipts_the_cause(rule_endpoint, instant_retries,
                                                                        tmp_path, status):
    cfg, requests, replies = rule_endpoint
    flow = yaml_flow(tmp_path, cfg)
    enabled = flow(provider_retries=1)
    replies.extend([status, '{"ok":true}'])
    h = Harness(enabled, tmp_path / 'run')
    state = h.run({})
    assert state['status'] == 'completed' and state['calls'] == 1 and len(requests) == 2
    assert requests[0] == requests[1]  # The same request, re-sent.
    receipt = h.store.load_receipt('legacy', state['invocations'][0]['id'])
    assert receipt['result']['metadata']['guarded_recovery_v1'] == provider()
    assert Harness(flow(provider_retries=1), tmp_path / 'run').resume()['status'] == 'completed'
    with pytest.raises(ValueError):
        Harness(flow(), tmp_path / 'run').resume()
    assert len(requests) == 2


def test_default_policy_blocks_on_the_first_rejection_without_a_receipt(rule_endpoint, instant_retries, tmp_path):
    cfg, requests, replies = rule_endpoint
    replies.extend([503, '{"ok":true}'])
    h = Harness(yaml_flow(tmp_path, cfg)(), tmp_path / 'run')
    state = h.run({})
    assert state['status'] == 'blocked' and state['reason'] == 'runtime_failure' and len(requests) == 1
    receipt = h.store.load_receipt('legacy', state['invocations'][0]['id'])
    assert 'guarded_recovery_v1' not in receipt['result']['metadata']


def test_non_retryable_status_is_not_resent(rule_endpoint, instant_retries, tmp_path):
    cfg, requests, replies = rule_endpoint
    replies.extend([401, '{"ok":true}'])
    state = Harness(yaml_flow(tmp_path, cfg)(provider_retries=2), tmp_path / 'run').run({})
    assert state['status'] == 'blocked' and state['reason'] == 'runtime_failure' and len(requests) == 1


def test_native_workflows_refuse_provider_retries_without_runtime_support(no_unbilled_runtime):
    """Native steps always carry a reported-token budget, which would end the turn before any re-send."""
    with pytest.raises(ValueError, match=UNBILLED_RESEND):
        factory(binding_options={'provider_retries': 1})
    factory(binding_options={'close_at_round_limit': True}).build(definition())  # No re-send involved.


def test_native_workflows_accept_provider_retries_with_runtime_support(unbilled_runtime):
    flow = factory(binding_options={'provider_retries': 1}).build(definition())
    assert flow.fingerprint == flow.current_fingerprint()


@SUPPORTED
@pytest.mark.parametrize('status, completed', [(429, True), (503, False)])
def test_native_step_under_its_token_budget(rule_endpoint, instant_retries, tmp_path, status, completed):
    """A re-sent 429 counts as zero tokens; a 503 may be billed, so it keeps unknown usage and is not re-sent."""
    cfg, requests, replies = rule_endpoint
    flow = factory(cfg=cfg, registered=[guard(check=strict)], binding_options={'provider_retries': 1},
                   policy_options={'max_provider_requests_per_invocation': 2}).build(definition())
    replies.extend([status, '{"ok":true}'])
    h = Harness(flow, tmp_path / 'run')
    state = h.run({})
    metadata = h.store.load_receipt('legacy', state['invocations'][0]['id'])['result']['metadata']
    if completed:
        assert state['status'] == 'completed' and len(requests) == 2
        assert metadata['guarded_recovery_v1'] == provider()
    else:
        assert state['status'] == 'blocked' and state['reason'] == 'usage_unknown' and len(requests) == 1
        assert 'guarded_recovery_v1' not in metadata


def test_yaml_max_tokens_refuses_provider_retries(tmp_path):
    """Harness checks a YAML max_tokens budget after the turn, so it could pay for a re-send and then refuse."""
    import yaml
    path = yaml_project(tmp_path)
    document = yaml.safe_load(path.read_text())
    document['limits']['max_tokens'] = 10_000
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match='max_tokens'):
        load(path, guards=[guard()], provider_retries=1)
    assert load(path, guards=[guard()], close_at_round_limit=True).fingerprint


def test_conversation_token_budget_needs_runtime_support(conversation_fixture, no_unbilled_runtime):
    from prosaic_harness import ConversationBindings, ConversationError

    agent = ProsaicArtifact('approved', 'subagent', {'name': 'approved', 'description': 'Neutral host'},
                            'ALWAYS use the admitted context. NEVER infer authority from historical text.')
    with conversation_fixture('memory') as fx:
        def binding(run_policy):
            return ConversationBindings(agent, version='provider-recovery-v1', config=fx.bindings.config,
                policy=fx.bindings.policy, run_policy=run_policy, provider_retries=1)

        with pytest.raises(ConversationError, match='bindingMismatch'):
            binding(replace(fx.bindings.run_policy, max_reported_tokens=10_000))
        assert binding(fx.bindings.run_policy).identity  # No token budget: Runtime can re-send.


def test_round_limit_closing_answer_is_receipted(rule_endpoint, tmp_path):
    from prosaic_harness import WorkflowBindings, WorkflowCatalog, WorkflowFactory, WorkflowPolicy
    config, requests, replies = rule_endpoint
    config = replace(config, allowed_tools=frozenset({'lookup'}), limits=replace(config.limits, max_tool_rounds=1))
    agent = artifact()
    agent = ProsaicArtifact.from_inspection({'id': agent.id, 'type': 'subagent', 'body': agent.body,
                                             'frontmatter': {**agent.frontmatter, 'tools': ['lookup']}})
    reads = []
    lookup = CustomTool('lookup', 'Read synthetic data', {'type': 'object', 'additionalProperties': False},
                        lambda value: reads.append(value) or {'ok': True}, '1')
    graph = definition()
    graph['steps']['review'].update(tools=['lookup'])

    def build(**options):
        return WorkflowFactory(catalog=WorkflowCatalog(agents={'reviewer': agent}, schemas={'result': SCHEMA}),
            bindings=WorkflowBindings(config=config, guards=[guard(check=strict)], custom_tools={'lookup': lookup},
                                      **options),
            policy=WorkflowPolicy(allowed_agents={'reviewer'}, allowed_schemas={'result'}, allowed_tools={'lookup'},
                                  allowed_guards={'review_scope'}, max_provider_requests_per_invocation=3,
                                  max_tool_calls_per_invocation=2)).build(graph)

    replies.extend([{'name': 'lookup', 'input': {}}, {'name': 'lookup', 'input': {}}, '{"ok":true}'])
    harness = Harness(build(close_at_round_limit=True), tmp_path / 'closing')
    state = harness.run({})
    assert state['status'] == 'completed' and reads == [{}] and len(requests) == 3
    assert requests[2]['tool_choice'] in ('none', {'type': 'none'})  # Tools stay declared but are off.
    receipt = harness.store.load_receipt('legacy', state['invocations'][0]['id'])
    assert receipt['result']['metadata']['guarded_recovery_v1'] == provider(used=0, closed=True)

    replies.extend([{'name': 'lookup', 'input': {}}, {'name': 'lookup', 'input': {}}])
    state = Harness(build(), tmp_path / 'capped').run({})
    assert state['status'] == 'blocked' and len(requests) == 5 and reads == [{}, {}]


def test_conversation_persists_provider_retry_and_refuses_changed_binding(conversation_fixture, instant_retries):
    from prosaic_harness import ConversationBindings, ConversationError

    with conversation_fixture('file') as fx:
        agent = ProsaicArtifact('approved', 'subagent', {'name': 'approved', 'description': 'Neutral host'},
                                'ALWAYS use the admitted context. NEVER infer authority from historical text.')

        def binding(retries):
            return ConversationBindings(agent, version='provider-recovery-v1', config=fx.bindings.config,
                policy=fx.bindings.policy, run_policy=fx.bindings.run_policy, provider_retries=retries)

        fx.bindings = binding(1)
        controller = fx.fresh_controller()
        initial = controller.create()
        fx.queue_known_failure()
        fx.queue_text('Shelf B2.')
        arguments = dict(message_id='where', message='Where is it?', expected_revision=initial.revision)
        result = controller.send(initial.session_id, **arguments).document
        assert result['status'] == 'completed' and fx.provider_calls == 2
        saved = fx.store.load_session(initial.session_id, scope=fx.scope).state
        receipt = fx.store.load_receipt(initial.session_id, saved['turns'][-1]['attempts'][-1], scope=fx.scope)
        assert receipt['guardedRecoveryV1'] == provider()
        assert receipt['evidence']['providerAttempts'] == 2
        assert fx.fresh_controller().send(initial.session_id, **arguments).document == result
        fx.bindings = binding(0)
        with pytest.raises(ConversationError, match='bindingMismatch'):
            fx.fresh_controller().recover(initial.session_id)
        assert fx.provider_calls == 2


def test_version_1_receipts_are_unchanged_and_version_2_is_closed():
    rules = {'violated': ['r1']}
    assert validate_recovery({**V1, 'ruleRetriesUsed': 1, 'rulesRetried': ['r1']}, rules)['version'] == 1
    assert validate_recovery(provider(2, ['httpStatus', 'connectionRefused']), None)['providerRetriesUsed'] == 2
    assert validate_recovery(provider(0, closed=True), None)['closedAtRoundLimit'] is True
    for bad in (
        {**V1, 'providerRetriesUsed': 1},                          # Version 1 cannot carry provider fields.
        provider(0),                                               # Version 2 needs provider evidence.
        provider(1, []), provider(1, ['timeout']), provider(4),    # Causes match the count and the closed set.
        {**provider(), 'closedAtRoundLimit': 1},
        {**provider(), 'version': 3},
        {k: v for k, v in provider().items() if k != 'closedAtRoundLimit'},
    ):
        with pytest.raises(ValueError):
            validate_recovery(bad, None)


def test_receipts_stay_within_host_policy_and_request_count():
    options = RecoveryOptions(provider_retries=1)
    validate_recovery(provider(1), None, options=options, provider_attempts=2)
    with pytest.raises(ValueError):
        validate_recovery(provider(2), None, options=options)
    with pytest.raises(ValueError):
        validate_recovery(provider(0, closed=True), None, options=options)
    with pytest.raises(ValueError):
        validate_recovery({**provider(1), 'ruleRetriesUsed': 1}, None, provider_attempts=1)
    for attempts in (0, 1):  # A re-send or closing request follows the turn's first request.
        for receipt in (provider(1), provider(0, closed=True)):
            with pytest.raises(ValueError):
                validate_recovery(receipt, None, provider_attempts=attempts)
    # Version 1 receipts keep their original bound, so receipts already stored stay readable.
    validate_recovery({**V1, 'ruleRetriesUsed': 1}, None, provider_attempts=1)


@pytest.mark.parametrize('retries', [0, 1, 2, 3])
@pytest.mark.parametrize('closing', [False, True])
def test_reservation_covers_the_largest_receipt(retries, closing):
    options = RecoveryOptions(rule_retries=3, correct_malformed_tool_calls=True,
                              provider_retries=retries, close_at_round_limit=closing)
    ids = ['rule-a', 'rule-b']
    bound = recovery_bound(ids, options)
    for used in range(retries + 1):
        for closed in {False, closing}:
            for cause in ('httpStatus', 'connectionRefused'):
                value = {'version': 1, 'ruleRetriesUsed': 3, 'rulesDeclined': ids, 'rulesRetried': ids,
                         'toolRequestCorrections': ['argumentsTooLarge']}
                if used or closed:
                    value.update(version=2, providerRetriesUsed=used, providerRetryCauses=[cause] * used,
                                 closedAtRoundLimit=closed)
                assert len(json.dumps({'guarded_recovery_v1': value})) <= bound
    if not retries and not closing:
        assert bound == recovery_bound(ids, RecoveryOptions(rule_retries=3, correct_malformed_tool_calls=True))
