"""Test-only helpers: reusable backend assertions and stable fingerprints.

Fixtures and cleanup belong to the caller. NEVER use anything here to admit,
seal or compare production workflows; the engine does not import this module.
"""
import ipaddress
from copy import deepcopy
from urllib.parse import urlsplit, urlunsplit
from .contracts import seal
from .run_store import RunAlreadyExists, RevisionConflict, ReceiptConflict
from .workflow import Workflow, digest, runtime_identity

__all__ = ['assert_run_store_contract', 'assert_session_store_contract',
           'stable_identity', 'stable_fingerprint']


def _is_loopback(host):
    if host == 'localhost':
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    # 127.0.0.0/8 and ::1 only; scoped or IPv4-mapped forms stay untouched.
    return address.is_loopback if address.version == 4 else address == ipaddress.IPv6Address('::1')


def _stable_url(url):
    """Return ``url`` with an explicit loopback port replaced by 0, else unchanged."""
    if type(url) is not str:
        return url
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return url  # Malformed (for example a non-numeric port): leave it sealed verbatim.
    # urlsplit strips surrounding whitespace, removes tabs and newlines anywhere
    # and drops an empty "?" or "#". Normalise only URLs it round-trips exactly,
    # so nothing but the port can differ between the sealed and stable forms.
    # It also lowercases the scheme, which Runtime accepts in any case
    # ("HTTP://"): compare the scheme case-insensitively, everything after it
    # exactly, and keep the caller's scheme spelling in the result.
    scheme = len(parts.scheme)
    if url[:scheme].lower() != parts.scheme or url[scheme:] != urlunsplit(parts)[scheme:]:
        return url
    # Without userinfo the netloc is exactly "host:port"; keep the host spelling.
    if port is None or host is None or '@' in parts.netloc or not _is_loopback(host):
        return url
    stable = urlunsplit(parts._replace(netloc=parts.netloc.rpartition(':')[0] + ':0'))
    return url[:scheme] + stable[scheme:]


def stable_identity(config):
    """``runtime_identity(config)`` with every explicit loopback port set to 0.

    Loopback means ``localhost``, 127.0.0.0/8 and ``::1``, in any letter case.
    Scheme and host spelling (letter case included), path and every non-loopback
    URL are unchanged. Left verbatim, port included: userinfo,
    ``localhost.``, ``0.0.0.0``, ``[::ffff:127.0.0.1]``, scoped ``[::1%lo0]``,
    ``127.1``, URLs without a port, malformed ports, and URLs ``urlsplit`` does
    not round-trip exactly (whitespace, empty ``?`` or ``#``).
    Test-only: the result MUST NOT be compared with production seals.
    """
    value = runtime_identity(config)
    for endpoint in value.get('profiles', {}).values():
        if 'base_url' in endpoint:
            endpoint['base_url'] = _stable_url(endpoint['base_url'])
    return value


def stable_fingerprint(workflow):
    """Digest of exactly what ``workflow`` sealed, using ``stable_identity``.

    The material comes from the same code path that produced
    ``workflow.fingerprint``; that path is first checked to reproduce the
    real seal. Test-only: the result MUST NOT be compared with production seals.
    """
    if not isinstance(workflow, Workflow):
        raise TypeError('stable_fingerprint requires a built Workflow')
    if digest(workflow._fingerprint_payload()) != workflow.fingerprint:
        raise ValueError('workflow material no longer reproduces its fingerprint')
    return digest(workflow._fingerprint_payload(identity=stable_identity))


def _raises(error, operation):
    try:
        operation()
    except error:
        return
    raise AssertionError(f'expected {error.__name__}')


def assert_run_store_contract(store, *, state, receipt):
    run_id = state['run_id']
    with store.lease(run_id) as lease:
        revision = store.create_run(run_id, state, lease)
        snapshot = store.load_run(run_id)
        assert snapshot.state == state and snapshot.revision == revision
        snapshot.state['inputs'] = {'mutated': True}
        assert store.load_run(run_id).state['inputs'] == state['inputs']
        _raises(RunAlreadyExists, lambda: store.create_run(run_id, state, lease))
        newer = seal(deepcopy(state) | {'inputs': {'new': True}})
        next_revision = store.save_run(run_id, newer, revision, lease)
        assert next_revision != revision
        _raises(RevisionConflict, lambda: store.save_run(run_id, state, revision, lease))
        store.save_receipt(run_id, receipt['id'], receipt, lease)
        store.save_receipt(run_id, receipt['id'], deepcopy(receipt), lease)
        assert store.load_receipt(run_id, receipt['id']) == receipt
        changed = seal(receipt | {'events': [{'event': 'different'}]})
        _raises(ReceiptConflict, lambda: store.save_receipt(run_id, receipt['id'], changed, lease))


def assert_session_store_contract(store, *, scope, state, receipt):
    """Caller owns provisioning/cleanup and supplies a pending allocated attempt."""
    from .session_contracts import mark_dispatch, seal as session_seal
    from .conversation_errors import SessionAlreadyExists
    sid,aid=state['sessionId'],receipt['invocationId']
    with store.lease(sid,scope=scope) as lease:
        revision=store.create_session(sid,state,lease,scope=scope)
        loaded=store.load_session(sid,scope=scope)
        assert loaded.state==state and loaded.revision==revision
        loaded.state['turns'].append({'forged':True})
        assert store.load_session(sid,scope=scope).state==state
        _raises(SessionAlreadyExists,lambda:store.create_session(sid,state,lease,scope=scope))
        running=mark_dispatch(state,aid)
        newer=store.save_session(sid,running,revision,lease,scope=scope)
        assert newer!=revision
        _raises(RevisionConflict,lambda:store.save_session(sid,running,revision,lease,scope=scope))
        store.save_receipt(sid,aid,receipt,lease,scope=scope)
        store.save_receipt(sid,aid,deepcopy(receipt),lease,scope=scope)
        assert store.load_receipt(sid,aid,scope=scope)==receipt
        changed=session_seal(receipt|{'result':receipt['result']|{'answer':'changed'}})
        _raises(ReceiptConflict,lambda:store.save_receipt(sid,aid,changed,lease,scope=scope))
