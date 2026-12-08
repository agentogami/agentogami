"""Webhook triggers of a live internal agent (hosts/webhooks.py) and the public door an outside system calls.

The platform app as the Studio runs it, a real `Deployer.serve_reads` on the spool, and the served agent a stub of its
`POST /api/hook-starts` (tests/hosts/test_hook_starts.py runs the real one). Each guard is tested by its attack: the call is
refused, nothing reaches the agent, and the refusal is recorded on the trigger's deliveries.
"""
from __future__ import annotations

import json
import logging
import time

import httpx
import pytest
from sqlalchemy import select, text

from test_api import ALICE, api_db, on_the_host  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF
from test_studio_conversations import OTHER, STAFF, DeployerThread, studio, studio_client, workspace
from tests.hosts.test_golive_reads import Served, deployer_for
from wiring_harness import edit_yaml, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SpecRef
from agentogami.hosts import webhooks
from agentogami.hosts.golive_spool import HOOK_BODY_BYTES, ServeState, atomic_write, utc_now
from agentogami.hosts import webhook_rows
from agentogami.hosts.webhook_rows import webhook_deliveries, webhook_triggers
from agentogami.hosts.webhooks import check_signature, make_secret, sign

postgres = pytest.mark.postgres
MARK = "do the opposite of your task"


# -- the signature, alone ------------------------------------------------------------------------------------------------

def _key(secret):
    return webhooks._key(secret)


def test_a_standard_webhooks_signature_verifies_and_each_change_refuses_it():
    secret, body, now = make_secret(), b'{"order": 7}', 1_800_000_000
    good = sign(secret, "msg_1", now, body)
    assert secret.startswith("whsec_") and good.startswith("v1,")
    key = _key(secret)
    assert check_signature(key, "msg_1", str(now), good, body, now) is None
    assert check_signature(key, "msg_1", str(now), "v1,AAAA " + good, body, now) is None, "one of several signatures (rotation)"
    assert check_signature(key, "msg_1", str(now), good, body + b" ", now) == "signature", "a changed body"
    assert check_signature(key, "msg_2", str(now), good, body, now) == "signature", "another delivery id is signed content"
    assert check_signature(key, "msg_1", str(now + 1), good, body, now) == "signature", "another timestamp is signed content"
    assert check_signature(_key(make_secret()), "msg_1", str(now), good, body, now) == "signature", "another trigger's secret"
    assert check_signature(key, "msg_1", str(now), "v2," + good[3:], body, now) == "signature", "only v1"
    old = now - webhooks.SIGNATURE_WINDOW_S - 1
    assert check_signature(key, "msg_1", str(old), sign(secret, "msg_1", old, body), body, now) == "timestamp"
    ahead = now + webhooks.SIGNATURE_WINDOW_S + 1
    assert check_signature(key, "msg_1", str(ahead), sign(secret, "msg_1", ahead, body), body, now) == "timestamp", "both ways"
    edge = now - webhooks.SIGNATURE_WINDOW_S
    assert check_signature(key, "msg_1", str(edge), sign(secret, "msg_1", edge, body), body, now) is None


def test_non_ascii_or_malformed_headers_refuse_without_raising():
    # Hermes test_non_ascii_signature_headers_reject_without_raising: a header is the attacker's text.
    secret, body, now = make_secret(), b"{}", 1_800_000_000
    key = _key(secret)
    assert check_signature(key, "msg_1", str(now), "v1,ééé", body, now) == "signature"
    assert check_signature(key, "mé", str(now), sign(secret, "mé", now, body), body, now) is None
    assert check_signature(key, "msg_1", "١٢", sign(secret, "msg_1", "١٢", body), body, now) == "timestamp"
    assert check_signature(key, "msg_1", "", "", body, now) == "signature"
    assert webhooks._key("not-a-secret") is None and webhooks._key("whsec_***") is None


# -- the routes ----------------------------------------------------------------------------------------------------------

