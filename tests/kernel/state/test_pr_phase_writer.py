"""04.54: exact private phase writer; generic stores gain no journal authority."""
from pathlib import Path

import pytest

from agentogami.hosts.pr_phases import phases
from agentogami.kernel.state.namespaces import NamespaceStore, StoreTable
from agentogami.kernel.state.writers import WRITERS
from single_writer_scan import scan_single_writer


def test_pr_phase_is_not_registerable_as_generic_capability_state():
    with pytest.raises(ValueError, match='private'):
        NamespaceStore('exec', {'phases': StoreTable(phases, key='op_id', revision='digest', owner='op_id')},
            units=object(), fence=object(), authority=object())


def test_pr_phase_only_exact_host_file_may_write_immutable_plan_and_terminal_receipt(tmp_path):
    source = Path('agentogami/hosts/pr_phases.py').read_text(encoding='utf-8')
    (tmp_path / 'agentogami/kernel').mkdir(parents=True)
    host = tmp_path / 'agentogami/hosts'
    host.mkdir(parents=True)
    (host / 'pr_phases.py').write_text(source, encoding='utf-8')
    assert scan_single_writer(tmp_path, WRITERS) == []
    (host / 'untrusted.py').write_text(source, encoding='utf-8')
    assert any('untrusted.py' in problem for problem in scan_single_writer(tmp_path, WRITERS))
    capability = tmp_path / 'agentogami/capabilities/exec'
    capability.mkdir(parents=True)
    (capability / 'forged.py').write_text(source, encoding='utf-8')
    assert any('forged.py' in problem for problem in scan_single_writer(tmp_path, WRITERS))
    (host / 'pr_phases.py').write_text(source.replace("values(state='finished', receipt=receipt)",
        "values(state='finished', digest='different')"), encoding='utf-8')
    assert any('pr_phases.py' in problem for problem in scan_single_writer(tmp_path, WRITERS))
