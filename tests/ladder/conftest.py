"""05.39: the ladder's own import paths and gate.

The ladder reuses the native test harnesses (tests/hosts, tests/clients) and runs a real Docker Compose stack per rung, so it
is OFF unless `AGENTOGAMI_LADDER=1` (the CI job `ladder` sets it; so does a person running it by hand). Its helper modules sit
beside the tests, and the harness modules it imports sit in tests/hosts.
"""
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for folder in (HERE, HERE.parent / 'hosts'):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))


def pytest_configure(config):
    config.addinivalue_line('markers', 'ladder: a rung of the ladder gate (05.39): needs Docker, Postgres and AGENTOGAMI_LADDER=1')


def pytest_collection_modifyitems(items):
    """Without AGENTOGAMI_LADDER=1 a rung is a DEFERRED skip: the Postgres jobs set AGENTOGAMI_REQUIRE_POSTGRES=1, which turns any
    other skip of a Postgres test into a failure (agentogami/testing/pytest_plugin.py), and the rungs belong to the `ladder` job."""
    if os.environ.get('AGENTOGAMI_LADDER') == '1':
        return
    mark = pytest.mark.skip(reason='deferred: a rung boots Docker Compose stacks; the CI job `ladder` runs it '
                                   '(AGENTOGAMI_LADDER=1)')
    for item in items:
        if item.get_closest_marker('ladder') is not None and 'tests/ladder' in item.nodeid.replace('\\', '/'):
            item.add_marker(mark)


@pytest.fixture
def ladder_on():
    """Kept for a rung run by hand: it states what the rung needs."""
    if os.environ.get('AGENTOGAMI_LADDER') != '1':
        pytest.skip('the ladder boots Docker Compose stacks: set AGENTOGAMI_LADDER=1 (the CI job `ladder` does)')
