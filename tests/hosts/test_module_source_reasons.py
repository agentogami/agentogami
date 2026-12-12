"""A generated module that does not check is still refused with the one fixed sentence, and the operator's log now names
the module and which check failed (missing, not a regular single-link file or a link, changed during the read, declaration
does not match its name). The log carries no path, no source text and no exception text."""
import asyncio
import logging
import os
from types import SimpleNamespace

import pytest

from agentogami import custom_tools
from agentogami.contracts import SpecRejected
from agentogami.hosts.kept_query_reads import KeptQueryReads
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import kept_queries
from agentogami.kernel.compose.composer import Composer
from agentogami.kernel.compose.kept_queries import check_module_sources, module_source_problem
from agentogami.kernel.events import tool_progress

MANIFEST = {'name': 'lookup_order', 'version': 1, 'purpose': 'Look up one order by its number', 'side_effects': False,
            'secret_refs': [], 'egress': ['api.shop.example'], 'dependencies': ['httpx'], 'reads': [], 'writes': [],
            'traces_to': []}
CODE = ('import httpx\n\n'
        'def lookup_order(order_id: int) -> dict:\n'
        '    return {"id": order_id}\n')
SOURCE_HASH = 'sha256:' + 'a' * 64
REFUSAL = 'fixed query source changed'


def _module(root):
    declaration = custom_tools.declaration_of(MANIFEST, CODE, SOURCE_HASH)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    return module


def _missing(root, module, monkeypatch):
    os.remove(root / 'src' / module / '__init__.py')
    os.rmdir(root / 'src' / module)


def _two_links(root, module, monkeypatch):
    os.link(root / 'src' / module / '__init__.py', root / 'second-name.py')


def _folder_link(root, module, monkeypatch):
    os.rename(root / 'src' / module, root / 'elsewhere')
    os.symlink(root / 'elsewhere', root / 'src' / module, target_is_directory=True)


def _changed_while_read(root, module, monkeypatch):
    # Every identity read differs, as when a writer replaces the file between the checks of one read
    monkeypatch.setattr(kept_queries, '_identity', lambda info: object())


def _edited(root, module, monkeypatch):
    path = root / 'src' / module / '__init__.py'
    path.write_text(path.read_text(encoding='utf-8').replace('order_id', 'order_no'), encoding='utf-8', newline='\n')


CASES = [
    (_missing, 'source missing from the client folder'),
    (_two_links, 'source is not a regular single-link file, or is a link'),
    (_folder_link, 'source is not a regular single-link file, or is a link'),
    (_changed_while_read, 'source changed during the read'),
    (_edited, 'declaration does not match its name'),
]


def _no_leak(text, root):
    assert str(root) not in text and 'order_' not in text and 'Traceback' not in text


def test_a_module_that_checks_has_no_problem(tmp_path):
    module = _module(tmp_path)
    assert module_source_problem(tmp_path, [module]) is None and check_module_sources(tmp_path, [module]) is True


@pytest.mark.parametrize('break_it,reason', CASES, ids=[case[0].__name__.strip('_') for case in CASES])
def test_each_failed_check_is_still_refused_and_names_its_reason(tmp_path, monkeypatch, break_it, reason):
    module = _module(tmp_path)
    break_it(tmp_path, module, monkeypatch)
    assert check_module_sources(tmp_path, [module]) is False, 'the source check still refuses it'
    assert module_source_problem(tmp_path, ['other.module', module]) == (module, reason)


def test_no_client_folder_is_named_too():
    module = custom_tools.PREFIX + 'b' * 64
    assert module_source_problem(None, [module]) == (module, 'the deployment has no client folder')
    assert check_module_sources(None, [module]) is False


@pytest.mark.parametrize('break_it,reason', CASES, ids=[case[0].__name__.strip('_') for case in CASES])
def test_the_composer_logs_the_module_and_reason_and_keeps_the_fixed_refusal(tmp_path, monkeypatch, caplog,
                                                                                   break_it, reason):
    module = _module(tmp_path)
    break_it(tmp_path, module, monkeypatch)
    composer = Composer.__new__(Composer)
    composer._kept_queries = KeptQueryReads(None, units=None, fence=None, authority=None, clock=None, client_root=tmp_path)
    spec = SimpleNamespace(tools=SimpleNamespace(modules=(module,)))

    async def snapshot(ref):
        return spec

    composer._snapshot = snapshot
    ref = SimpleNamespace(client_id='acme', name='sales-summary', version=1)
    with caplog.at_level(logging.WARNING, logger='agentogami.kernel.compose.composer'):
        with pytest.raises(SpecRejected) as refused:
            asyncio.run(composer.assemble(ref))
    assert refused.value.report == {'refusals': [REFUSAL]}
    [line] = [record.getMessage() for record in caplog.records if module in record.getMessage()]
    assert 'acme' in line and 'sales-summary@1' in line and line.endswith(reason)
    _no_leak(caplog.text, tmp_path)


@pytest.mark.parametrize('break_it,reason', CASES, ids=[case[0].__name__.strip('_') for case in CASES])
def test_opening_the_kernel_logs_the_module_and_reason_and_keeps_the_fixed_refusal(tmp_path, monkeypatch, caplog,
                                                                                         break_it, reason):
    module = _module(tmp_path)
    break_it(tmp_path, module, monkeypatch)
    monkeypatch.setattr(tool_progress, '_preview_scrub', None)   # open_kernel sets it; the test leaves it as it was
    host = SimpleNamespace(settings=SimpleNamespace(client_id='acme'), secrets=object(), units=None)
    client = SimpleNamespace(root=tmp_path, spec=SimpleNamespace(name='sales-summary', tools=SimpleNamespace(modules=(module,))),
                             deploy=SimpleNamespace(providers=()))

    async def open_it():
        async with open_kernel(host, client):
            pass

    with caplog.at_level(logging.WARNING, logger='agentogami.hosts'):
        with pytest.raises(SpecRejected) as refused:
            asyncio.run(open_it())
    assert refused.value.report == {'refusals': [REFUSAL]}
    [line] = [record.getMessage() for record in caplog.records if module in record.getMessage()]
    assert 'acme' in line and 'sales-summary' in line and line.endswith(reason)
    _no_leak(caplog.text, tmp_path)
