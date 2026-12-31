"""The connector kit's offline checks: every entry of the shipped catalog (agentogami/data/connections/) passes them, and each
check refuses what it is there to refuse (a secret-shaped value, an address that is not https and public, a tool in both
classes). The made-up entry beside this file stands in for a real one in the attacks."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import yaml

from agentogami import connections

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CATALOG = REPO / "agentogami" / "data" / "connections"
SCHEMA = REPO / "agentogami" / "schemas" / "connection-entry.schema.json"
FIXTURE = HERE / "example_bookings.yaml"
FIXTURES = sorted(HERE.glob("example_*.yaml"))


def _raw():
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def _entries():
    return sorted(CATALOG.glob("*.yaml"))


@pytest.mark.parametrize("path", [*_entries(), *FIXTURES], ids=lambda path: path.name)
def test_every_entry_passes_every_check(path):
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert connections.problems(raw, slug=path.stem) == []
    entry = connections.load_entry(path)
    assert set(entry.tools.read).isdisjoint(entry.tools.write)


def test_the_catalog_folder_holds_only_entries_and_its_readme():
    assert {path.name for path in CATALOG.iterdir() if path.name != "__pycache__"} - {"README.md"} == {
        path.name for path in _entries()}


def test_an_empty_catalog_loads_and_finds_nothing(tmp_path):
    assert connections.catalog(tmp_path) == {} and connections.catalog(tmp_path / "missing") == {}
    assert connections.find("calendar", {}) == {"count": 0, "found": []}
    assert isinstance(connections.catalog(), dict)      # the shipped folder loads, whatever it holds


def test_the_shipped_schema_is_the_one_the_format_writes():
    assert SCHEMA.read_text(encoding="utf-8") == connections.schema_text(), (
        'agentogami/schemas/connection-entry.schema.json is stale: run python -c "from pathlib import Path; from '
        "agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json')"
        '.write_text(schema_text())"')


def test_every_entry_parses_against_the_json_schema_too():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    for path in [*_entries(), *FIXTURES]:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        jsonschema.validate(json.loads(json.dumps(raw, default=str)), schema)
    broken = {**_raw(), "kind": "ftp"}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(json.loads(json.dumps(broken, default=str)), schema)


@pytest.mark.parametrize("where, value", [
    (("note",), "Use the token xoxb-1234567890-abcdefghijkl for the workspace."),
    (("steps",), ["Open Settings.", "Your key is sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"]),
    (("what_it_gives",), "Bookings; api key: Q2hhbmdlTWUxMjM0NTY3ODkwYWJjZGVmZ2g"),
    (("reach", "url"), "https://mcp.bookings.example.com/mcp?access_token=abc123"),
])
def test_an_entry_with_a_secret_shaped_value_fails_the_check(where, value):
    raw = _raw()
    target = raw
    for key in where[:-1]:
        target = target[key]
    target[where[-1]] = value
    found = connections.problems(raw)
    assert found, value
    with pytest.raises(ValueError):
        _write_and_load(raw)


@pytest.mark.parametrize("url", [
    "http://mcp.bookings.example.com/mcp", "https://localhost/mcp", "https://127.0.0.1/mcp", "https://10.1.2.3/mcp",
    "https://192.168.0.10/mcp", "https://169.254.169.254/latest", "https://[::1]/mcp", "https://8.8.8.8/mcp",
    "https://intranet/mcp", "https://bookings.corp/mcp", "https://printer.local/mcp", "https://metadata.google.internal/mcp",
    "https://user:pw@mcp.bookings.example.com/mcp", "ftp://mcp.bookings.example.com/mcp"])
def test_an_entry_with_an_http_or_private_address_fails_the_check(url):
    for field in ("reach", "source"):
        raw = _raw()
        if field == "reach":
            raw["reach"]["url"] = url
        else:
            raw["source"] = url
        found = connections.problems(raw)
        assert any(field in problem for problem in found), (field, url, found)


def test_every_tool_is_in_exactly_one_class_and_the_probe_is_a_read():
    raw = _raw()
    raw["tools"]["write"] = [*raw["tools"]["write"], "get_availability"]
    assert any("both read and write" in problem for problem in connections.problems(raw))
    raw = _raw()
    raw["probe"] = "create_booking"
    assert any("probe" in problem for problem in connections.problems(raw))
    raw = _raw()
    raw["tools"]["personal_data"] = ["send_everything"]
    assert any("personal_data" in problem for problem in connections.problems(raw))


def test_the_format_refuses_unknown_fields_a_missing_digest_and_a_file_named_after_another_slug():
    assert connections.problems({**_raw(), "token": "x"})
    raw = _raw()
    del raw["tools"]["reviewed_digest"]
    assert any("reviewed_digest" in problem for problem in connections.problems(raw))
    raw = _raw()
    raw["auth"] = {"type": "key"}
    assert any("steps" in problem for problem in connections.problems(raw))
    assert any("named other_slug.yaml" in problem for problem in connections.problems(_raw(), slug="other_slug"))


def test_a_broken_entry_is_left_out_of_the_catalog_and_the_others_load(tmp_path):
    (tmp_path / "example_bookings.yaml").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    broken = copy.deepcopy(_raw())
    broken.update(slug="broken", note="password: Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA")
    (tmp_path / "broken.yaml").write_text(yaml.safe_dump(broken), encoding="utf-8")
    assert list(connections.catalog(tmp_path)) == ["example_bookings"]


def _write_and_load(raw, tmp=None):
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / f"{raw['slug']}.yaml"
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        return connections.load_entry(path)


def test_the_guide_shows_the_example_entry_as_it_is():
    guide = (REPO / "docs" / "ADDING-A-CONNECTION.md").read_text(encoding="utf-8")
    assert "```yaml\n" + FIXTURE.read_text(encoding="utf-8") + "```" in guide
