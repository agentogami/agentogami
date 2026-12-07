"""The brain's prompt variants are all under an automatic check (owner's decision of 2026-11-19: p12 the default, p11 the
rollback; Issue #172: p13 the default, p12 the rollback and p11 the older one; clients/brain/README.md, "Prompt version and
rollback"). Each rollback has its marker (`prompt_p11`, `prompt_p12`), its pinned list and its own child process here.

The brain module binds its prompt when it is imported (`brain.tool_text.PROMPT`: the tool list, the tool texts and the host's p12
lines follow it), so one process can show only one variant. The default process (p12) runs the tests that fit it. A test that
asserts the p11 rollback carries `@pytest.mark.prompt_p11` and is deselected there; this module runs every such test in a process
started with AGENTOGAMI_BRAIN_PROMPT=p11, so the full suite checks the rollback as it checks the default.

The set is pinned: `tests/fixtures/prompt_p11_nodeids.txt` lists the exact node ids the p11 process must run (regenerate it with
`AGENTOGAMI_BRAIN_PROMPT=p11 python tests/fixture_writers/prompt_p11_nodeids_writer.py --write` when a test is marked or unmarked).
A deleted or misspelt marker, a renamed test or a module whose `pytestmark` went missing changes what the child ran and fails here
by name. With a database URL set, nothing may be skipped; without one, only the tests the list marks `postgres` may be.

Which job runs what: the `test` job of ci.yml (no database) runs this module; its `postgres` job runs the p11 process's Postgres tests
(`-m "prompt_p11 and postgres"`) with AGENTOGAMI_REQUIRE_POSTGRES, so a skipped one fails there; the home server's full suite runs both.
The generated files of both variants are also checked by the python job of pr-checks.yml, the job that gates `dev`.

Offline: conftest's network guard applies in the child."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ROLLBACKS = ("p11", "p12", "p14")   # P12 since p13 became the default; p14, the lean trial profile (not a rollback)
LIST = REPO / "tests" / "fixtures" / "prompt_p11_nodeids.txt"
REGENERATE = "AGENTOGAMI_BRAIN_PROMPT=p11 python tests/fixture_writers/prompt_p11_nodeids_writer.py --write"
# A node id may hold spaces (test_prompt_p12.py's parametrized rules), so the id runs up to the outcome word
_LINE = re.compile(r"^(tests/\S+::.+?)\s+(PASSED|SKIPPED|FAILED|ERROR|XFAIL|XPASS)\b", re.M)


def _list(version: str) -> Path:
    return REPO / "tests" / "fixtures" / f"prompt_{version}_nodeids.txt"


def _regenerate(version: str) -> str:
    return REGENERATE.replace("=p11", f"={version}")


def _pinned(version: str = "p11") -> dict[str, bool]:
    """{node id: needs Postgres}, from the committed list of `version`."""
    found = {}
    for line in _list(version).read_text(encoding="utf-8").splitlines():
        postgres = line.endswith(" postgres")   # A node id may hold spaces, so the flag is read from the end
        found[line.removesuffix(" postgres")] = postgres
    return found


@pytest.mark.parametrize("version", ROLLBACKS)
def test_the_pinned_list_is_what_the_markers_say_in_a_rollback_process(version):
    """The list names tests that exist: every node id's file is in the tree (a cheap check that needs no child); the exact comparison
    with the rollback's process is the next test's, which runs those tests and so sees what really ran."""
    pinned = _pinned(version)
    assert len(pinned) >= 8 and all(node.startswith("tests/") for node in pinned)
    for node in pinned:
        assert (REPO / node.split("::")[0]).is_file(), f"{node}: no such test file; regenerate with `{_regenerate(version)}`"


@pytest.mark.slow
@pytest.mark.parametrize("version", ROLLBACKS)
def test_every_rollback_test_passes_in_its_own_process_and_the_set_is_the_pinned_one(version):
    from brain.tool_text import PROMPT
    if os.environ.get("AGENTOGAMI_BRAIN_PROMPT", "").strip() == version or PROMPT == version:
        pytest.skip(f"already a {version} process: the prompt_{version} tests run in this one")
    pinned = _pinned(version)
    REGENERATE = _regenerate(version)
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_CURRENT_TEST"}
    env["AGENTOGAMI_BRAIN_PROMPT"] = version
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run([sys.executable, "-m", "pytest", "tests", "-m", f"prompt_{version}", "-v", "-rfEs", "--no-header", "-p",
                           "no:cacheprovider"], capture_output=True, text=True, env=env, cwd=str(REPO), timeout=1800)
    tail = (done.stdout + done.stderr)[-3000:]
    assert done.returncode == 0, tail
    outcomes = {node: result for node, result in _LINE.findall(done.stdout)}
    missing, extra = sorted(set(pinned) - set(outcomes)), sorted(set(outcomes) - set(pinned))
    assert not missing and not extra, (f"the {version} process ran a different set than tests/fixtures/prompt_{version}_nodeids.txt "
                                       f"(missing {missing}, extra {extra}); if a test was marked or unmarked on purpose, "
                                       f"regenerate with `{REGENERATE}`")
    bad = {node: result for node, result in outcomes.items() if result not in ("PASSED", "SKIPPED")}
    assert not bad, (bad, tail)
    database = bool(env.get("AGENTOGAMI_TEST_DATABASE_URL"))
    skipped = sorted(node for node, result in outcomes.items() if result == "SKIPPED")
    if database:
        assert not skipped, f"a database is configured, yet the {version} process skipped: {skipped}"
    else:
        assert all(pinned[node] for node in skipped), f"skipped tests that need no database: {[n for n in skipped if not pinned[n]]}"
    assert sum(result == "PASSED" for result in outcomes.values()) >= sum(not needs for needs in pinned.values()), tail
