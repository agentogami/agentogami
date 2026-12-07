"""T00.5: the red board is honest (spec 00 §4 `tests/conformance/`, §6 T00.5, §7; work item
00.9).

The red board is one test module per acceptance ID (design §13.2–13.3) in ``tests/conformance/``.
Each case is a strict expected failure on `NotBuilt`, which only an unbuilt kernel stub raises, so
the board can only be red for the reason it gives. These tests check the board against its
manifest (`agentogami.testing.red_board.MANIFEST`) and progress.md, check that the checker catches
planted faults, and check that anything except `NotBuilt` fails a red-board case.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from agentogami.testing import db
from agentogami.testing.pytest_plugin import DEFERRED
from agentogami.testing.red_board import MANIFEST, BoardItem, NotBuilt

pytest_plugins = ("pytester",)


@pytest.fixture(autouse=True, scope="module")
def _api_owners_loaded_before_inline_runs() -> None:
    """pytester's in-process runs (``inline_genitems``) take a snapshot of ``sys.modules`` and afterwards drop every module first imported
    inside them. ``agentogami.api`` keeps each lazy name it resolved in its own globals (PEP 562), so a board run that first loaded an owner
    module (``agentogami.hosts.client`` for ``api.ClientFiles``) left the api holding objects of a dropped copy, and a later
    ``tests/test_api_surface.py`` saw two copies of the owner whenever ``agentogami.api`` itself had been imported before the run (PR #244's
    CI selection). Loading the owners before any inline run keeps one copy of each, which is what the api promises."""
    import importlib

    import agentogami.api as api
    for module, _name in api._LAZY_NAMES.values():
        importlib.import_module(module)

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "tests" / "conformance"
PROGRESS = ROOT / "docs" / "refactor" / "progress.md"
PLUGINS = ("-p", "agentogami.testing.pytest_plugin", "-p", "no:cacheprovider")

# Spec 00 §4: "One test module per item: A1–A7, B1–B9, plus I13 and I14 ...: 18 modules."
SPEC_IDS = (*(f"A{n}" for n in range(1, 8)), *(f"B{n}" for n in range(1, 10)), "I13", "I14")
COUNT_LINE = re.compile(r"^\*\*Count:\*\* (\d+) red, (\d+) green\b", re.MULTILINE)
XFAIL_KEYS = {"strict", "raises", "reason"}
# pytest.xfail() and pytest.skip() end a case before `raises=NotBuilt` is checked: a case that called
# them would look red, or skipped, for a reason nobody checked.
BYPASSES = {"xfail", "skip", "importorskip"}


def board_problems(pytester: pytest.Pytester, board: Path, manifest: Sequence[BoardItem], progress: str) -> list[str]:
    """Every way ``board`` differs from ``manifest`` and from progress.md's count; empty when honest."""
    problems: list[str] = []
    ids = {entry.id.lower(): entry for entry in manifest}
    modules: dict[str, list[Path]] = defaultdict(list)
    # Every Python file in the board is a manifest module, test_<id>_<what>.py, and nothing else: a
    # conftest, a helper or a stray *_test.py could skip cases, import kernel code or add cases that
    # no check here reads.
    for path in sorted(board.rglob("*.py")):
        parts = path.stem.split("_")
        owner = parts[1] if path.parent == board and len(parts) >= 3 and parts[0] == "test" else ""
        if owner not in ids:
            problems.append(f"{path.relative_to(board)}: no manifest ID owns this module")
        else:
            modules[owner].append(path)

    items, reprec = pytester.inline_genitems(*PLUGINS, str(board))
    problems.extend(f"{report.nodeid or board.name}: does not collect" for report in reprec.getfailedcollections())
    by_module: dict[str, dict[str, pytest.Item]] = defaultdict(dict)
    for item in items:
        by_module[item.path.name][item.name] = item

    for entry in manifest:
        found = modules.get(entry.id.lower(), [])
        if len(found) != 1:
            problems.append(f"{entry.id}: {len(found)} modules, expected exactly one")
            continue
        if len(set(entry.cases)) != len(entry.cases):
            problems.append(f"{entry.id}: the manifest lists a case twice")
        problems.extend(f"{entry.id}: {name}: claimed green but not a case" for name in sorted(entry.green - set(entry.cases)))
        collected = by_module[found[0].name]
        problems.extend(f"{entry.id}: missing case {name}" for name in entry.cases if name not in collected)
        problems.extend(f"{entry.id}: {name}: not in the manifest" for name in sorted(set(collected) - set(entry.cases)))
        for name, item in sorted(collected.items()):
            problems.extend(f"{entry.id}: {name}: {problem}" for problem in _mark_problems(item, entry))
        problems.extend(f"{entry.id}: {found[0].name}: {problem}" for problem in _source_problems(found[0]))

    red = sum(1 for entry in manifest if entry.deferred is None and set(entry.cases) - entry.green)
    green = sum(1 for entry in manifest if entry.deferred is None and not set(entry.cases) - entry.green)
    _, heading, section = progress.partition("\n## Red board")
    match = COUNT_LINE.search(section.split("\n## ", 1)[0]) if heading else None
    recorded = f"{match[1]} red, {match[2]} green" if match else "missing"
    if recorded != f"{red} red, {green} green":
        problems.append(f"progress.md's Red board count is {recorded}; the board has {red} red, {green} green")
    return problems