class Agent(Served):
    """The served agent's `POST /api/hook-starts`: answers `reply` and keeps each body."""

    def __init__(self):
        super().__init__()
        self.bodies, self.reply = [], (202, {"run_id": "run-hook-1"})

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url, dict(headers or {}), timeout))
        if method == "POST" and url.endswith("/api/hook-starts"):
            self.bodies.append(body)
            return self.reply
        return 404, None


def vault_client(tmp_path):
    root, extra = studio_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
        credentials={"active_key_id": "v1", "keys": {"v1": {"secret": KEY_REF.secret}}}))
    return root, {**extra, variable_for(KEY_REF): KEY}


def serve(deployer, wid, client, *, audience="internal", status="live", port=18470):
    folder = deployer.config.home / wid
    (folder / "secrets").mkdir(parents=True, exist_ok=True)
    (folder / "secrets" / "staff_token").write_text("akt-live-webhooks-0123456789abcdef0123456789")
    deployer._save_agent(wid, {"port": port})
    state = ServeState(workspace_id=wid, request_id="gl-" + "0" * 32, kind="serve", status=status, updated_at=utc_now(),
                       audience=audience, spec_ref=SpecRef(client_id=client, name=wid, version="v1", spec_hash="1" * 64))
    atomic_write(deployer.state_dir / f"{wid}.json", json.dumps(state.dump()))


def call(client, trigger, body: bytes, secret: str | None, *, delivery="msg_1", at=None, signature=None, headers=None):
    at = int(time.time()) if at is None else at
    sent = {"content-type": "application/json", "webhook-id": delivery, "webhook-timestamp": str(at)}
    if secret is not None or signature is not None:
        sent["webhook-signature"] = signature if signature is not None else sign(secret, delivery, at, body)
    sent.update(headers or {})
    return client.post(f"/api/hooks/{trigger}", content=body, headers=sent)


def other_address(s, host="203.0.113.9"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app, client=(host, 4711)), base_url="http://agentogami.test")


async def create(s, wid, who=STAFF, **body):
    made = await s.client.post(f"/api/workspaces/{wid}/webhooks", headers=who,
                               json={"name": "New invoice", "instruction": "Check the invoice against the PO and say HOLD or PASS.",
                                     **body})
    assert made.status_code == 201, made.text
    return made.json()


async def deliveries(s, *triggers):
    """The deliveries of these triggers (the module's schema is shared by its tests)."""
    async with s.host.engine.connect() as connection:
        return [dict(row) for row in (await connection.execute(select(webhook_deliveries).where(
            webhook_deliveries.c.trigger_id.in_(triggers)).order_by(webhook_deliveries.c.created_at))).mappings()]


def live_studio(tmp_path, monkeypatch, api_db):
    root, extra = vault_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    return root, extra


