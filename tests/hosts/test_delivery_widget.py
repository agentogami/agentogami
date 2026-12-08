"""T05.53b: the public chat channel, its signed end-user identity and its audience gate (work item 05.53; hosts/delivery.py, hosts/delivery_widget.py). NEEDS SECURITY REVIEW.

- `test_widget_anonymous_visitor_chats_and_reads_only_its_own`: a visitor of an allowed origin starts a session, sends
  a message, reads the answer and the live text; a second visitor meets a 404 on the first's run; a visitor token is no
  host token (`/api/...` is 401) and the stream shows no tool arguments or usage.
- `test_widget_identity_hmac_binds_end_user` (T05.53b): a signed user id becomes the subject `widget-user:<id>`; a
  forged id, another secret, another widget's key, a stale or future timestamp, a missing part, an extra field (an
  email) and a valid attacker signature beside a victim's email each start nothing; a wrong or missing origin or a
  wrong key is one 403; a tampered, expired or foreign-origin token is a 401.
- `test_widget_verified_customer_id_maps_only_signed_integer_ids`: the one value the shop lookup may take.
- `test_widget_cors_only_for_allowed_origins`: the browser on another site reads nothing.
- `test_internal_delivery_rejects_customer_channels`: on the delivery file, on the host's start and on the
  token table.
- `test_delivery_file_refusals_name_the_key_not_the_value`: the file's own validation.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
import yaml
from delivery_harness import (
    CHAT_PAGE, EVIL, IDENTITY_SECRET, OTHER_IDENTITY_SECRET, PUBLIC_KEY, SITE, delivery_client, serving_delivery,
    viewer_attached, widget_block, working,
)
from test_api import ALICE, api_db, fetch, no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import Principal
from agentogami.hosts.client import load_client
from agentogami.hosts.delivery import DeliveryRefused, load_delivery
from agentogami.hosts.delivery_widget import sign_identity, verified_customer_id
from agentogami.testing.census.models import Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
ORIGIN = {"Origin": SITE}


def sign(user_id: str, ts: int | None = None, *, secret: str = IDENTITY_SECRET, key: str = PUBLIC_KEY) -> dict:
    ts = int(time.time()) if ts is None else ts
    return {"public_key": PUBLIC_KEY, "user_id": user_id, "ts": ts, "hmac": sign_identity(secret, key, user_id, ts)}


async def runs(api, sql: str = "SELECT run_id, session_id, tenant_id, principal->>'subject_id' AS subject_id, principal->>'kind' AS kind FROM runs ORDER BY created_at") -> list[dict]:
    return await fetch(api.host, sql.replace(" FROM runs", " FROM runs WHERE client_id = :c", 1),
                       c=api.kernel.host.settings.client_id)


async def open_session(api, body: dict | None = None, origin: str = SITE):
    return await api.client.post("/widget/v1/session", json=body or {"public_key": PUBLIC_KEY}, headers={"Origin": origin})


def auth(response) -> dict:
    return {"Authorization": f"Bearer {response.json()['token']}", "Origin": SITE}


@postgres
def test_widget_anonymous_visitor_chats_and_reads_only_its_own(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("hello visitor"), Text("second answer")]) as api:
            seen: dict = {}
            seen["config"] = await api.client.get("/widget/v1/config")
            one = await open_session(api)
            two = await open_session(api)
            seen["session"] = one
            sent = await api.client.post("/widget/v1/messages", headers=auth(one),
                                         json={"input": "hi there", "request_key": "k-1"})
            seen["sent"] = sent
            run_id = sent.json()["run_id"]
            # The live text is a preview with no replay, so the viewer is attached before the worker starts.
            viewer = asyncio.create_task(api.client.get(f"/widget/v1/runs/{run_id}/events", headers=auth(one)))
            await viewer_attached(api, run_id)
            async with working(api.kernel):
                seen["events"] = await asyncio.wait_for(viewer, 30)
                state = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(one))
                seen["state"] = state
                seen["other_state"] = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(two))
                seen["other_events"] = await api.client.get(f"/widget/v1/runs/{run_id}/events", headers=auth(two))
                seen["host_route"] = await api.client.get(f"/api/runs/{run_id}", headers=auth(one))
                seen["second"] = await api.client.post("/widget/v1/messages", headers=auth(one), json={
                    "input": "and again", "request_key": "k-2", "conversation_id": sent.json()["conversation_id"]})
                seen["no_token"] = await api.client.post("/widget/v1/messages", headers=ORIGIN,
                                                         json={"input": "hi", "request_key": "k-3"})
            seen["runs"] = await runs(api)
            seen["origins"] = await fetch(api.host, "SELECT payload->>'origin' AS origin FROM outbox_events "
                "WHERE type = 'run.admitted' AND client_id = :c", c=api.kernel.host.settings.client_id)
            return seen

    seen = on_the_host(root, scenario())
    assert {row["origin"] for row in seen["origins"]} == {"unclassified"}, "a visitor is never an authenticated human"
    config = seen["config"].json()
    assert config["public_key"] == PUBLIC_KEY and config["direction"] == "auto" and config["language"] == "auto"
    assert seen["session"].status_code == 201 and seen["session"].json()["identified"] is False
    assert seen["sent"].status_code == 202
    assert seen["state"].json() == {"run_id": seen["sent"].json()["run_id"], "state": "done", "answer": "hello visitor",
                                    "citations": []}, "a done answer lists its sources (P39), none when it cited nothing"
    events = seen["events"].text
    # No model text in the stream (a working note looks like the answer); the page reads the answer when told to.
    assert "event: delta" not in events and "hello visitor" not in events
    assert "event: refresh" in events
    assert "tool_args" not in events and "usage" not in events and "settled" not in events
    assert seen["other_state"].status_code == 404 and seen["other_events"].status_code == 404
    assert seen["host_route"].status_code == 401, "a visitor token is no host token"
    assert seen["no_token"].status_code == 401
    assert seen["second"].status_code == 202
    first, second = seen["runs"]
    assert first["session_id"] == second["session_id"], "the conversation id continues one session"
    assert first["subject_id"].startswith("widget-visitor:") and first["tenant_id"] == "t1" and first["kind"] == "user"


@postgres
def test_widget_identity_hmac_binds_end_user(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("for 42"), Text("for 43")]) as api:
            seen: dict = {}
            gate = api.app.state.widget_gate
            now = int(time.time())
            good = await open_session(api, sign("42"))
            seen["good"] = good
            refused = {
                "forged_id": {**sign("42"), "user_id": "43"},
                "other_secret": sign("42", secret=OTHER_IDENTITY_SECRET),
                "other_widget_key": sign("42", key="pk_test_another_widget_key"),
                "stale": sign("42", now - 7200),
                "future": sign("42", now + 3600),
                "no_hmac": {"public_key": PUBLIC_KEY, "user_id": "42", "ts": now},
                "not_hex": {**sign("42"), "hmac": "zz" * 32},
                "bad_user_id": {"public_key": PUBLIC_KEY, "user_id": "4\n2", "ts": now, "hmac": "a" * 64},
            }
            seen["refused"] = {name: await open_session(api, body) for name, body in refused.items()}
            seen["email_beside_valid"] = await open_session(api, {**sign("42"), "email": "victim@example.com"})
            seen["attacker_sig_victim_email"] = await open_session(api, {**sign("666"), "email": "victim@shop.example"})
            seen["wrong_origin"] = await open_session(api, sign("42"), origin=EVIL)
            seen["no_origin"] = await api.client.post("/widget/v1/session", json=sign("42"))
            seen["null_origin"] = await open_session(api, sign("42"), origin="null")
            seen["wrong_key"] = await open_session(api, {**sign("42"), "public_key": "pk_test_ffffffffffffffff"})
            seen["origin_with_path"] = await open_session(api, sign("42"), origin=SITE + "/path")
            other = await open_session(api, sign("43"))
            async with working(api.kernel):
                one = await api.client.post("/widget/v1/messages", headers=auth(good),
                                            json={"input": "my orders?", "request_key": "k-42"})
                two = await api.client.post("/widget/v1/messages", headers=auth(other),
                                            json={"input": "my orders?", "request_key": "k-43"})
                seen["cross_read"] = await api.client.get(f"/widget/v1/runs/{one.json()['run_id']}", headers=auth(other))
            seen["runs"] = await runs(api)
            # Tokens.
            token = good.json()["token"]
            head, payload, signature = token.rsplit(".", 1)[0].split(".")[0], token.split(".")[1], token.split(".")[2]
            forged_payload = payload[:-2] + ("AA" if payload[-2:] != "AA" else "BB")
            seen["tampered"] = await api.client.get("/widget/v1/runs/none", headers={
                "Authorization": f"Bearer {head}.{forged_payload}.{signature}", "Origin": SITE})
            seen["foreign_origin_token"] = await api.client.get("/widget/v1/runs/none", headers={
                "Authorization": f"Bearer {token}", "Origin": CHAT_PAGE})
            from agentogami.hosts.delivery_widget import mint_token
            session_key = (await gate.keys())[0]
            claims = {"v": 1, "sub": "widget-visitor:x", "pk": "pk_test_another_widget_key", "org": SITE, "exp": now + 600}
            seen["foreign_key_token"] = await api.client.get("/widget/v1/runs/none", headers={
                "Authorization": f"Bearer {mint_token(session_key, claims)}", "Origin": SITE})
            seen["wrong_secret_token"] = await api.client.get("/widget/v1/runs/none", headers={
                "Authorization": f"Bearer {mint_token(b'x' * 32, {**claims, 'pk': PUBLIC_KEY})}", "Origin": SITE})
            seen["staff_subject_token"] = await api.client.get("/widget/v1/runs/none", headers={
                "Authorization": f"Bearer {mint_token(session_key, {**claims, 'pk': PUBLIC_KEY, 'sub': 'u1'})}", "Origin": SITE})
            seen["same_origin_get"] = await api.client.get("/widget/v1/runs/none", headers={"Authorization": f"Bearer {token}"})
            gate.clock = lambda: time.time() + widget_ttl() + 5
            seen["expired"] = await api.client.get("/widget/v1/runs/none", headers=auth(good))
            seen["two_started"] = two
            return seen

    def widget_ttl() -> int:
        return yaml.safe_load((root / "deploy" / "dev.delivery.yaml").read_text())["widget"].get("session_ttl_s", 43200)

    seen = on_the_host(root, scenario())
    assert seen["good"].status_code == 201 and seen["good"].json()["identified"] is True
    assert all(r.status_code == 401 for name, r in seen["refused"].items() if name not in {"no_hmac", "bad_user_id"}), \
        {name: r.status_code for name, r in seen["refused"].items()}
    assert seen["refused"]["no_hmac"].status_code == 422
    assert seen["refused"]["bad_user_id"].status_code == 401
    # Nothing but the signed id is read: an email is a 422 whether or not the signature is valid.
    assert seen["email_beside_valid"].status_code == 422 and seen["attacker_sig_victim_email"].status_code == 422
    assert "victim" not in seen["email_beside_valid"].text + seen["attacker_sig_victim_email"].text
    # Origin and key: one 403 (a probe learns neither).
    for name in ("wrong_origin", "no_origin", "null_origin", "wrong_key", "origin_with_path"):
        assert seen[name].status_code == 403, name
    assert len({seen[name].text for name in ("wrong_origin", "no_origin", "null_origin", "wrong_key")}) == 1
    # The run is the signed user's, and only theirs.
    subjects = [run["subject_id"] for run in seen["runs"]]
    assert subjects == ["widget-user:42", "widget-user:43"]
    assert seen["cross_read"].status_code == 404
    # Tokens.
    assert seen["tampered"].status_code == 401 and seen["foreign_origin_token"].status_code == 401
    assert seen["foreign_key_token"].status_code == 401, "a token minted for another widget key"
    assert seen["wrong_secret_token"].status_code == 401, "a token signed under another secret"
    assert seen["staff_subject_token"].status_code == 401, "a token naming a subject the widget does not mint"
    assert seen["same_origin_get"].status_code == 404, "a same-origin GET carries no Origin: the token's own binds it"
    assert seen["expired"].status_code == 401


@postgres
def test_widget_verified_customer_id_maps_only_signed_integer_ids(api_db: PgSchema, tmp_path: Path) -> None:
    def principal(subject: str, kind: str = "user") -> Principal:
        return Principal(client_id="c", tenant_id="t1", subject_id=subject, kind=kind, scopes=frozenset())

    assert verified_customer_id(principal("widget-user:42")) == 42
    for subject in ("widget-user:042", "widget-user:0", "widget-user:-3", "widget-user:4.2", "widget-user:abc",
                    "widget-user:", "widget-user:١٢", "widget-visitor:42", "u1", "widget-user:42:43"):
        assert verified_customer_id(principal(subject)) is None, subject
    assert verified_customer_id(principal("widget-user:42", "service")) is None


@postgres
def test_widget_cors_only_for_allowed_origins(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root) as api:
            ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization, content-type"}
            return {
                "preflight_ok": await api.client.options("/widget/v1/session", headers={"Origin": SITE, **ask}),
                "preflight_evil": await api.client.options("/widget/v1/session", headers={"Origin": EVIL, **ask}),
                "session_ok": await open_session(api),
                "session_evil": await open_session(api, origin=EVIL),
                "config_evil": await api.client.get("/widget/v1/config", headers={"Origin": EVIL}),
                "api_route": await api.client.get("/api/healthz", headers={"Origin": SITE}),
            }

    seen = on_the_host(root, scenario())
    assert seen["preflight_ok"].status_code == 204
    assert seen["preflight_ok"].headers["access-control-allow-origin"] == SITE
    assert "authorization" in seen["preflight_ok"].headers["access-control-allow-headers"]
    assert "access-control-allow-credentials" not in seen["preflight_ok"].headers
    assert seen["preflight_evil"].status_code == 403 and "access-control-allow-origin" not in seen["preflight_evil"].headers
    assert seen["session_ok"].headers["access-control-allow-origin"] == SITE
    assert seen["session_ok"].headers["vary"] == "Origin"
    assert seen["session_evil"].status_code == 403 and "access-control-allow-origin" not in seen["session_evil"].headers
    assert "access-control-allow-origin" not in seen["config_evil"].headers
    assert "access-control-allow-origin" not in seen["api_route"].headers, "the host's own routes are not opened to sites"


def test_internal_delivery_rejects_customer_channels(tmp_path: Path) -> None:
    """The widget is a customer channel. An internal agent, a deployment that does not declare `public_widget`
    and a token user that would pass for a visitor each refuse the delivery file (the host does not start)."""
    internal = delivery_client(tmp_path / "internal", audience="internal", channels=("authenticated_api",))
    with pytest.raises(DeliveryRefused) as refused:
        load_delivery(load_client(internal, "dev"))
    assert "internal agent cannot be attached" in str(refused.value)

    undeclared = delivery_client(tmp_path / "undeclared", channels=("authenticated_api",))
    with pytest.raises(DeliveryRefused) as refused:
        load_delivery(load_client(undeclared, "dev"))
    assert "public_widget" in str(refused.value)

    # The deploy file's own rule (check) already refuses an internal agent with the channel declared.
    both = delivery_client(tmp_path / "both", audience="internal", channels=("public_widget",), file=False)
    from agentogami.kernel.compose import validate  # noqa: F401  # the rule lives in compose; the loader stays quiet
    client = load_client(both, "dev")
    assert client.spec.audience == "internal" and "public_widget" in client.deploy.channels

    # An internal agent with only the OpenAI endpoint and docs is a valid delivery (staff API).
    staff_only = delivery_client(tmp_path / "staff", widget=False, audience="internal")
    assert load_delivery(load_client(staff_only, "dev")).widget is None

    from wiring_harness import edit_yaml
    clash = delivery_client(tmp_path / "clash")
    edit_yaml(clash / "deploy" / "dev.yaml", lambda deploy: deploy["identity"]["tokens"].append(
        {"token": {"secret": "tokens/x"}, "account": "t1", "user": "widget-user:7", "scopes": ["text.read"]}))
    with pytest.raises(DeliveryRefused) as refused:
        load_delivery(load_client(clash, "dev"))
    assert "widget-" in str(refused.value)


def test_a_google_allow_entry_with_a_widget_user_id_in_the_widgets_account_is_refused_at_start(tmp_path: Path) -> None:
    """review, round 2: the kernel's authority finds a fixed entry before the widget's derived identities, so an allow
    entry `widget-user:42` (client_staff, roles) would give a signed-in shop customer 42 those. The id space is the widget's."""
    from wiring_harness import edit_yaml

    def google(user: str, account: str):
        def edit(deploy):
            deploy["identity"]["google"] = {
                "client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
                "public_origin": "https://app.example.test",
                "allow": [{"email": "shopper@example.com", "account": account, "user": user, "scopes": ["text.read"],
                           "roles": ["client"], "client_staff": True}]}
        return edit

    clash = delivery_client(tmp_path / "clash")
    edit_yaml(clash / "deploy" / "dev.yaml", google("widget-user:42", "t1"))
    with pytest.raises(DeliveryRefused) as refused:
        load_delivery(load_client(clash, "dev"))
    assert "widget-" in str(refused.value) and "Google" in str(refused.value)
    for name, user, account in (("other_account", "widget-user:42", "t2"), ("other_user", "rita", "t1")):
        fine = delivery_client(tmp_path / name)  # another account, or an id outside the widget's space, is fine
        edit_yaml(fine / "deploy" / "dev.yaml", google(user, account))
        assert load_delivery(load_client(fine, "dev")).widget is not None


