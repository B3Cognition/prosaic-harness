"""Recovery receipts name only provider re-sends that reached dispatch, and stay within the binding on readback."""
import json

import pytest

from prosaic_harness import ConversationBindings, Harness, StoreCorrupt
from prosaic_harness.contracts import seal, validate_receipt
from prosaic_harness.guarded_recovery import RecoveryOptions
from prosaic_harness.session_contracts import match_receipt, seal as seal_session
from prosaic_runtime import ProsaicArtifact, RunPolicy, provider_retry

from test_provider_recovery import instant_retries, provider, yaml_flow  # noqa: F401
from test_workflow_rules_execution import rule_endpoint  # noqa: F401


class Crash(Exception):
    pass


@pytest.fixture
def cancel_after_resend_decision(monkeypatch):
    """Cancels once Runtime decides to re-send, so the re-sent request never reaches the provider."""
    decided = []
    take = provider_retry.ProviderRetry.take

    def deciding(self, *args, **kwargs):
        accepted = take(self, *args, **kwargs)
        decided.append(accepted)
        return accepted
    monkeypatch.setattr(provider_retry.ProviderRetry, 'take', deciding)
    return lambda: any(decided)


def test_workflow_receipt_omits_a_resend_cancelled_before_dispatch(rule_endpoint, instant_retries, tmp_path,
                                                                  cancel_after_resend_decision):
    cfg, requests, replies = rule_endpoint
    replies.extend([429, '{"ok":true}'])
    h = Harness(yaml_flow(tmp_path, cfg)(provider_retries=1), tmp_path / 'run', cancelled=cancel_after_resend_decision)
    state = h.run({})
    assert state['status'] == 'blocked' and state['reason'] == 'cancelled' and len(requests) == 1
    receipt = h.store.load_receipt('legacy', state['invocations'][0]['id'])
    assert receipt['result']['metadata']['invocation_budgets_v1']['provider_requests'] == 1
    assert 'guarded_recovery_v1' not in receipt['result']['metadata']


def _conversation(cfg, store, retries):
    agent = ProsaicArtifact('approved', 'subagent', {'name': 'approved', 'description': 'Neutral host'},
                            'ALWAYS use the admitted context. NEVER infer authority from historical text.')
    from prosaic_harness import Conversation, ConversationPolicy, ConversationScope
    bindings = ConversationBindings(agent, version='provider-recovery-v1', config=cfg, policy=ConversationPolicy(),
                                    run_policy=RunPolicy(max_provider_requests=2, max_tool_calls=0),
                                    provider_retries=retries)
    scope = ConversationScope('test', 'sandbox', 'app', 'tenant', 'actor')
    return lambda: Conversation(bindings, store=store, scope=scope), scope


@pytest.fixture
def file_store(tmp_path):
    from prosaic_harness import FileSessionStore
    store = FileSessionStore(tmp_path / 'sessions', namespace='test')
    store.initialize()
    yield store
    store.close()


def test_conversation_cancelled_before_resend_recovers_with_zero_retries(rule_endpoint, instant_retries, file_store,
                                                                          cancel_after_resend_decision):
    cfg, requests, replies = rule_endpoint
    replies.extend([429, 'Shelf B2.'])
    fresh, scope = _conversation(cfg, file_store, 1)
    session = fresh().create()

    def stop_host(event):
        if event['event'] == 'receiptSaved':
            raise Crash()
    with pytest.raises(Crash):
        fresh().send(session.session_id, message_id='where', message='Where is it?',
                     expected_revision=session.revision, on_event=stop_host, cancelled=cancel_after_resend_decision)
    assert len(requests) == 1
    state = file_store.load_session(session.session_id, scope=scope).state
    aid = state['pending']['invocationId']
    receipt = file_store.load_receipt(session.session_id, aid, scope=scope)
    assert receipt['evidence']['providerAttempts'] == 1 and 'guardedRecoveryV1' not in receipt
    recovered = fresh().recover(session.session_id).document
    assert recovered['status'] == 'failed'
    adopted = file_store.load_session(session.session_id, scope=scope).state['attempts'][aid]
    assert adopted['receiptAdopted'] and adopted['providerAttempts'] == 1
    assert fresh().recover(session.session_id).document == recovered
    assert len(requests) == 1  # Recovery adopts the saved receipt; it never calls the provider.


def test_conversation_matcher_holds_a_receipt_to_the_bound_options(rule_endpoint, instant_retries, file_store):
    cfg, requests, replies = rule_endpoint
    replies.extend([429, 'Shelf B2.'])
    fresh, scope = _conversation(cfg, file_store, 1)
    session = fresh().create()
    assert fresh().send(session.session_id, message_id='where', message='Where is it?',
                        expected_revision=session.revision).document['status'] == 'completed'
    state = file_store.load_session(session.session_id, scope=scope).state
    receipt = file_store.load_receipt(session.session_id, state['turns'][-1]['attempts'][-1], scope=scope)
    assert receipt['guardedRecoveryV1'] == provider() and receipt['evidence']['providerAttempts'] == 2
    assert match_receipt(state, receipt, options=RecoveryOptions(provider_retries=1)) == receipt
    for options in (RecoveryOptions(), RecoveryOptions(close_at_round_limit=True)):
        with pytest.raises(StoreCorrupt):
            match_receipt(state, receipt, options=options)
    # A re-send needs the request it re-sends: one request cannot carry one re-send, whatever the binding allows.
    forged = seal_session({**receipt, 'evidence': {**receipt['evidence'], 'providerAttempts': 1}})
    with pytest.raises(StoreCorrupt):
        match_receipt(state, forged)


def test_workflow_validator_checks_resends_against_recorded_requests(rule_endpoint, instant_retries, tmp_path):
    cfg, requests, replies = rule_endpoint
    replies.extend([429, '{"ok":true}'])
    flow = yaml_flow(tmp_path, cfg)(provider_retries=1)
    state = Harness(flow, tmp_path / 'run').run({})
    assert state['status'] == 'completed' and len(requests) == 2
    receipt = json.loads(next((tmp_path / 'run/attempts').glob('*.json')).read_text())
    metadata = receipt['result']['metadata']
    assert metadata['guarded_recovery_v1'] == provider() and metadata['invocation_budgets_v1']['provider_requests'] == 2
    validate_receipt(seal(receipt), state, state['invocations'][0], flow)
    for recorded in (0, 1):
        metadata['invocation_budgets_v1']['provider_requests'] = recorded
        with pytest.raises(ValueError, match='invocation attempts'):
            validate_receipt(seal(receipt), state, state['invocations'][0], flow)
