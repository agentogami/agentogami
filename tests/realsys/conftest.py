"""W5: the real-system offline suite (`pytest tests/realsys -q`, or `-m realsys` from anywhere).

Every file here reproduces the integration shape of one REAL client system, as a live golden run met it, with no model and no
network (the suite's network guard still applies; the Postgres tests use only AGENTOGAMI_TEST_DATABASE_URL). The harnesses are the
existing ones: the host tests' (tests/hosts), the ladder's tools-only designer (tests/ladder) and the adapters' world support.
Their helper modules sit beside the tests that own them, so this conftest puts those folders on the import path, as
tests/ladder/conftest.py does, and marks every test of this folder `realsys`.
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
for folder in (REPO, HERE, REPO / 'tests' / 'hosts', REPO / 'tests' / 'ladder', REPO / 'tests' / 'adapters',
               REPO / 'tests' / 'capabilities'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))


def pytest_configure(config):
    config.addinivalue_line('markers', 'realsys: the offline suite of real-system integration shapes (tests/realsys/README.md)')


def pytest_collection_modifyitems(items):
    for item in items:
        if HERE in Path(str(item.fspath)).resolve().parents:
            item.add_marker(pytest.mark.realsys)