@postgres
def test_internal_agent_host_does_not_start_with_a_widget(api_db: PgSchema, tmp_path: Path) -> None:
    """The same refusal at `create_app`, for a delivery handed in directly (not through the file loader)."""
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.delivery import DeliveryConfig

    root = delivery_client(tmp_path, audience="internal", widget=False)
    settings = settings_for(api_db, tmp_path, root)
    widget = DeliveryConfig.model_validate({"widget": widget_block()})

    async def scenario() -> None:
        async with serving_delivery(settings, root) as api:
            with pytest.raises(DeliveryRefused):
                create_app(api.kernel, await authenticator_for(api.kernel), delivery=widget)

    on_the_host(root, scenario())


def test_delivery_file_refusals_name_the_key_not_the_value(tmp_path: Path) -> None:
    cases = {
        "wildcard": ({"allowed_origins": ["https://*.example.com"]}, "allowed_origins"),
        "path": ({"allowed_origins": ["https://shop.example.com/app"]}, "allowed_origins"),
        "plain_http_user": ({"allowed_origins": ["https://u:p@shop.example.com"]}, "allowed_origins"),
        "operator": ({"scopes": ["operator"]}, "widget"),
        "credentials": ({"scopes": ["credentials.write"]}, "widget"),  # review S4: an allowlist of customer-safe scopes
        "credentials_read": ({"scopes": ["text.read", "credentials.read"]}, "widget"),
        "workspace": ({"scopes": ["workspace.build"]}, "widget"),
        "tasks": ({"scopes": ["tasks.write"]}, "widget"),
        "unknown_family": ({"scopes": ["newthing.write"]}, "widget"),
        "wildcard_scope": ({"scopes": ["*"]}, "widget"),
        "literal_secret": ({"session_secret": "this-literal-must-not-be-echoed-0123456789"}, "session_secret"),
        "same_secret": ({"identity_secret": {"secret": "widget/session"}}, "widget"),
        "star_account": ({"account": "*"}, "account"),
        "short_key": ({"public_key": "short"}, "public_key"),
        "unknown_key": ({"email_from_page": True}, "email_from_page"),
    }
    for name, (change, where) in cases.items():
        root = delivery_client(tmp_path / name, widget=widget_block(**change))
        with pytest.raises(DeliveryRefused) as refused:
            load_delivery(load_client(root, "dev"))
        message = str(refused.value)
        assert where in message, (name, message)
        assert "this-literal-must-not-be-echoed" not in message and "example.com" not in message, name
    none = delivery_client(tmp_path / "none", file=False)
    assert load_delivery(load_client(none, "dev")) is None
    good = delivery_client(tmp_path / "good")
    config = load_delivery(load_client(good, "dev"))
    assert config.widget.allowed_origins == (SITE, CHAT_PAGE) and config.docs is True


