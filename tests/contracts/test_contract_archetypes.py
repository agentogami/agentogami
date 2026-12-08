"""T01.19: every BuildSpec key has a home in AgentSpec, and the fixtures that show it validate (work
item 01.19; spec 01 section 4.5 and section 5 row 01.19; as amended by design section
12.2 L1166-1258 and section 4.5 L353).

What this file proves, by test:

* ``test_buildspec_keys_all_mapped`` (a) every ``_SPEC_KEYS`` entry has a row in the section 4.5
  table, and every row names a key that is in ``_SPEC_KEYS`` (exact both ways; the dial names the
  rows also quote are checked against ``_DIAL_NAMES``); (c) every key an archetype sets, and every
  card its requires-closure adds, is named in the mapping comment at the top of that archetype's
  fixture, and every AgentSpec path the comment names exists in the fixture. A key is "never
  dropped silently" (section 4.5): it lands in AgentSpec, or the comment says deploy config,
  Principal, report or compiler input check.
* ``test_fixtures_validate_as_agentspec`` (b) the four archetype fixtures
  (``golden/archetypes/<name>.agent.yaml``, one per archetype in ``agentogami/data/archetypes``,
  profile ``assist``) and the two examples' ``agent.yaml`` validate as ``AgentSpec``, which refuses
  secrets, URLs, environment references and unknown keys.
* ``test_example_python_parses_and_uses_only_listed_api_names`` (d) the examples' Python parses, and
  every name it imports from ``agentogami.api`` is one the module exports (``agentogami.api.__all__``).
  ``test_api_names_are_on_the_design_lines_they_cite``: each exported name occurs on the design lines
  ``DESIGN_LINES`` cites, or, for a name the design does not show, on its implementing spec row
  cited by how it starts (the specs are living documents, so no line number), and the citation tables
  cover exactly the exported names. T02.72
  (``tests/test_api_surface.py``) replaced the hand list this file kept before ``agentogami.api``
  existed: it imports the examples and checks each attribute they use.
* ``test_the_checks_catch_planted_faults`` (e) each check above fails when its fault is planted in
  a temp copy: a key with no row, a row with no key, a fixture with an unknown key, an archetype
  key missing from the comment, a path the comment names that the fixture lacks, a name
  ``agentogami.api`` does not export, a syntax error.

PyYAML reads the fixtures. It is a dependency of the ``kernel`` extra (``pyproject.toml`` pins
``pyyaml==6.0.3``, for compose's ``agent.yaml`` and deploy-file reading, 02.90), not of the core. A
venv without the ``kernel`` extra fails this file at import, loudly.

"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from agentogami import api, buildspec_schema as buildspec
from agentogami import contracts as c

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SPEC_01 = ROOT / "docs" / "refactor" / "specs" / "01-contracts-sdk.md"
DESIGN = ROOT / "docs" / "refactor" / "design" / "FINAL_DESIGN_merged.md"
FIXTURES = HERE / "golden" / "archetypes"
EXAMPLES = ROOT / "examples"

ARCHETYPES = tuple(buildspec.list_archetypes())
EXAMPLE_NAMES = ("assist_minimal", "approved_action")
EXAMPLE_PYTHON = ("tools.py", "run_agent.py")

# Where a BuildSpec key may go besides a path in the fixture (spec 01 section 4.5: "never in
# AgentSpec: the compiler's input check, the deploy config, or the Principal"; "a key with no
# AgentSpec home goes to the deploy config, the Principal or the report").
OTHER_HOMES = ("deploy config", "Principal", "report", "compiler input check")

# The design lines that show each name `agentogami.api` exports (02.72 built the module; its names are
# `agentogami.api.__all__`). The design gives no module list for `agentogami.api` (design section 4.5 L353
# says clients import only it; section 12.2 L1230-1231 imports the tool names from it). `RunStatus` is
# the one name the two `run_agent.py` callers read; the design defines it at L465. The callers start a
# run through the host routes of spec 02 and spec 03, because the design shows no Python call that
# starts one (design L1157 shows `agentogami.api.serve(...)` with no parameters, so no example calls
# `serve`). `NEVER`, which spec 02's `agentogami.api` names: L393 gives the rule "never | always |
# when(...)" and L1230 imports `ALWAYS`, but the design names no constant for "never", which a READ
# tool needs. The test checks that each name occurs on each line it cites.
DESIGN_LINES: dict[str, tuple[int, ...]] = {
    "tool": (1230,),
    "ToolSpec": (387, 1230),
    "EffectClass": (379, 1230),
    "ALWAYS": (1230, 1246),
    "NEVER": (393,),  # the design has the word, not the name
    "AuthorizedAction": (437, 1230),
    "ToolContext": (394, 1231),
    "ToolOutcome": (460, 1231),
    "Lookup": (1231,),
    "RunStatus": (465,),
}

# A name the design does not show, on the spec 02 row it implements instead: `volatile` (02.02 part b), the
# client's layer-7 state, is compose-context.md's 02.97 row ("volatile client state (the brain's stage, briefing
# and needs) rendered in layer 7"); the design's section 10.1 (L981-1000) lists the layers and names no client hook.
# The spec is a living document, so the row is found by how its line starts (as `spec_rows` finds spec 01's table),
# not by a line number that any edit above it would move (review of 7083f14, F3).
SPEC_02_COMPOSE = ROOT / "docs" / "refactor" / "specs" / "02-governed-assistant" / "compose-context.md"
SPEC_ROWS: dict[str, tuple[str, ...]] = {
    "volatile": ("| 02.97 context |",),
}

# W10 (A1-02): `SecretRef`, the `{secret: name}` reference of a deploy file, which the design shows only as YAML
# (section 12.2 L1212-1223); spec 01's `SecretResolver` row names it.
SPEC_01_ROWS: dict[str, tuple[str, ...]] = {
    "SecretRef": ("| `SecretResolver` |",),
}

SPEC_04_V1 = ROOT / "docs" / "refactor" / "specs" / "04-capabilities" / "v1.md"
SPEC_04_ROWS: dict[str, tuple[str, ...]] = {
    "Passage": ("| `Passage`; `TenantScope` |",),
    "TenantScope": ("| `Passage`; `TenantScope` |",),
    "Retriever": ("| `Retriever` port, in `contracts.py`, exported by `api` |",),
    "CitationToolContext": ("| `CitationToolContext` optional port, exported by `api` |",),
}

SPEC_04_CONNECTIONS = ROOT / "docs" / "refactor" / "specs" / "04-capabilities" / "connections-knowledge.md"
SPEC_04_CONNECTIONS_ROWS = {"kept_read": ("**04.88 implementation interface:**",)}

SPEC_03 = ROOT / "docs" / "refactor" / "specs" / "03-durable-actions.md"
SPEC_03_ROWS: dict[str, tuple[str, ...]] = {
    "LookupFound": ("| types |",),
    "LookupAbsent": ("| types |",),
    "LookupIndeterminate": ("| types |",),
    "LookupResumable": ("LookupResumable is an additive validated lookup variant.",),
    "CancellationToolContext": ("**Implementation reference, 2026-10-14 (03.13;",),
}

# The 05.48 row names the 16 `agentogami.api` exports that the reviewed 05.48 ratchet commits (fe296a91, 156403b0,
# c48a20d8) added, so each one cites a spec line. No product meaning change: the names already ship.
SPEC_05_RELEASE = ROOT / "docs" / "refactor" / "specs" / "05-product-migration-release" / "release.md"
SPEC_05_ROWS: dict[str, tuple[str, ...]] = {
    "AgentSpec": ("| 05.48 |",),
    "Profile": ("| 05.48 |",),
    "RunIdentity": ("| 05.48 |",),
    "Refusal": ("| 05.48 |",),
    "SpecReport": ("| 05.48 |",),
    "MappingReport": ("| 05.48 |",),
    "MappingEntry": ("| 05.48 |",),
    "CompileMeta": ("| 05.48 |",),
    "BuildSpecError": ("| 05.48 |",),
    "BuildSpecCompileError": ("| 05.48 |",),
    "to_agentspec": ("| 05.48 |",),
    "render_json": ("| 05.48 |",),
    "McpToolRecord": ("| 05.48 |",),
    "ToolBinding": ("| 05.48 |",),
    "ToolEffect": ("| 05.48 |",),
    "NativeToolLostResponseFixture": ("| 05.48 |",),
    # The 05.48 row also names the redaction helpers (contracts MINOR 5.1.0).
    "sanitize_error": ("| 05.48 |",),
    "StreamRedactor": ("| 05.48 |",),
    "register_secret_value": ("| 05.48 |",),
    "looks_like_secret": ("| 05.48 |",),
    # 05.49: the move of the brain package adds what it takes from the core (contracts MINOR 5.3.0); the 05.49 row names them.
    **{name: ("| 05.49 |",) for name in (
        "SpecRef", "SpecRejected", "core_version", "CARD_CAPABILITIES", "validate_buildspec_input", "BUILDSPEC_OPTIONAL_CARDS",
        "BUILDSPEC_DIAL_DEFAULTS", "check_buildspec_limit", "resolve_buildspec", "buildspec_defaults", "buildspec_diff",
        "buildspec_built_status", "buildspec_not_built_cards", "buildspec_auto_enabled_reasons", "buildspec_archetypes",
        "capability_catalog", "INDEX_CAPS", "IndexFile", "SessionIndex", "scan_memory_content", "FILE_READ_MAX_BYTES",
        "check_agent", "ClientFiles", "ClientFileMissing", "check_environment", "load_client", "HostSettings", "SettingsError",
    )},
}

# Imports a client must not make (design section 4.5 L353: clients import only `agentogami.api`;
# `agentogami check` reports a direct import of pydantic_ai agents or models).
FORBIDDEN_TOP_LEVEL = ("agentogami", "pydantic_ai")


# ---------------------------------------------------------------------------------------------
# (a) the section 4.5 table against `_SPEC_KEYS`
# ---------------------------------------------------------------------------------------------


def spec_rows(text: str) -> list[tuple[str, str]]:
    """The rows of the table under spec 01's section 4.5, as (BuildSpec key cell, goes-to cell)."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith("### 4.5 "))
    rows: list[tuple[str, str]] = []
    for line in lines[start + 1:]:
        if line.startswith("#"):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        assert len(cells) == 2, f"a section 4.5 row must have two cells: {line!r}"
        if cells[0].startswith(("BuildSpec key", "---")):
            continue
        rows.append((cells[0], cells[1]))
    return rows


