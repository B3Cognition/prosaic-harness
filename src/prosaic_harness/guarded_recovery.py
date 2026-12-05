"""Host policy and closed receipt material for Runtime turn recovery."""
from dataclasses import dataclass, replace
import json

from prosaic_runtime import ProsaicRuntime, RuntimeAdapter

from .session_codec import owned


@dataclass(frozen=True)
class RecoveryOptions:
    rule_retries: int = 1
    correct_malformed_tool_calls: bool = False
    provider_retries: int = 0
    close_at_round_limit: bool = False

    def __post_init__(self):
        if type(self.rule_retries) is not int or not 0 <= self.rule_retries <= 3:
            raise ValueError('rule_retries must be an integer from 0 to 3')
        if type(self.correct_malformed_tool_calls) is not bool:
            raise ValueError('correct_malformed_tool_calls must be boolean')
        if type(self.provider_retries) is not int or not 0 <= self.provider_retries <= 3:
            raise ValueError('provider_retries must be an integer from 0 to 3')
        if type(self.close_at_round_limit) is not bool:
            raise ValueError('close_at_round_limit must be boolean')

    def runtime_options(self):
        return {
            **({'rule_retries': self.rule_retries} if self.rule_retries != 1 else {}),
            **({'correct_malformed_tool_calls': True} if self.correct_malformed_tool_calls else {}),
            **({'provider_retries': self.provider_retries} if self.provider_retries else {}),
            **({'close_at_round_limit': True} if self.close_at_round_limit else {}),
        }

    def material(self):
        options = self.runtime_options()
        return {'guardedRecoveryV1': {'version': 1, **options}} if options else {}

    def check_runtime(self, runtime):
        if runtime is None:
            return
        if type(runtime) is RuntimeAdapter and not self.runtime_options():
            runtime = runtime.runtime
        if type(runtime) is ProsaicRuntime:
            if (runtime._rule_retries, runtime._correct_malformed_tool_calls,
                    runtime._provider_retries, runtime._close_at_round_limit) == (
                    self.rule_retries, self.correct_malformed_tool_calls,
                    self.provider_retries, self.close_at_round_limit):
                return
        elif not self.runtime_options():
            return
        raise ValueError('workflow recovery options mismatch')


# Runtime counts a re-sent HTTP 429 or 529, or refused connection, as zero reported tokens, so a token cap admits it.
UNBILLED_RESEND = 'provider_retry_unbilled_usage_v1'


def check_budgeted_retries(options, *, runtime_cap=False, harness_cap=False):
    """Refuse provider re-sends that a token budget would stop, or pay for and then refuse."""
    if not options.provider_retries:
        return
    if harness_cap:
        # Harness checks a YAML max_tokens budget after the turn, so it cannot keep Runtime from paying for a
        # re-sent request whose usage is unknown and then refusing the step.
        raise ValueError('provider_retries cannot be combined with a workflow max_tokens budget')
    if runtime_cap and UNBILLED_RESEND not in ProsaicRuntime.capabilities:
        raise ValueError('provider_retries under a token budget needs a Runtime with ' + UNBILLED_RESEND)


CORRECTIONS = frozenset({
    'batchShape', 'terminalBatch', 'callShape', 'callIdentity',
    'functionShape', 'toolNotGranted', 'argumentsMalformed', 'argumentsTooLarge', 'argumentsSchema',
})
# Runtime re-sends a provider request only for these causes (TurnFailure.retryable).
PROVIDER_RETRY_CAUSES = frozenset({'httpStatus', 'connectionRefused'})
GROUPS = ('rulesDeclined', 'rulesRetried')
_V1_FIELDS = frozenset({'version', 'ruleRetriesUsed', 'rulesDeclined', 'rulesRetried', 'toolRequestCorrections'})
_V2_FIELDS = _V1_FIELDS | {'providerRetriesUsed', 'providerRetryCauses', 'closedAtRoundLimit'}


def _receipt(retries, declined, retried, corrections, provider_causes=(), closed=False):
    """Version 1 unless provider recovery was observed, so earlier receipts and readers are unchanged."""
    value = {'version': 1, 'ruleRetriesUsed': retries, 'rulesDeclined': declined,
             'rulesRetried': retried, 'toolRequestCorrections': corrections}
    if provider_causes or closed:
        value.update(version=2, providerRetriesUsed=len(provider_causes),
                     providerRetryCauses=list(provider_causes), closedAtRoundLimit=closed)
    return value


