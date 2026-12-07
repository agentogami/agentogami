"""Bug-class sweep 1, P65: a byte bound is measured in the bytes that will really be sent or stored.

`json.dumps` escapes every non-ASCII character as a six-byte `\\uXXXX` by default, so a bound measured on that string counts
a Persian character (two bytes in UTF-8) three times over: Persian text hit the cap at a third of the size it should
(G6 run 1: the judge payload; the sweep found the same measure in three more places). Each test uses Persian text that fits the
bound in UTF-8 but not escaped, and a plain-ASCII twin that really exceeds the bound, so the bound itself still holds.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from agentogami.adapters.http import spec_import
from agentogami.capabilities.tasks.file_text import MAX_READ_BYTES, MAX_SEARCH_RESULTS
from agentogami.contracts import SpecRef
from agentogami.hosts.delivery_receipt import MAX_RECEIPT_BYTES, check_receipt
from agentogami.hosts.memory import _BoundMemory

PERSIAN = 'سلام دنیا، این یک متن فارسی است. '          # 2 bytes a letter in UTF-8, 6 once escaped
SPEC = SpecRef(client_id='c1', name='orders', version='v2', spec_hash='a' * 64)
DIGEST = 'sha256:' + '1' * 64


def _receipt(note):
    return {'schema': 1, 'status': 'smoke_passed', 'client': 'orders', 'agentogami_version': '1', 'environment': 'dev',
            'image': {'ref': 'orders:1', 'digest': DIGEST, 'base': 'agentogami:1'}, 'health': {'service': 'app', 'status': 'healthy'},
            'steps': {'built': True, 'booted': True, 'smoke_passed': True}, 'smoke': 'ok', 'provider': 'other',
            'note': note, 'created_at': '2026-10-17T10:00:00+00:00'}


def test_persian_receipt_is_measured_in_utf8_bytes_and_an_oversize_one_is_still_refused():
    note = PERSIAN * (MAX_RECEIPT_BYTES // (len(PERSIAN.encode('utf-8')) * 2))      # about half the cap in UTF-8
    assert len(json.dumps(note).encode('utf-8')) > MAX_RECEIPT_BYTES > len(json.dumps(note, ensure_ascii=False).encode('utf-8'))
    assert check_receipt(_receipt(note), SPEC)['image_digest'] == DIGEST
    with pytest.raises(ValueError, match='missing or too large'):
        check_receipt(_receipt('x' * MAX_RECEIPT_BYTES), SPEC)
    with pytest.raises(ValueError, match='missing or too large'):
        check_receipt(_receipt(PERSIAN * 2 * (MAX_RECEIPT_BYTES // len(PERSIAN.encode('utf-8')))), SPEC)


def _memory(files):
    """The search path of a bound memory, over a stub store: only the folder listing and the file reads are used."""
    async def allowed(identity, name):
        return True
    store = SimpleNamespace(memory_paths=lambda principal, folder: sorted(files),
        memory_read=lambda principal, folder, path: {'content': files[path], 'version': 1})
    identity = SimpleNamespace(principal=SimpleNamespace(subject_id='u1', tenant_id='t1'))
    return _BoundMemory(SimpleNamespace(_read_allowed=allowed, store=store), identity, [])


def _search(files, query):
    return asyncio.run(_memory(files).search({'folder': 'user', 'query': query}))


def test_memory_search_does_not_cut_persian_matches_at_a_third_of_the_size_cap():
    line = 'کلیدواژه ' + PERSIAN * 6             # one match is about 410 UTF-8 bytes, about 1040 escaped
    files = {'notes.md': '\n'.join(line for _ in range(MAX_SEARCH_RESULTS + 20))}
    assert MAX_SEARCH_RESULTS * 1000 > MAX_READ_BYTES > MAX_SEARCH_RESULTS * 450
    found = _search(files, 'کلیدواژه').model_result
    # the 100-match cap is what ends the list, not the byte cap measured on escaped text
    assert len(found['matches']) == MAX_SEARCH_RESULTS and found['truncated'] is True
    assert sum(len(json.dumps(m, ensure_ascii=False).encode('utf-8')) for m in found['matches']) <= MAX_READ_BYTES


def test_memory_search_byte_cap_still_applies_to_real_bytes():
    line = 'needle ' + 'x' * 480                   # plain ASCII: about 540 bytes a match, so the byte cap ends the list first
    files = {'notes.md': '\n'.join(line for _ in range(MAX_SEARCH_RESULTS))}
    found = _search(files, 'needle').model_result
    assert found['truncated'] is True and len(found['matches']) < MAX_SEARCH_RESULTS
    assert sum(len(json.dumps(m).encode('utf-8')) for m in found['matches']) <= MAX_READ_BYTES


def _openapi(description):
    return {'openapi': '3.0.3', 'info': {'title': 't', 'description': description}, 'servers': [{'url': 'https://api.test'}],
            'paths': {'/orders': {'get': {'operationId': 'listOrders', 'responses': {'200': {'description': 'ok'}}}}}}


def test_persian_openapi_document_is_measured_in_utf8_bytes():
    letters = spec_import.MAX_DOC_BYTES // 3            # 2 bytes each in UTF-8 (about 2/3 of the cap), 6 once escaped
    doc = _openapi('ب' * letters)
    assert len(json.dumps(doc).encode('utf-8')) > spec_import.MAX_DOC_BYTES > len(json.dumps(doc, ensure_ascii=False).encode('utf-8'))
    assert spec_import.from_openapi(doc)['spec']['tools']
    with pytest.raises(spec_import.SpecImportError, match='exceeds'):
        spec_import.from_openapi(_openapi('x' * spec_import.MAX_DOC_BYTES))
    with pytest.raises(spec_import.SpecImportError, match='exceeds'):
        spec_import.from_openapi(_openapi('ب' * (spec_import.MAX_DOC_BYTES // 2 + 1)))