def row_keys(rows: list[tuple[str, str]]) -> set[str]:
    """The backticked names in the first column. A parenthesised aside such as `(`card-graph.json`)`
    names a file, not a key."""
    keys: set[str] = set()
    for key_cell, _ in rows:
        keys |= set(re.findall(r"`([^`]+)`", re.sub(r"\([^)]*\)", "", key_cell)))
    return keys


def key_row_problems(spec_keys: frozenset[str], dial_names: frozenset[str], rows: list[tuple[str, str]]) -> list[str]:
    """Where `_SPEC_KEYS` and the section 4.5 rows disagree. The rows also quote the dials by name
    (`max_turns`, ...), which are keys of `dials`, so those are held to `_DIAL_NAMES` instead."""
    named = row_keys(rows)
    problems = [f"_SPEC_KEYS has {key!r}, but spec 01 section 4.5 has no row for it" for key in sorted(spec_keys - named)]
    problems += [
        f"spec 01 section 4.5 has a row for {key!r}, which is not in _SPEC_KEYS"
        for key in sorted(named - spec_keys - dial_names)
    ]
    problems += [f"the dial {name!r} has no row in spec 01 section 4.5" for name in sorted(dial_names - named)]
    return problems


# ---------------------------------------------------------------------------------------------
# (b) and (c) the archetype fixtures and their mapping comments
# ---------------------------------------------------------------------------------------------

