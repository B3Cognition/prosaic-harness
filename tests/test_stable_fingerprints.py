"""Test-only stable fingerprints never weaken the production seal."""
import ast
import inspect
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml
from prosaic_runtime import EndpointConfig, ProsaicArtifact

import prosaic_harness
from prosaic_harness import Workflow
from prosaic_harness.workflow import digest, runtime_identity
from prosaic_harness.testing import stable_fingerprint, stable_identity
from test_workflow_factory import config, factory, graph

LOOPBACK = ['http://localhost:{port}/v1', 'https://LOCALHOST:{port}/v1', 'http://127.0.0.1:{port}/v1',
            'http://127.8.9.10:{port}/api/v1', 'http://[::1]:{port}/v1', 'http://[::1]:{port}',
            # Runtime accepts any scheme case; the result keeps the caller's spelling.
            'HTTP://localhost:{port}/v1', 'Http://LOCALHOST:{port}/v1', 'HTTPS://[::1]:{port}/v1',
            'hTTp://127.0.0.1:{port}', 'HTTP://LocalHost:{port}/Api/V1']
REMOTE = ['http://192.0.2.10:{port}/v1', 'https://api.example.test:{port}/v1',
          'http://[2001:db8::1]:{port}/v1', 'http://localhost.example.test:{port}/v1',
          'http://128.0.0.1:{port}/v1', 'http://[::ffff:127.0.0.1]:{port}/v1',
          'HTTP://192.0.2.10:{port}/v1', 'HTTPS://API.EXAMPLE.TEST:{port}/v1']


def endpoint_config(*urls):
    profiles = {f'p{index}': EndpointConfig(url, 'synthetic', features={'streaming': False})
                for index, url in enumerate(urls)}
    return config(profiles=profiles, routes={'fast': 'p0'}, default_profile='p0')


def build(*urls):
    return factory(cfg=endpoint_config(*urls)).build(graph())


@pytest.mark.parametrize('template', LOOPBACK)
def test_loopback_port_is_stable_only_in_test_mode(template):
    first, second = (endpoint_config(template.format(port=port)) for port in (50123, 50124))
    assert runtime_identity(first) != runtime_identity(second)
    assert stable_identity(first) == stable_identity(second)
    assert stable_identity(first)['profiles']['p0']['base_url'] == template.format(port=0)
    a, b = build(template.format(port=50123)), build(template.format(port=50124))
    assert a.fingerprint != b.fingerprint
    assert stable_fingerprint(a) == stable_fingerprint(b)


@pytest.mark.parametrize('template', REMOTE)
def test_non_loopback_hosts_are_never_normalised(template):
    first, second = (endpoint_config(template.format(port=port)) for port in (50123, 50124))
    assert stable_identity(first) == runtime_identity(first)
    assert stable_identity(first) != stable_identity(second)
    a, b = build(template.format(port=50123)), build(template.format(port=50124))
    assert a.fingerprint != b.fingerprint
    assert stable_fingerprint(a) != stable_fingerprint(b)
    # No loopback endpoint: the stable path reproduces the production seal exactly.
    assert stable_fingerprint(a) == a.fingerprint


@pytest.mark.parametrize('left,right', [
    ('http://localhost:50123/v1', 'http://localhost:50124/v2'),
    ('http://localhost:50123/v1', 'http://127.0.0.1:50124/v1'),
    ('http://localhost:50123/v1', 'https://localhost:50124/v1'),
    ('http://[::1]:50123/v1', 'http://127.0.0.1:50124/v1'),
    ('http://localhost:50123/v1', 'http://192.0.2.10:50124/v1'),
    # Letter case is a difference too, so it is never folded away.
    ('http://localhost:50123/v1', 'HTTP://localhost:50124/v1'),
    ('https://[::1]:50123/v1', 'Https://[::1]:50124/v1'),
    ('http://localhost:50123/v1', 'http://LOCALHOST:50124/v1'),
    ('HTTP://localhost:50123/v1', 'HTTP://localhost:50124/V1'),
])
def test_path_scheme_and_host_differences_remain_in_both_modes(left, right):
    a, b = build(left), build(right)
    assert a.fingerprint != b.fingerprint
    assert stable_fingerprint(a) != stable_fingerprint(b)



def test_uppercase_scheme_port_is_normalised_and_spelling_kept():
    # The reviewer's case: only the port differs, so the stable fingerprints match.
    a, b = build('HTTP://localhost:50123/v1'), build('HTTP://localhost:50124/v1')
    assert a.fingerprint != b.fingerprint
    assert stable_fingerprint(a) == stable_fingerprint(b)
    assert stable_identity(endpoint_config('HTTP://localhost:50123/v1'))['profiles']['p0']['base_url'] == \
        'HTTP://localhost:0/v1'
    # The scheme spelling is part of the sealed URL, so it is not folded into "http".
    lower = build('http://localhost:50123/v1')
    assert stable_fingerprint(a) != stable_fingerprint(lower)

