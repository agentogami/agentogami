"""The generated RPC stub carries the project's declared Apache-2.0 licence in the image."""
import hashlib
import json
from pathlib import Path


def test_sandbox_rpc_stub_packages_declared_project_license():
    repository = Path(__file__).resolve().parents[1]
    inputs = repository / 'deploy/sandbox/native-inputs'
    license_path = inputs / 'licenses/agentogami/LICENSE'
    assert license_path.is_file(), 'RPC stub project licence is missing from image inputs'
    text = license_path.read_text(encoding='utf-8')
    assert text.startswith('Copyright 2026 Alex Mofidi\n\n                                 Apache License')
    notices = (inputs / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf-8')
    assert 'licenses/agentogami/LICENSE' in notices.split('## wheel:', 1)[0]
    assert 'declared Apache-2.0 licence' in notices.split('## wheel:', 1)[0]
    assert 'COPY licenses/ /opt/agentogami/licenses/' in (inputs / 'Dockerfile').read_text(encoding='utf-8')
    lock = json.loads((repository / 'deploy/sandbox/native-lock.json').read_bytes())
    identity = lock['files']['licenses/agentogami/LICENSE']
    raw = license_path.read_bytes()
    assert (identity['sha256'], identity['bytes']) == (hashlib.sha256(raw).hexdigest(), len(raw))
    assert 'Matching source/distribution materials remain pending.' in notices