_MISSING = object()
# `#   dials.max_turns -> limits.per_run.model_requests`: two or more spaces after the `#`.
_MAP_LINE = re.compile(r"^#\s{2,}(?P<key>[A-Za-z_][\w.]*)\s+->\s+(?P<destination>\S.*)$")


def parse_mapping(text: str) -> dict[str, list[str]]:
    """The mapping comment: BuildSpec key -> its destinations, from the comment block at the top of
    a fixture. A destination is a path in the fixture, or one of `OTHER_HOMES`, with an optional
    aside in parentheses; several are separated by `;`."""
    mapping: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line.startswith("#"):
            if line.strip():
                break
            continue
        if match := _MAP_LINE.match(line):
            mapping[match["key"]] = split_destinations(match["destination"])
    return mapping


def split_destinations(text: str) -> list[str]:
    """Split on `;` outside parentheses."""
    parts: list[str] = []
    depth = 0
    current = ""
    for char in text:
        depth += char == "("
        depth -= char == ")"
        if char == ";" and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    parts.append(current.strip())
    return parts


def lookup(data: Any, dotted: str) -> Any:
    node = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def destination_problem(part: str, data: dict[str, Any]) -> str | None:
    if any(part == home or part.startswith(f"{home} ") for home in OTHER_HOMES):
        return None
    path = part.split()[0] if part else ""
    if lookup(data, path) is _MISSING:
        return f"{part!r} is not one of {OTHER_HOMES} and is not a path in the fixture"
    return None


