"""A Go live agent's email is sent by the platform (Postgres; the fake SMTP server of the email tests, nothing leaves the
process).

The served agent is a real host whose export said `relay: platform` (`deploy/dev.email.yaml`): its `send_email` goes
through its own dispatch (the card, the staff's approval) and then waits on its outbox. The platform is a real
`PlatformMail` with the platform's `EmailHost` (the owner's sealed `smtp` card); the deployer between them is
`AsgiDeployer`, which does what `Deployer._relay_live` does (the served routes, with the staff token) in-process
(`test_email_relay_spool.py` runs the real spool leg).

- `test_a_live_agents_approved_email_is_sent_once_by_the_platform_and_its_answer_is_the_tool_result`
- `test_a_platform_that_never_answers_leaves_the_email_unknown_and_stops_the_run`
- `test_an_answer_lost_after_the_platform_sent_is_unknown_and_a_replay_never_sends_twice`
- `test_the_platform_runs_the_same_checks_again_and_sends_nothing_they_refuse`
- `test_another_workspaces_agent_cannot_send_from_this_workspaces_mail_account`
- `test_the_outbox_answers_only_the_deployments_staff_token`
"""
import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlalchemy import text

from test_api import ALICE, BOB, CAROL, OPS, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_email_capability import DESTINATION, PASSWORD, REF, RULE, _Turns
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.capabilities.email.descriptor import EmailConfig
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
from agentogami.contracts import SpecRef
from agentogami.hosts import email_relay
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.email import EmailHost
from agentogami.hosts.email_platform import PlatformMail
from agentogami.hosts.email_relay import RelaySend
from agentogami.hosts.golive_reads import LiveAnswer
from agentogami.hosts.golive_spool import ServeState, atomic_write, utc_now
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.fakes.smtp import FakeSmtp

pytestmark = pytest.mark.postgres

WID, OTHER_WID = "ws_" + "a" * 12, "ws_" + "b" * 12
CALL = {"to": "ana@client.example", "subject": "Your order", "body": "Your cake is ready for pickup at 4."}
AGENT_EMAIL = {"account": REF, "allowed_recipients": ["ana@client.example", "bob@client.example"]}


def _root(tmp_path):
    root = credential_root(tmp_path)

    def spec(raw):
        raw.update(profile="act", audience="customer", tools={"modules": []}, capabilities={"email": AGENT_EMAIL})
        raw["policy"] = {"approvals": {CONNECTOR_WRITE_RULE: RULE}}
    edit_yaml(root / "agent.yaml", spec)

    def deploy(raw):
        alice, bob = raw["identity"]["tokens"][:2]
        alice.update(scopes=[*alice["scopes"], "connectors.write"])
        bob.update(client_staff=True, roles=["supervisor"])
    edit_yaml(root / "deploy/dev.yaml", deploy)
    # what the Go live export writes: the platform sends; no owner, server or password is in the project
    (root / "deploy/dev.email.yaml").write_text(yaml.safe_dump({"relay": "platform"}), encoding="utf-8")
    return root


class AsgiDeployer:
    """The deployer's two relay calls (`Deployer._relay_live`), in-process: the served routes with the staff token (BOB).
    The served agent is `WID`'s; `lose_answers` drops each `outbox_done` on its way (the platform's answer lost)."""

    def __init__(self, api, *, lose_answers=False):
        self.api, self.lose_answers, self.seen = api, lose_answers, []

    async def read(self, request):
        self.seen.append(json.dumps(request.dump()))
        if request.workspace_id != WID:
            return LiveAnswer(None, 200, {"sends": []} if request.op == "outbox" else None)   # another agent, with nothing waiting
        if request.op == "outbox":
            reply = await self.api.get("/api/email-relay/outbox", headers=BOB)
        elif self.lose_answers:
            return LiveAnswer("timeout")
        else:
            reply = await self.api.post(f"/api/email-relay/outbox/{request.relay_key}", headers=BOB,
                                        json=request.relay.model_dump(mode="json"))
        self.seen.append(reply.text)
        return LiveAnswer(None, reply.status_code, reply.json() if reply.status_code == 200 else None)