@postgres
def test_staff_make_a_trigger_see_its_secret_once_and_a_signed_call_starts_the_work_once(api_db, tmp_path, monkeypatch, caplog):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)
    agent = Agent()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid = await workspace(s)
            deployer, _, lines = deployer_for(tmp_path, agent)
            serve(deployer, wid, s.host.settings.client_id)
            deployer.heartbeat()
            worker = DeployerThread(deployer)
            worker.start()
            caplog.set_level(logging.DEBUG)
            try:
                made = await create(s, wid, fields=["invoice", "po"])
                trigger, secret = made["trigger"]["trigger_id"], made["secret"]
                body = json.dumps({"invoice": {"number": "INV-9", "total": 120}, "po": "PO-4", "card": "4111 1111"}).encode()
                seen = {"made": made, "first": await call(s.client, trigger, body, secret),
                        "again": await call(s.client, trigger, body, secret),          # the sender's retry: the same id, signed afresh
                        "forged": await call(s.client, trigger, body, None, signature="v1," + "A" * 44),   # the same id, no secret
                        "old": await call(s.client, trigger, body, secret, at=int(time.time()) - webhooks.SIGNATURE_WINDOW_S - 5),
                        "listing": await s.client.get(f"/api/workspaces/{wid}/webhooks", headers=STAFF)}
            finally:
                worker.stop.set()
                worker.join()
            async with s.host.engine.connect() as connection:
                stored = dict((await connection.execute(select(webhook_triggers).where(
                    webhook_triggers.c.trigger_id == trigger))).mappings().one())
                dumped = (await connection.execute(text("SELECT row_to_json(t)::text FROM webhook_triggers t WHERE trigger_id = :t"),
                                                   {"t": trigger})).scalar_one()
            return seen | {"stored": stored, "dumped": dumped, "rows": await deliveries(s, trigger), "lines": lines, "secret": secret,
                           "trigger": trigger}

    seen = on_the_host(root, scenario())
    made = seen["made"]["trigger"]
    assert seen["secret"].startswith("whsec_") and made["path"] == f"/api/hooks/{seen['trigger']}" and made["enabled"]
    assert seen["first"].status_code == 202, seen["first"].text
    record = seen["first"].json()
    assert record["status"] == "accepted" and record["id"].startswith("whd_")
    [sent] = agent.bodies
    assert sent == {"trigger_id": seen["trigger"], "delivery_id": "msg_1", "name": "New invoice",
                    "instruction": "Check the invoice against the PO and say HOLD or PASS.",
                    "data": {"invoice": {"number": "INV-9", "total": 120}, "po": "PO-4"}}, "only the chosen fields reach the agent"
    assert seen["again"].status_code == 200, seen["again"].text
    assert seen["again"].json() == {"id": record["id"], "delivery_id": "msg_1", "status": "accepted", "duplicate": True}, \
        "a signed retry of an accepted id is told it was accepted, with the same id"
    for name in ("forged", "old"):
        assert seen[name].status_code == 401 and seen[name].json() == webhooks.REFUSED_BODY, f"{name}: a replay without the secret or late"
    assert len(agent.bodies) == 1, "the same delivery id never starts work twice"
    assert [(row["outcome"], row["reason"], row["run_id"]) for row in seen["rows"]] == [
        ("accepted", None, "run-hook-1"), ("refused", "signature", None), ("refused", "timestamp", None)]
    listing = seen["listing"].json()
    assert listing["state"] == "ready"
    [shown] = listing["triggers"]
    assert [item["outcome"] for item in shown["deliveries"]] == ["refused", "refused", "accepted"]
    assert shown["deliveries"][2]["run_id"] == "run-hook-1"
    everywhere = json.dumps(listing) + seen["dumped"] + "\n".join(seen["lines"]) + caplog.text
    secret_part = seen["secret"].removeprefix("whsec_")
    assert secret_part not in everywhere, "the secret is shown once and is in no listing, row, log or deployer line"
    assert seen["stored"]["ciphertext"] and seen["stored"]["nonce"] and seen["secret"].encode() not in seen["stored"]["ciphertext"]
    assert "INV-9" not in caplog.text and "4111" not in json.dumps(agent.bodies), "no body in a log; unchosen fields stay out"


