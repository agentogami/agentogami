"""T01.07: every contract record has a golden fixture that parses and dumps back equal (work item
01.07; spec 01 section 4.1 and section 4.2 "Versioning and golden fixtures"; section 5 row 01.07).

``tests/contracts/golden/records/`` holds one JSON file per case, named ``<Record>.<case>.json``,
for every data class in ``agentogami.contracts.__all__``: the pydantic records, and the one plain
value class, ``Secret``. Ports (``Protocol``), errors and enums are not data classes: a port has no
fields, an error is raised, and an enum's values show up in the records that use them. The cases are
written by ``record_golden_writer.py`` from Python values taken from the design (section 5, section 8.1
and section 12.2), with fixed ids, fixed UTC timestamps and the sha256 of the empty string where a
digest is needed. The fixtures are the contract's wire form, so before 1.0.0 a change to a record
regenerates them with a progress.md line (spec 01 section 4.2), and after 1.0.0 it needs its bump.

What this file proves, offline:

* ``test_contracts_golden_roundtrip`` (the gate): each fixture parses with its record's
  ``model_validate_json`` and ``model_dump(mode="json")`` gives the fixture's JSON back, compared as
  parsed JSON, so key order does not matter. A rename or a retype of a field breaks the parse (a
  record refuses unknown keys and reads its numbers strictly), and a changed default or serializer
  breaks the dump. A set is dumped sorted by the contract itself (see the last test), so a fixture
  holds its sets in that order and the comparison needs no help from the writer.
* ``test_every_record_has_a_fixture_or_an_exemption``: no record is left without a golden. The few
  records that cannot be JSON by design are in ``EXEMPT``, each with its reason; an exempt record
  never has a fixture.
* ``test_no_fixture_is_orphaned``: every fixture names a record that exists, so a deleted or renamed
  record takes its fixtures with it.
* ``test_the_writer_builds_exactly_the_committed_fixtures``: ``record_golden_writer.py --check``
  passes, so the committed files are what the writer builds and cannot be edited by hand.
* ``test_the_checks_can_fail``: on a temporary copy, a renamed field, a retyped field, a dropped
  fixture, an orphan file, an exemption that has a fixture and a drifted value are each caught.
* ``test_a_set_field_dumps_the_same_json_under_every_hash_seed`` (F-1): a record from each
  ``frozenset`` field dumps byte-identical JSON in child processes under PYTHONHASHSEED 0, 1 and 7,
  sorted; ``test_a_set_field_keeps_its_python_form_and_reads_back``: sorting is for JSON only.

Pattern from hermes-agent@0a374d167 tests/tui_gateway/contracts/test_generated.py:
test_catalog_covers_the_whole_wire (L85-91) and tui_gateway/contracts/registry.py:assert_complete
(L145-162), with changes: Hermes checks that every wire method and event has a contract and no
contract is orphaned, and raises with the full lists; here the same two directions run between the
data classes of ``contracts.__all__`` and the fixture files, and the exemptions are explicit.
Pattern from deepagents@4394bcd libs/deepagents/tests/unit_tests/smoke_tests/test_system_prompt.py:
_assert_snapshot (L55-64), with changes: Deep Agents compares a rendered text with a committed
snapshot and rewrites it with ``--update-snapshots``; here the committed JSON is parsed by the
record, dumped again and compared as JSON, and the writer script (not a pytest flag) rewrites it.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

import record_golden_writer as writer
from agentogami import contracts as c

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "records"

# A record that cannot be a JSON golden by design, with the reason. Every other data class in
# `contracts.__all__` has at least one fixture. Each of these was tried: it cannot be dumped to JSON,
# or cannot be parsed from JSON, or its JSON would not be the record.
EXEMPT: dict[str, str] = {
    "Secret": (
        "never serializes, prints or pickles, and a record's JSON refuses it "
        "(spec 01 §4.1 SecretResolver row; 01.05; Secret docstring)"
    ),
    "RunDeps": (
        "a live object that is never stored or serialized; `stop` is a port object that JSON "
        "cannot carry (RunDeps docstring)"
    ),
    "ToolSpec": (
        "holds a model class and callables, so it is a live object, never stored or serialized "
        "(ToolSpec docstring; design §5 L387)"
    ),
    "ApprovalWhen": (
        "holds a predicate callable, which is reviewed tool code with no JSON form "
        "(ApprovalWhen docstring; design §5 L393)"
    ),
    "ToolBinding": "holds a ToolSpec and the tool's callable `fn` (ToolBinding docstring; spec 04 README 'Contracts')",
    "ToolsetBinding": (
        "holds the SDK toolset, an opaque object, and ToolSpecs "
        "(ToolsetBinding docstring; spec 04 README 'Contracts')"
    ),
    "AssembledAgent": (
        "a live object: `engine` is the opaque SDK agent, left out of every dump and required to parse "
        "(AssembledAgent docstring)"
    ),
    "RunTally": (
        "a run's live, mutable count and queues inside RunDeps, never stored or serialized; runtime "
        "persists what it drains, and each queued item is a ReadAudit or a ToolDenial, which have their fixtures "
        "(RunTally docstring)"
    ),
}

# A tagged-union variant is also read through its union, which is how a stored `Decision`, `Lookup`,
# `ApprovalRule` or `FitResult` is read: the fixture must come back as the same class.
UNIONS: dict[str, Any] = {
    "ApprovalNever": c.ApprovalRule,
    "ApprovalAlways": c.ApprovalRule,
    "LookupFound": c.Lookup,
    "LookupAbsent": c.Lookup,
    "LookupIndeterminate": c.Lookup,
    "LookupResumable": c.Lookup,
    "Allow": c.Decision,
    "Ask": c.Decision,
    "Deny": c.Decision,
    "FitOk": c.FitResult,
    "ContextLimit": c.FitResult,
}


# ---------------------------------------------------------------------------
# The records, the fixtures and the three checks (each takes a folder, so the last test can plant
# a fault in a copy)
# ---------------------------------------------------------------------------


def data_classes() -> dict[str, type]:
    """The data classes of `contracts.__all__`, by name: every class that is not a port (a
    `Protocol`), an error or an enum. These are the pydantic records and `Secret`."""
    found: dict[str, type] = {}
    for name in c.__all__:
        thing = getattr(c, name)
        if (
            inspect.isclass(thing)
            and not issubclass(thing, (Exception, Enum))
            and not getattr(thing, "_is_protocol", False)
        ):
            found[name] = thing
    return found


def fixture_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.iterdir() if path.is_file()) if directory.is_dir() else []


def record_of(path: Path) -> str | None:
    """The record a fixture is for, from `<Record>.<case>.json`; `None` for any other file name."""
    parts = path.name.split(".")
    return parts[0] if len(parts) == 3 and parts[2] == "json" and parts[0] and parts[1] else None


def differences(expected: Any, actual: Any, path: str = "$") -> list[str]:
    """Where two JSON values differ, one line each."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        found = [f"{path}.{key} was dropped" for key in expected if key not in actual]
        found += [f"{path}.{key} was added" for key in actual if key not in expected]
        for key in expected.keys() & actual.keys():
            found += differences(expected[key], actual[key], f"{path}.{key}")
        return found
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        return [line for i, (a, b) in enumerate(zip(expected, actual)) for line in differences(a, b, f"{path}[{i}]")]
    return [] if expected == actual else [f"{path}: {expected!r} became {actual!r}"]