def test_every_profile_is_normalised_independently():
    first = endpoint_config('http://localhost:50123/v1', 'http://[::1]:50124/v1', 'https://api.example.test:8443/v1')
    second = endpoint_config('http://localhost:60001/v1', 'http://[::1]:60002/v1', 'https://api.example.test:8443/v1')
    profiles = stable_identity(first)['profiles']
    assert {name: value['base_url'] for name, value in profiles.items()} == {
        'p0': 'http://localhost:0/v1', 'p1': 'http://[::1]:0/v1', 'p2': 'https://api.example.test:8443/v1'}
    assert stable_identity(first) == stable_identity(second)
    changed = endpoint_config('http://localhost:60001/v1', 'http://[::1]:60002/v1', 'https://api.example.test:9443/v1')
    assert stable_identity(first) != stable_identity(changed)


@pytest.mark.parametrize('url,with_port', [('http://localhost/v1', 'http://localhost:1/v1'),
    ('https://127.0.0.1/v1', 'https://127.0.0.1:1/v1'), ('http://[::1]/v1', 'http://[::1]:1/v1'),
    ('https://api.example.test/v1', 'https://api.example.test:1/v1')])
def test_urls_without_ports_are_unchanged(url, with_port):
    cfg = endpoint_config(url)
    assert stable_identity(cfg) == runtime_identity(cfg)
    workflow = build(url)
    assert stable_fingerprint(workflow) == workflow.fingerprint
    # An implicit port is not treated as equal to an explicit one.
    assert stable_identity(cfg) != stable_identity(endpoint_config(with_port))


@pytest.mark.parametrize('url', ['http://localhost:99999/v1', 'http://localhost:port/v1',
                                 'http://user@localhost:5/v1', 'http://user:secret@[::1]:5/v1'])
def test_malformed_or_credentialed_urls_are_left_verbatim(url):
    cfg = endpoint_config('http://localhost:1/v1')
    # EndpointConfig rejects some of these; bypass it to prove the helper is safe anyway.
    object.__setattr__(cfg.profiles['p0'], 'base_url', url)
    assert stable_identity(cfg)['profiles']['p0']['base_url'] == url
    assert stable_identity(cfg) == runtime_identity(cfg)


@pytest.mark.parametrize('url', ['http://127.0.0.1:50123/v\t1', 'http://127.0.0.1:50123/v1\n',
                                 ' http://127.0.0.1:50123/v1', 'http://local\rhost:50123/v1',
                                 'http://127.0.0.1:50123/v1?', 'http://127.0.0.1:50123/v1#',
                                 'HTTP://127.0.0.1:50123/v1?', ' HTTP://127.0.0.1:50123/v1',
                                 'HT\tTP://127.0.0.1:50123/v1', 'HTTP://127.0.0.1:50123/v1\n'])
def test_urls_that_do_not_round_trip_keep_every_difference(url):
    # Runtime accepts these, and urlsplit would silently drop the whitespace or
    # empty query that makes them differ from the clean URL.
    clean = build('http://127.0.0.1:50124/v1')
    workflow = build(url)
    assert stable_identity(endpoint_config(url))['profiles']['p0']['base_url'] == url
    assert stable_fingerprint(workflow) == workflow.fingerprint != clean.fingerprint
    assert stable_fingerprint(workflow) != stable_fingerprint(clean)


# Every form docs/workflow-factory.md lists as left verbatim, port included.
VERBATIM = ['http://u:p@127.0.0.1:{port}/', 'http://localhost.:{port}/v1', 'http://0.0.0.0:{port}/v1',
            'http://[::ffff:127.0.0.1]:{port}/v1', 'http://[::1%lo0]:{port}/v1', 'http://127.1:{port}/v1',
            'http://localhost/v1', 'http://localhost:99999/v1', 'http://localhost:port/v1',
            ' http://127.0.0.1:{port}/v1', 'http://127.0.0.1:{port}/v\t1', 'http://127.0.0.1:{port}/v1?',
            'http://127.0.0.1:{port}/v1#', 'HTTP://u:p@127.0.0.1:{port}/', 'HTTP://127.0.0.1:{port}/v1?',
            'HTTP://localhost.:{port}/v1']


@pytest.mark.parametrize('template', VERBATIM)
def test_documented_verbatim_forms_keep_their_port(template):
    identities = []
    for port in (50123, 50124):
        url = template.format(port=port)
        cfg = endpoint_config('http://localhost:1/v1')
        object.__setattr__(cfg.profiles['p0'], 'base_url', url)  # Runtime rejects userinfo.
        assert stable_identity(cfg)['profiles']['p0']['base_url'] == url
        assert stable_identity(cfg) == runtime_identity(cfg)
        identities.append(stable_identity(cfg))
    if '{port}' in template:
        assert identities[0] != identities[1]


