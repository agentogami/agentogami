"""The brain's default is p12 since 2026-11-19 (owner). Production holds workspaces and conversations that p11 (and, before the
project record, p11's three note tools) made; they continue under p12. What a workspace of that kind looks like to p12, from the
records it holds: no `project/tried.md`, no `project/why-archive.md`, a plan the p12 rule would not accept, earlier notes that the
project record replaced (`decision-log.md`, `progress-briefing.md`).

The contract these tests are written from (clients/brain/README.md "Prompt version and rollback"; project_record.py module doc):
* nothing a client or the brain wrote is lost silently: a p11 plan, reason, decision log or briefing is still shown, whole or with
  the cut said and the whole file kept; the first p12 change to a p11 reason archives it, it never erases it;
* p12's files render as empty, never as an error, on a workspace that has none of them;
* the record stamp (Resume block, catch-up check) is computed from whatever the workspace has, absent files included, and moves
  when a p11 note changes;
* a rollback after p12 wrote its parts (tried lines, archived reasons) keeps them: p11 reads and rewrites the same file.

No database: the governed write on a real workspace store, the pure renderers on what the host reads from it."""
from __future__ import annotations

import json

import pytest

from agentogami.contracts import OutcomeKind
from brain import project_files as pf
from brain import project_record as pr
from brain import tool_text
from tests.capabilities.test_workspace_lessons import _notes
from tests.clients.brain.test_p11_guards import _action

# What a p11 workspace of production holds (before and after RF-22): the needs, a free-text plan, two reasons, and the earlier notes
# of the three tools update_project replaced.
P11_PLAN = "Done: draft. Next: ask the reply language, then build once."
NEEDS = "- [S1] Answer shop questions\n- [S2] Money goes to the team\n"
DECISION_LOG = "".join(f"## ADR {n}: keep the first design simple\n{'Because the client asked for it. ' * 6}\n\n" for n in range(1, 30))
BRIEFING = "The client runs a tea shop; the first design answers opening hours and prices."


@pytest.fixture
def p11_workspace(tmp_path, monkeypatch):
    """A workspace as p11 left it. The record is written by update_project's own path at p11 (project/notes.json is engine-owned:
    no other writer can plant it); the earlier notes and the needs by their own owners."""
    store, wid, principal, notes = _notes(tmp_path)
    store.write_file(wid, "needs/user-needs.md", NEEDS, "brain")
    store.write_file(wid, "decision-log.md", DECISION_LOG, "brain")
    store.write_file(wid, "progress-briefing.md", BRIEFING, "brain")
    with monkeypatch.context() as at_p11:
        at_p11.setattr(tool_text, "PROMPT", "p11")
        for args, key in (({"section": "now", "text": P11_PLAN}, "p11-now"),
                          ({"section": "why", "text": "Refunds go to the team; the agent collects details.", "kind": "you-said",
                            "traces_to": "S2"}, "p11-w1"),
                          ({"section": "why", "text": "No phone number was given, so the agent invents none."}, "p11-w2")):
            assert _write(notes, args, key).kind is OutcomeKind.SUCCESS
    assert json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 1, "p11 writes schema 1"
    return store, wid, principal, notes


def _write(notes, args, key):
    return notes.execute(_action(notes, "update_project", args, key=key))


def _read(store, wid):
    return pr.parse_notes(store.read_file(wid, pr.NOTES_PATH))


def _record(store, wid, principal):
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.project_record import _store_part, assemble
    return assemble(_store_part(ProductServices(store.root, workspaces=store), principal, wid, None), [], [])


@pytest.fixture
def p12(monkeypatch):
    """A p12 write path: the project record's structural rules read the prompt at call time (a default process already runs p12)."""
    monkeypatch.setattr(tool_text, "PROMPT", "p12")


def test_a_p11_record_is_shown_whole_at_p12_with_the_cut_of_an_earlier_note_said(p11_workspace):
    """PROJECT.md as project_read renders it: the p11 plan and both reasons, the briefing whole, the long decision log cut at its
    limit with the cut said and "kept in the workspace" (the file is not touched)."""
    store, wid, principal, _ = p11_workspace
    facts, notes, legacy = _record(store, wid, principal)
    text = pr.render_project(facts, notes, legacy)
    designer = text[text.index("<!-- designer:begin -->"):]
    assert P11_PLAN in designer and "W1 (you said; S2): Refunds go to the team" in designer and "W2 (designer added)" in designer
    assert BRIEFING in designer and "Earlier briefing (progress-briefing.md, kept as written)" in designer
    assert "Earlier decisions (decision-log.md, kept as written)" in designer
    assert f"Cut at {pr.LEGACY_SHOWN:,} of {len(DECISION_LOG.strip()):,} characters; the whole file is kept in the workspace." in designer
    assert store.read_file(wid, "decision-log.md") == DECISION_LOG, "the earlier note file is kept whole"
    # the facts of the platform's part never come from these files
    platform = text[:text.index("<!-- platform:end -->")]
    assert "ADR 1" not in platform and P11_PLAN not in platform