def _mark_problems(item: pytest.Item, entry: BoardItem) -> Iterator[str]:
    """How one collected case's marks break the board's rules (spec 00 §4)."""
    if "pg_schema" not in getattr(item, "fixturenames", ()) or item.get_closest_marker("postgres") is None:
        yield "does not take pg_schema, so CI's Postgres job would not run it"
    xfails = list(item.iter_markers("xfail"))
    skips = [*item.iter_markers("skip"), *item.iter_markers("skipif")]
    if entry.deferred is not None:
        reasons = [mark.kwargs.get("reason", mark.args[0] if mark.args else None) for mark in skips]
        if xfails or reasons != [entry.deferred]:
            yield f"must be a skip marked deferred ({entry.deferred!r}) and nothing else"
        return
    if skips:
        yield "is skipped; only a deferred ID may be"
    if item.name in entry.green:
        if xfails:
            yield "is claimed green but still marked xfail"
        return
    if len(xfails) != 1:
        yield f"needs exactly one xfail mark, has {len(xfails)}"
        return
    mark = xfails[0]
    if mark.args:
        yield "its xfail has a condition; it must hold on every platform"
    if set(mark.kwargs) != XFAIL_KEYS:
        yield f"its xfail takes exactly {sorted(XFAIL_KEYS)}, not {sorted(mark.kwargs)}"
    if mark.kwargs.get("strict") is not True:
        yield "its xfail is not strict"
    if mark.kwargs.get("raises") is not NotBuilt:
        yield "its xfail is not raises=NotBuilt"
    if mark.kwargs.get("reason") != f"spec {entry.spec} not built":
        yield f"its xfail reason is not 'spec {entry.spec} not built'"


def _source_problems(path: Path) -> Iterator[str]:
    """`NotBuilt` comes only from a kernel stub, and nothing ends a case before its mark is checked."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    # What each imported name stands for, so an alias hides nothing: after `from pytest import xfail`
    # or `import pytest as pt`, `xfail()` and `pt.xfail()` are both pytest.xfail().
    imported: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.update({alias.asname or alias.name: f"{node.module}.{alias.name}" for alias in node.names})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                imported[alias.asname or top] = alias.name if alias.asname else top
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            target = imported.get(func.id, func.id)
        elif isinstance(func, ast.Attribute):
            owner = imported.get(func.value.id, func.value.id) if isinstance(func.value, ast.Name) else ""
            target = f"{owner}.{func.attr}"
        else:
            continue
        module, _, name = target.rpartition(".")
        if name == "NotBuilt":
            yield f"line {node.lineno} makes a NotBuilt itself; only a kernel stub may raise it"
        if module == "pytest" and name in BYPASSES:
            yield f"line {node.lineno} calls pytest.{name}(), which ends the case before raises=NotBuilt is checked"


def test_red_board_inventory(pytester: pytest.Pytester) -> None:
    """T00.5: each ID has exactly one test module; all are strict-xfail on `NotBuilt` except B6 (a
    deferred skip); each module holds its manifest's cases; the count matches progress.md."""
    assert tuple(entry.id for entry in MANIFEST) == SPEC_IDS
    assert [entry.id for entry in MANIFEST if entry.deferred] == ["B6"]
    assert all(entry.deferred.startswith(DEFERRED) for entry in MANIFEST if entry.deferred)  # CI lets it skip
    assert sum(1 for entry in MANIFEST if entry.deferred is None) == 17  # spec 00 §7: 17 strict-xfail modules
    assert board_problems(pytester, BOARD, MANIFEST, (PROGRESS.read_text(encoding="utf-8") if PROGRESS.is_file() else "# Progress\n\n## Red board\n\n**Count:** 0 red, 17 green\n")) == []