def _provider_outcomes(value):
    if value['version'] == 1:
        return 0, False
    used, causes, closed = value['providerRetriesUsed'], value['providerRetryCauses'], value['closedAtRoundLimit']
    if type(used) is not int or not 0 <= used <= 3:
        raise ValueError('guarded recovery provider retry count')
    if (type(causes) is not list or len(causes) != used
            or any(type(cause) is not str or cause not in PROVIDER_RETRY_CAUSES for cause in causes)):
        raise ValueError('guarded recovery provider retry cause')
    if type(closed) is not bool:
        raise ValueError('guarded recovery closing flag')
    if not (used or closed):
        raise ValueError('guarded recovery version without provider recovery')
    return used, closed


def validate_recovery(value, rules, *, provider_attempts=None, options=None):
    value = owned(value, maximum=262_144, nodes=1024)
    if (type(value) is not dict or type(value.get('version')) is not int or value['version'] not in (1, 2)
            or value.keys() != (_V2_FIELDS if value['version'] == 2 else _V1_FIELDS)):
        raise ValueError('guarded recovery receipt fields')
    retries, corrections = value['ruleRetriesUsed'], value['toolRequestCorrections']
    if type(retries) is not int or not 0 <= retries <= 3:
        raise ValueError('guarded recovery retry count')
    if (type(corrections) is not list or len(corrections) > 1
            or any(type(code) is not str or code not in CORRECTIONS for code in corrections)):
        raise ValueError('guarded recovery correction code')
    has_ids = False
    for key in GROUPS:
        ids = value[key]
        if (type(ids) is not list or len(ids) > 256
                or any(type(item) is not str for item in ids) or len(ids) != len(set(ids))
                or not set(ids) <= set(rules['violated'] if rules else ())):
            raise ValueError('guarded recovery rule IDs')
        has_ids |= bool(ids)
    provider, closed = _provider_outcomes(value)
    if not (retries or corrections or has_ids or provider or closed):
        raise ValueError('empty guarded recovery receipt')
    if options is not None and (retries > options.rule_retries or (
            corrections and not options.correct_malformed_tool_calls)
            or provider > options.provider_retries or (closed and not options.close_at_round_limit)):
        raise ValueError('guarded recovery exceeds host policy')
    if value['rulesRetried'] and not retries:
        raise ValueError('guarded recovery retry IDs without a retry')
    # Each rule retry, correction, provider re-send and closing request is a provider request of its own, made after
    # the turn's first request. Version 1 keeps its original bound, so receipts already stored stay readable.
    if provider_attempts is not None and (type(provider_attempts) is not int or retries + len(corrections) + provider
                                          + closed > provider_attempts - (value['version'] == 2)):
        raise ValueError('guarded recovery exceeds invocation attempts')
    return value


def recovery_receipt(turn, rules):
    attempts = turn.evidence.to_dict()['providerAttempts']
    corrections = list(turn.tool_request_corrections)
    causes = tuple(turn.provider_retry_causes)
    # A re-send is receipted only once its request was dispatched. Runtime may name a re-send it then never sent,
    # for example when the turn is cancelled during the wait; the turn's own request count is the evidence.
    started = attempts - 1 - turn.rule_retries_used - len(corrections) - turn.closed_at_round_limit
    causes = causes[:max(0, started)]
    value = _receipt(turn.rule_retries_used, list(turn.rules_declined),
                     list(turn.rules_retried), corrections, causes, turn.closed_at_round_limit)
    if any(value[key] for key in value if key != 'version'):
        return validate_recovery(value, rules, provider_attempts=attempts)
    return None


def attempts_of(metadata):
    """Provider requests a workflow result records, or None when it carries no such evidence."""
    budget = metadata.get('invocation_budgets_v1') if type(metadata) is dict else None
    count = budget.get('provider_requests') if type(budget) is dict else None
    return count if type(count) is int and count >= 0 else None


def with_recovery(turn, result, rules):
    recovery = recovery_receipt(turn, rules)
    return replace(result, metadata={**result.metadata, 'guarded_recovery_v1': recovery}) if recovery else result


def recovery_bound(ids, options):
    provider = options.provider_retries or options.close_at_round_limit
    if not ids and not options.correct_malformed_tool_calls and not provider:
        return 0
    corrections = [max(CORRECTIONS, key=len)] if options.correct_malformed_tool_calls else []
    value = _receipt(options.rule_retries, ids, ids, corrections)
    if provider:
        # The largest version 2 receipt: every allowed re-send with the longest cause, and the longer literal false.
        value.update(version=2, providerRetriesUsed=options.provider_retries,
                     providerRetryCauses=[max(PROVIDER_RETRY_CAUSES, key=len)] * options.provider_retries,
                     closedAtRoundLimit=False)
    return len(json.dumps({'guarded_recovery_v1': value}))


def recovery_nodes(options):
    """Extra JSON nodes a version 2 receipt may add: three fields and up to three causes."""
    return 6 if options.provider_retries or options.close_at_round_limit else 0