def test_stable_identity_returns_fresh_data_without_touching_config():
    cfg = endpoint_config('http://localhost:50123/v1')
    before = runtime_identity(cfg)
    stable_identity(cfg)['profiles']['p0']['model'] = 'changed'
    assert cfg.profiles['p0'].base_url == 'http://localhost:50123/v1'
    assert runtime_identity(cfg) == before


def _yaml_workflow(tmp_path, monkeypatch, url):
    root = tmp_path / url.split(':')[-1].replace('/', '_')
    (root / '.prosaic').mkdir(parents=True)
    (root / 'result.json').write_text(json.dumps({'type': 'object', 'required': ['approved'],
        'properties': {'approved': {'type': 'boolean'}}, 'additionalProperties': False}))
    (root / 'runtime.yml').write_text(yaml.safe_dump({'default_profile': 'local', 'routes': {'fast': 'local'},
        'profiles': {'local': {'base_url': url, 'model': 'synthetic'}}}))
    (root / 'flow.yml').write_text(yaml.safe_dump({'version': 1, 'start': 'author', 'runtime': 'runtime.yml',
        'source': '.prosaic', 'limits': {'max_calls': 2, 'timeout_s': 10}, 'steps': {
            'author': {'kind': 'agent', 'agent': 'subagents/author.md', 'schema': 'result.json', 'next': 'done'},
            'done': {'kind': 'finish'}}}))
    monkeypatch.setattr('prosaic_harness.workflow.inspect_artifact', lambda *a, **k: ProsaicArtifact(
        'author', 'subagent', {'name': 'author', 'description': 'Synthetic author', 'model_tier': 'fast'}, 'Return JSON.'))
    return Workflow.load(root / 'flow.yml')


def test_loaded_workflows_use_the_same_stable_path(tmp_path, monkeypatch):
    a = _yaml_workflow(tmp_path, monkeypatch, 'http://127.0.0.1:50123/v1')
    b = _yaml_workflow(tmp_path, monkeypatch, 'http://127.0.0.1:50124/v1')
    c = _yaml_workflow(tmp_path, monkeypatch, 'http://127.0.0.1:50125/v2')
    assert a.fingerprint != b.fingerprint
    assert stable_fingerprint(a) == stable_fingerprint(b) != stable_fingerprint(c)
    remote = _yaml_workflow(tmp_path, monkeypatch, 'https://api.example.test:8443/v1')
    assert stable_fingerprint(remote) == remote.fingerprint


def test_stable_fingerprint_refuses_material_that_no_longer_matches_its_seal():
    workflow = build('http://localhost:50123/v1')
    sealed = workflow.fingerprint
    assert stable_fingerprint(workflow) != sealed and workflow.fingerprint == sealed
    workflow.prepare_inputs({})  # Production readmission is unaffected by the helper.
    workflow.definition['name'] = 'changed'
    with pytest.raises((ValueError, prosaic_harness.WorkflowAdmissionError)):
        stable_fingerprint(workflow)
    with pytest.raises(TypeError):
        stable_fingerprint(object())


def test_production_sealing_defaults_to_the_real_identity():
    from prosaic_harness import factory as factory_module, workflow as workflow_module
    for function in (factory_module._identity_payload, factory_module._NativeWorkflow._fingerprint_payload,
                     workflow_module.Workflow._fingerprint_payload):
        # Resolved at call time, not bound at import, so the default is None.
        assert inspect.signature(function).parameters['identity'].default is None
    workflow = build('http://localhost:50123/v1')
    assert workflow.current_fingerprint() == workflow.fingerprint == digest(workflow._fingerprint_payload())
    assert workflow.fingerprint != build('http://localhost:50124/v1').fingerprint


def test_patching_the_module_identity_still_changes_the_seal(monkeypatch):
    # Same behaviour as before the testing helpers existed: the seal looks up
    # runtime_identity at call time, so a patched module attribute applies.
    from prosaic_harness import factory as factory_module
    before = build('http://localhost:50123/v1').fingerprint
    monkeypatch.setattr(factory_module, 'runtime_identity', lambda cfg: {'replaced': True})
    assert build('http://localhost:50123/v1').fingerprint != before


def test_engine_never_imports_or_references_the_testing_helpers():
    package = Path(prosaic_harness.__file__).parent
    for path in package.rglob('*.py'):
        if path.name == 'testing.py':
            continue
        text = path.read_text()
        assert 'stable_identity' not in text and 'stable_fingerprint' not in text, path
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ''] + [f'{node.module or ""}.{alias.name}' for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            assert not any(name.split('.')[-1] == 'testing' for name in names), path
        assert "'testing'" not in text and '"testing"' not in text, path  # No dynamic import either.
    probe = ('import sys, pkgutil, importlib, prosaic_harness\n'
             'for m in pkgutil.walk_packages(prosaic_harness.__path__, "prosaic_harness."):\n'
             '    if m.name != "prosaic_harness.testing": importlib.import_module(m.name)\n'
             'assert "prosaic_harness.testing" not in sys.modules\n')
    subprocess.run([sys.executable, '-c', probe], check=True, timeout=120)