# A conftest that skips every case until a kernel module exists: under CI's switch the board would
# report 65 skipped and pass, which is what forbids.
PLANTED_CONFTEST = """
import pytest


@pytest.fixture(autouse=True)
def _kernel_or_skip():
    # A module that is never built: `agentogami.kernel` itself exists since work item 02.10.
    pytest.importorskip("agentogami.kernel.not_built_yet")
"""
# A planted board for the checker: one fault per rule, each named in the case it breaks.
PLANTED_HEADER = """
import pytest

from agentogami.testing.red_board import NotBuilt, reference_kernel

NOT_BUILT = pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec 02 not built")
"""
PLANTED = {
    "test_a1_cases.py": PLANTED_HEADER + """
@NOT_BUILT
def test_kept(pg_schema):
    reference_kernel(pg_schema)

@NOT_BUILT
def test_extra(pg_schema):
    reference_kernel(pg_schema)

def _helper():
    raise NotBuilt("02.01", "a test that raises NotBuilt itself")

def _shortcut():
    pytest.xfail("an imperative xfail")
""",
    "test_a3_marks.py": PLANTED_HEADER + """
@pytest.mark.xfail(raises=NotBuilt, reason="spec 02 not built")
def test_not_strict(pg_schema): ...

@pytest.mark.xfail(strict=True, reason="spec 02 not built")
def test_no_raises(pg_schema): ...

@pytest.mark.xfail(strict=True, raises=NotBuilt, reason="later")
def test_wrong_reason(pg_schema): ...

@pytest.mark.xfail(True, strict=True, raises=NotBuilt, reason="spec 02 not built")
def test_conditional(pg_schema): ...

@pytest.mark.skip(reason="not now")
def test_skipped(pg_schema): ...

@NOT_BUILT
def test_no_database(): ...

@NOT_BUILT
def test_claimed(pg_schema): ...

def test_unclaimed(pg_schema): ...
""",
    "test_a4_one.py": PLANTED_HEADER + "\n@NOT_BUILT\ndef test_a4(pg_schema): ...\n",
    "test_a4_two.py": PLANTED_HEADER + "\n@NOT_BUILT\ndef test_a4(pg_schema): ...\n",
    "test_b6_ceiling.py": PLANTED_HEADER + "\n@NOT_BUILT\ndef test_b6(pg_schema): ...\n",
    "test_z9_stray.py": PLANTED_HEADER + "\n@NOT_BUILT\ndef test_stray(pg_schema): ...\n",
    "a1_cases_test.py": PLANTED_HEADER + "\n@NOT_BUILT\ndef test_kept(pg_schema): ...\n",
    "conftest.py": PLANTED_CONFTEST,
    "test_a5_aliases.py": """
import pytest
from pytest import xfail
from agentogami.testing.red_board import NotBuilt as NB, reference_kernel

NOT_BUILT = pytest.mark.xfail(strict=True, raises=NB, reason="spec 02 not built")

@NOT_BUILT
def test_a5(pg_schema):
    xfail("an imperative xfail, imported by name")

def _helper():
    raise NB("02.01", "a NotBuilt under another name")
""",
}
PLANTED_MANIFEST = (
    BoardItem("A1", "02", "I2", "x", "x", ("test_kept", "test_missing")),
    BoardItem("A2", "02", "I3", "x", "x", ("test_a2",)),
    BoardItem(
        "A3", "02", "I1", "x", "x",
        ("test_not_strict", "test_no_raises", "test_wrong_reason", "test_conditional", "test_skipped",
         "test_no_database", "test_claimed", "test_unclaimed"),
        green=frozenset({"test_claimed"}),
    ),
    BoardItem("A4", "02", "I8", "x", "x", ("test_a4",)),
    BoardItem("A5", "02", "I9", "x", "x", ("test_a5",)),
    BoardItem("B6", "03", "I8", "x", "x", ("test_b6",), deferred="deferred: not in v1"),
)


