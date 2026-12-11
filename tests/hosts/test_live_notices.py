"""The client's staff are told by email when a live agent waits for them (hosts/live_notices.py, sent by the platform's
relay, hosts/email_platform.py). Nothing is really sent: the fake SMTP server of the email tests.

- `test_a_notice_waits_for_news_and_is_rate_limited_per_agent_and_per_day` (no database)
- `test_the_notice_names_the_agent_and_the_inbox_and_nothing_else`
- `test_staff_switch_notices_on_and_one_notice_goes_when_a_card_starts_waiting_with_no_customer_data` (Postgres)
- `test_notices_are_set_only_by_the_owning_staff_and_only_to_an_address_the_card_allows` (Postgres)
- `test_a_failed_notice_is_recorded_and_blocks_nothing` (Postgres)
"""
import json
from types import SimpleNamespace

import pytest

from test_api import ALICE, api_db, bearer, no_network, on_the_host, token_entry, token_values, token_variable  # noqa: F401
from test_email_capability import DESTINATION, PASSWORD, REF
from test_sealed_credentials import KEY, KEY_REF, credential_root
from test_studio_conversations import OTHER, OTHER_TOKEN, STAFF, STAFF_TOKEN, studio, workspace
from wiring_harness import edit_yaml, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SpecRef
from agentogami.hosts import live_notices
from agentogami.hosts.email import EmailHost
from agentogami.hosts.email_platform import PlatformMail
from agentogami.hosts.golive_reads import LiveAnswer
from agentogami.hosts.golive_spool import ServeState, atomic_write, utc_now
from agentogami.hosts.live_notices import NOTICES, Notices, notice_text
from agentogami.testing.fakes.smtp import FakeSmtp

QUESTION = "MARKER-VISITOR-7731: please cancel my order, my card ends 4242"
ARGUMENT = "MARKER-ARGUMENT-5150"
TEAM = "team@client.example"


def card(approval_id):
    return {"kind": "write", "approval_id": approval_id, "run_id": "run-live-9", "conversation": "cv_" + "a" * 32,
            "channel": "widget", "question": QUESTION, "tool": "cancel_order",
            "description": f"Cancel one order in the shop, with note = {ARGUMENT}.", "args": {"note": ARGUMENT},
            "resource_key": "custom:cancel_order", "digest": "ab" * 32, "revision": 0, "expires_at": "2026-11-21T20:00:00+00:00"}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_a_notice_waits_for_news_and_is_rate_limited_per_agent_and_per_day(tmp_path):
    clock = Clock()
    notices = Notices(tmp_path, clock=clock)
    wid = "ws_" + "a" * 12
    assert notices.should_send(wid, {"c1"}) is True, "a card that starts waiting is news"
    assert notices.should_send(wid, {"c1"}) is False, "the same card is not news twice"
    clock.now += 60
    assert notices.should_send(wid, {"c1", "c2"}) is False, "a new card inside the window waits for it to end"
    clock.now += live_notices.EVERY_S
    assert notices.should_send(wid, {"c1", "c2"}) is True, "after the window, the news that came meanwhile goes in one notice"
    clock.now += live_notices.EVERY_S
    assert notices.should_send(wid, {"c3"}) is True
    clock.now += live_notices.EVERY_S
    notices.should_send(wid, {"c4"})
    assert notices.should_send(wid, set()) is False, "nothing waits: no notice"
    clock.now += live_notices.EVERY_S
    assert notices.should_send(wid, set()) is False
    sent = 0
    for index in range(30):
        clock.now += live_notices.EVERY_S
        sent += notices.should_send(wid, {f"d{index}"})
    record = json.loads((tmp_path / f"{wid}.record.json").read_text())
    assert len([at for at in record["sent"] if clock.now - at < 24 * 3600]) == live_notices.PER_DAY, "the daily cap holds"
    assert QUESTION not in json.dumps(record), "the record holds ids and times only"


def test_the_notice_names_the_agent_and_the_inbox_and_nothing_else():
    subject, body = notice_text("Bakery helper", 2, "https://studio.example/")
    assert subject == "Bakery helper is waiting for your team"
    assert "Bakery helper has 2 requests waiting" in body and "https://studio.example/inbox" in body
    subject, body = notice_text("Evil\r\nBcc: x@y.example", 1, None)
    assert "\r" not in subject and "\n" not in subject and "the Inbox in Studio" in body


