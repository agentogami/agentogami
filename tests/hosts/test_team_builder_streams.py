"""An open stream of a removed, demoted or signed-out team builder ends within one re-check interval.

A builder signs in with the account owner's principal, so every stream they open (the workspace's events, a run's events, a team
agent's answer) would otherwise go on carrying the owner's data after the owner removed them. Each stream asks
`auth.still_signed_in` at most every interval, and ends without a closing frame once it says no. The attacks:
- the owner removes a builder, or makes them a member, while the builder's tab follows the owner's workspace: the builder's stream
  ends, the owner's own stream on the same workspace goes on;
- a run's event stream whose viewer is no longer signed in ends, without `: stream closed` (the client would otherwise reconnect and
  be refused); one whose viewer stays signed in goes on;
- a builder's team chat answer stream ends once they are removed; the owner's goes on. A builder talks to a team agent as their
  own member (their own memory and conversations), never as the owner.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import httpx
import pytest
from test_admin_people import people_client, run
from test_api import api_db, no_network  # noqa: F401 (fixtures)
from test_api_events import WITHIN, Viewer
from test_team_builders import invite, team_on  # noqa: F401 (fixture)
from test_team_routes import MIA, PAT, SAFE, fresh, sign_in
from tests.kernel.state.conftest import state_db  # noqa: F401 (fixture)

from agentogami.contracts import Principal
from agentogami.hosts import auth, workspace_events
from agentogami.hosts.api import _relay
from agentogami.hosts.auth import SessionPerson, Unauthorized
from agentogami.hosts.identity_registry import invite_account, person_id
from agentogami.testing.db import run_async

QUICK = 0.05


@pytest.fixture
def quick_streams(monkeypatch):
    monkeypatch.setattr(workspace_events, "HEARTBEAT_S", QUICK)
    monkeypatch.setattr(workspace_events, "READ_TIMEOUT_S", QUICK / 2)
    monkeypatch.setattr(auth, "STREAM_RECHECK_S", QUICK)


def cookie_of(browser: httpx.AsyncClient) -> dict[str, str]:
    return {"Cookie": "; ".join(f"{name}={value}" for name, value in browser.cookies.items())}


@pytest.mark.postgres
@pytest.mark.usefixtures("studio_on_a_non_brain_client", "team_on", "quick_streams")
@pytest.mark.parametrize("change", ["removed", "made a member"])
def test_a_builders_workspace_event_stream_ends_when_the_owner_removes_or_demotes_them(api_db, tmp_path_factory, change):
    tmp = tmp_path_factory.mktemp("team")
    root = people_client(tmp)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            await invite(pat, MIA)
            mia, _ = await sign_in(api, MIA)
            ws = (await pat.post("/api/workspaces", headers=SAFE, json={})).json()["workspace_id"]
            path = f"/api/workspaces/{ws}/events"
            builder, owner = Viewer(api.app, path, cookie_of(mia)), Viewer(api.app, path, cookie_of(pat))
            try:
                for viewer in (builder, owner):
                    await viewer.until(lambda v: len(v.frames) >= 2, "two heartbeats")
                if change == "removed":
                    done = await pat.delete(f"/api/account/team/{person_id(MIA)}", headers=SAFE)
                else:
                    done = await pat.patch(f"/api/account/team/{person_id(MIA)}", headers=SAFE,
                                           json={"role": "member", "request_id": "r"})
                assert done.status_code in (200, 204), done.text
                await builder.ended()
                beats = len(owner.frames)
                await owner.until(lambda v: len(v.frames) > beats + 2, "the owner's stream goes on")
                assert not owner.task.done()
            finally:
                for viewer in (builder, owner):
                    await viewer.leave()

    run(root, scenario())


class _Kernel:
    """A run whose stream never speaks: only the keep-alives pass, so only the re-check can end it."""

    def __init__(self) -> None:
        async def silent():
            await asyncio.Event().wait()
            yield  # pragma: no cover

        @contextlib.asynccontextmanager
        async def subscribe(run_id, follow):
            yield silent()

        self.deltas = SimpleNamespace(subscribe=subscribe)
        self.events = SimpleNamespace(stream=lambda scope, run_id, cursor: silent())


VIEWER = Principal(client_id="c1", tenant_id="acme", subject_id="alice", kind="user", scopes=())


def test_a_run_event_stream_ends_once_its_viewer_is_no_longer_signed_in(monkeypatch):
    monkeypatch.setattr(auth, "STREAM_RECHECK_S", QUICK)
    asked: list[bool] = []
    signed_in = {"yes": True}

    def recheck() -> bool:
        asked.append(signed_in["yes"])
        return signed_in["yes"]

    async def scenario():
        body = _relay(_Kernel(), VIEWER, "run_1", 0, None, recheck=recheck)
        got = [await asyncio.wait_for(anext(body), WITHIN) for _ in range(4)]   # the head and keep-alives: the viewer is in
        signed_in["yes"] = False
        rest = [chunk async for chunk in body]
        return got, rest

    got, rest = run_async(asyncio.wait_for(scenario(), WITHIN))
    assert True in asked and asked[-1] is False, "asked while the viewer stayed, and the no ended it"
    assert b": stream closed" not in b"".join(got + rest), "no closing comment: the client's reconnect is refused instead"
    assert len(rest) <= 1, "it ended at the first chunk after the no"


def test_a_run_event_stream_whose_viewer_stays_signed_in_goes_on(monkeypatch):
    monkeypatch.setattr(auth, "STREAM_RECHECK_S", QUICK)
    asked: list[int] = []

    async def scenario():
        body = _relay(_Kernel(), VIEWER, "run_1", 0, None, recheck=lambda: asked.append(1) or True)
        got = [await asyncio.wait_for(anext(body), WITHIN) for _ in range(6)]
        await body.aclose()
        return got

    got = run_async(scenario())
    assert len(got) == 6 and len(asked) >= 2, "keep-alives at the re-check interval, each re-check said yes"


def test_still_signed_in_is_the_same_principal_and_no_refusal():
    class Table:
        def __init__(self, answer):
            self.answer = answer

        def authenticate(self, request, **kwargs):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    other = VIEWER.model_copy(update={"subject_id": "bita"})
    assert auth.still_signed_in(Table(VIEWER), None, VIEWER) is True
    assert auth.still_signed_in(Table(other), None, VIEWER) is False, "signed in again as someone else"
    assert auth.still_signed_in(Table(Unauthorized("gone")), None, VIEWER) is False
    assert auth.still_signed_in(Table(auth.OwnerOnly("demoted")), None, VIEWER) is False


# ---- the team door ------------------------------------------------------------------------------------------------------

BEA = "bea@example.com"


@pytest.fixture
def builder_door(monkeypatch):
    """The team door's test platform with one more token: Bea, a builder of Alice's account (Alice's principal, Bea's person)."""
    import developer_harness
    import test_team_chat_platform as platform_tests

    class Authn(developer_harness.Authn):
        def __init__(self, **tokens):
            super().__init__(**tokens)
            self.tokens["tok-bea"] = tokens["alice"]

        def authenticate(self, request, allow_query_token=False, **more):
            found = super().authenticate(request, allow_query_token, **more)
            if request.headers.get("authorization") == "Bearer tok-bea":
                request.state.team_person = SessionPerson(BEA, "builder", found.tenant_id)
            return found

    made: list[Authn] = []
    monkeypatch.setattr(platform_tests, "Authn", lambda **tokens: made.append(Authn(**tokens)) or made[-1])
    return platform_tests, made


@pytest.mark.postgres
def test_a_builder_reaches_a_team_agent_as_their_own_member_not_the_owner(state_db, tmp_path, builder_door):
    platform_tests, _ = builder_door

    async def body(p):
        await p.session("alice")
        await p.session("bea")
        return [call.headers["x-agentogami-member"] for call in p.calls], p.client

    (owner, builder), client = platform_tests.platform(state_db, tmp_path, body)
    from agentogami.hosts.delivery_widget import member_subject
    assert owner == member_subject(client, "acme", "alice")
    assert builder == member_subject(client, "acme", invite_account(BEA)) != owner, "the builder's own memory and conversations"


@pytest.mark.postgres
def test_a_builders_team_chat_answer_stream_ends_once_they_are_removed(state_db, tmp_path, builder_door, monkeypatch, caplog):
    platform_tests, made = builder_door
    monkeypatch.setattr(auth, "STREAM_RECHECK_S", QUICK / 5)
    CHUNKS = 30

    async def body(p):
        authn = made[-1]

        async def answer(remove: bool):
            for n in range(CHUNKS):
                if remove and n == 2:
                    authn.tokens.pop("tok-bea")   # the owner removes Bea while her answer streams
                await asyncio.sleep(QUICK / 5)
                yield f"data: {n}\n\n".encode()

        async def upstream(request):
            p.calls.append(request)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=answer(remove=request.headers["x-agentogami-member"] != owner_member))

        from agentogami.hosts.delivery_widget import member_subject
        owner_member = member_subject(p.client, "acme", "alice")
        p.gateway._transport = httpx.MockTransport(upstream)   # no upstream client made yet: the first call makes it with this
        path = f"/api/workspaces/{p.wid}/team-chat/widget/v1/runs/run_1/events"
        token = {"X-Agentogami-Visitor-Token": "Bearer " + platform_tests.VISITOR}
        mine = await asyncio.wait_for(p.http.get(path, headers={"Authorization": "Bearer tok-alice", **token}), WITHIN)
        hers = await asyncio.wait_for(p.http.get(path, headers={"Authorization": "Bearer tok-bea", **token}), WITHIN)
        return mine, hers

    with caplog.at_level(logging.INFO, logger="agentogami.hosts.agent_gateway"):
        mine, hers = platform_tests.platform(state_db, tmp_path, body)
    assert mine.status_code == 200 and mine.text.count("data:") == CHUNKS, "the owner's answer is whole"
    assert hers.status_code == 200 and hers.text.count("data:") < CHUNKS, "the removed builder's answer stopped"
    assert any("no longer signed in" in r.getMessage() for r in caplog.records)