# DECISION-NEEDED: at p12 the brain reads an earlier note (decision-log.md, progress-briefing.md) only as PROJECT.md shows it, the
# first LEGACY_SHOWN characters of each, and the project tree has no path for the rest (the client sees the whole file in Studio;
# nothing is lost). A production p11 workspace of the three-note-tools era can hold a log of many ADRs: should project_read offer
# the two files as read-only paths, so the brain can page the whole of an earlier log and not only its head? (A change to the tree
# of WS-A, `project_files.TREE`, and its tests.) — see docs/use-cases/BRAIN-P12-CORE.md "Existing workspaces"
def test_what_the_brain_cannot_read_of_an_earlier_note_is_exactly_the_cut_the_file_says():
    """The gap above, pinned: the shown part is a prefix of the file, and the file's whole text is the Studio's. The test fails when
    the cut changes silently (a longer prefix, or a cut with no message)."""
    legacy = pr.Legacy(decisions=DECISION_LOG, briefing=None)
    shown = pr.render_project(pr.ProjectFacts(), pr.Notes(), legacy)
    assert "ADR 1:" in shown and "ADR 29:" not in shown, "the head of the log is shown, the newest entries are not"
    assert f"Cut at {pr.LEGACY_SHOWN:,} of {len(DECISION_LOG.strip()):,} characters" in shown


def test_the_p12_files_render_as_empty_not_as_errors_on_a_workspace_that_has_none(p11_workspace):
    from agentogami.hosts.project_files import designer_notes
    from agentogami.hosts.product import ProductServices
    store, wid, principal, _ = p11_workspace
    notes = designer_notes(ProductServices(store.root, workspaces=store), principal, wid)
    assert (notes.tried_count, notes.archive_count) == (0, 0) and not notes.unreadable
    assert "Nothing tried and dropped yet." in pf.render_tried(notes) or "_" in pf.render_tried(notes)
    assert "Nothing replaced or removed yet." in pf.render_why_archive(notes)
    assert "could not be read" not in pf.render_tried(notes) + pf.render_why_archive(notes)
    # a workspace with no notes file at all (a client who never reached the project record) is the same
    bare_store, bare_wid, bare_principal, _ = _notes(store.root.parent / "bare")
    bare = designer_notes(ProductServices(bare_store.root, workspaces=bare_store), bare_principal, bare_wid)
    assert pf.render_why_archive(bare).endswith("_Nothing replaced or removed yet._\n") and not bare.unreadable


def test_the_record_stamp_is_computed_from_a_p11_workspace_and_moves_when_a_p11_note_changes(p11_workspace):
    from agentogami.hosts.brain_resume import store_stamp
    store, wid, principal, notes = p11_workspace
    first = store_stamp(store, wid)
    assert first == store_stamp(store, wid) and len(first) == 16
    bare_store, bare_wid, _, _ = _notes(store.root.parent / "bare2")
    assert store_stamp(bare_store, bare_wid) != first, "absent files are part of the stamp, not a crash"
    store.write_file(wid, "needs/user-needs.md", NEEDS + "- [S3] Take cake orders\n", "brain")
    assert store_stamp(store, wid) != first, "a changed need moves it: a conversation that missed it is not caught up"