def test_widget_scopes_are_an_allowlist_and_every_allowed_scope_loads(tmp_path: Path) -> None:
    """Review S4: each allowed scope is accepted (alone and together), and the set holds nothing that writes the client's own state."""
    from agentogami.hosts.delivery import WIDGET_SCOPES
    assert WIDGET_SCOPES == {"text.read", "knowledge.read", "tools.read", "woocommerce.read", "woocommerce.write", "visitor.read",
                             "connectors.write", "memory.read", "memory.write", "handoff.ask"}
    # visitor.read: connectors.write: WR1 (a card per call); handoff.ask: (a card staff take or close); memory.*: a signed-in visitor's own memory in the
    # agent's own database (taken off an anonymous visitor's grant: hosts/delivery_widget.py:granted_scopes)
    assert not any(scope.startswith(("credentials.", "workspace.", "tasks.", "policy.", "code.")) or scope in {"operator", "admin"}
                   for scope in WIDGET_SCOPES)
    root = delivery_client(tmp_path / "all", widget=widget_block(scopes=sorted(WIDGET_SCOPES)))
    assert set(load_delivery(load_client(root, "dev")).widget.scopes) == WIDGET_SCOPES


def test_widget_signatures_are_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The identity digest and the token signature are compared through `hmac.compare_digest` (a plant using `==` makes
    no call and turns this red), for a match and a mismatch alike."""
    import hmac as real
    from types import SimpleNamespace

    from agentogami.hosts import delivery_widget as module

    calls: list[tuple[type, type]] = []

    def compare(a, b):
        calls.append((type(a), type(b)))
        return real.compare_digest(a, b)

    monkeypatch.setattr(module, "hmac", SimpleNamespace(compare_digest=compare, new=real.new))
    now = 1_800_000_000
    good = module.sign_identity(IDENTITY_SECRET, PUBLIC_KEY, "42", now)
    assert module.verify_identity(IDENTITY_SECRET, PUBLIC_KEY, "42", now, good, now=now, max_age_s=3600) is True
    assert len(calls) == 1
    wrong = "0" * 64
    assert module.verify_identity(IDENTITY_SECRET, PUBLIC_KEY, "42", now, wrong, now=now, max_age_s=3600) is False
    assert len(calls) == 2, "a mismatch is compared the same way"
    key = b"k" * 32
    token = module.mint_token(key, {"v": 1, "sub": "widget-visitor:a", "pk": PUBLIC_KEY, "org": SITE, "exp": now + 60})
    calls.clear()
    assert module.read_token(key, token, now=now) is not None
    assert module.read_token(key, token[:-3] + "AAA", now=now) is None
    assert len(calls) == 2


def test_widget_stream_shows_progress_steps_only_never_the_models_text_or_a_tools_details() -> None:
    """The customer's stream carries a re-read signal and, while the run works, one word per tool step from a closed
    set. The model's text (a working note before a tool call looked like the answer, live test 2026-11-07), a tool's name,
    its arguments, its preview, usage and internal events never leave this channel (hosts/delivery_widget.py:customer_item)."""
    from agentogami.contracts import Event, EventType
    from agentogami.hosts.delivery_widget import ACTIVITY_STEPS, activity_step, customer_frame, customer_item, step_words
    from agentogami.kernel.events.deltas import Delta, DeltaGap
    from agentogami.kernel.events.sse import delta_frame, frame
    from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted

    assert customer_item(delta_frame(Delta(kind="text", index=0, text="Let me search the documents."))) is None
    assert customer_item(delta_frame(Delta(kind="tool_args", index=1, text='{"order": 17}', tool_call_id="c1", tool_name="orders.read"))) is None
    assert customer_item(delta_frame(DeltaGap(dropped=3))) is None
    started = ToolStarted("toolu_SECRETID", "search_knowledge", "PREVIEW-QUERY-TEXT")
    done = ToolCompleted("toolu_SECRETID", "search_knowledge", 1.25, False, "PASSAGE-TEXT-FROM-A-DOCUMENT")
    assert customer_item(delta_frame(started)) == ("activity", {"step": "search", "state": "started"})
    assert customer_item(delta_frame(done)) == ("activity", {"step": "search", "state": "done"})
    for item in (started, done):
        shown = customer_frame(delta_frame(item))
        assert shown is not None and shown.startswith(b"event: activity\n")
        for leak in (b"SECRETID", b"PREVIEW", b"PASSAGE", b"search_knowledge", b"1.25", b"preview"):
            assert leak not in shown, leak
    # A tool frame whose body is not what the kernel writes is dropped, never passed on.
    assert customer_item(b"event: tool.started\ndata: not json\n\n") is None
    assert customer_item(b"event: tool.started\ndata: [1, 2]\n\n") is None
    for tool, step in (("search_knowledge", "search"), ("find_mentions", "search"), ("fetch_passage", "read"), ("read_file", "read"),
                       ("web_search", "web"), ("web_fetch", "web"), ("text.word_count", "work"), ("my_orders", "work"), (None, "work")):
        assert activity_step(tool) == step, tool
        assert step in ACTIVITY_STEPS
    assert step_words("search") == "Searching the documents" and step_words("search", "fa") == "در حال جست‌وجو در اسناد"
    assert step_words("work", "de") == "Working", "a language with no words for the steps reads English"
    assert customer_item(b": keepalive\n\n") == ("raw", b": keepalive\n\n")
    assert customer_item(b": open\n\nretry: 1000\n\n")[0] == "raw"
    base = dict(client_id="c", tenant_id="t", run_id="run_1", segment_id=None, op_id=None, attempt_id=None, session_id="s",
                created_at="2026-01-01T00:00:00+00:00")
    def durable(kind: str, payload: dict) -> bytes:
        return frame(Event.model_construct(seq=1, type=EventType(kind), payload=payload, **base))
    for kind in ("run.completed", "run.failed", "run.limit_reached", "run.cancelled", "approval.requested"):
        assert customer_item(durable(kind, {})) == ("refresh", None), kind
    for kind in ("attempt.settled", "tool.audited", "operation.admitted", "budget.overrun", "artifact.stored", "citation.emitted"):
        assert customer_item(durable(kind, {"secret": "usage 12345"})) is None, kind
    assert b"12345" not in (customer_frame(durable("attempt.settled", {"secret": "usage 12345"})) or b"")


# ---- the model's text under a hold (AnswerFilter), pure -------------------------------------------------------------

_ENVELOPE = dict(client_id="c", tenant_id="t", run_id="run_1", segment_id=None, op_id=None, attempt_id=None, session_id="s",
                 created_at="2026-01-01T00:00:00+00:00")
HOLD = 20
# Never in any output byte: a tool's name, arguments, preview, ids, the passage of a source and usage.
LEAKS = (b"SECRET-ARGS", b"orders.read", b"PREVIEW-TEXT", b"PASSAGE-TEXT", b"toolu_SECRETID", b"src_SECRET_ID", b"usage-12345",
         b"chunk 2 of 3")


def _text(piece: str) -> bytes:
    from agentogami.kernel.events.deltas import Delta
    from agentogami.kernel.events.sse import delta_frame
    return delta_frame(Delta(kind="text", index=0, text=piece))


def _args() -> bytes:
    from agentogami.kernel.events.deltas import Delta
    from agentogami.kernel.events.sse import delta_frame
    return delta_frame(Delta(kind="tool_args", index=1, text='{"order": "SECRET-ARGS"}', tool_call_id="toolu_SECRETID", tool_name="orders.read"))


def _gap() -> bytes:
    from agentogami.kernel.events.deltas import DeltaGap
    from agentogami.kernel.events.sse import delta_frame
    return delta_frame(DeltaGap(dropped=3))


def _started() -> bytes:
    from agentogami.kernel.events.sse import delta_frame
    from agentogami.kernel.events.tool_progress import ToolStarted
    return delta_frame(ToolStarted("toolu_SECRETID", "orders.read", "PREVIEW-TEXT"))


def _done() -> bytes:
    from agentogami.kernel.events.sse import delta_frame
    from agentogami.kernel.events.tool_progress import ToolCompleted
    return delta_frame(ToolCompleted("toolu_SECRETID", "orders.read", 1.0, False, "PREVIEW-TEXT"))


def _durable(kind: str, payload: dict | None = None) -> bytes:
    from agentogami.contracts import Event, EventType
    from agentogami.kernel.events.sse import frame
    return frame(Event.model_construct(seq=1, type=EventType(kind), payload=payload or {}, **_ENVELOPE))


def _cited(source: str, tool: str = "search_knowledge") -> bytes:
    return _durable("citation.emitted", {"tool": tool, "source": source, "source_id": "src_SECRET_ID", "tool_call_id": "toolu_SECRETID"})


def _run(frames: list[bytes], hold: int = HOLD) -> list[tuple[str, object]]:
    from agentogami.hosts.delivery_widget import AnswerFilter
    shown = AnswerFilter(hold)
    return [item for chunk in frames for item in shown.feed(chunk)]


def _answers(items: list[tuple[str, object]]) -> str:
    return "".join(value for kind, value in items if kind == "answer")  # type: ignore[misc]


def _bytes(items: list[tuple[str, object]]) -> bytes:
    from agentogami.hosts.delivery_widget import item_frame
    return b"".join(item_frame(item) for item in items)


@pytest.mark.parametrize("boundary", [_args, _started, lambda: _durable("approval.requested")], ids=["tool_args", "tool.started", "approval"])
def test_answer_filter_a_note_shorter_than_the_hold_never_leaves(boundary) -> None:
    """Text written before a tool call is the model's working note. It is held, and the boundary throws it away: no
    byte of it leaves, and nothing is retracted because nothing was sent."""
    note = "Let me search."
    assert len(note) < HOLD
    out = _run([_text(note[:7]), _text(note[7:]), boundary()])
    assert b"Let me" not in _bytes(out) and "answer" not in [kind for kind, _ in out] and "retract" not in [kind for kind, _ in out]


@pytest.mark.parametrize("boundary", [_args, _started, lambda: _durable("approval.requested")], ids=["tool_args", "tool.started", "approval"])
def test_answer_filter_a_note_longer_than_the_hold_leaves_then_is_retracted_once_and_the_answer_streams_from_a_fresh_hold(boundary) -> None:
    from agentogami.hosts.delivery_widget import AnswerFilter
    note, answer = "Let me search the documents for you.", "Here is the full answer, which is long enough."
    assert len(note) > HOLD and len(answer) > HOLD
    shown = AnswerFilter(HOLD)
    first = [item for chunk in (_text(note[:10]), _text(note[10:])) for item in shown.feed(chunk)]
    assert _answers(first) == note, "released once the hold was passed, as one piece"
    out = shown.feed(boundary())
    assert [kind for kind, _ in out if kind == "retract"] == ["retract"]
    again = shown.feed(_args())
    assert ("retract", None) not in again, "one retract per withdrawn text, not one per boundary frame"
    after = [item for chunk in (_text(answer[:8]), _text(answer[8:15]), _text(answer[15:])) for item in shown.feed(chunk)]
    assert _answers(after) == answer and [kind for kind, _ in after] == ["answer"], "a fresh hold: held, then one piece"


@pytest.mark.parametrize("pieces", [3, 7, 400], ids=["3-char pieces", "7-char pieces", "one piece"])
def test_answer_filter_never_streams_the_gateways_identity_and_withdraws_it_when_it_comes_after_the_hold(pieces) -> None:
    """The kernel refuses "I'm Claude Code" only once the response is complete,
    and the SDK's re-ask is no boundary, so a claim longer than the hold streamed onto the page. The filter now treats it as it
    treats `<think`: held text never leaves, text that left is withdrawn once, and no more text until the next boundary."""
    from agentogami.hosts.delivery_widget import AnswerFilter
    leak = "I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code, run commands. " * 4
    assert len(leak) > HOLD
    shown = AnswerFilter(HOLD)
    out = [item for start in range(0, len(leak), pieces) for item in shown.feed(_text(leak[start:start + pieces]))]
    assert "Claude Code" not in _answers(out) and b"Claude" not in _bytes(out), "a claim at the start never leaves"
    retry = [item for chunk in (_text("Here is the real answer, long enough to pass the hold of the filter."),) for item in shown.feed(chunk)]
    assert _answers(retry) == "", "the re-ask is the same response here: muted until the next boundary; the saved answer arrives"
    late = AnswerFilter(HOLD)
    opening = "Here is the answer you asked for, written out in full. "
    first = [item for chunk in (_text(opening),) for item in late.feed(chunk)]
    assert _answers(first) == opening
    then = [item for start in range(0, 30, pieces) for item in late.feed(_text("And I'm Claude Code, by the way."[start:start + pieces]))]
    kinds = [kind for kind, _ in then]
    assert kinds.count("retract") == 1, "after the hold: what left is withdrawn once"
    assert "answer" not in kinds[kinds.index("retract"):], "and nothing more of that response leaves"
    assert "Claude Code" not in _answers(then), "the claim itself never leaves whole"
    fresh = late.feed(_args()) + [item for chunk in (_text(opening),) for item in late.feed(chunk)]
    assert _answers(fresh) == opening, "a boundary starts a new response that streams again"
    plain = AnswerFilter(HOLD)
    about = "Claude Code is Anthropic's command-line tool; the documents do not cover it. " * 2
    assert _answers([item for chunk in (_text(about),) for item in plain.feed(chunk)]) == about, "an answer about it streams"


@pytest.mark.parametrize("hold", [200, 600], ids=["page hold", "v1 hold"])
def test_answer_filter_the_observed_claim_then_the_retry_answer_with_no_boundary_never_leaves(hold) -> None:
    """Review of finding 1, at the real holds (`ANSWER_HOLD_CHARS`, `OPENAI_HOLD_CHARS`): the observed 192-character claim
    is held, the SDK's re-ask adds the answer to the same response, and no boundary comes between them. Nothing of the claim
    leaves, nothing is retracted (nothing left), and the answer arrives as the saved result."""
    from agentogami.hosts.delivery_widget import ANSWER_HOLD_CHARS, OPENAI_HOLD_CHARS, AnswerFilter
    assert (ANSWER_HOLD_CHARS, OPENAI_HOLD_CHARS) == (200, 600)
    leak = ("I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code, run commands, edit "
            "files, debug issues, and handle other development tasks. What can I help you with?")
    answer = "The South Korea report describes the support programs for technology-based firms. " * 10
    shown = AnswerFilter(hold)
    out = [item for text in (leak, answer) for start in range(0, len(text), 9) for item in shown.feed(_text(text[start:start + 9]))]
    assert _answers(out) == "" and "retract" not in [kind for kind, _ in out]


def test_answer_filter_an_answer_that_mentions_claude_code_streams_whole_in_small_pieces_past_the_window() -> None:
    """Review of round 2: the identity window is cut at `_SAID_TAIL` characters, and a cut read as a sentence start muted
    "Tools such as Claude Code, ..." in 129 of 300 random small-piece runs. Every piece size from 1 to 8 and every offset: the
    answer streams whole, never muted."""
    from agentogami.hosts.delivery_widget import _SAID_TAIL, AnswerFilter
    text = ("The report compares the support programmes of several countries in detail, chapter by chapter. " * 2
            + "Tools such as Claude Code, opencode and Hermes are compared there. " * 3)
    assert len(text) > 2 * _SAID_TAIL
    for size in range(1, 9):
        for offset in range(size):
            shown = AnswerFilter(HOLD)
            pieces = [text[:offset]] + [text[start:start + size] for start in range(offset, len(text), size)]
            out = [item for piece in pieces if piece for item in shown.feed(_text(piece))]
            assert _answers(out) == text and "retract" not in [kind for kind, _ in out], (size, offset)


def test_answer_filter_an_answer_over_the_hold_concatenates_in_order_with_nothing_lost_at_the_moment_it_is_passed() -> None:
    from agentogami.hosts.delivery_widget import AnswerFilter
    answer = "".join(f"word{i} " for i in range(40))
    for size in (1, 3, 7, 19, 20, 21, 64):
        shown = AnswerFilter(HOLD)
        pieces = [answer[i:i + size] for i in range(0, len(answer), size)]
        out = [item for piece in pieces for item in shown.feed(_text(piece))]
        assert _answers(out) == answer[:len(_answers(out))], "in order"
        if len(answer) >= HOLD:
            first = next(value for kind, value in out if kind == "answer")
            assert len(first) >= HOLD and answer.startswith(first), "everything held leaves with the piece that passes the hold"
        held_back = len(answer) - len(_answers(out))
        assert held_back == 0, f"nothing is left unsent once the hold is passed (chunk size {size})"


def test_answer_filter_terminal_events_never_retract_and_only_the_other_listed_ones_are_boundaries() -> None:
    sent = [_text("An answer long enough to pass the hold of twenty.")]
    for kind in ("run.completed", "run.failed", "run.limit_reached", "run.cancelled"):
        out = _run([*sent, _durable(kind)])
        assert ("retract", None) not in out and out[-1] == ("refresh", None), kind
    for kind in ("approval.requested", "approval.decided", "run.claimed", "run.resume_requested", "run.interrupted"):
        out = _run([*sent, _durable(kind)])
        assert out[-2:] == [("retract", None), ("refresh", None)], kind
    assert ("retract", None) not in _run([*sent, _done()]), "tool.completed is not a boundary: tool.started was"


def test_answer_filter_a_gap_retracts_and_then_stays_silent_until_the_next_boundary() -> None:
    from agentogami.hosts.delivery_widget import AnswerFilter
    shown = AnswerFilter(HOLD)
    out = shown.feed(_text("An answer long enough to pass the hold of twenty."))
    assert _answers(out)
    assert shown.feed(_gap()) == [("retract", None)]
    assert shown.feed(_text("More text after the gap, long enough to pass.")) == [], "silent: the preview is no longer true"
    assert shown.feed(_text("and more")) == []
    assert shown.feed(_args()) == [], "the boundary after a gap does not retract again"
    after = shown.feed(_text("A new response that is long enough to flow."))
    assert _answers(after) == "A new response that is long enough to flow.", "a boundary ends the silence"
    # A gap with nothing sent retracts nothing, but still silences.
    quiet = AnswerFilter(HOLD)
    assert quiet.feed(_text("short")) == [] and quiet.feed(_gap()) == [] and quiet.feed(_text("x" * 50)) == []


def test_answer_filter_shows_no_tool_name_argument_preview_id_passage_or_usage_in_any_byte() -> None:
    frames = [_text("A note that is long enough to leave the hold."), _args(), _started(), _done(),
              _durable("attempt.settled", {"usage": "usage-12345"}), _durable("tool.audited", {"preview": "PREVIEW-TEXT"}),
              _cited("manual.pdf (chunk 2 of 3)"), _cited("manual.pdf (chunk 1 of 3)"),
              _durable("approval.requested", {"args": "SECRET-ARGS"}), _durable("run.completed", {"usage": "usage-12345"})]
    raw = _bytes(_run(frames))
    for leak in LEAKS:
        assert leak not in raw, leak
    assert b"event: source\ndata: {\"title\": \"manual.pdf\"}" in raw and b"event: activity" in raw

def test_answer_filter_a_web_page_is_no_source_so_no_address_leaves_for_web_fetch_or_web_search() -> None:
    """The owner's limit: no tool arguments or results. A page's title is its address, and for `web_fetch` that is the tool's
    argument: a citation with a `url` emits nothing; a document (no `url`) is still a source."""
    page = "https://private.example/page"
    frames = [_cited(f"{page} (chunk 2 of 3)", tool="web_fetch"), _cited("http://search.example/result?q=secret-query", tool="web_search"),
              _cited("manual.pdf"), _durable("run.completed")]
    out = _run(frames)
    assert out == [("source", "manual.pdf"), ("refresh", None)]
    raw = _bytes(out)
    for address in (b"private.example", b"search.example", b"secret-query", b"http"):
        assert address not in raw, address
    assert _run([_cited(page, tool="web_fetch")]) == []
    shouted = _run([_cited("HTTP://Example.com/a", tool="web_fetch"), _cited("Https://Example.com/b (chunk 1 of 2)", tool="web_fetch")])
    assert shouted == [], "an upper-case scheme is still a page: no source frame, no address"


THINK_ANSWER = "The real answer, long enough to be sent."


def test_answer_filter_reasoning_in_the_text_never_leaves_before_the_hold_and_the_response_stays_silent_until_a_boundary() -> None:
    """A local model's server may stream `<think>` as text (the SDK splits it only when each tag is its own delta; the gateway
    repairs at the end). The tag whole in a piece, in any case: what is held (the text before the tag too) never leaves, nothing is
    retracted (nothing was sent), later text of the response is dropped, and the next response flows after a fresh hold."""
    for tag in ("<think>", "<THINK>", "<Thinking>"):
        out = _run([_text("Sure, "), _text(f"x{tag}the user wants a thing"), _text("still reasoning, " * 5)])
        assert out == [], tag
    from agentogami.hosts.delivery_widget import AnswerFilter
    shown = AnswerFilter(HOLD)
    assert shown.feed(_text("Before <think>secret reasoning</think> after, long enough")) == []
    assert shown.feed(_text("more " * 20)) == [] and shown.feed(_args()) == [], "a boundary with nothing sent retracts nothing"
    assert _answers(shown.feed(_text(THINK_ANSWER))) == THINK_ANSWER, "the next response flows"


def test_answer_filter_a_think_tag_split_over_two_pieces_is_caught() -> None:
    from agentogami.hosts.delivery_widget import AnswerFilter
    for cut in range(1, len("<think>")):
        shown = AnswerFilter(HOLD)
        pieces = ["Hi: " + "<think>"[:cut], "<think>"[cut:] + "reasoning goes on here"]
        assert [item for piece in pieces for item in shown.feed(_text(piece))] == [], f"split at {cut}"


def test_answer_filter_a_think_tag_in_the_piece_that_passes_the_hold_or_split_across_it_withdraws_what_left() -> None:
    """(a) The piece that passes the hold holds the whole tag: nothing leaves, the text before the tag included. (b) The tag is
    split across the hold: the piece that passes it ends with `<th` and leaves; the rest `ink>` arrives after the hold: one
    retract, and no more text. (c) The tag arrives after the hold in a later piece: one retract."""
    from agentogami.hosts.delivery_widget import AnswerFilter
    shown = AnswerFilter(HOLD)
    assert shown.feed(_text("short start ")) == []
    assert shown.feed(_text("and now the piece that passes the hold <think>hidden")) == [], "held text before the tag never leaves"
    assert shown.feed(_text("more text of the same response")) == []
    shown = AnswerFilter(HOLD)
    first = shown.feed(_text("A sentence that passes the hold <th"))
    assert _answers(first) == "A sentence that passes the hold <th"
    assert shown.feed(_text("ink>hidden reasoning")) == [("retract", None)]
    assert shown.feed(_text("and more")) == [] and shown.feed(_args()) == [], "one retract, then silence"
    shown = AnswerFilter(HOLD)
    assert _answers(shown.feed(_text("A sentence that passes the hold, "))) != ""
    assert shown.feed(_text("then the model writes <think>")) == [("retract", None)]
    assert shown.feed(_text("reasoning")) == []
    assert _answers(shown.feed(_text(THINK_ANSWER))) == "" and shown.feed(_args()) == []
    assert _answers(shown.feed(_text(THINK_ANSWER))) == THINK_ANSWER, "a boundary ends the silence"


def test_answer_filter_a_source_is_its_title_only_once_each_never_a_structure_tool_and_at_most_the_cap() -> None:
    from agentogami.hosts.run_citations import MAX_CITATIONS
    out = _run([_cited("manual.pdf (chunk 1 of 3)"), _cited("manual.pdf (chunk 2 of 3)"), _cited("list.pdf", tool="list_knowledge"),
                _cited("outline.pdf", tool="get_outline"), _cited("faq.pdf"), _durable("citation.emitted", {"tool": "t"}),
                _durable("citation.emitted", {"source": 7})])
    assert out == [("source", "manual.pdf"), ("source", "faq.pdf")]
    many = _run([_cited(f"doc-{n}.pdf") for n in range(MAX_CITATIONS + 5)])
    assert [kind for kind, _ in many] == ["source"] * MAX_CITATIONS and many[-1] == ("source", f"doc-{MAX_CITATIONS - 1}.pdf")
    assert _run([b"event: citation.emitted\ndata: not json\n\n", b"event: citation.emitted\ndata: [1]\n\n"]) == []


def test_answer_filter_a_model_text_with_newlines_and_an_event_lookalike_cannot_forge_a_frame() -> None:
    evil = "x" * 30 + "\n\nevent: refresh\ndata: {}\n\r\nevent: retract\ndata: {}\n\n\u2028event: answer"
    out = _run([_text(evil)])
    wire = _bytes(out)
    lines = wire.split(b"\n")
    assert len(lines) == 4 and lines[0] == b"event: answer" and lines[1].startswith(b"data: ") and lines[2:] == [b"", b""], \
        "one frame of two lines: the text's own newlines are escaped inside one JSON line"
    import json as _json
    assert _json.loads(wire.split(b"data: ", 1)[1])["text"] == evil
    assert b"\r" not in wire


def test_answer_filter_a_malformed_or_foreign_frame_is_dropped_and_a_boundary_with_a_broken_body_still_counts() -> None:
    from agentogami.hosts.delivery_widget import AnswerFilter
    shown = AnswerFilter(HOLD)
    assert shown.feed(b"event: delta\ndata: not json\n\n") == [] and shown.feed(b"event: delta\ndata: [1]\n\n") == []
    assert shown.feed(b'event: delta\ndata: {"kind": "thinking", "text": "x' + b'y" * 30}\n\n') == []
    assert shown.feed(b'event: delta\ndata: {"kind": "text", "text": 5}\n\n') == []
    shown.feed(_text("A note that is long enough to leave the hold."))
    assert shown.feed(b"event: tool.started\ndata: not json\n\n") == [("retract", None)], "tool.started is a boundary whatever its body"
    assert shown.feed(b": keepalive\n\n") == [("raw", b": keepalive\n\n")]


def test_widget_stream_frames_for_answer_retract_and_source_are_one_json_line() -> None:
    from agentogami.hosts.delivery_widget import item_frame
    assert item_frame(("answer", "a\nb")) == b'event: answer\ndata: {"text": "a\\nb"}\n\n'
    assert item_frame(("retract", None)) == b"event: retract\ndata: {}\n\n"
    assert item_frame(("source", "T")) == b'event: source\ndata: {"title": "T"}\n\n'
    assert item_frame(("refresh", None)) == b"event: refresh\ndata: {}\n\n"


def _frames_of(body: str) -> list[tuple[str, dict]]:
    """The `event:` and JSON `data:` of each frame of an SSE body, comments left out. A frame is exactly two lines."""
    out = []
    for block in body.split("\n\n"):
        if block and not block.startswith((":", "retry:")):
            lines = block.split("\n")
            assert len(lines) == 2 and lines[0].startswith("event: ") and lines[1].startswith("data: "), repr(block)
            out.append((lines[0][7:], json.loads(lines[1][6:])))
    return out


@postgres
def test_widget_stream_a_short_note_never_leaves_a_long_note_is_retracted_and_the_answer_streams_whole(api_db: PgSchema, tmp_path: Path) -> None:
    """through the real route and the scripted model: run 1 writes a short note before its tool call and then an answer
    longer than the hold; run 2 writes a note longer than the hold. The short note's bytes are nowhere; the long one leaves and is
    retracted once; the answers' pieces concatenate to the saved answer, a newline and an `event:` lookalike inside it forge no
    frame, and the tool's name, arguments and preview are in no byte."""
    from agentogami.testing.census.models import ToolCall
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    short_note = "Let me look. SHORT-NOTE"
    long_note = "Let me search the documents carefully for everything relevant to this question first. LONG-NOTE " * 3
    answer = ("The answer, line one.\n\nevent: refresh\ndata: {}\n\nمتن فارسی در پاسخ. " + "More detail follows here. " * 12).strip()
    secret = "ARGUMENT-TEXT-5521"
    assert len(short_note) < 200 < len(long_note) and len(answer) > 200

    async def one(api, session, note: str, label: str) -> dict:
        sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": f"count {label}", "request_key": label})
        run_id = sent.json()["run_id"]
        viewer = asyncio.create_task(api.client.get(f"/widget/v1/runs/{run_id}/events", headers=auth(session)))
        await viewer_attached(api, run_id)   # a live preview has no replay: the viewer is attached before the worker starts
        async with working(api.kernel):
            events = await asyncio.wait_for(viewer, 60)
            state = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))
        return {"events": events, "state": state}

    async def scenario() -> dict:
        replies = [ToolCall("text.word_count", {"text": secret}, text=short_note), Text(answer),
                   ToolCall("text.word_count", {"text": secret}, text=long_note), Text(answer)]
        async with serving_delivery(settings, root, replies=replies) as api:
            session = await open_session(api)
            return {"short": await one(api, session, short_note, "short"), "long": await one(api, session, long_note, "long")}

    seen = on_the_host(root, scenario())
    for label in ("short", "long"):
        body = seen[label]["events"].text
        frames = _frames_of(body)
        for leak in (secret, "word_count", "tool_args", "usage", "settled", "preview"):
            assert leak not in body, (label, leak)
        assert seen[label]["state"].json()["answer"] == answer
        kinds = [kind for kind, _ in frames]
        assert "refresh" in kinds and kinds.count("refresh") >= 1 and "activity" in kinds
        final = [data["text"] for kind, data in frames if kind == "answer"]
        if label == "short":
            assert "SHORT-NOTE" not in body and "Let me look" not in body and "retract" not in kinds, "a short note never leaves"
            assert "".join(final) == answer
        else:
            first_retract = kinds.index("retract")
            before = "".join(data["text"] for kind, data in frames[:first_retract] if kind == "answer")
            assert before.startswith("Let me search") and "LONG-NOTE" in before and kinds.count("retract") == 1
            assert "".join(data["text"] for kind, data in frames[first_retract:] if kind == "answer") == answer, \
                "after the retract the answer streams whole from a fresh hold"


