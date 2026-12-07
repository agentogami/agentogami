"""The client writes the agent's conversation tags in Settings, and the build compiles them into the agent.

- The list is the person's own setting, recorded like the build audience (a revision, the exact actor, compare-and-set): only
  the workspace's human owner with build authority reads or writes it, through the host route; a service, a trigger and
  another owner are refused and nothing changes.
- A tag's id is made by code from its label once and never changes: a rename keeps it, so a count stays one tag's. A removed
  tag stays in the record marked removed, so an older conversation still shows its name; adding the same name again brings
  the same id back.
- The build compiles only the person's live tags into the AgentSpec; whatever the designer's draft says about tags is not used
  (the designer does not choose them in this slice). A rollback keeps the tags of the version it restores.
- Suggestions come from the purpose line by code (no model call), and only for names not on the list yet.
"""
import json
from types import SimpleNamespace

import httpx
import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.contracts import PrincipalKind
from agentogami.testing.db import run_async
from test_build_profile import HEADERS, fixture
from test_code_sandbox_build import _deployment, _draft

OWNER = {"client_id": "client", "tenant_id": "tenant", "subject_id": "person"}


def _store(tmp_path):
    store = WorkspaceStore(tmp_path)
    return store, store.create("owner", principal=tuple(OWNER.values()))


def test_no_tags_is_an_empty_list_without_a_write(tmp_path):
    store, wid = _store(tmp_path)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    record = store.conversation_tags(wid)
    assert {k: record[k] for k in ("tags", "revision", "actor")} == {"tags": [], "revision": 0, "actor": None}
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_ids_come_from_the_label_once_a_rename_keeps_them_and_a_removed_tag_stays_marked_removed():
    from agentogami.hosts.conversation_tags import live_tags, merged
    first = merged([], [{"label": "Billing", "meaning": "An invoice or a payment"}, {"label": "ارسال سفارش"},
                        {"label": "Billing!", "meaning": "the same slug"}])
    assert [(t["id"], t["label"], t["removed"]) for t in first] == [
        ("billing", "Billing", False), ("tag_1", "ارسال سفارش", False), ("billing_2", "Billing!", False)]
    second = merged(first, [{"id": "billing", "label": "Payments", "meaning": "Invoices, payments and refunds"},
                            {"id": "tag_1", "label": "ارسال سفارش"}])
    assert [(t["id"], t["label"], t["removed"]) for t in second] == [
        ("billing", "Payments", False), ("tag_1", "ارسال سفارش", False), ("billing_2", "Billing!", True)]
    third = merged(second, [{"id": "billing", "label": "Payments"}, {"id": "tag_1", "label": " ارسال سفارش "}, {"label": "billing!"}])
    assert [(t["id"], t["removed"]) for t in third] == [("billing", False), ("tag_1", False), ("billing_2", False)], \
        "the same name again is the same tag again"
    assert live_tags(third) == [{"id": "billing", "label": "Payments", "meaning": ""},
                                {"id": "tag_1", "label": "ارسال سفارش", "meaning": ""}, {"id": "billing_2", "label": "billing!", "meaning": ""}]


@pytest.mark.parametrize("tags", [
    [{"label": ""}], [{"label": "two\nlines"}], [{"label": "x" * 61}], [{"label": "A", "meaning": "x" * 301}],
    [{"label": "A", "meaning": "a\nb"}], [{"label": "A"}, {"label": " a "}], [{"id": "never_made", "label": "A"}],
    [{"label": f"Tag {n}"} for n in range(31)], [{"label": "A", "color": "red"}], [{"meaning": "no name"}], "Billing",
    [{"label": "Keys", "meaning": "the key is sk-ant-api03-" + "a" * 40}], [{"label": "Docs", "meaning": "see https://example.com/help"}],
])
def test_a_list_that_cannot_be_the_clients_tags_is_refused_in_plain_words(tags):
    from agentogami.hosts.conversation_tags import TagsRefused, merged
    with pytest.raises(TagsRefused) as refused:
        merged([], tags)
    assert "sk-ant" not in str(refused.value) and "example.com" not in str(refused.value)


@pytest.mark.parametrize("revision,actor,tags", [
    (1, OWNER, []),                                                                   # a stale revision
    (0, {**OWNER, "subject_id": "somebody-else"}, []),                               # not the owner
    (0, OWNER, [{"id": "Bad id", "label": "A", "meaning": "", "removed": False}]),   # not an id
    (0, OWNER, [{"id": "a", "label": "A", "meaning": "", "removed": False}] * 2),     # the same id twice
    (0, OWNER, [{"id": "a", "label": "A", "meaning": ""}]),                           # a key missing
])
def test_the_store_refuses_a_stale_foreign_or_malformed_list_and_nothing_changes(tmp_path, revision, actor, tags):
    store, wid = _store(tmp_path)
    before = store.status(wid)
    with pytest.raises(WorkspaceError):
        store.set_conversation_tags(wid, expected_revision=revision, principal=actor, tags=tags)
    assert store.status(wid) == before


