"""Test-suite network guard.

The agentogami core is offline by design (CLAUDE.md rule 5): no test may reach an
external host, so a refactor can never silently start making paid provider calls
from CI. Any attempt fails loudly instead of billing someone.

Loopback is allowed: on Windows, asyncio's proactor event loop wires its
self-pipe with a ``socket.socketpair()`` that connects to 127.0.0.1 — blocking
loopback would break every event-loop construction, not just network I/O.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest

# The brain package (clients/brain/src, release.md row 05.49) is a separate distribution; run from a checkout the
# suite and the processes it starts (hosts, scripts) import it from there.
_BRAIN_SRC = str(Path(__file__).resolve().parents[1] / "clients" / "brain" / "src")
if _BRAIN_SRC not in sys.path:
    sys.path.insert(0, _BRAIN_SRC)
if _BRAIN_SRC not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_BRAIN_SRC, os.environ.get("PYTHONPATH", "")) if p)

# The suite runs at the deployment default, the switch unset ('tasks': the platform's attack-style safety
# classes and a case the client's set marks `source: safety` are not sent, every other case is), which is production's path. A test that is ABOUT the platform's classes (their
# grading, the content-filter leniency, the pack versions) asks for the switch with the `attack_checks_on` fixture; a test of the
# old strictness sets it to 'strict'; a test of the default deletes nothing.
os.environ.pop("AGENTOGAMI_PLATFORM_ATTACK_CHECKS", None)


@pytest.fixture
def attack_checks_on(monkeypatch):
    """This test is about the withheld safety cases: the deployment sends everything (`on`), as before ."""
    monkeypatch.setenv("AGENTOGAMI_PLATFORM_ATTACK_CHECKS", "on")


@pytest.fixture
def client_safety_checks(monkeypatch):
    """This test is about the client's own safety cases: they are sent, the platform's attack classes are not (`client`; the
    default 'tasks', withholds a case the set marks `source: safety`)."""
    monkeypatch.setenv("AGENTOGAMI_PLATFORM_ATTACK_CHECKS", "client")


# agentogami's shared harness: the `postgres` marker and the `pg_schema` fixture (spec 00 §4; 00.7).
pytest_plugins = ("agentogami.testing.pytest_plugin",)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "off_purpose_question: the host adds the platform's one question off the client's business to a customer agent's first "
        "test set, as a deployment does (`_no_off_purpose_question` leaves it out of every other test)",
    )
    config.addinivalue_line(
        "markers",
        'law(name): this kernel test carries the Ring-0 law "L1".."L10" of docs/ENGINE-LAWS.md (05.71, T05.71)',
    )
    config.addinivalue_line(
        "markers",
        "prompt_p11: asserts the brain's p11 rollback prompt (the default is p12 since 2026-11-19). The brain module binds its prompt "
        "when it is imported, so the test can only run in a process started with AGENTOGAMI_BRAIN_PROMPT=p11: it is deselected in any "
        "other process, and tests/test_brain_prompt_variants.py runs every such test in a p11 process of its own",
    )
    config.addinivalue_line(
        "markers",
        "prompt_p12: asserts the brain's p12 rollback prompt (the default is p13 since ). As prompt_p11: it runs only in a "
        "process started with AGENTOGAMI_BRAIN_PROMPT=p12, and tests/test_brain_prompt_variants.py runs every such test in one",
    )
    config.addinivalue_line(
        "markers",
        "prompt_p14: asserts the brain's lean trial profile p14. As prompt_p11: it runs only in a process started with "
        "AGENTOGAMI_BRAIN_PROMPT=p14, and tests/test_brain_prompt_variants.py runs every such test in one",
    )
    config.addinivalue_line(
        "markers",
        "prompt_p13l: asserts the brain's p13l trial arm (p13 with lazy tool families). It runs only in a process started "
        "with AGENTOGAMI_BRAIN_PROMPT=p13l; tests/clients/brain/test_prompt_p13l.py runs every such test in one",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """A `prompt_p11` test runs only in a process whose brain prompt is p11 (see the marker): in any other process it is deselected
    (counted in the summary as deselected), not skipped, because the Postgres gate turns a skipped Postgres test into an error
    (AGENTOGAMI_REQUIRE_POSTGRES=1). tests/test_brain_prompt_variants.py runs them all in a p11 process and fails if none runs."""
    from brain.tool_text import PROMPT
    # The same for `prompt_p12`, the rollback since p13 became the default
    # And for `prompt_p14`, the lean trial profile; and `prompt_p13l`, the lazy-tools trial arm
    markers = [marker for marker in ("prompt_p11", "prompt_p12", "prompt_p13l", "prompt_p14") if marker != f"prompt_{PROMPT}"]
    gone = [item for item in items if any(marker in item.keywords for marker in markers)]
    if gone:
        config.hook.pytest_deselected(items=gone)
        items[:] = [item for item in items if not any(marker in item.keywords for marker in markers)]


@pytest.fixture
def brain_volatile_at_p11(monkeypatch: pytest.MonkeyPatch) -> None:
    """The brain's per-turn context (`brain.kernel.brain_turn_context`) rendered as p11 renders it, in any process.

    A test that uses the brain only as a source of volatile text (a compaction, busy-session or cache-prefix test) and asserts the
    p11 notes in the request (`[S1] ...` in the tail) pins it here; the invariant it guards (no split call/result pair, nothing
    written by a 409, a stable cached prefix) is the prompt's no business, so the test runs at the default. At p12 the notes come
    from the workspace's records as the host's own block (tests/hosts/test_brain_tail_resume.py), which a bare session id has none
    of. `brain_turn_context` reads `tool_text.PROMPT` at call time and `PROMPT_VERSION` from the kernel module."""
    from brain import kernel, tool_text
    monkeypatch.setattr(tool_text, "PROMPT", "p11")
    monkeypatch.setattr(kernel, "PROMPT_VERSION", "p11")


@pytest.fixture
def studio_on_a_non_brain_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Studio's backend (the workspace store, the vault, its routes) on a client that is not the brain.

    The host opens the product layer only for the client whose own services entry asks for it (A1-01, `hosts/services.py:brings_product_layer`; the brain's entry does, for a client that lists `brain.kernel`). Many tests of
    Studio's routes run them on the example client or a generated one, as the host once did for any client when any entry
    existed. A module (or test) that does this uses the fixture: the client counts as one whose entry asks. Only in-process
    hosts see it; a host started as a subprocess has the real gate, which `tests/hosts/test_services_seam.py` proves."""
    from agentogami.hosts import services

    monkeypatch.setattr(services, "brings_product_layer", lambda client: client is not None)


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