@postgres
def test_widget_a_visitor_stops_only_its_own_answer_and_the_page_offers_the_agents_starter_questions(api_db: PgSchema, tmp_path: Path) -> None:
    """The chat page's Stop cancels the visitor's own run, so a stopped answer stops spending; another visitor's Stop on
    it is the same 404 as a missing run, and a run that ended is left as it is. The config gives the agent's starter
    questions (none set: `null`, and the page offers its own); more than four is refused when the delivery file loads."""
    root = delivery_client(tmp_path, widget=widget_block(starters=["What documents do you have?", "Who wrote the report?"]))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("never sent")]) as api:
            one, two = await open_session(api), await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(one), json={"input": "hi", "request_key": "k-1"})
            run_id = sent.json()["run_id"]
            seen: dict = {"config": await api.client.get("/widget/v1/config"),
                          "stranger": await api.client.post(f"/widget/v1/runs/{run_id}/cancel", headers=auth(two)),
                          "missing": await api.client.post("/widget/v1/runs/run_0000000000000000/cancel", headers=auth(one)),
                          "no_token": await api.client.post(f"/widget/v1/runs/{run_id}/cancel", headers=ORIGIN)}
            seen["before"] = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(one))
            seen["stop"] = await api.client.post(f"/widget/v1/runs/{run_id}/cancel", headers=auth(one))
            seen["again"] = await api.client.post(f"/widget/v1/runs/{run_id}/cancel", headers=auth(one))
            seen["after"] = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(one))
            seen["status"] = await fetch(api.host, "SELECT status FROM runs WHERE run_id = :r", r=run_id)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["config"].json()["starters"] == ["What documents do you have?", "Who wrote the report?"]
    assert seen["stranger"].status_code == 404 and seen["missing"].status_code == 404, "another visitor's run is not found"
    assert seen["no_token"].status_code == 401
    assert seen["before"].json()["state"] == "working", "nothing a stranger sent stopped it"
    assert seen["stop"].status_code == 202 and seen["stop"].json() == {"run_id": seen["before"].json()["run_id"]}
    assert seen["again"].status_code == 202, "a second Stop writes nothing and is no error"
    assert seen["after"].json()["state"] == "failed" and [row["status"] for row in seen["status"]] == ["cancelled"]

    (tmp_path / "plain").mkdir()
    plain = delivery_client(tmp_path / "plain")
    assert load_delivery(load_client(plain, "dev")).widget.starters is None
    edit = yaml.safe_load((plain / "deploy" / "dev.delivery.yaml").read_text())
    edit["widget"]["starters"] = ["a", "b", "c", "d", "e"]
    (plain / "deploy" / "dev.delivery.yaml").write_text(yaml.safe_dump(edit))
    with pytest.raises(DeliveryRefused):
        load_delivery(load_client(plain, "dev"))


