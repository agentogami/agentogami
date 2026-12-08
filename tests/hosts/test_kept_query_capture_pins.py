"""04.96: a kept-query capture retains the spec ref's hash-shaped version, and nothing else long."""
import hashlib
import json

import pytest

from agentogami.adapters.sql import SqlRefused, SqlResult, safe_result
from agentogami.contracts import Secret, SpecRef
from agentogami.hosts.kept_query_reads import _metadata_pins
from agentogami.capabilities.quality.models import canonical

CREDENTIAL = Secret(json.dumps({"user": "synthetic_reader", "password": "unrelated-synthetic-password"}))
HEX = lambda label: hashlib.sha256(label.encode()).hexdigest()


def retained(facts, pins):
    return safe_result(SqlResult(True, rows=(facts,)), CREDENTIAL, _sha256=pins).rows[0]


def ref(version):
    return SpecRef(client_id='client', name='ws_x', version=version, spec_hash=HEX('spec'))


def facts_for(spec_ref, extra=None):
    return {'spec_ref': spec_ref.model_dump(mode='json'), 'prepared': {'digest': HEX('digest'), 'tool_version': HEX('tool')},
        **(extra or {})}


@pytest.mark.parametrize('version', [HEX('source'), '1.0.0', 'v2'])
def test_kept_capture_retains_the_spec_version_exactly(version):
    facts = facts_for(ref(version))
    pins = _metadata_pins(ref(version), HEX('digest'), HEX('tool'))
    assert canonical(retained(facts, pins)) == canonical(facts)


def test_workspace_built_hash_version_was_redacted_without_its_pin():
    spec_ref = ref(HEX('source'))
    unpinned = retained(facts_for(spec_ref), (spec_ref.spec_hash, HEX('digest'), HEX('tool')))
    assert unpinned['spec_ref']['version'] == '[redacted]'


def test_only_the_exact_version_is_pinned_other_long_blobs_stay_redacted():
    spec_ref = ref(HEX('source'))
    pins = _metadata_pins(spec_ref, HEX('digest'), HEX('tool'))
    assert HEX('source') in pins and len(pins) == 4
    other = HEX('credential-lookalike')
    facts = facts_for(spec_ref, {'note': other, 'embedded': 'prefix-' + HEX('source'), 'blob': 'A' * 80})
    safe = retained(facts, pins)
    assert safe['spec_ref']['version'] == HEX('source')
    assert safe['note'] == '[redacted]' and safe['embedded'] != facts['embedded'] and safe['blob'] != 'A' * 80
    assert canonical(safe) != canonical(facts)


def test_non_hex_version_adds_no_pin_and_non_hex_pins_stay_refused():
    pins = _metadata_pins(ref('1.0.0'), HEX('digest'), HEX('tool'))
    assert len(pins) == 3
    with pytest.raises(SqlRefused, match='^result_type_refused$'):
        retained({'v': 1}, pins + ('1.0.0',))


def test_prefixed_hash_version_gets_no_pin_and_fails_closed():
    version = 'sha256:' + HEX('source')
    facts = facts_for(ref(version))
    pins = _metadata_pins(ref(version), HEX('digest'), HEX('tool'))
    assert len(pins) == 3
    assert canonical(retained(facts, pins)) != canonical(facts)