def roundtrip_problem(path: Path) -> str | None:
    """Why this fixture does not parse and dump back equal, or `None` when it does."""
    name = record_of(path)
    record = data_classes().get(name or "")
    if record is None or not hasattr(record, "model_validate_json"):
        return f"{path.name}: names no pydantic record in contracts.__all__"
    text = path.read_text(encoding="utf-8")
    try:
        parsed = record.model_validate_json(text)  # type: ignore[attr-defined]
    except ValidationError as error:
        return f"{path.name}: does not parse as {name}: {error}"
    changed = differences(json.loads(text), parsed.model_dump(mode="json"))
    if changed:
        return f"{path.name}: {name} dumps back differently: {changed[:5]}"
    if name in UNIONS:
        try:
            read = TypeAdapter(UNIONS[name]).validate_json(text)
        except ValidationError as error:
            return f"{path.name}: its union does not read it: {error}"
        if type(read) is not record:
            return f"{path.name}: read through its union it is a {type(read).__name__}, not a {name}"
    return None


def coverage_problems(directory: Path, exempt: Mapping[str, str]) -> list[str]:
    """Records without a fixture or an exemption, and exemptions that are wrong (Hermes
    `assert_complete`: the full lists, not the first miss)."""
    records = set(data_classes())
    have = {record_of(path) for path in fixture_files(directory)}
    problems = []
    if missing := sorted(records - have - set(exempt)):
        problems.append(f"records with neither a fixture nor an exemption: {missing}")
    if both := sorted(set(exempt) & have):
        problems.append(f"records that are exempt and have a fixture: {both}")
    if unknown := sorted(set(exempt) - records):
        problems.append(f"exemptions that name no data class of contracts.__all__: {unknown}")
    if unexplained := sorted(name for name, why in exempt.items() if not why.strip()):
        problems.append(f"exemptions without a reason: {unexplained}")
    return problems