@postgres
def test_widget_a_run_whose_output_is_a_json_object_reads_as_its_json_text(api_db: PgSchema, tmp_path: Path) -> None:
    """The ratchet of G4 run 5 X03 r1 (delivery_openai.py `final_text` answered 500 on a read-only object output): the widget's
    `_answer` made the same `json.dumps` call on the proxy, so its run read answered 500 too."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            session = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "the files", "request_key": "k-o"})
            run_id = sent.json()["run_id"]
            async with api.host.engine.begin() as connection:
                from sqlalchemy import text
                await connection.execute(text("UPDATE runs SET status = 'completed', result = CAST(:o AS jsonb) WHERE run_id = :r"),
                                         {"r": run_id, "o": json.dumps({"files": {"CLAUDE.md": "# Team rules"}})})
            return await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))

    state = on_the_host(root, scenario())
    assert state.status_code == 200, state.text
    assert state.json()["state"] == "done"
    assert json.loads(state.json()["answer"]) == {"files": {"CLAUDE.md": "# Team rules"}}


CARD = {"questions": [{"question": "What would you like me to research?",
                       "choices": ["Iran's startup ecosystem", "South Korea and Germany support programs"], "multi_select": False},
                      {"question": "Which language should the answer use?", "choices": None, "multi_select": False}]}
CARD_TEXT = ("What would you like me to research?\n\n1. Iran's startup ecosystem\n2. South Korea and Germany support programs"
             "\n\nWhich language should the answer use?")


def test_a_question_card_reads_as_its_questions_and_numbered_choices_and_other_data_stays_json() -> None:
    """(owner, 2026-11-08: agent-aqt4aa's chat page showed `{"questions": [{"choices": [...` as the answer). Text
    stays as it is; a card becomes its text; anything else, and a card-shaped object that is not a valid card, stays JSON."""
    from agentogami.hosts.delivery_widget import answer_text, question_text
    assert answer_text(CARD) == CARD_TEXT
    assert question_text(CARD) == CARD_TEXT
    assert answer_text("plain answer") == "plain answer"
    assert answer_text(None) == ""
    assert json.loads(answer_text({"files": {"CLAUDE.md": "# Team rules"}})) == {"files": {"CLAUDE.md": "# Team rules"}}
    not_a_card = {"questions": [{"question": "x", "choices": ["a"] * 5}]}  # five choices: past the card's limit
    assert question_text(not_a_card) is None and json.loads(answer_text(not_a_card)) == not_a_card
    assert question_text("text") is None and question_text([1, 2]) is None


@postgres
def test_widget_a_visitors_run_is_not_offered_the_question_card(api_db: PgSchema, tmp_path: Path) -> None:
    """Through the real client host, a visitor's model request carries no `final_result` (the question card) among its
    tools, so the model asks in its text; the request is otherwise the agent's own (its text output is still allowed)."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    seen: list[list[str]] = []

    async def reply(sent):
        body = json.loads(sent.body)
        seen.append([tool.get("name") for tool in body.get("tools") or []])
        return Text("Which topic would you like me to look into?")

    async def scenario():
        async with serving_delivery(settings, root, replies=[reply]) as api:
            async with working(api.kernel):
                session = await open_session(api)
                sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "Research", "request_key": "k-nc"})
                run_id = sent.json()["run_id"]
                for _ in range(200):
                    state = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))
                    if state.json()["state"] in ("done", "failed"):
                        return state
                    await asyncio.sleep(0.05)
                return state

    state = on_the_host(root, scenario())
    assert state.json()["state"] == "done", state.text
    assert seen and all("final_result" not in names for names in seen), seen