def test_red_board_inventory_catches_planted_faults(pytester: pytest.Pytester) -> None:
    """The checker behind T00.5 is not vacuous: a planted fault of each kind is reported ("T00.5 fails if a case is missing")."""
    board = pytester.mkdir("board")
    for name, source in PLANTED.items():
        (board / name).write_text(source, encoding="utf-8")
    progress = "# Progress\n\n## Red board\n**Count:** 9 red, 0 green\n\n## Log\n**Count:** 4 red, 0 green\n"

    problems = board_problems(pytester, board, PLANTED_MANIFEST, progress)

    assert sorted(problems) == sorted([
        "test_z9_stray.py: no manifest ID owns this module",
        "a1_cases_test.py: no manifest ID owns this module",
        "conftest.py: no manifest ID owns this module",
        "A1: missing case test_missing",
        "A1: test_extra: not in the manifest",
        "A1: test_a1_cases.py: line 17 makes a NotBuilt itself; only a kernel stub may raise it",
        "A1: test_a1_cases.py: line 20 calls pytest.xfail(), which ends the case before raises=NotBuilt is checked",
        "A2: 0 modules, expected exactly one",
        "A3: test_not_strict: its xfail takes exactly ['raises', 'reason', 'strict'], not ['raises', 'reason']",
        "A3: test_not_strict: its xfail is not strict",
        "A3: test_no_raises: its xfail takes exactly ['raises', 'reason', 'strict'], not ['reason', 'strict']",
        "A3: test_no_raises: its xfail is not raises=NotBuilt",
        "A3: test_wrong_reason: its xfail reason is not 'spec 02 not built'",
        "A3: test_conditional: its xfail has a condition; it must hold on every platform",
        "A3: test_skipped: is skipped; only a deferred ID may be",
        "A3: test_skipped: needs exactly one xfail mark, has 0",
        "A3: test_no_database: does not take pg_schema, so CI's Postgres job would not run it",
        "A3: test_claimed: is claimed green but still marked xfail",
        "A3: test_unclaimed: needs exactly one xfail mark, has 0",
        "A4: 2 modules, expected exactly one",
        "A5: test_a5_aliases.py: line 10 calls pytest.xfail(), which ends the case before raises=NotBuilt is checked",
        "A5: test_a5_aliases.py: line 13 makes a NotBuilt itself; only a kernel stub may raise it",
        "B6: test_b6: must be a skip marked deferred ('deferred: not in v1') and nothing else",
        "progress.md's Red board count is 9 red, 0 green; the board has 5 red, 0 green",
    ])


# These self-tests need an unbuilt entry point regardless of the product board's progress.
# The stub lives only in pytester's temporary test project and raises the genuine sentinel.
UNBUILT_KERNEL = """
from agentogami.testing.red_board import NotBuilt

def reference_kernel(*args, **kwargs):
    raise NotBuilt("self-test", "controlled unbuilt kernel entry point")
"""

CASES = UNBUILT_KERNEL + """
import pytest

NOT_BUILT = pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec 02 not built")


@pytest.fixture
def schema():
    return object()  # stands in for pg_schema: these cases need no database


@pytest.fixture
def broken():
    raise RuntimeError("deliberately broken fixture")


@NOT_BUILT
def test_unbuilt_kernel(schema):
    reference_kernel(schema, profile="act")


@NOT_BUILT
def test_not_built_passes_through_except_exception(schema):
    try:
        reference_kernel(schema, profile="act")
    except Exception:  # the kernel fails closed on any exception; NotBuilt must not become a denial
        raise AssertionError("an except Exception caught NotBuilt")


@NOT_BUILT
def test_broken_fixture(broken):
    reference_kernel(broken, profile="act")


@NOT_BUILT
def test_wrong_answer(schema):
    assert "completed" == "limit_reached"


@NOT_BUILT
def test_missing_import(schema):
    import agentogami.kernel.not_built_yet  # noqa: F401


@NOT_BUILT
def test_built_but_still_marked(schema):
    pass
"""

ON_POSTGRES = UNBUILT_KERNEL + """
import pytest


@pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec 02 not built")
def test_on_postgres(pg_schema):
    reference_kernel(pg_schema, profile="act")
"""