class _Live(_Turns):
    def platform(self, tmp, *, lose_answers=False, owners=None, config=None):
        """The platform's relay: its EmailHost reads the owner's card from the vault (here the same host's), and a live state
        for `WID` (and `OTHER_WID`) as the deployer writes it."""
        credentials = self.app.state.credentials
        host = EmailHost(credentials, authority=self.kernel.composer._authority, client_id=self.settings.client_id,
                         spec_owner=lambda name: None, open_session=self.server.open_session)
        spool = tmp / "spool"
        (spool / "state").mkdir(parents=True, exist_ok=True)
        for wid in (WID, OTHER_WID):
            state = ServeState(workspace_id=wid, request_id="gl-" + "0" * 32, kind="serve", status="live", updated_at=utc_now(),
                               spec_ref=SpecRef(client_id=self.settings.client_id, name=wid, version="v1",
                                                spec_hash="1" * 64))
            atomic_write(spool / "state" / f"{wid}.json", json.dumps(state.dump()))
        owners = owners or {WID: (self.settings.client_id, "t1", "u1")}
        checked = config or EmailConfig.model_validate(AGENT_EMAIL)

        async def config_of(state):
            return checked
        self.deployer = AsgiDeployer(self.api, lose_answers=lose_answers)
        self.mail = PlatformMail(root=spool, reader=self.deployer, email=host, client_id=self.settings.client_id,
                                 owner_of=owners.get, config_of=config_of, ledger=tmp / "ledger")
        return self.mail

    async def approved_send(self, key, *, platform=True, passes=200):
        """One turn whose card BOB approves; its resume waits on the outbox while the platform passes (or never does)."""
        run_id = await self.turn(key)
        [card] = await self.cards(run_id)
        assert (await self.approve(card)).status_code == 200
        resumed = asyncio.create_task(self.resume(key + "-approved"))
        handled = 0
        while platform and not resumed.done() and passes:
            handled += await self.mail.pass_once()
            passes -= 1
            await asyncio.sleep(0.02)
        await resumed
        return run_id, handled


def _run(api_db, tmp_path_factory, replies, scenario, *, mode="ok"):
    tmp_path = tmp_path_factory.mktemp("email-live")
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    server = FakeSmtp(mode=mode, password=PASSWORD)
    model = CensusTransport("anthropic", replies)
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})

    async def run():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                assert kernel._email.relay is not None, "the Go live agent's email goes to its outbox"
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://live.test") as api:
                    # the client's mail account card, in the vault of its owner (t1, u1): on the platform, never on the agent
                    stored = await api.put(f"/api/credentials/{REF}", headers=ALICE, json={
                        "value": PASSWORD, "kind": "smtp", "expected_revision": None, "destination": DESTINATION})
                    assert stored.status_code == 204, stored.text
                    t = _Live(api, kernel, host, settings)
                    t.app, t.server = app, server
                    await scenario(t, server, model, tmp_path)
    on_the_host(root, run())


def _files_text(folder):
    return "".join(path.read_text(encoding="utf-8", errors="replace") for path in folder.rglob("*") if path.is_file())


