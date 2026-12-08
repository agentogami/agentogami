"""A Go live agent's email outbox is read and answered through the Go live spool, as the live Inbox's cards are
(a real `Deployer.serve_reads` on the spool files, the platform's real `PlatformMail.ask` through `LiveReader`; the served
agent is a stub of its two relay routes, `test_email_live.py` runs the real ones).

- `test_the_platform_reads_the_outbox_and_answers_one_send_through_the_deployer_with_the_staff_token_only`
- `test_an_agent_served_before_the_relay_and_a_bad_answer_are_named_and_reach_nothing`
- `test_the_platform_polls_only_its_own_clients_live_agents_that_email`
"""
from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import ValidationError

from agentogami.hosts import golive_reads
from agentogami.hosts.email_platform import PlatformMail
from agentogami.hosts.email_relay import RelayAnswer
from agentogami.hosts.golive_reads import LiveReader
from agentogami.hosts.golive_spool import ReadRequest, read_request_id, utc_now
from tests.hosts.test_golive_reads import CLIENT, TOKEN, Served, deployer_for, go_live
from tests.hosts.test_golive_deployer import WID, WID2
from tests.hosts.test_studio_conversations import DeployerThread

KEY = "c0ffee" + "0" * 26
SEND = {"key": KEY, "run_id": "run-live-1", "to": "ana@client.example", "subject": "Your order",
        "body": "MARKER-CUSTOMER-TEXT-4471: your cake is ready."}


class Outbox(Served):
    """The served agent's relay routes: the outbox holds `sends`; an answer is kept and answered `answer_status`."""

    def __init__(self, sends=(SEND,), *, outbox_status=200, answer_status=200):
        super().__init__()
        self.sends, self.outbox_status, self.answer_status, self.bodies = list(sends), outbox_status, answer_status, []

    def __call__(self, method, url, headers=None, body=None, timeout=10, **_):
        self.calls.append((method, url, dict(headers or {}), timeout))
        if method == "GET" and url.endswith("/api/email-relay/outbox"):
            return (self.outbox_status, {"sends": self.sends}) if self.outbox_status == 200 else (self.outbox_status, None)
        if method == "POST" and "/api/email-relay/outbox/" in url:
            self.bodies.append(body)
            return (200, {"key": url.rsplit("/", 1)[1], "outcome": body["outcome"]}) if self.answer_status == 200 \
                else (self.answer_status, None)
        return 404, None


def mail_for(deployer, config=object()):
    async def config_of(state):
        return config
    return PlatformMail(root=deployer.config.spool, reader=LiveReader(deployer.config.spool), email=None, client_id=CLIENT,
                        owner_of=lambda wid: None, config_of=config_of, ledger=deployer.config.spool / "ledger")


def test_the_platform_reads_the_outbox_and_answers_one_send_through_the_deployer_with_the_staff_token_only(tmp_path):
    served = Outbox()
    deployer, _, lines = deployer_for(tmp_path, served)
    go_live(deployer, client=CLIENT)
    deployer.heartbeat()
    mail = mail_for(deployer)
    worker = DeployerThread(deployer)
    worker.start()
    try:
        async def scenario():
            outbox = await mail.ask(WID, "outbox")
            done = await mail.ask(WID, "outbox_done", relay_key=KEY, relay=RelayAnswer(outcome="sent", message_id="<m1@x>"))
            return outbox, done
        outbox, done = asyncio.run(scenario())
    finally:
        worker.stop.set()
        worker.join()
    assert (outbox.reason, outbox.status, outbox.body) == (None, 200, {"sends": [SEND]})
    assert (done.reason, done.status) == (None, 200)
    get, post = served.calls
    assert (get[0], get[1]) == ("GET", "http://127.0.0.1:18470/api/email-relay/outbox")
    assert (post[0], post[1]) == ("POST", f"http://127.0.0.1:18470/api/email-relay/outbox/{KEY}")
    assert get[2] == post[2] == {"Authorization": "Bearer " + TOKEN}, "the staff token goes only in the header, to this agent"
    assert served.bodies == [{"outcome": "sent", "message_id": "<m1@x>", "message": None}]
    assert not any("MARKER-CUSTOMER-TEXT" in line for line in lines), "the deployer logs no email text"
    deployer.serve_reads()     # the next pass sweeps what the platform said it read
    left = [path.name for path in (deployer.config.spool / "state").glob("cv-*.json")]
    assert left == [], "every result was deleted once the platform read it"