def archetype_leaves(spec: dict[str, Any], prefix: str = "") -> set[str]:
    """Every key an archetype sets, dotted; an empty map such as `toggles: {}` counts as one."""
    leaves: set[str] = set()
    for key, value in spec.items():
        if isinstance(value, dict) and value:
            leaves |= archetype_leaves(value, f"{prefix}{key}.")
        else:
            leaves.add(f"{prefix}{key}")
    return leaves


def mapping_problems(name: str, text: str, data: dict[str, Any]) -> list[str]:
    spec = buildspec.load_archetype(name)
    # `toggles` -> `enabled_cards` and `auto_enabled` (section 4.5): the cards the closure adds
    # are mapped too.
    wanted = archetype_leaves(spec) | {f"auto_enabled.{card}" for card in buildspec.resolve(spec)["auto_enabled"]}
    mapping = parse_mapping(text)
    problems = [f"{name}: BuildSpec key {key!r} is not in the mapping comment" for key in sorted(wanted - mapping.keys())]
    problems += [
        f"{name}: the mapping comment names {key!r}, which the archetype does not set"
        for key in sorted(mapping.keys() - wanted)
        if not key.startswith("meta.")  # `meta` is the compiler's second argument (section 4.5)
    ]
    for key, parts in mapping.items():
        problems += [f"{name}: {key} -> {why}" for part in parts if (why := destination_problem(part, data))]
    return problems


def agentspec_problems(label: str, data: object) -> list[str]:
    if not isinstance(data, dict):
        return [f"{label}: the file is not a YAML mapping"]
    try:
        c.AgentSpec.model_validate(data)
    except ValidationError as error:
        return [f"{label}: not an AgentSpec: {error}"]
    return []