def test_a_live_agents_approved_email_is_sent_once_by_the_platform_and_its_answer_is_the_tool_result(
        api_db, tmp_path_factory, caplog):
    caplog.set_level(logging.DEBUG)
    replies = [ToolCall("send_email", CALL), Text("Sent.")]

    async def scenario(t, server, model, tmp):
        mail = t.platform(tmp)
        run_id = await t.turn("first")
        assert await mail.pass_once() == 0 and not server.sessions, "an unapproved email is never in the outbox"
        [card] = await t.cards(run_id)
        assert card["tool"] == "send_email" and CALL["body"] in card["description"], card
        assert (await t.approve(card)).status_code == 200
        resumed = asyncio.create_task(t.resume("first-approved"))
        handled = 0
        for _ in range(200):
            handled += await mail.pass_once()
            if resumed.done():
                break
            await asyncio.sleep(0.02)
        await resumed
        assert handled == 1, t.deployer.seen[-6:]
        [message] = server.delivered
        assert (message["From"], message["To"], message["Subject"]) == ("orders@bakery.example", CALL["to"], CALL["subject"])
        assert message.get_content().strip() == CALL["body"]
        [op] = await t.ops()
        assert op["status"] == "succeeded", op
        assert await t.run_status(run_id) == "completed"
        assert '\\"sent\\":true' in model.requests[-1].body.decode(), "the platform's answer is the tool's result"
        assert await mail.pass_once() == 0 and len(server.delivered) == 1, "an answered send leaves the outbox"
        [entry] = list((tmp / "ledger" / WID).glob("*.json"))
        assert json.loads(entry.read_text())["answer"]["outcome"] == "sent"
        # the password: in no spool message, ledger file, event, operation, approval, message row, model request or log
        assert PASSWORD not in "".join(t.deployer.seen)
        assert PASSWORD not in _files_text(tmp / "ledger")
        assert CALL["body"] not in _files_text(tmp / "ledger"), "the ledger keeps the outcome, not the customer's text"
        assert await t.leaks(PASSWORD) == []
        assert not any(PASSWORD in request.body.decode() for request in model.requests)
        ours = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("agentogami"))
        assert "platform email for" in ours, "the platform's send is recorded in its log"
        assert PASSWORD not in caplog.text and CALL["body"] not in ours, "no log line holds the password or the email's text"
    _run(api_db, tmp_path_factory, replies, scenario)