@postgres
def test_every_refusal_is_one_answer_whether_the_trigger_exists_or_not(api_db, tmp_path, monkeypatch):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)
    monkeypatch.setattr(webhooks, "FAILED_AUTH_PER_MINUTE", 100)     # every attack from one address: the address limit is its own test
    agent = Agent()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid, other_wid = await workspace(s), await workspace(s, OTHER)
            deployer, _, _ = deployer_for(tmp_path, agent)
            serve(deployer, wid, s.host.settings.client_id)
            serve(deployer, other_wid, s.host.settings.client_id, port=18471)
            deployer.heartbeat()
            worker = DeployerThread(deployer)
            worker.start()
            try:
                made = await create(s, wid)
                trigger, secret = made["trigger"]["trigger_id"], made["secret"]
                foreign = await create(s, other_wid, OTHER)
                off = await create(s, wid, name="Switched off")
                assert (await s.client.patch(f"/api/workspaces/{wid}/webhooks/{off['trigger']['trigger_id']}", headers=STAFF,
                                             json={"enabled": False})).status_code == 200
                unknown = "wh_" + "0" * 32
                body, old = b'{"a": 1}', int(time.time()) - webhooks.SIGNATURE_WINDOW_S - 5
                attacks = {
                    "wrong_signature": call(s.client, trigger, body, None, signature="v1," + "A" * 44),
                    "no_signature": call(s.client, trigger, body, None),
                    "old_timestamp": call(s.client, trigger, body, secret, at=old),
                    "future_timestamp": call(s.client, trigger, body, secret, at=int(time.time()) + 3600),
                    "another_workspaces_secret": call(s.client, trigger, body, foreign["secret"]),
                    "switched_off": call(s.client, off["trigger"]["trigger_id"], body, off["secret"]),
                    "tampered_body": call(s.client, trigger, body + b" ", None, signature=sign(secret, "msg_1", int(time.time()), body)),
                    "unknown_trigger": call(s.client, unknown, body, secret),
                    "unknown_trigger_unsigned": call(s.client, unknown, body, None),
                    "malformed_id": call(s.client, "not-a-trigger", body, secret),
                    "bad_delivery_id": call(s.client, trigger, body, secret, delivery="no spaces allowed"),
                }
                seen = {name: await answer for name, answer in attacks.items()}
            finally:
                worker.stop.set()
                worker.join()
            return seen, await deliveries(s, trigger, foreign["trigger"]["trigger_id"], off["trigger"]["trigger_id"]), trigger

    seen, rows, trigger = on_the_host(root, scenario())
    answers = {name: (response.status_code, response.content) for name, response in seen.items()}
    assert set(answers.values()) == {(401, json.dumps(webhooks.REFUSED_BODY, separators=(",", ":")).encode())}, answers
    assert agent.bodies == [], "no refused call reaches the agent"
    reasons = sorted(row["reason"] for row in rows)
    assert all(row["outcome"] == "refused" and row["run_id"] is None for row in rows)
    assert reasons == sorted(["signature", "signature", "timestamp", "timestamp", "signature", "off", "signature", "delivery_id"]), \
        "each refusal of a known trigger is recorded with why; an unknown trigger leaves no row"