def archetype_problems(name: str, text: str) -> list[str]:
    """Everything wrong with one archetype fixture's text."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        return [f"{name}: not YAML: {error}"]
    problems = agentspec_problems(name, data)
    if isinstance(data, dict):
        if data.get("profile") != "assist":  # section 4.5: archetypes default to assist
            problems.append(f"{name}: an archetype defaults to profile assist, not {data.get('profile')!r}")
        problems += mapping_problems(name, text, data)
    return problems


# ---------------------------------------------------------------------------------------------
# (d) the examples' Python
# ---------------------------------------------------------------------------------------------


def example_python_problems(label: str, source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"{label}: does not parse: {error}"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "agentogami.api":
                problems += [
                    f"{label}: imports {alias.name!r} from agentogami.api, which does not export it"
                    for alias in node.names
                    if alias.name not in api.__all__
                ]
            elif node.module.split(".")[0] in FORBIDDEN_TOP_LEVEL:
                problems.append(f"{label}: imports {node.module}; a client imports only agentogami.api")
        elif isinstance(node, ast.Import):
            problems += [
                f"{label}: imports {alias.name}; a client imports only agentogami.api"
                for alias in node.names
                if alias.name.split(".")[0] in FORBIDDEN_TOP_LEVEL
            ]
    return problems


def spec_row_lines(text: str, table: dict[str, tuple[str, ...]]) -> dict[str, tuple[int, ...]]:
    """`table`'s rows, each cited by how its line starts, as the line numbers they have in `text` (`SPEC_ROWS`). A row
    that `text` does not hold gets line 0, which `api_name_problems` reports."""
    lines = text.splitlines()
    return {
        name: tuple(next((n for n, line in enumerate(lines, start=1) if line.startswith(row)), 0) for row in rows)
        for name, rows in table.items()
    }


def api_name_problems(
    design_text: str, table: dict[str, tuple[int, ...]] = DESIGN_LINES, label: str = "DESIGN_LINES"
) -> list[str]:
    """Each name of `table` (`DESIGN_LINES`, or `SPEC_ROWS` through `spec_row_lines` on its spec's text) must occur on
    every line it cites."""
    lines = design_text.splitlines()
    problems: list[str] = []
    for name, cited in table.items():
        for number in cited:
            if not 1 <= number <= len(lines) or not re.search(rf"\b{re.escape(name)}\b", lines[number - 1], re.IGNORECASE):
                problems.append(f"{label}: {name} is not on line {number}")
    return problems


# ---------------------------------------------------------------------------------------------
# the tests
# ---------------------------------------------------------------------------------------------


def test_buildspec_keys_all_mapped() -> None:
    if not SPEC_01.is_file() or not DESIGN.is_file():
        pytest.skip('internal design docs live in platform repo')
    rows = spec_rows(SPEC_01.read_text(encoding="utf-8"))
    problems = key_row_problems(buildspec._SPEC_KEYS, buildspec._DIAL_NAMES, rows)

    shipped = {path.name.removesuffix(".agent.yaml") for path in FIXTURES.glob("*.agent.yaml")}
    problems += [f"archetype {name!r} has no fixture in {FIXTURES}" for name in sorted(set(ARCHETYPES) - shipped)]
    problems += [f"fixture {name!r} has no archetype in agentogami/data/archetypes" for name in sorted(shipped - set(ARCHETYPES))]
    for name in sorted(shipped & set(ARCHETYPES)):
        text = (FIXTURES / f"{name}.agent.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        problems += mapping_problems(name, text, data) if isinstance(data, dict) else [f"{name}: not a YAML mapping"]

    assert not problems, "\n  ".join(["BuildSpec keys are not all mapped:", *problems])


@pytest.mark.parametrize(
    "path",
    [FIXTURES / f"{name}.agent.yaml" for name in ARCHETYPES]
    + [EXAMPLES / name / "agent.yaml" for name in EXAMPLE_NAMES],
    ids=lambda path: f"{path.parent.name}/{path.name}",
)
def test_fixtures_validate_as_agentspec(path: Path) -> None:
    assert path.is_file(), f"{path} is missing"
    text = path.read_text(encoding="utf-8")
    if path.parent == FIXTURES:
        problems = archetype_problems(path.name.removesuffix(".agent.yaml"), text)
    else:
        problems = agentspec_problems(path.parent.name, yaml.safe_load(text))
    assert not problems, "\n  ".join(problems)


@pytest.mark.parametrize("example", EXAMPLE_NAMES)
def test_example_python_parses_and_uses_only_listed_api_names(example: str) -> None:
    problems: list[str] = []
    for filename in EXAMPLE_PYTHON:
        path = EXAMPLES / example / filename
        if not path.is_file():
            problems.append(f"{path} is missing")
            continue
        problems += example_python_problems(f"{example}/{filename}", path.read_text(encoding="utf-8"))
    assert not problems, "\n  ".join(problems)


def test_api_names_are_on_the_design_lines_they_cite() -> None:
    assert set(DESIGN_LINES).isdisjoint(SPEC_ROWS), "a name cites the design or, where it is silent, a spec"
    assert (set(DESIGN_LINES) | set(SPEC_ROWS)).isdisjoint(SPEC_04_ROWS)
    assert (set(DESIGN_LINES) | set(SPEC_ROWS) | set(SPEC_04_ROWS)).isdisjoint(SPEC_03_ROWS)
    assert (set(DESIGN_LINES) | set(SPEC_ROWS) | set(SPEC_04_ROWS) | set(SPEC_03_ROWS)).isdisjoint(SPEC_04_CONNECTIONS_ROWS)
    assert (set(DESIGN_LINES) | set(SPEC_ROWS) | set(SPEC_04_ROWS) | set(SPEC_03_ROWS) | set(SPEC_04_CONNECTIONS_ROWS)).isdisjoint(
        SPEC_05_ROWS)
    assert (set(DESIGN_LINES) | set(SPEC_ROWS) | set(SPEC_04_ROWS) | set(SPEC_03_ROWS) | set(SPEC_04_CONNECTIONS_ROWS) | set(
        SPEC_05_ROWS)).isdisjoint(SPEC_01_ROWS)
    assert set(DESIGN_LINES) | set(SPEC_ROWS) | set(SPEC_04_ROWS) | set(SPEC_03_ROWS) | set(SPEC_04_CONNECTIONS_ROWS) | set(
        SPEC_05_ROWS) | set(SPEC_01_ROWS) == set(api.__all__), "every name agentogami.api exports cites its lines"
    if not SPEC_01.is_file() or not DESIGN.is_file():
        pytest.skip('internal design docs live in platform repo')
    assert not api_name_problems(DESIGN.read_text(encoding="utf-8"))
    spec = SPEC_02_COMPOSE.read_text(encoding="utf-8")
    assert not api_name_problems(spec, spec_row_lines(spec, SPEC_ROWS), "SPEC_ROWS")
    spec04 = SPEC_04_V1.read_text(encoding="utf-8")
    assert not api_name_problems(spec04, spec_row_lines(spec04, SPEC_04_ROWS), "SPEC_04_ROWS")
    spec03 = SPEC_03.read_text(encoding="utf-8")
    assert not api_name_problems(spec03, spec_row_lines(spec03, SPEC_03_ROWS), "SPEC_03_ROWS")
    connections = SPEC_04_CONNECTIONS.read_text(encoding="utf-8")
    assert not api_name_problems(connections, spec_row_lines(connections, SPEC_04_CONNECTIONS_ROWS), "SPEC_04_CONNECTIONS_ROWS")
    spec05 = SPEC_05_RELEASE.read_text(encoding="utf-8")
    assert not api_name_problems(spec05, spec_row_lines(spec05, SPEC_05_ROWS), "SPEC_05_ROWS")
    if not SPEC_01.is_file() or not DESIGN.is_file():
        pytest.skip('internal design docs live in platform repo')
    spec01 = SPEC_01.read_text(encoding="utf-8")
    assert not api_name_problems(spec01, spec_row_lines(spec01, SPEC_01_ROWS), "SPEC_01_ROWS")


def test_the_checks_catch_planted_faults(tmp_path: Path) -> None:
    """Each check can fail: plant its fault in a copy (never in the real file) and see it caught."""
    if not SPEC_01.is_file() or not DESIGN.is_file():
        pytest.skip('internal design docs live in platform repo')
    rows = spec_rows(SPEC_01.read_text(encoding="utf-8"))
    spec_keys, dial_names = buildspec._SPEC_KEYS, buildspec._DIAL_NAMES
    assert key_row_problems(spec_keys, dial_names, rows) == []

    # (a) a key added to a copy of `_SPEC_KEYS` has no row; a key taken out leaves a row with no key.
    assert any("'invented_key'" in why and "no row" in why for why in key_row_problems(spec_keys | {"invented_key"}, dial_names, rows))
    assert any("'rag'" in why and "not in _SPEC_KEYS" in why for why in key_row_problems(spec_keys - {"rag"}, dial_names, rows))
    assert any("'max_turns_new'" in why for why in key_row_problems(spec_keys, dial_names | {"max_turns_new"}, rows))

    # (b) a fixture with an unknown key is not an AgentSpec. The copy lives in tmp_path.
    original = (FIXTURES / "assistant.agent.yaml").read_text(encoding="utf-8")
    assert archetype_problems("assistant", original) == []
    planted = tmp_path / "assistant.agent.yaml"
    planted.write_text(original + "\nbogus_key: 1\n", encoding="utf-8")
    assert any("Extra inputs are not permitted" in why for why in archetype_problems("assistant", planted.read_text(encoding="utf-8")))
    # ... and so is a fixture that holds a URL, where the deploy config belongs.
    with_url = original.replace("instructions:", "mcp_url: https://mcp.example.test/crm\ninstructions:", 1)
    assert archetype_problems("assistant", with_url)

    # (c) an archetype key missing from the mapping comment is caught, and so is a path the
    # comment names that the fixture lacks.
    without_line = "\n".join(line for line in original.splitlines() if not line.lstrip("# ").startswith("dials.max_turns "))
    assert without_line != original
    assert any("'dials.max_turns'" in why for why in archetype_problems("assistant", without_line))
    wrong_path = original.replace("-> limits.per_run.model_requests", "-> limits.per_run.model_requestz", 1)
    assert wrong_path != original
    assert any("model_requestz" in why for why in archetype_problems("assistant", wrong_path))

    # (d) a name agentogami.api does not export, a forbidden import and a syntax error.
    assert example_python_problems("x", "from agentogami.api import tool, ToolSpec") == []
    assert any("'serve_forever'" in why for why in example_python_problems("x", "from agentogami.api import serve_forever"))
    assert example_python_problems("x", "from agentogami.contracts import Principal")
    assert example_python_problems("x", "import pydantic_ai")
    assert any("does not parse" in why for why in example_python_problems("x", "def broken(:\n"))
    if not SPEC_01.is_file() or not DESIGN.is_file():
        pytest.skip('internal design docs live in platform repo')
    assert api_name_problems(DESIGN.read_text(encoding="utf-8")) == []
    assert api_name_problems("no such line\n")
    spec = SPEC_02_COMPOSE.read_text(encoding="utf-8")
    assert api_name_problems(spec, spec_row_lines(spec, SPEC_ROWS), "SPEC_ROWS") == []
    assert api_name_problems("no such line\n", spec_row_lines("no such line\n", SPEC_ROWS), "SPEC_ROWS")
    # A docs edit above the row moves it and nothing else: the citation follows it (F3). A row whose line no longer
    # names the API name, and a row that is gone, are caught.
    moved = "A line a docs edit added.\n" * 3 + spec
    assert api_name_problems(moved, spec_row_lines(moved, SPEC_ROWS), "SPEC_ROWS") == []
    renamed = spec.replace("volatile client state", "client state", 1)
    assert renamed != spec
    assert api_name_problems(renamed, spec_row_lines(renamed, SPEC_ROWS), "SPEC_ROWS")
    spec03 = SPEC_03.read_text(encoding="utf-8")
    assert not api_name_problems(spec03, spec_row_lines(spec03, SPEC_03_ROWS), "SPEC_03_ROWS")
    moved03 = "A line above the implementation reference.\n" + spec03
    assert not api_name_problems(moved03, spec_row_lines(moved03, SPEC_03_ROWS), "SPEC_03_ROWS")
    missing03 = spec03.replace("`CancellationToolContext`", "`MissingContext`", 1)
    assert missing03 != spec03
    assert api_name_problems(missing03, spec_row_lines(missing03, SPEC_03_ROWS), "SPEC_03_ROWS")