def test_a_platform_that_never_answers_leaves_the_email_unknown_and_stops_the_run(api_db, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(email_relay, "RELAY_WAIT_S", 0.5)
    replies = [ToolCall("send_email", CALL), Text("Done.")]

    async def scenario(t, server, model, tmp):
        mail = t.platform(tmp)
        run_id, _ = await t.approved_send("unreachable", platform=False)
        assert not server.sessions and not server.delivered
        assert [row["status"] for row in await t.ops()] == ["unknown"], "no answer is an unknown outcome, never a failure"
        assert await t.run_status(run_id) == "needs_reconciliation"
        assert t.kernel._email.relay.outbox() == (), "the send was withdrawn: it is never handed out later"
        assert await mail.pass_once() == 0 and not server.delivered, "a platform that comes back sends nothing"
    _run(api_db, tmp_path_factory, replies, scenario)


def test_an_answer_lost_after_the_platform_sent_is_unknown_and_a_replay_never_sends_twice(api_db, tmp_path_factory,
                                                                                          monkeypatch):
    monkeypatch.setattr(email_relay, "RELAY_WAIT_S", 1.5)
    replies = [ToolCall("send_email", CALL), Text("Done.")]

    async def scenario(t, server, model, tmp):
        mail = t.platform(tmp, lose_answers=True)
        sent = []
        original = mail.handle

        async def keep(wid, config, item):
            sent.append(item)
            return await original(wid, config, item)
        mail.handle = keep
        run_id, handled = await t.approved_send("lost")
        assert handled >= 1 and len(server.delivered) == 1, "the platform sent once"
        assert [row["status"] for row in await t.ops()] == ["unknown"], "its answer never came: unknown"
        assert await t.run_status(run_id) == "needs_reconciliation"
        # every later look at the same send (a pass that read it twice, a replayed spool request) answers from the ledger
        for _ in range(3):
            assert (await original(WID, EmailConfig.model_validate(AGENT_EMAIL), sent[0])).outcome == "sent"
        assert len(server.delivered) == 1 and len(server.sessions) == 1, "a replayed key never sends twice"
    _run(api_db, tmp_path_factory, replies, scenario)


def _send(**over):
    return RelaySend.model_validate({"key": "e" * 32, "run_id": "run-live-1", **CALL, **over})


@pytest.mark.parametrize("item, config, why", [
    (_send(to="boss@elsewhere.example"), None, "not on the list of recipients the client set"),
    (_send(subject="Ready\r\nBcc: everyone@elsewhere.example"), None, "one line"),
    (_send(to="ana@client.example, boss@elsewhere.example"), None, "not one plain email address"),
    (_send(to="eve@other.example"), {**AGENT_EMAIL, "allowed_recipients": ["eve@other.example"]},
     "not on the list of recipients the client set for this mail account"),
    (_send(body="x" * 30), {**AGENT_EMAIL, "max_body_chars": 10}, "longer than 10 characters"),
], ids=["off-the-agent-list", "subject-injection", "second-recipient", "off-the-card-list", "too-long"])
def test_the_platform_runs_the_same_checks_again_and_sends_nothing_they_refuse(api_db, tmp_path_factory, item, config, why):
    """The served agent's outbox is not trusted: the platform checks each send with its own copy of the serving spec and the
    card, as a send on the platform does."""
    async def scenario(t, server, model, tmp):
        checked = None if config is None else EmailConfig.model_validate(config)
        mail = t.platform(tmp, config=checked)
        answer = await mail.handle(WID, checked or EmailConfig.model_validate(AGENT_EMAIL), item)
        assert answer.outcome == "not_sent" and why in answer.message, answer
        assert not server.sessions, "a refused send opens no connection"
        assert not (tmp / "ledger" / WID).exists(), "nothing was claimed for it"
    _run(api_db, tmp_path_factory, [], scenario)


def test_the_platform_counts_max_per_run_per_workspace_and_run(api_db, tmp_path_factory):
    async def scenario(t, server, model, tmp):
        config = EmailConfig.model_validate({**AGENT_EMAIL, "max_per_run": 1})
        mail = t.platform(tmp, config=config)
        assert (await mail.handle(WID, config, _send(key="1" * 32))).outcome == "sent"
        second = await mail.handle(WID, config, _send(key="2" * 32))
        assert second.outcome == "not_sent" and "already sent 1 emails" in second.message
        assert (await mail.handle(WID, config, _send(key="3" * 32, run_id="run-live-2"))).outcome == "sent"
        assert len(server.delivered) == 2
    _run(api_db, tmp_path_factory, [], scenario)


def test_another_workspaces_agent_cannot_send_from_this_workspaces_mail_account(api_db, tmp_path_factory, caplog):
    """The attack: the agent of workspace B (another owner, who has no mail account card) puts a send in its outbox, and one
    that names this workspace and this account. Which workspace a send is for is the deployer's (the agent it called), so B's
    sends are checked against B's owner only: nothing is sent from A's card, and a send that names more is refused whole."""
    caplog.set_level(logging.INFO)

    async def scenario(t, server, model, tmp):
        owners = {WID: (t.settings.client_id, "t1", "u1"), OTHER_WID: (t.settings.client_id, "t1", "u2")}
        mail = t.platform(tmp, owners=owners)
        answer = await mail.handle(OTHER_WID, EmailConfig.model_validate(AGENT_EMAIL), _send())
        assert answer.outcome == "not_sent" and "has not entered this agent's mail account" in answer.message, answer
        assert not server.sessions, "A's mail account was never used for B's agent"

        class Forged:
            """B's outbox, with a send that names A's workspace and account."""
            def __init__(self):
                self.done = []

            async def read(self, request):
                if request.op == "outbox":
                    body = {"sends": [{**_send().model_dump(), "workspace_id": WID, "account": REF}]}
                    return LiveAnswer(None, 200, body if request.workspace_id == OTHER_WID else {"sends": []})
                self.done.append(request)
                return LiveAnswer(None, 200, {})
        forged = Forged()
        mail.reader = forged
        assert await mail.pass_once() == 0
        assert not server.sessions and forged.done == [], "a send that names more than itself is refused whole"
        assert "is not a list of sends; nothing was sent" in caplog.text, "the refusal is recorded"
    _run(api_db, tmp_path_factory, [], scenario)


def test_the_outbox_answers_only_the_deployments_staff_token(api_db, tmp_path_factory):
    """A request that did not come from the deployer (which alone holds the staff token) is refused: no token, a visitor's
    widget session, a person who is not staff, an operator. None of them sees a send or can answer one."""
    replies = [ToolCall("send_email", CALL), Text("Done.")]

    async def scenario(t, server, model, tmp):
        from agentogami.hosts.delivery_widget import SESSION_PREFIX
        run_id = await t.turn("held")
        [card] = await t.cards(run_id)
        assert (await t.approve(card)).status_code == 200
        resumed = asyncio.create_task(t.resume("held-approved"))
        for _ in range(200):
            if t.kernel._email.relay.outbox():
                break
            await asyncio.sleep(0.02)
        [waiting] = t.kernel._email.relay.outbox()
        answer = {"outcome": "sent", "message_id": "<forged@x>"}
        for who, status in (({}, 401), ({"Authorization": f"Bearer {SESSION_PREFIX}forged"}, 403), (ALICE, 403),
                            (CAROL, 403), (OPS, 403)):
            assert (await t.api.get("/api/email-relay/outbox", headers=who)).status_code == status, who
            forged = await t.api.post(f"/api/email-relay/outbox/{waiting.key}", headers=who, json=answer)
            assert forged.status_code == status, (who, forged.text)
        assert t.kernel._email.relay.outbox() == (waiting,), "no refused caller answered the send"
        # the deployer's own answer (the staff token) is the only one the agent takes
        assert (await t.api.post(f"/api/email-relay/outbox/{waiting.key}", headers=BOB,
                                 json={"outcome": "not_sent", "message": "The platform did not send it."})).status_code == 200
        await resumed
        assert [row["status"] for row in await t.ops()] == ["failed"]
        assert not server.sessions
    _run(api_db, tmp_path_factory, replies, scenario)


def test_a_staff_rule_on_the_recipient_approves_a_live_email_and_the_platform_sends_it(api_db, tmp_path_factory):
    """on a Go live agent: BOB (client staff) makes a rule from a real card, on `to`, with its daily count, through the
    staff's own function the served route calls; the next email to that recipient is approved by the rule (no card) and the
    platform sends it once; another recipient still gets the card."""
    other = {**CALL, "to": "bob@client.example"}
    replies = [ToolCall("send_email", CALL),                      # the first conversation waits on its card
               ToolCall("send_email", CALL), Text("Sent."),        # the second: approved by the rule, sent by the platform
               ToolCall("send_email", other)]                      # the third: another recipient, its own card

    async def scenario(t, server, model, tmp):
        from starlette.requests import Request
        from agentogami.kernel.policy import by_rule
        from agentogami.kernel.policy.approval_rules import RuleDraft
        mail = t.platform(tmp)
        first = await t.turn("first")
        [card] = await t.cards(first)
        authenticator = await authenticator_for(t.kernel)
        request = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"",
                           "headers": [(b"authorization", BOB["Authorization"].encode())]})
        staff = authenticator.authenticate(request)
        await by_rule.add(t.kernel.host.units, authenticator, staff, from_approval=card["approval_id"],
                          draft=RuleDraft.model_validate({"conditions": [{"arg": "to", "op": "equals", "value": CALL["to"]}],
                                                          "max_per_day": 3}),
                          set_by="staff-bob", now=t.kernel.clock)
        resumed = asyncio.create_task(t.turn("by-rule", session="mail-2"))
        while not resumed.done():
            await mail.pass_once()
            await asyncio.sleep(0.02)
        ruled = await resumed
        assert await t.cards(ruled) == [], "the rule approved it: no card"
        assert [m["To"] for m in server.delivered] == [CALL["to"]], "the platform sent it once"
        assert await t.run_status(ruled) == "completed"
        third = await t.turn("other", session="mail-3")
        assert [c["tool"] for c in await t.cards(third)] == ["send_email"], "another recipient still waits for a person"
        assert len(server.delivered) == 1
    _run(api_db, tmp_path_factory, replies, scenario)