def test_the_first_p12_changes_to_a_p11_record_keep_everything_the_client_and_the_brain_wrote(p11_workspace, p12):
    """The p11 plan (free text) is refused as a new p12 plan with the fix named and is still on file; a p12 plan replaces it; a
    replaced or removed p11 reason moves to the archive, dated, and the file becomes schema 2 only then; a tried line is added
    beside the p11 record."""
    store, wid, principal, notes = p11_workspace
    # "Done: draft. Next: ask the reply language." is stored in the canonical form now; free text with no step is not
    refused = _write(notes, {"section": "now", "text": "Done the draft; the reply language is still to ask."}, "free")
    assert refused.kind is OutcomeKind.NO_EFFECT_FAILURE and "The plan has no current step" in refused.model_result
    assert _read(store, wid).now == P11_PLAN, "nothing was written: the p11 plan stays"
    assert json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 1
    plan = "done: the draft\nnow: ask the reply language\nnext: build once"
    assert _write(notes, {"section": "now", "text": plan}, "plan").kind is OutcomeKind.SUCCESS
    replaced = _write(notes, {"section": "why", "action": "replace", "id": "W2", "text": "No phone given: point to Support."}, "w2")
    assert replaced.kind is OutcomeKind.SUCCESS and "kept in project/why-archive.md" in replaced.model_result
    removed = _write(notes, {"section": "why", "action": "remove", "id": "W1"}, "w1")
    assert removed.kind is OutcomeKind.SUCCESS
    tried = "tried: a vector search on the price list; result: 3 of 5 prices wrong; dropped: the prices change daily"
    assert _write(notes, {"section": "tried", "text": tried}, "tried").kind is OutcomeKind.SUCCESS
    stored = _read(store, wid)
    assert stored.now == plan and [e.id for e in stored.why] == ["W2"] and stored.next_id == 3
    assert [(a.id, a.how, a.text.split(",")[0].split(";")[0]) for a in stored.archive] == [
        ("W2", "replaced", "No phone number was given"), ("W1", "removed", "Refunds go to the team")]
    assert stored.tried_count == 1 and json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 2
    assert store.read_file(wid, "decision-log.md") == DECISION_LOG and store.read_file(wid, "progress-briefing.md") == BRIEFING


def test_a_rollback_to_p11_keeps_what_p12_wrote(p11_workspace, p12, monkeypatch):
    """Rollback (AGENTOGAMI_BRAIN_PROMPT=p11): p11 reads the schema-2 record p12 wrote and keeps the tried lines and the archive in
    whatever it writes next, so a rollback never drops a line the client's project had gained. (p11's own `replace` still erases a
    reason, as it always did: the archive keeps what p12 archived.)"""
    store, wid, principal, notes = p11_workspace
    assert _write(notes, {"section": "now", "text": "now: ask the reply language"}, "plan").kind is OutcomeKind.SUCCESS
    _write(notes, {"section": "why", "action": "replace", "id": "W2", "text": "No phone given: point to Support."}, "w2")
    tried = "tried: a vector search on the price list; result: 3 of 5 prices wrong; dropped: the prices change daily"
    assert _write(notes, {"section": "tried", "text": tried}, "tried").kind is OutcomeKind.SUCCESS
    before = _read(store, wid)
    assert before.tried_count == 1 and before.archive_count == 1
    monkeypatch.setattr(tool_text, "PROMPT", "p11")
    assert _write(notes, {"section": "now", "text": "Next: build."}, "p11-plan").kind is OutcomeKind.SUCCESS
    after = _read(store, wid)
    assert after.now == "Next: build." and after.tried == before.tried and after.archive == before.archive
    assert after.why == before.why and json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 2
    # and p11's reads of it (the per-turn model view) show the notes without raising
    facts, notes_record, legacy = _record(store, wid, principal)
    pr.model_view(facts, notes_record, legacy)


@pytest.mark.parametrize("change", [{"section": "why", "action": "replace", "id": "W2", "text": "No phone given: point to Support."},
                                    {"section": "why", "action": "remove", "id": "W2"}])
def test_a_rollback_p11_why_replace_or_remove_keeps_the_schema_2_fields_p12_wrote(p11_workspace, p12, monkeypatch, change):
    """The p11 `why` paths erase the replaced or removed reason (as p11 always did) but keep what p12 wrote: the tried lines and the
    archive (and their fold counts) stay in the schema-2 file, so a rollback never drops them."""
    store, wid, principal, notes = p11_workspace
    tried = "tried: a vector search on the price list; result: 3 of 5 prices wrong; dropped: the prices change daily"
    assert _write(notes, {"section": "now", "text": "now: ask the reply language"}, "plan").kind is OutcomeKind.SUCCESS
    assert _write(notes, {"section": "why", "action": "replace", "id": "W1", "text": "Refunds: team."}, "w1").kind is OutcomeKind.SUCCESS
    assert _write(notes, {"section": "tried", "text": tried}, "tried").kind is OutcomeKind.SUCCESS
    before = _read(store, wid)
    assert before.tried_count == 1 and before.archive_count == 1 and json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 2
    monkeypatch.setattr(tool_text, "PROMPT", "p11")
    assert _write(notes, change, "p11-why").kind is OutcomeKind.SUCCESS
    after = _read(store, wid)
    assert after.tried == before.tried and after.archive == before.archive, "p12's lines and archive are kept by a p11 why write"
    assert (after.tried_folded, after.archive_folded) == (before.tried_folded, before.archive_folded)
    assert json.loads(store.read_file(wid, pr.NOTES_PATH))["schema"] == 2
    assert [e.id for e in after.why] != [e.id for e in before.why] or after.why != before.why, "the p11 write did change the why list"