def _root(tmp_path):
    root = credential_root(tmp_path)

    def staff(deploy):
        deploy["identity"]["tokens"].extend([
            {**token_entry("staff", "t1", "staff1", "text.read", "credentials.write"), "client_staff": True},
            {**token_entry("staffb", "t1", "staff_b", "text.read", "credentials.write"), "client_staff": True}])
    edit_yaml(root / "deploy" / "dev.yaml", staff)
    return root, {token_variable("staff"): STAFF_TOKEN, token_variable("staffb"): OTHER_TOKEN, variable_for(KEY_REF): KEY}


class Desk:
    """The deployer's answer to the platform's desk read: the cards `waiting` (with the visitor's words and the action), and
    `day_limit`, the served agent's own stop at its day limit (hosts/day_limit.py), when it has one today."""

    def __init__(self):
        self.waiting, self.asked, self.day_limit = [], [], None

    async def read(self, request):
        self.asked.append(request.op)
        if request.op == "desk":
            body = {"approvals": [card(item) for item in self.waiting]}
            if self.day_limit is not None:
                body["day_limit"] = self.day_limit
            return LiveAnswer(None, 200, body)
        return LiveAnswer(None, 200, {"sends": []})


def _run(api_db, tmp_path, scenario, *, mode="ok"):
    root, extra = _root(tmp_path)
    server = FakeSmtp(mode=mode, password=PASSWORD)

    async def run():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid = await workspace(s)
            stored = await s.client.put(f"/api/credentials/{REF}", headers=STAFF, json={
                "value": PASSWORD, "kind": "smtp", "expected_revision": None,
                "destination": {**DESTINATION, "allowed_recipients": [TEAM, "@client.example"]}})
            assert stored.status_code == 204, stored.text
            spool = tmp_path / "spool"
            (spool / "state").mkdir(parents=True)
            state = ServeState(workspace_id=wid, request_id="gl-" + "0" * 32, kind="serve", status="live", updated_at=utc_now(),
                               spec_ref=SpecRef(client_id=s.host.settings.client_id, name=wid, version="v1", spec_hash="1" * 64))
            atomic_write(spool / "state" / f"{wid}.json", json.dumps(state.dump()))
            clock = Clock()
            notices = Notices(s.products.root / NOTICES, clock=clock)
            host = EmailHost(s.app.state.credentials, authority=s.kernel.composer._authority, client_id=s.host.settings.client_id,
                             spec_owner=lambda name: None, open_session=server.open_session)
            desk = Desk()

            async def no_email(state):
                return None
            mail = PlatformMail(root=spool, reader=desk, email=host, client_id=s.host.settings.client_id,
                                owner_of={wid: (s.host.settings.client_id, "t1", "staff1")}.get, config_of=no_email,
                                ledger=tmp_path / "ledger", notices=notices, name_of=lambda _: "Bakery helper",
                                origin="https://studio.example")
            await scenario(SimpleNamespace(s=s, wid=wid, mail=mail, desk=desk, clock=clock, notices=notices), server)
    on_the_host(root, run())