def test_an_agent_served_before_the_relay_and_a_bad_answer_are_named_and_reach_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(golive_reads, "READ_WAIT_S", 2.0)
    served = Outbox(outbox_status=404, answer_status=404)
    deployer, _, _ = deployer_for(tmp_path, served)
    go_live(deployer, client=CLIENT)
    deployer.heartbeat()
    mail = mail_for(deployer)
    worker = DeployerThread(deployer)
    worker.start()
    try:
        async def scenario():
            return (await mail.ask(WID, "outbox"),
                    await mail.ask(WID, "outbox_done", relay_key=KEY, relay=RelayAnswer(outcome="unknown")))
        old, gone = asyncio.run(scenario())
    finally:
        worker.stop.set()
        worker.join()
    assert old.reason == "not_supported", "a build served before  has no outbox: said, never a 500"
    assert (gone.reason, gone.status) == (None, 404), "an answer for a send nobody waits on changes nothing"
    # a request that names a send or an answer on any other operation, or half an answer, is refused before it is written
    for fields in ({"op": "outbox", "relay_key": KEY}, {"op": "desk", "relay": RelayAnswer(outcome="sent")},
                   {"op": "outbox_done", "relay_key": KEY}, {"op": "outbox_done", "relay": RelayAnswer(outcome="sent")}):
        with pytest.raises(ValidationError):
            ReadRequest(request_id=read_request_id(), client_id=CLIENT, workspace_id=WID, requested_at=utc_now(), **fields)
    with pytest.raises(ValidationError):
        RelayAnswer(outcome="sent", message="line one\nBcc: everyone@elsewhere.example")


def test_the_platform_polls_only_its_own_clients_live_agents_that_email(tmp_path):
    served = Outbox(sends=())
    deployer, _, _ = deployer_for(tmp_path, served)
    go_live(deployer, WID, client=CLIENT)
    go_live(deployer, WID2, client="another-client")
    deployer.heartbeat()
    asked = []

    async def config_of(state):
        asked.append(state.workspace_id)
        return object()
    mail = PlatformMail(root=deployer.config.spool, reader=LiveReader(deployer.config.spool), email=None, client_id=CLIENT,
                        owner_of=lambda wid: None, config_of=config_of, ledger=tmp_path / "ledger")
    assert [state.workspace_id for state in mail.live()] == [WID], "another client's live agent is never asked"
    stopped = tmp_path / "spool-stopped"
    stopped.mkdir()
    deployer2, _, _ = deployer_for(stopped, served)
    go_live(deployer2, WID, client=CLIENT, status="stopped")
    silent = PlatformMail(root=deployer2.config.spool, reader=LiveReader(deployer2.config.spool), email=None, client_id=CLIENT,
                          owner_of=lambda wid: None, config_of=config_of, ledger=tmp_path / "ledger2")
    assert silent.live() == [], "a stopped agent is not polled"

    async def never(state):
        return None
    quiet = PlatformMail(root=deployer.config.spool, reader=LiveReader(deployer.config.spool), email=None, client_id=CLIENT,
                         owner_of=lambda wid: None, config_of=never, ledger=tmp_path / "ledger3")
    assert asyncio.run(quiet.pass_once()) == 0
    assert not list((deployer.config.spool / "requests").glob("cv-*.json")), "an agent that does not email gets no request"
    assert json.dumps(asked) == "[]"


def test_the_platform_takes_the_email_config_from_its_own_snapshot_of_the_serving_version(tmp_path):
    """Which agents email and under which rules is the platform's copy of the version the deployer serves (the snapshot of
    its SpecRef), never what the agent says; a version the platform cannot read, or one without email, is not polled."""
    from types import SimpleNamespace
    from agentogami.capabilities.email.descriptor import EmailConfig
    from agentogami.contracts import SpecRef
    from agentogami.hosts.email_platform import platform_mail_for
    from agentogami.hosts.golive_spool import ServeState

    class Composer:
        def __init__(self):
            self.asked = []

        async def _snapshot(self, ref):
            self.asked.append(ref.spec_hash)
            if ref.spec_hash == "1" * 64:
                return SimpleNamespace(capabilities={"email": {"account": "bakery_mail",
                                                               "allowed_recipients": ["@client.example"]}})
            if ref.spec_hash == "2" * 64:
                return SimpleNamespace(capabilities={"web": {}})
            raise LookupError("not a version of this platform")
    products = SimpleNamespace(root=tmp_path / "products")
    assert platform_mail_for(email=None, products=products, composer=Composer(), client_id=CLIENT, environ={}) is None, \
        "a server that serves no agents relays nothing"
    composer = Composer()
    mail = platform_mail_for(email=None, products=products, composer=composer, client_id=CLIENT,
                             environ={"AGENTOGAMI_GOLIVE_DIR": str(tmp_path / "spool")})

    def state(digit):
        return ServeState(workspace_id=WID, request_id="gl-" + "0" * 32, kind="serve", status="live", updated_at=utc_now(),
                          spec_ref=SpecRef(client_id=CLIENT, name=WID, version="v1", spec_hash=digit * 64))

    async def scenario():
        return [await mail.config_of(state(digit)) for digit in "1231"]
    found = asyncio.run(scenario())
    assert found[0] == EmailConfig(account="bakery_mail", allowed_recipients=("@client.example",))
    assert found[1:3] == [None, None] and found[3] is found[0]
    assert composer.asked == ["1" * 64, "2" * 64, "3" * 64], "each version is read once"
    assert mail.ledger.root == tmp_path / "products" / ".platform" / "email-relay"