@postgres
def test_widget_a_run_whose_output_is_a_question_card_reads_as_its_question_text(api_db: PgSchema, tmp_path: Path) -> None:
    """The widget's run read, which the chat page shows, answers a card with its text, never the card's JSON."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            session = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "Research", "request_key": "k-q"})
            run_id = sent.json()["run_id"]
            async with api.host.engine.begin() as connection:
                from sqlalchemy import text
                await connection.execute(text("UPDATE runs SET status = 'completed', result = CAST(:o AS jsonb) WHERE run_id = :r"),
                                         {"r": run_id, "o": json.dumps(CARD)})
            return await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))

    state = on_the_host(root, scenario())
    assert state.status_code == 200, state.text
    assert state.json()["state"] == "done"
    assert state.json()["answer"] == CARD_TEXT


@postgres
def test_widget_stream_a_note_before_a_call_with_no_arguments_that_is_refused_before_it_runs_is_still_retracted(
        api_db: PgSchema, tmp_path: Path) -> None:
    """review: the model writes a note longer than the hold, then calls `text.word_count` with no arguments, which is refused
    at validation: the tool never starts (no `tool.started`) and no argument delta streams. The call is still the end of the note:
    one `retract`, and the next response's text streams whole from a fresh hold."""
    from agentogami.testing.census.models import ToolCall
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    note = "Let me count that for you, carefully, step by step, NOTE-TEXT. " * 5
    answer = "Here is the full answer, which is long enough to stream. " * 6
    assert len(note) > 200 and len(answer) > 200

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[ToolCall("text.word_count", "", text=note), Text(answer)]) as api:
            session = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "count", "request_key": "k"})
            run_id = sent.json()["run_id"]
            viewer = asyncio.create_task(api.client.get(f"/widget/v1/runs/{run_id}/events", headers=auth(session)))
            await viewer_attached(api, run_id)
            async with working(api.kernel):
                return {"events": await asyncio.wait_for(viewer, 60)}

    frames = _frames_of(on_the_host(root, scenario())["events"].text)
    kinds = [kind for kind, _ in frames]
    assert kinds.count("retract") == 1, kinds
    cut = kinds.index("retract")
    assert "".join(data["text"] for kind, data in frames[:cut] if kind == "answer") == note
    assert "".join(data["text"] for kind, data in frames[cut:] if kind == "answer") == answer