@pytest.mark.postgres
def test_staff_switch_notices_on_and_one_notice_goes_when_a_card_starts_waiting_with_no_customer_data(api_db, tmp_path, caplog):
    async def scenario(t, server):
        url = f"/api/workspaces/{t.wid}/live-notices"
        read = await t.s.client.get(url, headers=STAFF)
        assert read.status_code == 200 and read.json()["on"] is False, "off by default"
        assert {"ref": REF, "allowed_recipients": [TEAM, "@client.example"]} in read.json()["accounts"]
        t.desk.waiting = ["c1"]
        await t.mail.pass_once()
        assert t.desk.asked == [] and not server.sessions, "notices off: the desk is not even read"
        on = await t.s.client.put(url, headers=STAFF, json={"on": True, "account": REF, "address": TEAM})
        assert on.status_code == 200, on.text
        t.clock.now += live_notices.CHECK_S
        await t.mail.pass_once()
        [message] = server.delivered
        assert (message["To"], message["From"]) == (TEAM, DESTINATION["sender"])
        assert message["Subject"] == "Bakery helper is waiting for your team"
        text = message.get_content()
        assert "https://studio.example/inbox" in text and "1 request waiting" in text
        for secret in (QUESTION, ARGUMENT, "cancel", "4242", "cv_"):
            assert secret not in text and secret not in message["Subject"], secret
        await t.mail.pass_once()
        t.clock.now += live_notices.CHECK_S
        await t.mail.pass_once()
        assert len(server.delivered) == 1, "the same waiting card is told once"
        record = json.loads((t.s.products.root / NOTICES / f"{t.wid}.record.json").read_text())
        assert record["last"]["outcome"] == "sent", "the notice is recorded"
        assert QUESTION not in json.dumps(record) and PASSWORD not in caplog.text
        off = await t.s.client.put(url, headers=STAFF, json={"on": False})
        assert off.status_code == 200
        t.desk.waiting = ["c1", "c2"]
        t.clock.now += live_notices.EVERY_S
        await t.mail.pass_once()
        assert len(server.delivered) == 1, "switched off: no notice"
    _run(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_notices_are_set_only_by_the_owning_staff_and_only_to_an_address_the_card_allows(api_db, tmp_path):
    async def scenario(t, server):
        url = f"/api/workspaces/{t.wid}/live-notices"
        good = {"on": True, "account": REF, "address": TEAM}
        mine = await workspace(t.s, ALICE)              # ALICE owns this one and is not staff
        seen = {
            "other_staff": await t.s.client.put(url, headers=OTHER, json=good),
            "unknown": await t.s.client.put("/api/workspaces/ws_000000000000/live-notices", headers=OTHER, json=good),
            "other_staff_read": await t.s.client.get(url, headers=OTHER),
            "owner_not_staff": await t.s.client.put(f"/api/workspaces/{mine}/live-notices", headers=ALICE, json=good),
            "anonymous": await t.s.client.put(url, json=good),
            "off_the_card": await t.s.client.put(url, headers=STAFF, json={**good, "address": "boss@elsewhere.example"}),
            "no_card": await t.s.client.put(url, headers=STAFF, json={**good, "account": "not_a_card"}),
            "injection": await t.s.client.put(url, headers=STAFF, json={**good, "address": f"{TEAM}\r\nBcc: x@elsewhere.example"}),
            "list": await t.s.client.put(url, headers=STAFF, json={**good, "address": f"{TEAM}, x@elsewhere.example"}),
            "half": await t.s.client.put(url, headers=STAFF, json={"on": True, "address": TEAM}),
            "extra": await t.s.client.put(url, headers=STAFF, json={**good, "body": "anything"}),
        }
        assert seen["other_staff"].status_code == 404 and seen["other_staff"].content == seen["unknown"].content, \
            "another owner's staff meet the same 404 as a workspace that does not exist"
        assert seen["other_staff_read"].status_code == 404
        # An owner who is not staff sets their own agent's notices, but only from a mail account card of their own: the
        # staff member's card is no card of theirs
        assert seen["owner_not_staff"].status_code == 422 and seen["owner_not_staff"].json()["code"] == "no_account"
        assert seen["anonymous"].status_code == 401
        assert seen["off_the_card"].status_code == 422 and seen["off_the_card"].json()["code"] == "not_allowed"
        assert seen["no_card"].status_code == 422 and seen["no_card"].json()["code"] == "no_account"
        for name in ("injection", "list", "extra"):
            assert seen[name].status_code == 422, (name, seen[name].text)
        assert seen["half"].status_code == 422 and seen["half"].json()["code"] == "incomplete"
        assert (await t.s.client.get(url, headers=STAFF)).json()["on"] is False, "no refused request switched it on"
        t.desk.waiting = ["c1"]
        t.clock.now += live_notices.CHECK_S
        await t.mail.pass_once()
        assert not server.sessions
    _run(api_db, tmp_path, scenario)


@pytest.mark.postgres
def test_a_failed_notice_is_recorded_and_blocks_nothing(api_db, tmp_path):
    async def scenario(t, server):
        url = f"/api/workspaces/{t.wid}/live-notices"
        assert (await t.s.client.put(url, headers=STAFF, json={"on": True, "account": REF, "address": TEAM})).status_code == 200
        t.desk.waiting = ["c1"]
        t.clock.now += live_notices.CHECK_S
        assert await t.mail.pass_once() == 0, "the pass goes on after a failed notice"
        record = json.loads((t.s.products.root / NOTICES / f"{t.wid}.record.json").read_text())
        assert record["last"]["outcome"] == "not_sent"
        t.clock.now += live_notices.CHECK_S
        await t.mail.pass_once()
        assert len(server.sessions) == 1, "a failed notice is not retried before its window ends"
    _run(api_db, tmp_path, scenario, mode="refuse_message")


def test_a_first_go_live_switches_notices_on_to_the_one_address_the_owner_named_and_nothing_else_changes(tmp_path):
    """Notices are on by default for an agent going live the first time, when the owner's mail account cards
    name one address unambiguously; an agent that was live before keeps its setting (off when never set), and a setting staff
    wrote is never replaced."""
    notices = Notices(tmp_path)
    one = [{"ref": "team-mail", "allowed_recipients": ["Team@Client.example"]}]
    assert live_notices.first_default(notices, "ws_new", one, served_before=False) is True
    setting, stored = notices.setting("ws_new")
    assert setting.complete() and (setting.account, setting.address) == ("team-mail", "team@client.example")
    assert stored["set_by"] == live_notices.DEFAULT_SET_BY
    assert live_notices.first_default(notices, "ws_old", one, served_before=True) is False, "a live agent is not changed silently"
    assert notices.setting("ws_old")[0].on is False
    notices.put_setting("ws_chosen", live_notices.NoticeSetting(on=False), by="staff-1")
    assert live_notices.first_default(notices, "ws_chosen", one, served_before=False) is False, "the staff's own choice stays"
    assert notices.setting("ws_chosen")[1]["set_by"] == "staff-1"
    for unclear in ([], [{"ref": "a", "allowed_recipients": ["@client.example"]}],
                    [{"ref": "a", "allowed_recipients": ["x@client.example", "y@client.example"]}],
                    [*one, {"ref": "b", "allowed_recipients": ["y@client.example"]}]):
        assert live_notices.first_default(notices, "ws_unclear", unclear, served_before=False) is False, unclear
        assert notices.setting("ws_unclear")[0].on is False, "no address is guessed"


STOPPED = {"amount": "5.00", "currency": "USD", "display": "USD 5.00", "stopped_at": "2026-12-10T14:05:09+00:00",
           "until": "2026-12-11T00:00:00+00:00"}


@pytest.mark.postgres
def test_one_email_tells_the_owner_the_agent_stopped_at_its_day_limit_and_only_with_notices_on(api_db, tmp_path):
    """The served desk's `day_limit` (the engine's records only: a model has no path to it) is told once per agent and UTC day,
    from the owner's own mail account card, with the Studio's words and the agent's page; nothing when notices are off or the card
    is gone; a malformed one is no notice."""
    async def scenario(t, server):
        url = f"/api/workspaces/{t.wid}/live-notices"
        t.desk.day_limit = STOPPED
        await t.mail.pass_once()
        assert not server.sessions, "notices off: nothing is sent"
        assert (await t.s.client.put(url, headers=STAFF, json={"on": True, "account": REF, "address": TEAM})).status_code == 200
        t.clock.now += live_notices.CHECK_S
        await t.mail.pass_once()
        [message] = server.delivered
        assert (message["To"], message["From"]) == (TEAM, DESTINATION["sender"])
        assert message["Subject"] == "Bakery helper has stopped answering for today"
        text = message.get_content()
        assert ("Bakery helper reached its daily spending limit of USD 5.00 at 14:05 UTC and has stopped answering until 00:00 UTC. "
                "To raise the limit, tell the designer the amount; the new limit applies as soon as the new version is live.") in text
        assert f"https://studio.example/workspaces/{t.wid}/agent/" in text
        for secret in (QUESTION, ARGUMENT, "cv_", "run-"):
            assert secret not in text, secret
        for _ in range(3):   # the second stop of the day, a later pass, the window over: the same stop is told once
            t.clock.now += live_notices.EVERY_S
            await t.mail.pass_once()
        assert len(server.delivered) == 1, "one email for the day's stop"
        t.desk.day_limit = {**STOPPED, "stopped_at": "2026-12-11T09:30:00+00:00", "until": "2026-12-12T00:00:00+00:00"}
        t.clock.now += live_notices.EVERY_S
        await t.mail.pass_once()
        assert len(server.delivered) == 2 and "at 09:30 UTC" in server.delivered[1].get_content(), "the next day's stop is told"
        t.desk.day_limit = {**STOPPED, "amount": 5, "stopped_at": "2026-12-12T08:00:00+00:00"}
        t.clock.now += live_notices.EVERY_S
        await t.mail.pass_once()
        assert len(server.delivered) == 2, "a desk that is not the notice's shape tells nothing"
        assert (await t.s.client.put(url, headers=STAFF, json={"on": False})).status_code == 200
        t.desk.day_limit = {**STOPPED, "stopped_at": "2026-12-13T08:00:00+00:00"}
        t.clock.now += live_notices.EVERY_S
        await t.mail.pass_once()
        assert len(server.delivered) == 2, "switched off: no email"
        # On, but from a mail account card the owner no longer has (removed after notices were switched on)
        t.notices.put_setting(t.wid, live_notices.NoticeSetting(on=True, account="removed_card", address=TEAM), by="staff1")
        t.clock.now += live_notices.EVERY_S
        await t.mail.pass_once()
        assert len(server.delivered) == 2, "no mail account card connected: nothing is sent"
    _run(api_db, tmp_path, scenario)