def test_the_store_keeps_the_list_with_its_revision_and_actor(tmp_path):
    store, wid = _store(tmp_path)
    entry = {"id": "orders", "label": "Orders", "meaning": "", "removed": False}
    saved = store.set_conversation_tags(wid, expected_revision=0, principal=OWNER, tags=[entry])
    assert {k: saved[k] for k in ("tags", "revision", "actor")} == {"tags": [entry], "revision": 1, "actor": OWNER}
    assert WorkspaceStore(tmp_path).conversation_tags(wid) == saved


def test_the_owner_writes_the_list_through_the_route_and_a_stale_or_secret_shaped_one_is_refused(tmp_path):
    app, store, _, _, wid = fixture(tmp_path)
    store.write_file(wid, "needs/user-needs.md", "# Needs\n\n- [S1] Answer customers about their orders, delivery and refunds\n", "brain")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition/tags"
            empty = (await client.get(path, headers=HEADERS)).json()
            saved = await client.put(path, headers=HEADERS, json={"expected_revision": 0, "tags": [
                {"label": "Orders", "meaning": "Where an order is"}]})
            stale = await client.put(path, headers=HEADERS, json={"expected_revision": 0, "tags": []})
            secret = await client.put(path, headers=HEADERS, json={"expected_revision": 1, "tags": [
                {"label": "Keys", "meaning": "use sk-ant-api03-" + "a" * 40}]})
            again = (await client.get(path, headers=HEADERS)).json()
            return empty, saved, stale, secret, again
    empty, saved, stale, secret, again = run_async(scenario())
    assert empty["tags"] == [] and empty["revision"] == 0 and empty["in_build"] is None
    assert saved.status_code == 200, saved.text
    assert saved.json()["tags"] == [{"id": "orders", "label": "Orders", "meaning": "Where an order is", "removed": False}]
    assert stale.status_code == 409 and secret.status_code == 422
    assert "sk-ant" not in secret.text, "a refusal never echoes the value"
    assert again["tags"] == saved.json()["tags"] and again["revision"] == 1
    labels = [item["label"] for item in again["suggested"]]
    assert "Orders" not in labels and {"Delivery", "Returns and refunds"} <= set(labels), "from the purpose line, by code"


@pytest.mark.parametrize("options", [{"kind": PrincipalKind.SERVICE}, {"kind": PrincipalKind.TRIGGER}, {"scopes": ()}])
def test_a_model_a_trigger_or_a_caller_without_build_authority_cannot_write_tags(tmp_path, options):
    """The attack: tags are the client's own setting. A model's principal (a service), a trigger or anyone without build authority
    is refused, and the record is unchanged."""
    app, store, _, _, wid = fixture(tmp_path, **options)
    before = store.status(wid)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{wid}/composition/tags"
            put = await client.put(path, headers=HEADERS, json={"expected_revision": 0, "tags": [{"label": "Mine"}]})
            return put.status_code, (await client.get(path, headers=HEADERS)).status_code
    assert run_async(scenario()) == (403, 403)
    assert store.status(wid) == before


def test_another_owners_workspace_is_a_404_and_nothing_changes(tmp_path):
    app, store, products, principal, wid = fixture(tmp_path)
    foreign = products.create(principal.model_copy(update={"subject_id": "other-person"}))
    before = store.status(foreign)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/workspaces/{foreign}/composition/tags"
            return ((await client.get(path, headers=HEADERS)).status_code,
                    (await client.put(path, headers=HEADERS, json={"expected_revision": 0, "tags": [{"label": "A"}]})).status_code)
    assert run_async(scenario()) == (404, 404)
    assert store.status(foreign) == before


class _TaggedStore:
    def __init__(self, tags):
        self.tags = tags

    def build_profile(self, wid):
        return {'profile': 'assist', 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': 'customer', 'revision': 0, 'actor': None}

    def conversation_tags(self, wid):
        return {"tags": [{**tag, "removed": False} for tag in self.tags], "revision": 1, "actor": None}


def test_the_build_compiles_the_persons_live_tags_and_never_the_drafts_own():
    from agentogami.hosts.buildspec_destination import compile_typed_draft
    draft = _draft({})
    draft.spec["conversation_tags"] = [{"id": "designer_pick", "label": "Chosen by the designer"}]
    person = [{"id": "orders", "label": "Orders", "meaning": "Where an order is"}]
    compiled, *_ = compile_typed_draft(_TaggedStore(person), "ws_" + "a" * 12, draft, _deployment())
    assert [tag.model_dump() for tag in compiled.conversation_tags] == person
    untagged, *_ = compile_typed_draft(_TaggedStore([]), "ws_" + "a" * 12, draft, _deployment())
    assert untagged.conversation_tags == () and "conversation_tags" not in untagged.model_dump(mode="json")
    restored, *_ = compile_typed_draft(_TaggedStore(person), "ws_" + "a" * 12, draft, _deployment(),
                                       override={"conversation_tags": [{"id": "older", "label": "Older"}]})
    assert [tag.id for tag in restored.conversation_tags] == ["older"], "a rollback keeps the version's own tags"


def test_the_build_card_shows_the_tags_the_build_compiles():
    from agentogami.hosts.buildspec_destination import build_card
    card = build_card({'spec': {'profile': 'assist', 'conversation_tags': [{"id": "orders", "label": "Orders", "meaning": "m"}]},
                       'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
                       'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None}})
    assert card['conversation_tags'] == [{"id": "orders", "label": "Orders", "meaning": "m"}]