def orphan_problems(directory: Path) -> list[str]:
    """Fixture files that name no record."""
    records = set(data_classes())
    problems = []
    for path in fixture_files(directory):
        name = record_of(path)
        if name is None:
            problems.append(f"{path.name}: not named <Record>.<case>.json")
        elif name not in records:
            problems.append(f"{path.name}: {name} is not a data class of contracts.__all__")
    return problems


# ---------------------------------------------------------------------------
# T01.07
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", fixture_files(GOLDEN_DIR), ids=lambda path: path.name)
def test_contracts_golden_roundtrip(path: Path) -> None:
    """Each fixture parses with its record's `model_validate_json` and dumps back to the same JSON."""
    problem = roundtrip_problem(path)
    assert problem is None, problem


def test_the_record_set_is_found() -> None:
    """The discovery itself: the data classes are found, and ports, errors and enums are not."""
    found = data_classes()
    assert {"Principal", "Operation", "AgentSpec", "Event", "Allow", "Secret", "ToolSpec"} <= set(found)
    # `Decision` is a union alias: its variants are the data classes.
    for other in ("Decision", "UnitOfWork", "SecretResolver", "Conflict", "LimitReached", "RunStatus", "EventType"):
        assert other not in found, f"{other} is not a data class"
    assert all(name in found for name in EXEMPT), "an exemption names something that is not a data class"


def test_every_record_has_a_fixture_or_an_exemption() -> None:
    problems = coverage_problems(GOLDEN_DIR, EXEMPT)
    assert not problems, "\n  ".join(["the golden fixtures do not cover the contracts:", *problems])


def test_no_fixture_is_orphaned() -> None:
    problems = orphan_problems(GOLDEN_DIR)
    assert not problems, "\n  ".join(["fixtures without a record:", *problems])