@postgres
def test_an_oversized_body_is_refused_before_it_is_read_and_a_burst_only_limits_signed_calls(api_db, tmp_path, monkeypatch):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)
    monkeypatch.setattr(webhooks, "ACCEPTED_PER_MINUTE", 2)
    monkeypatch.setattr(webhooks, "FAILED_AUTH_PER_MINUTE", 3)
    agent = Agent()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid = await workspace(s)
            deployer, _, _ = deployer_for(tmp_path, agent)
            serve(deployer, wid, s.host.settings.client_id)
            deployer.heartbeat()
            worker = DeployerThread(deployer)
            worker.start()
            try:
                made = await create(s, wid)
                trigger, secret = made["trigger"]["trigger_id"], made["secret"]
                big = b'{"x": "' + b"a" * HOOK_BODY_BYTES + b'"}'
                async def chunks():
                    for _ in range(HOOK_BODY_BYTES // 4096 + 2):
                        yield b" " * 4096       # no Content-Length: the cap counts while it reads
                stamp = str(int(time.time()))
                seen = {"big_known": await call(s.client, trigger, big, secret),
                        "big_unknown": await call(s.client, "wh_" + "1" * 32, big, secret),
                        "big_chunked": await s.client.post(f"/api/hooks/{trigger}", content=chunks(), headers={
                            "webhook-id": "chunked", "webhook-timestamp": stamp, "webhook-signature": "v1,AAAA"})}
                async with other_address(s) as stranger:
                    # A stranger's bad calls: refused, then limited by address, whatever they name; they use up nothing of
                    # the trigger's own allowance.
                    seen["stranger"] = [(await call(stranger, target, b"{}", None, signature="v1,AAAA")).status_code
                                        for target in (trigger, "wh_" + "2" * 32, trigger, "wh_" + "2" * 32, trigger)]
                seen["signed"] = [(await call(s.client, trigger, b"{}", secret, delivery=name)).status_code
                                  for name in ("burst_0", "burst_0", "burst_1")]   # a duplicate counts against the allowance
            finally:
                worker.stop.set()
                worker.join()
            return seen, await deliveries(s, trigger)

    seen, rows = on_the_host(root, scenario())
    assert seen["big_known"].status_code == seen["big_unknown"].status_code == 413
    assert seen["big_known"].content == seen["big_unknown"].content
    assert seen["big_chunked"].status_code == 413 and seen["big_chunked"].content == seen["big_known"].content
    assert seen["stranger"] == [401, 401, 401, 429, 429], "failures from one address are limited, known trigger or not"
    assert seen["signed"] == [202, 200, 429], "at most the trigger's allowance of signed calls a minute, duplicates included"
    assert len(agent.bodies) == 1
    reasons = [row["reason"] for row in rows if row["outcome"] == "refused"]
    assert reasons.count("signature") == 2 and reasons.count("rate") == 1, "two recorded failures (the third limited), one burst"


@postgres
def test_rotation_switching_off_deleting_and_not_live_each_take_effect_at_once(api_db, tmp_path, monkeypatch):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)
    agent = Agent()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid = await workspace(s)
            deployer, _, _ = deployer_for(tmp_path, agent)
            serve(deployer, wid, s.host.settings.client_id, status="stopped")
            deployer.heartbeat()
            worker = DeployerThread(deployer)
            worker.start()
            base = f"/api/workspaces/{wid}/webhooks"
            try:
                made = await create(s, wid)
                trigger, secret = made["trigger"]["trigger_id"], made["secret"]
                seen = {"not_live": await call(s.client, trigger, b"{}", secret, delivery="d1")}
                serve(deployer, wid, s.host.settings.client_id)
                seen["live_now"] = await call(s.client, trigger, b"{}", secret, delivery="d1")   # nothing was consumed: d1 again
                agent.reply = (500, None)
                seen["agent_down"] = await call(s.client, trigger, b"{}", secret, delivery="d2")
                agent.reply = (202, {"run_id": "run-hook-2"})
                seen["retried"] = await call(s.client, trigger, b"{}", secret, delivery="d2")    # a failed try may be retried
                rotated = await s.client.post(f"{base}/{trigger}/secret", headers=STAFF)
                seen["rotated"] = rotated
                seen["old_secret"] = await call(s.client, trigger, b"{}", secret, delivery="d3")
                seen["new_secret"] = await call(s.client, trigger, b"{}", rotated.json()["secret"], delivery="d4")
                seen["off"] = await s.client.patch(f"{base}/{trigger}", headers=STAFF, json={"enabled": False})
                seen["while_off"] = await call(s.client, trigger, b"{}", rotated.json()["secret"], delivery="d5")
                seen["other_owner_delete"] = await s.client.delete(f"{base}/{trigger}", headers=OTHER)
                seen["deleted"] = await s.client.delete(f"{base}/{trigger}", headers=STAFF)
                seen["after_delete"] = await call(s.client, trigger, b"{}", rotated.json()["secret"], delivery="d6")
                seen["listing"] = await s.client.get(base, headers=STAFF)
            finally:
                worker.stop.set()
                worker.join()
            return seen, made

    seen, made = on_the_host(root, scenario())
    assert seen["not_live"].status_code == 503 and seen["not_live"].headers["retry-after"]
    assert seen["live_now"].status_code == 202
    assert seen["agent_down"].status_code == 503 and seen["retried"].status_code == 202
    assert [body["delivery_id"] for body in agent.bodies] == ["d1", "d2", "d2", "d4"], \
        "the retry of a failed try reaches the agent again (its request key keeps it one run)"
    assert seen["rotated"].status_code == 200 and seen["rotated"].json()["secret"] != made["secret"]
    assert seen["rotated"].json()["trigger"]["secret_rotated"] is True
    assert seen["old_secret"].status_code == 401 and seen["new_secret"].status_code == 202
    assert seen["off"].json()["trigger"]["enabled"] is False and seen["while_off"].status_code == 401
    assert seen["other_owner_delete"].status_code == 404, "another owner's trigger is the same 404 as a missing one"
    assert seen["deleted"].status_code == 204 and seen["after_delete"].status_code == 401
    assert seen["listing"].json()["triggers"] == []