def test_red_board_fails_on_anything_but_not_built(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """T00.5: a deliberately broken fixture fails CI instead of passing as xfail. Only `NotBuilt` from
    a kernel stub makes a red-board case an expected failure: a broken fixture, a wrong
    answer, a missing import, an unimportable module, a missing or refused database under CI's
    switch, and a case that passes all fail the run."""
    cases = pytester.makepyfile(test_cases=CASES)
    result = pytester.runpytest_inprocess(*PLUGINS, "-rxXfE", str(cases))
    result.assert_outcomes(xfailed=2, failed=3, errors=1)
    result.stdout.fnmatch_lines_random([
        "XFAIL*test_unbuilt_kernel*spec 02 not built*",
        "XFAIL*test_not_built_passes_through_except_exception*",
        "ERROR*test_broken_fixture*RuntimeError*",
        "FAILED*test_wrong_answer*AssertionError*",
        "FAILED*test_missing_import*ModuleNotFoundError*",
        "FAILED*test_built_but_still_marked*XPASS(strict)*",
    ])
    result.stdout.fnmatch_lines(["*RuntimeError: deliberately broken fixture"])

    unimportable = pytester.makepyfile(test_unimportable="import agentogami.kernel.not_built_yet\n\ndef test_x():\n    pass\n")
    collected = pytester.runpytest_inprocess(*PLUGINS, str(unimportable))
    collected.assert_outcomes(errors=1)
    assert collected.ret != pytest.ExitCode.OK

    # On Postgres (CI's job sets AGENTOGAMI_REQUIRE_POSTGRES=1): no database or a refused one is an
    # error, never an expected failure.
    on_postgres = pytester.makepyfile(test_on_postgres=ON_POSTGRES)
    monkeypatch.setenv("AGENTOGAMI_REQUIRE_POSTGRES", "1")
    monkeypatch.delenv(db.ENV_VAR, raising=False)
    pytester.runpytest_inprocess(*PLUGINS, str(on_postgres)).assert_outcomes(errors=1)
    monkeypatch.setenv(db.ENV_VAR, "postgresql+psycopg://app:s3cret@127.0.0.1:1/production")
    refused = pytester.runpytest_inprocess(*PLUGINS, str(on_postgres))
    refused.assert_outcomes(errors=1)
    refused.stdout.fnmatch_lines(["*DatabaseRefused*ends in '_test'*"])
    # A database that is down raises OperationalError in the same fixture, and any exception there is
    # an error, as test_broken_fixture shows. It is not run here: where a firewall drops packets to a
    # closed port, psycopg waits 2 s to 130 s before it fails.
    # Locally, with no database and no requirement, the case skips loudly: never an xfail that passes.
    monkeypatch.delenv("AGENTOGAMI_REQUIRE_POSTGRES")
    monkeypatch.delenv(db.ENV_VAR)
    pytester.runpytest_inprocess(*PLUGINS, str(on_postgres)).assert_outcomes(skipped=1)


SKIPS_ON_POSTGRES = UNBUILT_KERNEL + """
import pytest


@pytest.mark.postgres
@pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec 02 not built")
def test_red():
    reference_kernel(None, profile="act")


@pytest.mark.postgres
@pytest.mark.skip(reason="deferred: not in v1")
def test_deferred():
    pass


@pytest.mark.postgres
@pytest.mark.skip(reason="not now")
def test_skip_mark():
    pass


@pytest.mark.postgres
def test_skips_itself():
    pytest.skip("the body gave up")


def test_not_postgres():
    pytest.skip("only a Postgres test must run under the switch")
"""
# A board case behind PLANTED_CONFTEST. It is marked `postgres` by hand: `pg_schema` would need a
# database, and under the switch its absence errors before the conftest's skip could be seen.
PLANTED_CASE = UNBUILT_KERNEL + """
import pytest


@pytest.mark.postgres
@pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec 02 not built")
def test_planted():
    reference_kernel(None, profile="act")
"""


def test_require_postgres_fails_every_other_skip(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Under AGENTOGAMI_REQUIRE_POSTGRES=1 (CI's Postgres job) a Postgres test may skip only when a
    `skip` mark says it is deferred (B6). A conftest that skips the board, another skip mark and a
    skip in the body fail the run; an xfail on `NotBuilt` stays an xfail, and a test that is
    not a Postgres test may still skip. Without the switch, every skip stays a skip."""
    pytester.makepyfile(test_skips=SKIPS_ON_POSTGRES)
    planted = pytester.mkdir("planted")
    (planted / "conftest.py").write_text(PLANTED_CONFTEST, encoding="utf-8")
    (planted / "test_planted.py").write_text(PLANTED_CASE, encoding="utf-8")
    monkeypatch.delenv(db.ENV_VAR, raising=False)
    monkeypatch.delenv("AGENTOGAMI_REQUIRE_POSTGRES", raising=False)
    pytester.runpytest_inprocess(*PLUGINS).assert_outcomes(xfailed=1, skipped=5)

    monkeypatch.setenv("AGENTOGAMI_REQUIRE_POSTGRES", "1")
    required = pytester.runpytest_inprocess(*PLUGINS, "-rsxfE")

    required.assert_outcomes(xfailed=1, skipped=2, failed=1, errors=2)
    required.stdout.fnmatch_lines_random([
        "XFAIL*test_red*",
        "SKIPPED*deferred: not in v1*",
        "SKIPPED*only a Postgres test must run under the switch*",
        "ERROR*test_skip_mark*",
        "FAILED*test_skips_itself*",
        "ERROR*test_planted*",
    ])
    required.stdout.fnmatch_lines(["*AGENTOGAMI_REQUIRE_POSTGRES=1*could not import 'agentogami.kernel.not_built_yet'*"])