def test_the_writer_builds_exactly_the_committed_fixtures(capsys: pytest.CaptureFixture[str]) -> None:
    """`record_golden_writer.py --check` passes, in-process: every case has its file, every file is
    what the writer renders, and no file is left that no case builds."""
    code = writer.main(["--check"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert not writer.check(GOLDEN_DIR)


# ---------------------------------------------------------------------------
# The checks themselves can fail (so a pass means something). Every fault is planted in a copy.
# ---------------------------------------------------------------------------


def test_the_checks_can_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "records"
    shutil.copytree(GOLDEN_DIR, work)

    def load(name: str) -> Any:
        return json.loads((work / name).read_text(encoding="utf-8"))

    def save(name: str, data: Any) -> None:
        (work / name).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")

    def restore(name: str) -> None:
        shutil.copyfile(GOLDEN_DIR / name, work / name)

    def problems_of(name: str) -> str:
        problem = roundtrip_problem(work / name)
        assert problem is not None, f"{name}: the planted fault was not caught"
        return problem

    # The copy is clean first, so each failure below is the planted fault and nothing else.
    assert [p for p in map(roundtrip_problem, fixture_files(work)) if p] == []
    assert coverage_problems(work, EXEMPT) == [] and orphan_problems(work) == [] and writer.check(work) == []

    # A renamed field: the record refuses the unknown key and misses its own.
    principal = load("Principal.supervisor.json")
    principal["subject"] = principal.pop("subject_id")
    save("Principal.supervisor.json", principal)
    assert "does not parse as Principal" in problems_of("Principal.supervisor.json")
    assert "Principal.supervisor.json: differs" in "\n".join(writer.check(work))
    restore("Principal.supervisor.json")

    # A retyped field: a count written as text is refused (the numbers are strict).
    reviewers = load("ReviewerRule.minimal.json")
    save("ReviewerRule.minimal.json", {**reviewers, "count": "1"})
    assert "does not parse as ReviewerRule" in problems_of("ReviewerRule.minimal.json")
    restore("ReviewerRule.minimal.json")

    # A value the record reads but dumps in another form: money is stored with six places (01.06 F7).
    budget = load("BudgetSpec.full.json")
    save("BudgetSpec.full.json", {**budget, "per_run": "2.0"})
    assert "dumps back differently" in problems_of("BudgetSpec.full.json")
    assert "BudgetSpec.full.json: differs" in "\n".join(writer.check(work))
    restore("BudgetSpec.full.json")

    # A set is dumped sorted by the contract, so a fixture whose set is in another order is not what the
    # record dumps (a frozenset iterates in a different order in each process: F-1).
    principal = load("Principal.supervisor.json")
    save("Principal.supervisor.json", {**principal, "scopes": principal["scopes"][::-1]})
    assert "dumps back differently" in problems_of("Principal.supervisor.json")
    assert "Principal.supervisor.json: differs" in "\n".join(writer.check(work))
    restore("Principal.supervisor.json")

    # A union that does not read its own variant (`Allow` is not in `FitResult`).
    monkeypatch.setitem(UNIONS, "Allow", c.FitResult)
    assert "its union does not read it" in problems_of("Allow.default.json")
    monkeypatch.undo()
    assert roundtrip_problem(work / "Allow.default.json") is None

    # A dropped fixture: the record's last one is a coverage failure; one of several is the writer's.
    (work / "Principal.supervisor.json").unlink()
    assert "Principal" in "\n".join(coverage_problems(work, EXEMPT))
    assert "Principal.supervisor.json: missing" in writer.check(work)
    restore("Principal.supervisor.json")
    (work / "Operation.resolved.json").unlink()
    assert coverage_problems(work, EXEMPT) == []
    assert "Operation.resolved.json: missing" in writer.check(work)
    restore("Operation.resolved.json")

    # An orphan: a fixture for a record that does not exist, a name that is not <Record>.<case>.json,
    # and a fixture for something that is a union and not a record.
    save("Nothing.example.json", principal)
    save("Principal.json", principal)
    save("Decision.allow.json", {"kind": "allow"})
    found = "\n".join(orphan_problems(work))
    assert "Nothing.example.json: Nothing is not a data class" in found
    assert "Principal.json: not named <Record>.<case>.json" in found
    assert "Decision.allow.json: Decision is not a data class" in found
    assert "names no pydantic record" in problems_of("Nothing.example.json")
    assert "Nothing.example.json: no case builds it" in writer.check(work)
    for name in ("Nothing.example.json", "Principal.json", "Decision.allow.json"):
        (work / name).unlink()

    # An exemption that has a fixture, one that names no record, and one with no reason.
    save("ToolSpec.example.json", {"name": "workorders.create"})
    assert "ToolSpec" in "\n".join(coverage_problems(work, EXEMPT))
    (work / "ToolSpec.example.json").unlink()
    assert "Nope" in "\n".join(coverage_problems(work, {**EXEMPT, "Nope": "not a record"}))
    assert "Secret" in "\n".join(coverage_problems(work, {**EXEMPT, "Secret": " "}))
    assert "AgentSpec" in "\n".join(coverage_problems(work, {**EXEMPT, "AgentSpec": "tried"}))

    # And the copy is clean again.
    assert coverage_problems(work, EXEMPT) == [] and orphan_problems(work) == [] and writer.check(work) == []


# ---------------------------------------------------------------------------
# F-1: a set field dumps the same JSON in every process
# ---------------------------------------------------------------------------

# A `frozenset[str]` iterates in an order that depends on `PYTHONHASHSEED`, so an unsorted dump would
# give a different string from one run to the next, and so a different digest or hash over it. Every
# set field in a record therefore dumps sorted in JSON (`contracts._SortedSet`), and each fixture
# holds its sets in that order with no help from the writer. The probe runs in a child process per
# seed, because the seed is fixed when the interpreter starts.
# Pattern from hermes-agent@0a374d167 plugins/hermes-achievements/dashboard/plugin_api.py:_json_safe
# (L191-198: a set becomes `sorted(...)` before `json.dumps(..., sort_keys=True)`), with changes: Hermes
# sorts at its one write site; here the record's own serializer does, so every dump path agrees.
REPO_ROOT = Path(__file__).resolve().parents[2]
HASH_SEEDS = ("0", "1", "7")

SET_PROBE = '''
import json
from datetime import datetime, timezone

from pydantic import BaseModel

from agentogami import contracts as c

NAMES = frozenset(f"{area}.{verb}" for area in ("assets", "crm", "workorders", "billing", "reports", "admin")
                  for verb in ("read", "write"))
LIMITS = c.Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=2_000_000)
PRINCIPAL = c.Principal(client_id="acme", tenant_id="acme", subject_id="sup-alice",
                        kind=c.PrincipalKind.USER, scopes=NAMES)


class Args(BaseModel):
    x: int


records = {
    "Principal.scopes": (PRINCIPAL, "scopes"),
    "RunScope.allowed_tools": (c.RunScope(allowed_tools=NAMES, limits=LIMITS, depth=0,
                                          deadline=datetime(2026, 10, 15, 9, tzinfo=timezone.utc)), "allowed_tools"),
    "ToolSpec.scopes": (c.ToolSpec(name="t", version="1", input_model=Args, effect=c.EffectClass.READ, scopes=NAMES,
                                   approval=c.ApprovalNever()), "scopes"),
    "ReviewerRule.roles": (c.ReviewerRule(roles=NAMES, count=1), "roles"),
}
out = {}
for label, (record, field) in records.items():
    # `ToolSpec` holds a model class, which has no JSON form: only the set field is dumped.
    only = {"include": {field}}
    out[label] = {
        "model_dump_json": record.model_dump_json(**only),
        "model_dump": json.dumps(record.model_dump(mode="json", **only)),
        "list": record.model_dump(mode="json", **only)[field],
    }
nested = c.RunIdentity(principal=PRINCIPAL, acting_as=None, session_id="s", run_id="r", segment_id="g",
                       root_run_id="r", parent_run_id=None, policy_revision=1, generation=1)
out["RunIdentity.principal.scopes"] = {
    "model_dump_json": nested.model_dump_json(),
    "model_dump": json.dumps(nested.model_dump(mode="json")),
    "list": nested.model_dump(mode="json")["principal"]["scopes"],
}
print(json.dumps(out, sort_keys=True))
'''


def probe_under(seed: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", SET_PROBE],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONHASHSEED": seed},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, f"PYTHONHASHSEED={seed}: {done.stderr[-2000:]}"
    return done.stdout


def test_a_set_field_dumps_the_same_json_under_every_hash_seed() -> None:
    """Principal.scopes, RunScope.allowed_tools, ToolSpec.scopes and ReviewerRule.roles (and a record
    that holds a Principal) dump byte-identical JSON under PYTHONHASHSEED 0, 1 and 7, sorted."""
    outputs = {seed: probe_under(seed) for seed in HASH_SEEDS}
    assert len(set(outputs.values())) == 1, "the JSON of a set field changes with PYTHONHASHSEED:\n" + "\n".join(
        f"  seed {seed}: {text[:300]}" for seed, text in outputs.items()
    )
    dumped = json.loads(outputs[HASH_SEEDS[0]])
    assert set(dumped) == {
        "Principal.scopes", "RunScope.allowed_tools", "ToolSpec.scopes", "ReviewerRule.roles",
        "RunIdentity.principal.scopes",
    }
    for label, forms in dumped.items():
        assert len(forms["list"]) == 12, f"{label}: the probe set must be big enough to change order"
        assert forms["list"] == sorted(forms["list"]), f"{label}: the set is not dumped sorted"


def test_a_set_field_keeps_its_python_form_and_reads_back() -> None:
    """Sorting is for JSON only: a Python dump keeps the frozenset, and a JSON list reads back as one."""
    names = frozenset(f"scope.{letter}" for letter in "hgfedcba")
    principal = c.Principal(
        client_id="acme", tenant_id="acme", subject_id="sup-alice", kind=c.PrincipalKind.USER, scopes=names
    )
    assert type(principal.model_dump()["scopes"]) is frozenset
    assert principal.model_dump()["scopes"] == names
    assert principal.model_dump(mode="json")["scopes"] == sorted(names)
    assert c.Principal.model_validate_json(principal.model_dump_json()) == principal
    assert c.ReviewerRule(roles=frozenset("hgfedcba"), count=1).model_dump(mode="json")["roles"] == list("abcdefgh")