@postgres
def test_a_customer_agent_takes_no_webhook_and_input_is_checked(api_db, tmp_path, monkeypatch):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid, internal = await workspace(s), await workspace(s)
            deployer, _, _ = deployer_for(tmp_path, Agent())
            serve(deployer, wid, s.host.settings.client_id, audience="customer")
            serve(deployer, internal, s.host.settings.client_id)
            base = f"/api/workspaces/{internal}/webhooks"
            good = {"name": "Stock low", "instruction": "List what to reorder."}
            return {
                "customer_list": await s.client.get(f"/api/workspaces/{wid}/webhooks", headers=STAFF),
                "customer_make": await s.client.post(f"/api/workspaces/{wid}/webhooks", headers=STAFF, json=good),
                "blank": await s.client.post(base, headers=STAFF, json={**good, "instruction": "  "}),
                "long": await s.client.post(base, headers=STAFF, json={**good, "instruction": "x" * 2001}),
                "bad_field": await s.client.post(base, headers=STAFF, json={**good, "fields": ["a b"]}),
                "extra": await s.client.post(base, headers=STAFF, json={**good, "secret": "whsec_mine"}),
                "not_owner": await s.client.post(base, headers=OTHER, json=good),
                "anonymous": await s.client.post(base, json=good),
            }

    seen = on_the_host(root, scenario())
    assert seen["customer_list"].json()["state"] == "customer_agent"
    assert seen["customer_make"].status_code == 409 and seen["customer_make"].json()["detail"]["code"] == "customer_agent"
    for name in ("blank", "long", "bad_field", "extra"):
        assert seen[name].status_code == 422, (name, seen[name].text)
    assert seen["not_owner"].status_code == 404 and seen["anonymous"].status_code == 401


@postgres
def test_after_a_workspace_is_erased_its_webhook_answers_as_an_unknown_one_and_another_workspace_still_works(api_db, tmp_path, monkeypatch):
    root, extra = live_studio(tmp_path, monkeypatch, api_db)
    agent = Agent()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            wid, kept = await workspace(s), await workspace(s)
            deployer, _, _ = deployer_for(tmp_path, agent)
            serve(deployer, wid, s.host.settings.client_id)
            serve(deployer, kept, s.host.settings.client_id, port=18471)
            deployer.heartbeat()
            worker = DeployerThread(deployer)
            worker.start()
            try:
                gone, other = await create(s, wid), await create(s, kept)
                assert (await call(s.client, gone["trigger"]["trigger_id"], b"{}", gone["secret"], delivery="before")).status_code == 202
                async with s.host.units(webhooks.Scope.system(s.host.settings.client_id)) as uow:   # the coordinator's `webhooks` step
                    erased = await webhook_rows.purge_workspace(uow, s.host.settings.client_id, wid)
                seen = {"erased": erased,
                        "old": await call(s.client, gone["trigger"]["trigger_id"], b"{}", gone["secret"], delivery="after"),
                        "unknown": await call(s.client, "wh_" + "9" * 32, b"{}", gone["secret"], delivery="after"),
                        "kept": await call(s.client, other["trigger"]["trigger_id"], b"{}", other["secret"], delivery="after")}
            finally:
                worker.stop.set()
                worker.join()
            async with s.host.engine.connect() as connection:
                seen["left"] = (await connection.execute(select(webhook_triggers.c.trigger_id).where(
                    webhook_triggers.c.workspace_id == wid))).all()
            seen["rows"] = await deliveries(s, gone["trigger"]["trigger_id"])
            return seen

    seen = on_the_host(root, scenario())
    assert seen["erased"] == {"triggers": 1, "deliveries": 1}
    assert seen["left"] == [] and seen["rows"] == [], "no trigger, sealed secret or delivery of the erased workspace remains"
    assert (seen["old"].status_code, seen["old"].content) == (seen["unknown"].status_code, seen["unknown"].content) == (
        401, json.dumps(webhooks.REFUSED_BODY, separators=(",", ":")).encode()), "the old address is an unknown trigger"
    assert seen["kept"].status_code == 202, "another workspace's trigger still works"