_real_connect = socket.socket.connect
_real_create_connection = socket.create_connection


class _NetworkBlockedError(RuntimeError):
    pass


def _deny(address: object) -> None:
    raise _NetworkBlockedError(
        f"External network access is blocked in the test suite (target: {address!r}). "
        "Live provider runs are explicit opt-in scripts, never tests (CLAUDE.md rule 5)."
    )


def _is_loopback(address: object) -> bool:
    return (
        isinstance(address, tuple)
        and len(address) >= 2
        and isinstance(address[0], str)
        and address[0] in _LOOPBACK_HOSTS
    )


@pytest.fixture(autouse=True)
def _offline_database_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline tests' database is on loopback, and they dial it with `PostgresDriver(dev=True)`; a card storing that
    address is accepted here only. Production keeps the default and refuses it (the attack test turns this off)."""
    monkeypatch.setenv("AGENTOGAMI_OFFLINE_TESTS_DIAL_LOOPBACK", "1")   # read at the call; no import here (see credential_routes)


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def guarded_connect(self: socket.socket, address: object) -> None:
        # A Unix socket is a path on this machine, never the network (S1: the code sandbox's socket).
        if self.family != socket.AF_UNIX and not _is_loopback(address):
            _deny(address)
        _real_connect(self, address)

    def guarded_create_connection(address: object, *args: object, **kwargs: object) -> socket.socket:
        if not _is_loopback(address):
            _deny(address)
        return _real_create_connection(address, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


@pytest.fixture(autouse=True)
def _no_off_purpose_question(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host tests prove the staging, publishing and evaluation mechanics with sets of an exact size, published by the sha of the
    payload the test itself wrote. The platform's own question (`capabilities/quality/off_purpose`) would be one case more in each
    of them, so it is left out here; the tests that are about it, and one whole chain from the staging to the report, keep it with
    the marker `off_purpose_question`."""
    if request.node.get_closest_marker("postgres") is None or request.node.get_closest_marker("off_purpose_question") is not None:
        return
    try:
        from agentogami.hosts.quality import _BoundQuality
    except ImportError:   # an installation without the service extra has no host to stage a set in
        return

    async def none(self: object, action: object, uow: object) -> None:
        return None

    monkeypatch.setattr(_BoundQuality, "off_purpose_case", none)


@pytest.fixture
def one_case_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """P37 / the evaluation driver runs up to four case attempts at once. A test that proves an exact order or
    one attempt's crash, stop or recovery point (the journal's sequence, `case_index` kills) runs the former one-at-a-time
    driver (`PARALLEL_CASES = 1`); the parallel driver has tests/hosts/test_quality_parallel.py."""
    from agentogami.hosts import quality_driver
    monkeypatch.setattr(quality_driver, "PARALLEL_CASES", 1)
