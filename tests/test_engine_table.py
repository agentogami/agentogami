"""Next round item b — the engine table (our design), and propose_spec at p8 using it.

The owner's decisions on 0d6a53d, item 4: "the engine table, labelled our design. Seed its
rows from the G3 conformance review …, which already ties each must rule to a file:line; each
row cites its G3 row. An id with no row is background only". The proposal the owner approved:
propose_spec refuses a cited id whose mechanism the spec does not use.

Attack-asserting: a citation for a capability the design leaves off, or for a recommendation
this build does not implement, REFUSES and writes nothing; p7 is unchanged (its replies are
pinned in tests/test_brain_p8.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from brain import engine_table
from brain.prompt import render_system_prompt
from brain.ext.research import (
    ResearchStore, derive_snapshot_id, parse_pack_text, research_prompt_rule,
)
from brain.ext.workspace import WorkspaceStore
from tests.legacy_brain_names import names as legacy_tool_names
from tests.native_brain import Conversation

ROOT = Path(__file__).resolve().parents[1]
G3 = ROOT / "docs" / "reviews" / "2026-10-04-research-conformance-pass2.md"
RECHECK = ROOT / "docs" / "reviews" / "2026-10-06-engine-table-recheck.md"   # HE D2
LEDGER = ROOT / "docs" / "reviews" / "README.md"
FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
TABLE = engine_table.load()


def _flat(text: str) -> str:
    return " ".join(text.split())


# --------------------------------------------------------------------------- #
# the table itself: labelled, and every row cites G3 rows that say what it says
# --------------------------------------------------------------------------- #

def test_the_table_is_labelled_our_design_and_names_its_sources() -> None:
    assert "our design" in TABLE["label"] and "not research" in TABLE["label"]
    assert "NET-NEW" in TABLE["label"]
    if G3.is_file():
        assert (ROOT / TABLE["g3"]["doc"]) == G3
    assert TABLE["g3"]["assessed_pack"] == "r18 0bd9fa3d5fa39031"
    assert TABLE["linked_from"]["snapshot_id"] == "6f4f1b28a039a2b6"      # b16 (HE D2)
    assert TABLE["made_by"] == "scripts/make_engine_table.py"
    assert (ROOT / TABLE["made_by"]).is_file()


def _g3_sections(doc: Path = G3) -> dict[str, str]:
    out, topic = {}, None
    for line in doc.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^## (\w+)", line)
        if m:
            topic = m.group(1)
            out[topic] = ""
        elif line.startswith("# "):
            topic = None
        elif topic:
            out[topic] += line + "\n"
    return out


if G3.is_file():
    def test_every_row_cites_g3_rows_that_say_what_the_row_says() -> None:
        sections, rechecked = _g3_sections(), _g3_sections(RECHECK)
        ledger = LEDGER.read_text(encoding="utf-8")
        assert len(TABLE["rows"]) == 104
        for rid, row in TABLE["rows"].items():
            assert rid.startswith(row["topic"] + ".") and row["rules"], rid
            for rule in row["rules"]:
                cited = rechecked if "rechecked" in rule else sections
                line = next(ln for ln in cited[row["topic"]].splitlines()
                            if ln.startswith(f"| {rule['rule']} {rule['title']} |"))
                code = [c.strip() for c in line.split("|")][4]
                if rule["code"] == "does not apply":
                    assert code == "—", (rid, rule)
                else:
                    verdict = rule["code"] + (f" ({rule['qualifier']})" if "qualifier" in rule
                                              else "")
                    assert code.startswith(f"**{verdict}**"), (rid, rule, code)
                if "gap" in rule:
                    assert f"gap {rule['gap']}" in line, (rid, rule)
                fixed = "gap" in rule and re.search(           # a row may name it second
                    rf"^\| [^|]*\b{re.escape(rule['gap'])}\b[^|]*\|[^|]*\| \*\*FIXED", ledger, re.M)
                assert ("since" in rule) == bool(fixed), (rid, rule)

def test_the_budgets_rows_link_through_the_pack_s_own_rule_links() -> None:
    """Checked without the generator: in the b14 fixture, a recommendation's rules are the
    rules that use a claim it cites."""
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    for rec in data["topics"]["budgets"]["proposals"]:
        rules = {u["id"] for c in rec["cites"] for u in data["claims"].get(c, {}).get(
            "used_by") or () if u.get("kind") == "rule" and u.get("topic") == "budgets"}
        row = TABLE["rows"][f"budgets.{rec['id']}"]
        assert row["name"] == rec["name"]
        assert {r["rule"] for r in row["rules"]} == rules


if G3.is_file():
    def test_the_generator_makes_the_same_budgets_rows_from_the_fixture(tmp_path) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("met", ROOT / "scripts" /
                                                      "make_engine_table.py")
        met = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(met)
        rs = ResearchStore(tmp_path / ".platform")
        rs.copy_in(B14, B14_ID)
        g3 = met.parse_g3(G3.read_text(encoding="utf-8"))
        fixed = met.parse_ledger(LEDGER.read_text(encoding="utf-8"))
        made, dropped = met.make_table(rs.reader(), B14_ID, g3, fixed)
        assert dropped == [] and made["label"] == TABLE["label"]
        assert made["rows"] == {k: v for k, v in TABLE["rows"].items() if k.startswith("budgets.")}

@pytest.mark.parametrize("rid, state", [
    ("budgets.R1", "implemented"), ("external_memory.R2", "implemented"),
    ("hitl.R2", "partial"), ("stopping.R2", "none"), ("perception_grounding.R1", "none"),
    ("external_memory.R1", "none"), ("prompt_caching.R3", "implemented"),
])
def test_the_state_of_a_row(rid, state) -> None:
    assert engine_table.state(TABLE["rows"][rid]) == state


def test_a_rule_fixed_since_the_review_is_never_none() -> None:
    row = {"rules": [{"rule": "C1", "title": "t", "code": "missing", "since": "FIXED"}]}
    assert engine_table.state(row) == "partial"
    assert "missing at the review, fixed since" in engine_table.rules_text(row)


def test_a_row_applies_only_to_the_same_recommendation() -> None:
    name = TABLE["rows"]["stopping.R2"]["name"]
    assert engine_table.row("stopping.R2", name) is not None
    assert engine_table.row("stopping.R2", name + " (changed)") is None
    assert engine_table.row("stopping.R2", None) is None
    assert engine_table.row("external_memory.R1", "anything") is None      # no row


# --------------------------------------------------------------------------- #
# propose_spec at p8
# --------------------------------------------------------------------------- #

@pytest.fixture()
def table_pack(tmp_path):
    """TEST FIXTURE, built here, not research: the b14 budgets subset plus copies of its
    budgets topic under external_memory, stopping and planning_tools, whose R1/R2 carry the
    names of the engine table's rows for those ids (planning_tools.R2 keeps a budgets name,
    so it matches no row). Only ids and names matter to these tests."""
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    for topic, renames in (("external_memory", ("R2",)), ("stopping", ("R2",)),
                           ("planning_tools", ("R1",))):
        copy = json.loads(json.dumps(data["topics"]["budgets"]))
        for rec in copy["proposals"]:
            if rec["id"] in renames:
                rec["name"] = TABLE["rows"][f"{topic}.{rec['id']}"]["name"]
        data["topics"][topic] = copy
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    path = tmp_path / "table-pack.js"
    path.write_text("window.KB = " + json.dumps(data, ensure_ascii=False) + ";\n",
                    encoding="utf-8")
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(path, data["meta"]["snapshot_id"])
    return store, rs, data["meta"]["snapshot_id"]


def _propose(rs, sid, toggles, recs):
    """The propose-time table guard over a conversation that opened every cited id (`records.design_refusal`)."""
    conv = Conversation()
    proposals = rs.reader().proposals()
    for rid in recs:
        conv.open_recommendation(sid, rid, [("name", proposals[rid][1]["name"])])
    spec = {"v": 1, "toggles": toggles, "system_prompt": "Answer from the price list.",
            "research": {"snapshot_id": sid, "recommendations": recs}}
    return conv.propose(json.dumps(spec), rs)


def _row(rs, rid):
    return engine_table.row(rid, rs.reader().proposals()[rid][1]["name"])


def test_citing_a_capability_the_design_leaves_off_is_refused(table_pack) -> None:
    store, rs, sid = table_pack
    out = _propose(rs, sid, {}, ["external_memory.R2"])
    assert out == ("REFUSED: external_memory.R2 cites a capability this design does not use or this build does not "
                   "implement")


def test_the_same_citation_with_the_capability_on_is_accepted_and_explained(table_pack) -> None:
    store, rs, sid = table_pack
    assert _propose(rs, sid, {"external_memory": True}, ["external_memory.R2"]) == ""
    found = _row(rs, "external_memory.R2")
    assert "C2 Recall only what matters, under a cap: meets" in engine_table.rules_text(found)


def test_a_card_added_on_its_own_counts_as_on(table_pack) -> None:
    store, rs, sid = table_pack
    assert _propose(rs, sid, {"rag_quality": True}, ["external_memory.R2"]) == ""


def test_citing_what_this_build_does_not_implement_is_refused(table_pack) -> None:
    store, rs, sid = table_pack
    out = _propose(rs, sid, {}, ["stopping.R2", "budgets.R1"])
    assert out.startswith("REFUSED: stopping.R2 cites a capability")
    assert "budgets.R1" not in out                 # an implemented id is not a problem
    assert ("C3 Do not accept an unchecked finish: missing; C4 Let the real check decide: missing") in \
        engine_table.rules_text(_row(rs, "stopping.R2"))


def test_an_id_with_no_row_is_background_only(table_pack) -> None:
    store, rs, sid = table_pack
    # planning_tools.R2 carries a name no row has: background only, even with the card off
    assert _row(rs, "planning_tools.R2") is None
    assert _propose(rs, sid, {}, ["planning_tools.R2", "budgets.R1"]) == ""
    assert "C1 Enforce every cap at one checkpoint: meets" in engine_table.rules_text(_row(rs, "budgets.R1"))


def test_a_row_for_an_optional_card_left_off_refuses_even_beside_a_good_id(table_pack) -> None:
    store, rs, sid = table_pack
    out = _propose(rs, sid, {}, ["budgets.R1", "planning_tools.R1"])
    assert out.startswith("REFUSED") and "planning_tools.R1" in out


def test_the_b14_fixture_s_budgets_ids_are_always_on(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "w")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(B14, B14_ID)
    assert _propose(rs, B14_ID, {}, ["budgets.R2", "budgets.R4"]) == ""
    assert ("C2 Say which cap tripped: meets; C3 Hand back the partial work on a trip: meets"
            in engine_table.rules_text(_row(rs, "budgets.R2")))


def test_the_p8_research_rule_says_so_only_with_research(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "w")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(B14, B14_ID)
    sent = legacy_tool_names("v0", "p8", research=True)
    rule = "The spec's research block lists only recommendations the design uses"
    with_rs = _flat(render_system_prompt(stage="understand", tools=sent,
                                         research=research_prompt_rule(rs)))
    assert rule in with_rs and "Reasons for leaving a capability out go in the ADR" in with_rs
    assert rule not in _flat(render_system_prompt(stage="understand", tools=sent))
    assert rule not in _flat(render_system_prompt(stage="understand", prompt_version="p7",
                                                  research=research_prompt_rule(rs)))