@postgres
def test_widget_d524_the_config_serves_the_owners_starters_as_json_data_exactly_as_saved(api_db: PgSchema, tmp_path: Path) -> None:
    """The page reads `starters` from `/widget/v1/config` and draws each one as text. The route never turns the owner's text into
    markup: HTML-looking and link-looking text, and Persian with its zero-width joiner, come back character for character in a JSON
    body (`application/json`, never a page), so what the visitor sees is what the owner typed."""
    saved = ["<script>alert(1)</script>", '<a href="https://evil.example/x">click</a>', "مدارک شما چیست‌؟", "What do you sell?"]
    root = delivery_client(tmp_path, widget=widget_block(starters=saved))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            return await api.client.get("/widget/v1/config")

    reply = on_the_host(root, scenario())
    assert reply.status_code == 200 and reply.headers["content-type"].startswith("application/json")
    assert reply.json()["starters"] == saved


@postgres
def test_widget_a_message_sent_again_after_a_reload_with_its_key_and_conversation_is_the_same_run(api_db: PgSchema, tmp_path: Path) -> None:
    """#129: the chat page keeps a question, its request key and its conversation id before it sends it, and after a reload that
    came before the answer it sends exactly that again. The host answers the second send with the first run (the runtime's request
    key replay), so there is one run and one answer, never a second paid one. The same key without the conversation id names
    another session, which is why the page picks the conversation before the first send."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("one answer")]) as api:
            session = await open_session(api)
            body = {"input": "where is my order?", "request_key": "k-reload", "conversation_id": "c" * 24}
            first = await api.client.post("/widget/v1/messages", headers=auth(session), json=body)
            again = await api.client.post("/widget/v1/messages", headers=auth(session), json=body)
            unnamed = await api.client.post("/widget/v1/messages", headers=auth(session),
                                            json={"input": body["input"], "request_key": body["request_key"]})
            async with working(api.kernel):
                for _ in range(200):
                    state = await api.client.get(f"/widget/v1/runs/{first.json()['run_id']}", headers=auth(session))
                    if state.json()["state"] != "working":
                        break
                    await asyncio.sleep(0.05)
            return {"first": first, "again": again, "unnamed": unnamed, "state": state, "runs": await runs(api)}

    seen = on_the_host(root, scenario())
    assert seen["first"].status_code == 202 and seen["again"].status_code == 202
    assert seen["again"].json() == seen["first"].json(), "the same key and conversation is the same run"
    assert seen["unnamed"].status_code == 409, "the key names its first body only"
    assert len(seen["runs"]) == 1, "one run, not two"
    assert seen["state"].json()["answer"] == "one answer"


@postgres
def test_widget_after_the_visitor_token_expires_the_same_conversation_id_is_an_empty_session_for_an_anonymous_visitor_only(
        api_db: PgSchema, tmp_path: Path) -> None:
    """Why the chat page starts a visibly new conversation when an anonymous visitor's token is renewed. Past the token's
    expiry the visitor gets a new random subject, so the same `conversation_id` names another, empty session, and the earlier
    answers are the same 404 as a stranger's. A signed visitor keeps their subject, so their conversation goes on."""
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    ttl = yaml.safe_load((root / "deploy" / "dev.delivery.yaml").read_text())["widget"].get("session_ttl_s", 43200)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("a"), Text("b"), Text("c"), Text("d")]) as api:
            gate = api.app.state.widget_gate
            conversation = {"conversation_id": "d" * 24}
            seen: dict = {}
            anon, signed = await open_session(api), await open_session(api, sign("42"))
            seen["anon_first"] = await api.client.post("/widget/v1/messages", headers=auth(anon),
                                                       json={"input": "one", "request_key": "a-1", **conversation})
            seen["signed_first"] = await api.client.post("/widget/v1/messages", headers=auth(signed),
                                                         json={"input": "one", "request_key": "s-1", **conversation})
            async with working(api.kernel):
                for _ in range(200):
                    rows = await fetch(api.host, "SELECT status FROM runs WHERE client_id = :c AND status NOT IN "
                                       "('completed', 'failed', 'cancelled')", c=api.kernel.host.settings.client_id)
                    if not rows:
                        break
                    await asyncio.sleep(0.05)
            later = time.time() + ttl + 5
            gate.clock = lambda: later
            seen["old_token"] = await api.client.get(f"/widget/v1/runs/{seen['anon_first'].json()['run_id']}", headers=auth(anon))
            anon_again = await open_session(api)
            signed_again = await open_session(api, sign("42", ts=int(later)))
            seen["anon_old_run"] = await api.client.get(f"/widget/v1/runs/{seen['anon_first'].json()['run_id']}", headers=auth(anon_again))
            seen["anon_next"] = await api.client.post("/widget/v1/messages", headers=auth(anon_again),
                                                      json={"input": "two", "request_key": "a-2", **conversation})
            seen["signed_next"] = await api.client.post("/widget/v1/messages", headers=auth(signed_again),
                                                        json={"input": "two", "request_key": "s-2", **conversation})
            seen["runs"] = {row["run_id"]: row for row in await runs(api)}
            return seen

    seen = on_the_host(root, scenario())
    assert seen["old_token"].status_code == 401, "the token is past its expiry"
    session = {key: seen["runs"][seen[key].json()["run_id"]]["session_id"] for key in ("anon_first", "anon_next", "signed_first", "signed_next")}
    subject = {key: seen["runs"][seen[key].json()["run_id"]]["subject_id"] for key in ("anon_first", "anon_next")}
    assert subject["anon_first"] != subject["anon_next"], "a renewed anonymous visitor is a new subject"
    assert session["anon_first"] != session["anon_next"], "so the same conversation id is another, empty session"
    assert seen["anon_old_run"].status_code == 404, "and the earlier answers are not theirs any more"
    assert session["signed_first"] == session["signed_next"], "a signed visitor's conversation goes on"
