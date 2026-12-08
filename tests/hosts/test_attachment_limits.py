"""Upload limits (owner, 2026-11-03; 's 4 files and 25 MiB, 's admin, 's paid): one 25 MiB file uploads, a body over the
upload route's cap is 413 before it is read, every other route keeps its 10 MB cap, and the file COUNT is the caller's own: 4 for most,
8 for an admin or a paid account, enforced on the server (the upload route and both run-start routes), never only in Studio.

Attack-asserting, from the contract: the forbidden thing (a 5th file for a free account, a 9th for anyone, a body past the cap, a JSON
body past 10 MB) is REFUSED and nothing is stored. The wire contract is `tests/contracts/test_generated_wire.py`; the browser's side is
`ui/e2e/attachments.spec.ts`.
"""
import asyncio
import dataclasses
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from agentogami.contracts import Cost, Principal, PrincipalKind
from agentogami.hosts.attachments import (
    MAX_CONCURRENT_UPLOADS, MAX_FILES, MAX_FILES_ELEVATED, UPLOAD_RETRY_AFTER_S, AttachmentLimits, UploadSlots, attachment_limit,
    upload_body_cap)
from agentogami.hosts.package import _nginx, _upload_body_bytes
from agentogami.kernel.budget import PeriodAllowances
from agentogami.kernel.dispatch.attachments import MAX_FILE_SIZE
from agentogami.kernel.runtime import OPERATOR_SCOPE
from agentogami.kernel.state import tables
from agentogami.testing.db import run_async

from test_api import ALICE, BOB, CAROL, OPS, api_client, api_db, on_the_host, serving  # noqa: F401
from test_attachment_uploads import pdf_bytes
from wiring_harness import edit_yaml, settings_for


def text_files(count, prefix="note"):
    return [("files", (f"{prefix}-{i}.txt", f"Document number {i}.".encode(), "text/plain")) for i in range(count)]


def padded_pdf(size):
    """A valid PDF of exactly `size` bytes (a comment before EOF), so the upload is the real size without a huge converted text."""
    raw = pdf_bytes()
    head, tail = raw.rsplit(b"\nstartxref\n", 1)
    out = head + b"\n%" + b"x" * (size - len(raw) - 3) + b"\n\nstartxref\n" + tail
    assert len(out) == size
    return out


async def stored(api, session_id):
    async with api.host.engine.connect() as connection:
        return (await connection.execute(select(func.count()).select_from(tables.attachment_sources).where(
            tables.attachment_sources.c.session_id == session_id))).scalar_one()


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")


# --- the 413: one big file uploads; a body past the route's cap does not; JSON routes keep 10 MB -------------------------------


@pytest.mark.postgres
def test_a_single_25_mib_file_and_a_20_mib_file_upload_through_the_real_app(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            for size, session in ((25 * 1024 * 1024, "one-25"), (20 * 1024 * 1024, "one-20")):
                sent = await api.client.post(f"/api/sessions/{session}/attachments", headers=ALICE,
                    files=[("files", ("report.pdf", padded_pdf(size), "application/pdf"))])
                assert sent.status_code == 201, sent.text
                assert sent.json()[0]["name"] == "report.pdf"
            # the per-file limit stays the server's own: 25 MiB + 1 byte is 413 and stores nothing
            over = await api.client.post("/api/sessions/one-26/attachments", headers=ALICE,
                files=[("files", ("big.txt", b"x" * (25 * 1024 * 1024 + 1), "text/plain"))])
            assert over.status_code == 413, over.text
            assert await stored(api, "one-26") == 0

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_body_over_the_upload_cap_is_413_before_any_of_it_is_read_and_a_json_route_keeps_10_mb(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    upload_cap = upload_body_cap(settings.max_body_bytes)

    async def unread():
        raise AssertionError("an over-cap body was read")
        yield b""

    async def scenario():
        async with serving(settings, root) as api:
            refused = await api.client.post("/api/sessions/cap/attachments", content=unread(),
                headers={**ALICE, "content-type": "multipart/form-data; boundary=x", "content-length": str(upload_cap + 1)})
            assert refused.status_code == 413, refused.text
            # a JSON route: 10,000,001 bytes is refused, with nothing stored; the same size is fine for the upload route's cap
            body = b'{"input": "' + b"a" * settings.max_body_bytes + b'", "request_key": "k-json-cap"}'
            json_refused = await api.client.post("/api/sessions/json-cap/runs", content=body,
                headers={**ALICE, "content-type": "application/json"})
            assert json_refused.status_code == 413, json_refused.text[:200]
            other = await api.client.post("/api/sessions/json-cap/attachments", content=b"", headers={
                **ALICE, "content-type": "application/json"})
            assert other.status_code == 422   # past the guard (not 413): the route's own rule, with the same small body
            assert await stored(api, "cap") == 0

    on_the_host(root, scenario())


# --- the count: 4 for most, 8 for an admin or a paid account -----------------------------------------------------------------


@pytest.mark.postgres
def test_a_free_account_may_send_4_files_and_is_refused_a_5th_with_nothing_stored(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            shown = await api.client.get("/api/attachments/limits", headers=ALICE)
            assert shown.status_code == 200 and shown.json() == {"max_files": 4, "max_file_bytes": MAX_FILE_SIZE}
            assert (await api.client.get("/api/attachments/limits")).status_code == 401
            ok = await api.client.post("/api/sessions/free-4/attachments", headers=ALICE, files=text_files(4))
            assert ok.status_code == 201 and len(ok.json()) == 4, ok.text
            refused = await api.client.post("/api/sessions/free-5/attachments", headers=ALICE, files=text_files(5))
            assert refused.status_code == 422 and "at most 4 files" in refused.text, refused.text
            assert await stored(api, "free-5") == 0, "a refused batch publishes none of its files"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_an_admin_may_send_8_files_and_is_refused_the_9th(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            for who in (OPS, CAROL):   # an operator of the client's own account, and an operator of another account
                assert (await api.client.get("/api/attachments/limits", headers=who)).json()["max_files"] == 8
            ok = await api.client.post("/api/sessions/admin-8/attachments", headers=OPS, files=text_files(8))
            assert ok.status_code == 201 and len(ok.json()) == 8, ok.text
            refused = await api.client.post("/api/sessions/admin-9/attachments", headers=OPS, files=text_files(9))
            assert refused.status_code == 422 and "at most 8 files" in refused.text, refused.text
            assert await stored(api, "admin-9") == 0

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_paid_comped_account_may_send_8_files_and_a_free_one_on_the_same_host_only_4(api_db, tmp_path):
    root = api_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda raw: raw["budget"].update(per_deployment_day=5000))
    edit_yaml(root / "deploy" / "dev.yaml", lambda raw: raw.update(budget={"principal_day": {"currency": "USD", "amount": 2_000_000}}))
    # the plan file names t1 (ALICE and BOB's account) as comped: the same list the day caps and `Billing.comped` read
    (root / "deploy" / "dev.plans.yaml").write_text(
        "paid:\n  day: {currency: USD, amount: 50000000}\n  accounts: [t1]\n", encoding="utf-8")
    settings = dataclasses.replace(settings_for(api_db, tmp_path, root), client_id="client-of-this-test")

    async def scenario():
        async with serving(settings, root) as api:
            assert (await api.client.get("/api/attachments/limits", headers=ALICE)).json()["max_files"] == 8
            ok = await api.client.post("/api/sessions/paid-8/attachments", headers=ALICE, files=text_files(8))
            assert ok.status_code == 201 and len(ok.json()) == 8, ok.text
            refused = await api.client.post("/api/sessions/paid-9/attachments", headers=ALICE, files=text_files(9))
            assert refused.status_code == 422 and "at most 8 files" in refused.text
            assert await stored(api, "paid-9") == 0

    on_the_host(root, scenario())


REFS = [f"{i:032x}" for i in range(1, 10)]


async def admitted_refs(api, run_id):
    async with api.host.engine.connect() as connection:
        payload = (await connection.execute(text(
            "SELECT payload FROM outbox_events WHERE run_id = :run AND type = 'run.admitted'"), {"run": run_id})).scalar_one()
    return payload["attachment_refs"]


async def uploaded(api, who, session, count):
    sent = await api.client.post(f"/api/sessions/{session}/attachments", headers=who, files=text_files(count, session[:6]))
    assert sent.status_code == 201 and len(sent.json()) == count, sent.text
    return [item["artifact_ref"] for item in sent.json()]


@pytest.mark.postgres
def test_an_admin_uploads_8_real_files_and_starts_a_run_with_all_8_on_both_start_routes(api_db, tmp_path, monkeypatch):
    """The ratchet of the review's critical finding: the run-admitted payload (`RunAdmittedPayload`) had its own bound of 4, so 5 to 8
    real refs passed every host check and then failed at `outbox.prepare_payload` as a 500. This takes REAL refs through admission."""
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            session = "eight-refs"
            refs = await uploaded(api, OPS, session, 8)
            started = await api.client.post(f"/api/sessions/{session}/runs", headers=OPS,
                json={"input": "Read all eight.", "request_key": "k-8-session", "attachment_refs": refs})
            assert started.status_code == 202, started.text
            assert await admitted_refs(api, started.json()["run_id"]) == refs
            # POST /api/workspaces/{id}/agent/runs: a built agent needs the whole build journey, so the route's hand-off to the runtime
            # is recorded instead (the admission itself, with 8 real refs, is the session route's run just above: the same
            # `_start_authenticated`)
            workspace = (await api.client.post("/api/workspaces", json={}, headers=OPS)).json()["workspace_id"]
            agent_refs = await uploaded(api, OPS, f"agent:{workspace}", 8)
            handed = []

            async def record(principal, session_id, input, request_key, supersede=False, **more):
                handed.append((session_id, list(more["attachment_refs"])))
                return "run_recorded"
            monkeypatch.setattr(api.kernel.runtime, "_start_authenticated", record)
            designed = await api.client.post(f"/api/workspaces/{workspace}/agent/runs", headers=OPS,
                json={"input": "Read all eight.", "request_key": "k-8-agent", "attachment_refs": agent_refs, "mode": "chat"})
            assert designed.status_code == 202, designed.text
            assert handed == [(f"agent:{workspace}", agent_refs)]

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_run_start_names_at_most_the_callers_own_number_of_attachments_on_both_routes(api_db, tmp_path):
    """The count is checked where a message is sent, not only where files are uploaded: a conversation can collect files over
    several uploads, so the start routes are the real per-message gate. Past the count check an unknown ref is the foreign 404."""
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            workspace = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            admin_workspace = (await api.client.post("/api/workspaces", json={}, headers=OPS)).json()["workspace_id"]
            routes = {"session": ("/api/sessions/start-limits/runs", "/api/sessions/start-limits-admin/runs"),
                      "agent": (f"/api/workspaces/{workspace}/agent/runs", f"/api/workspaces/{admin_workspace}/agent/runs")}

            async def start(url, who, count, key):
                return await api.client.post(url, headers=who,
                    json={"input": "Read these.", "request_key": key, "attachment_refs": REFS[:count], "mode": "chat"})

            for name, (free_url, admin_url) in routes.items():
                free_5 = await start(free_url, ALICE, 5, f"k-free-5-{name}")
                assert free_5.status_code == 422 and "at most 4 files" in free_5.text, (name, free_5.text)
                free_4 = await start(free_url, ALICE, 4, f"k-free-4-{name}")
                assert free_4.status_code != 422, (name, free_4.text)   # past the count check: the refs are unknown (404), or no agent is built (400)
                admin_8 = await start(admin_url, OPS, 8, f"k-admin-8-{name}")
                assert admin_8.status_code != 422, (name, admin_8.text)
                admin_9 = await start(admin_url, OPS, 9, f"k-admin-9-{name}")
                assert admin_9.status_code == 422, (name, admin_9.text)   # the ceiling: the body itself is refused
            async with api.host.engine.connect() as connection:
                started = (await connection.execute(select(func.count()).select_from(tables.runs).where(
                    tables.runs.c.session_id.like("start-limits%") | tables.runs.c.session_id.like("agent:%")))).scalar_one()
            assert started == 0, "a refused start admits no run"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_retry_of_an_already_admitted_start_is_answered_after_the_plan_ended_but_a_new_message_is_refused(api_db, tmp_path, monkeypatch):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            refs = await uploaded(api, OPS, "downgrade", 6)
            body = {"input": "Read six.", "request_key": "k-downgrade", "attachment_refs": refs}
            first = await api.client.post("/api/sessions/downgrade/runs", headers=OPS, json=body)
            assert first.status_code == 202, first.text

            async def free(kernel, principal):
                return MAX_FILES
            monkeypatch.setattr("agentogami.hosts.attachments.attachment_limit", free)   # the account is no longer admin or paid
            retry = await api.client.post("/api/sessions/downgrade/runs", headers=OPS, json=body)
            assert retry.status_code == 202 and retry.json() == first.json(), "the same key is answered by its run, not a 422"
            fresh = await api.client.post("/api/sessions/downgrade/runs", headers=OPS, json={**body, "request_key": "k-new-message"})
            assert fresh.status_code == 422 and "at most 4 files" in fresh.text, fresh.text

    on_the_host(root, scenario())


# --- the uploads in flight: bounded in the process and per person --------------------------------------------------------------


def test_upload_slots_bound_the_process_and_each_person_and_free_on_leave():
    slots = UploadSlots()
    a, b, c = principal("t1"), principal("t2"), principal("t3")
    assert slots.enter(a) and not slots.enter(a), "one per person"
    assert slots.enter(b) and not slots.enter(c), f"{MAX_CONCURRENT_UPLOADS} in the process"
    slots.leave(a)
    assert slots.enter(c) and not slots.enter(a)
    for who in (b, c):
        slots.leave(who)
    assert slots.running == 0 and slots.by_principal == {}, "nothing is kept once every upload has left"


@pytest.mark.postgres
def test_a_second_upload_of_one_person_and_a_third_in_the_process_are_429_with_retry_after_and_the_slot_frees(api_db, tmp_path):
    import asyncio
    root = api_client(tmp_path)

    def multipart(release, name):
        async def body():
            yield (f'--B\r\nContent-Disposition: form-data; name="files"; filename="{name}.txt"\r\n\r\nHeld text.').encode()
            await release.wait()
            yield b"\r\n--B--\r\n"
        return body()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            release = asyncio.Event()
            headers = {"content-type": "multipart/form-data; boundary=B"}
            held = [asyncio.create_task(api.client.post(f"/api/sessions/held-{who}/attachments", content=multipart(release, who),
                                                        headers={**token, **headers}))
                    for who, token in (("alice", ALICE), ("ops", OPS))]
            slots = api.client._transport.app.state.upload_slots
            for _ in range(200):   # both are inside the route, past authentication, with their slot taken
                if slots.running == 2:
                    break
                await asyncio.sleep(0.05)
            assert slots.running == 2
            same = await api.client.post("/api/sessions/held-again/attachments", headers=ALICE, files=text_files(1))
            assert same.status_code == 429 and same.headers["retry-after"] == str(UPLOAD_RETRY_AFTER_S), same.text
            assert "Another upload is in progress" in same.text
            third = await api.client.post("/api/sessions/held-third/attachments", headers=BOB, files=text_files(1))
            assert third.status_code == 429 and third.headers["retry-after"] == str(UPLOAD_RETRY_AFTER_S), third.text
            assert "The host is busy with other uploads" in third.text
            assert await stored(api, "held-again") == 0 and await stored(api, "held-third") == 0
            release.set()
            done = await asyncio.gather(*held)
            assert [r.status_code for r in done] == [201, 201], [r.text for r in done]
            after = await api.client.post("/api/sessions/held-after/attachments", headers=ALICE, files=text_files(1))
            assert after.status_code == 201, "the slots are free again once the uploads end"

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_the_upload_slot_is_released_on_every_failure_path(api_db, tmp_path):
    """Round 2 review: a 413 mid-stream, a 422 for a 5th file, a truncated body, a body that raises and a cancelled request each give
    the slot back, so the person can upload again afterwards."""
    root = api_client(tmp_path)
    headers = {"content-type": "multipart/form-data; boundary=B"}

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            slots = api.client._transport.app.state.upload_slots

            async def big():   # a chunked file part over 25 MiB (no Content-Length, so the guard's header check does not stop it)
                yield b'--B\r\nContent-Disposition: form-data; name="files"; filename="big.txt"\r\n\r\n'
                for _ in range(26):
                    yield b"x" * (1024 * 1024)
                yield b"\r\n--B--\r\n"
            r = await api.client.post("/api/sessions/leak-413/attachments", content=big(), headers={**ALICE, **headers})
            assert r.status_code == 413, r.text
            assert slots.running == 0 and slots.by_principal == {}, ("413", slots.running, slots.by_principal)

            r = await api.client.post("/api/sessions/leak-422/attachments", headers=ALICE, files=text_files(5))
            assert r.status_code == 422, r.text
            assert slots.running == 0 and slots.by_principal == {}, ("422", slots.running)

            async def truncated():
                yield b'--B\r\nContent-Disposition: form-data; name="files"; filename="t.txt"\r\n\r\nhalf'
            r = await api.client.post("/api/sessions/leak-trunc/attachments", content=truncated(), headers={**ALICE, **headers})
            assert r.status_code == 422, r.text
            assert slots.running == 0, ("truncated", slots.running)

            async def broken():
                yield b'--B\r\nContent-Disposition: form-data; name="files"; filename="b.txt"\r\n\r\nsome'
                raise ConnectionResetError("client went away")
            try:
                await api.client.post("/api/sessions/leak-broken/attachments", content=broken(), headers={**ALICE, **headers})
            except Exception:
                pass   # a stream that raises may reach the caller as that error: either way the slot must be free
            assert slots.running == 0 and slots.by_principal == {}, ("broken", slots.running)

            release = asyncio.Event()

            async def held():
                yield b'--B\r\nContent-Disposition: form-data; name="files"; filename="h.txt"\r\n\r\nheld'
                await release.wait()
                yield b"\r\n--B--\r\n"
            task = asyncio.create_task(api.client.post("/api/sessions/leak-cancel/attachments", content=held(), headers={**OPS, **headers}))
            for _ in range(200):
                if slots.running == 1:
                    break
                await asyncio.sleep(0.05)
            assert slots.running == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert slots.running == 0 and slots.by_principal == {}, ("cancel", slots.running)

            after = await api.client.post("/api/sessions/leak-after/attachments", headers=ALICE, files=text_files(1))
            assert after.status_code == 201, after.text

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_reused_request_key_after_a_downgrade_cannot_carry_other_refs_or_another_session(api_db, tmp_path, monkeypatch):
    """Round 2 review: the already-admitted bypass of the count check is only for the SAME message; a reused key with other refs, other
    input or another session reaches the runtime's fingerprint check and admits nothing."""
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            refs = await uploaded(api, OPS, "reuse", 8)
            body = {"input": "Read six.", "request_key": "k-reuse", "attachment_refs": refs[:6]}
            first = await api.client.post("/api/sessions/reuse/runs", headers=OPS, json=body)
            assert first.status_code == 202, first.text

            async def free(kernel, principal):
                return MAX_FILES
            monkeypatch.setattr("agentogami.hosts.attachments.attachment_limit", free)
            other_refs = await api.client.post("/api/sessions/reuse/runs", headers=OPS, json={**body, "attachment_refs": refs})
            other_input = await api.client.post("/api/sessions/reuse/runs", headers=OPS, json={**body, "input": "new message"})
            refs_b = await uploaded(api, OPS, "reuse-b", 4)
            other_session = await api.client.post("/api/sessions/reuse-b/runs", headers=OPS,
                json={**body, "attachment_refs": refs_b + refs_b[:2]})
            for refused in (other_refs, other_input, other_session):
                assert refused.status_code != 202, refused.text
            async with api.host.engine.connect() as connection:
                admitted = (await connection.execute(select(func.count()).select_from(tables.runs).where(
                    tables.runs.c.session_id.in_(["reuse", "reuse-b"])))).scalar_one()
            assert admitted == 1, "only the first message was admitted"

    on_the_host(root, scenario())


def test_a_long_name_is_shortened_in_its_stem_and_keeps_its_suffix():
    from agentogami.kernel.dispatch.attachments import MAX_NAME_CHARS, display_name
    persian = "قرارداد همکاری " * 20 + ".pdf"   # about 300 characters of Persian
    shown = display_name(persian)
    assert len(shown) <= MAX_NAME_CHARS and shown.endswith(".pdf") and shown.startswith("قرارداد")
    assert display_name("a/b\\" + "x" * 200 + ".DOCX").endswith(".DOCX")
    assert display_name("notes.txt") == "notes.txt" and display_name("dir/My   file.md") == "My file.md"
    assert display_name("y" * 200) == "y" * MAX_NAME_CHARS   # no suffix to keep


@pytest.mark.postgres
def test_a_200_character_persian_pdf_name_is_stored_with_its_suffix_and_is_read_as_a_pdf(api_db, tmp_path):
    """Review round 5: the display name was cut at 120 characters and lost `.pdf`, so `extract_document` refused the stored name as an
    unsupported format and the ingest skipped the file."""
    from agentogami.capabilities.knowledge.ingest import extract_document
    root = api_client(tmp_path)
    name = ("قرارداد همکاری " * 14)[:196] + ".pdf"
    assert len(name) == 200

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            raw = pdf_bytes("Persian contract text.")
            sent = await api.client.post("/api/sessions/long-name/attachments", headers=ALICE, files=[("files", (name, raw, "application/pdf"))])
            assert sent.status_code == 201, sent.text
            stored = sent.json()[0]["name"]
            assert stored.endswith(".pdf") and len(stored) <= 120, stored
            assert "Persian contract text" in await extract_document(raw, stored)

    on_the_host(root, scenario())


def test_the_two_busy_sentences_say_which_limit_was_hit():
    slots = UploadSlots()
    a, b, c = principal("t1"), principal("t2"), principal("t3")
    assert slots.busy(a) is None
    slots.enter(a)
    assert slots.busy(a) == "person"
    slots.enter(b)
    assert slots.busy(c) == "process" and slots.busy(a) == "person"


# --- `attachment_limit` on its own: who counts as admin or paid ---------------------------------------------------------------


def principal(tenant, *scopes, client="deployment", user="u1"):
    return Principal(client_id=client, tenant_id=tenant, subject_id=user, kind=PrincipalKind.USER, scopes=frozenset(scopes))


def member(account, admin, user="u1"):
    """A registry person: what `attachment_limit` reads is their own identity's client, account and user."""
    mine = principal(account, user=user)
    return SimpleNamespace(account=account, admin=admin, allowed=SimpleNamespace(identity=SimpleNamespace(principal=mine)))


def kernel_of(*, people=None, allowances=None, saved=None):
    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(session=None)

    return SimpleNamespace(
        identity=None if people is None else SimpleNamespace(people=lambda: people),
        budget=None if allowances is None else SimpleNamespace(allowances=allowances),
        host=SimpleNamespace(units=units), saved=saved)


def limit(kernel, who, monkeypatch, saved=None):
    async def read_caps(uow, client_id):
        return saved
    monkeypatch.setattr("agentogami.kernel.budget.caps.read_caps", read_caps)
    return run_async(attachment_limit(kernel, who))


def test_admin_by_the_identity_registry_is_the_person_not_the_account(monkeypatch):
    kernel = kernel_of(people=[member("shared", True, "adm"), member("shared", False, "peer"), member("acct-plain", False)])
    assert limit(kernel, principal("shared", user="adm"), monkeypatch) == MAX_FILES_ELEVATED   # Admin by Gmail; no operator scope on this route
    assert limit(kernel, principal("shared", user="peer"), monkeypatch) == MAX_FILES, "another person on an admin's account is not an admin"
    assert limit(kernel, principal("shared", user="adm", client="other-client"), monkeypatch) == MAX_FILES
    assert limit(kernel, principal("acct-plain"), monkeypatch) == MAX_FILES
    assert limit(kernel, principal("acct-stranger"), monkeypatch) == MAX_FILES
    # a person made admin, then removed, is read live: the next request gets 4
    kernel.identity = SimpleNamespace(people=lambda: [member("shared", False, "adm")])
    assert limit(kernel, principal("shared", user="adm"), monkeypatch) == MAX_FILES


def test_only_the_operator_scope_is_elevated_without_a_registry_or_a_paid_list_not_the_deployments_account_or_the_wildcard(monkeypatch):
    kernel = kernel_of()
    assert limit(kernel, principal("t9", OPERATOR_SCOPE), monkeypatch) == MAX_FILES_ELEVATED
    assert limit(kernel, principal("deployment"), monkeypatch) == MAX_FILES, "a person on the deployment's own account is not thereby an admin"
    assert limit(kernel, principal("*"), monkeypatch) == MAX_FILES
    assert limit(kernel, principal("t9", "text.read"), monkeypatch) == MAX_FILES


def test_a_subscribed_or_hand_marked_account_is_paid_and_a_free_one_is_not(monkeypatch):
    from agentogami.kernel.budget.caps import SavedCaps
    from datetime import datetime, timezone
    usd = lambda amount: Cost(amount=amount, currency="USD")  # noqa: E731
    files = PeriodAllowances(principal_day=usd(2_000_000), paid_day=usd(50_000_000))
    saved = SavedCaps(currency="USD", platform_day=None, trial_day=2_000_000, paid_day=50_000_000, paid_accounts=("comped-acct",),
                      revision=1, updated_by="u", updated_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
                      subscribed_accounts=("subscribed-acct",))
    kernel = kernel_of(allowances=files)
    assert limit(kernel, principal("subscribed-acct"), monkeypatch, saved) == MAX_FILES_ELEVATED   # An active subscription
    assert limit(kernel, principal("comped-acct"), monkeypatch, saved) == MAX_FILES_ELEVATED        # the operator's hand-marking
    assert limit(kernel, principal("free-acct"), monkeypatch, saved) == MAX_FILES
    # unsubscribed again: the next request is back to 4
    gone = dataclasses.replace(saved, subscribed_accounts=())
    assert limit(kernel, principal("subscribed-acct"), monkeypatch, gone) == MAX_FILES


def test_a_host_with_no_registry_and_no_budget_gives_only_the_default(monkeypatch):
    assert limit(kernel_of(), principal("t9"), monkeypatch) == MAX_FILES


def test_the_run_admitted_payload_takes_the_kernel_ceiling_of_refs_and_no_more():
    """The review's critical finding, as a unit: the payload's own bound was 4, so 5 to 8 refs failed at `prepare_payload`."""
    from agentogami.kernel.events.registry import RunAdmittedPayload
    base = {"session_id": "s", "spec_hash": "h", "core_release": "r", "policy_revision": 0}
    assert len(RunAdmittedPayload(**base, attachment_refs=["a" * 32] * MAX_FILES_ELEVATED).attachment_refs) == MAX_FILES_ELEVATED
    with pytest.raises(ValueError):
        RunAdmittedPayload(**base, attachment_refs=["a" * 32] * (MAX_FILES_ELEVATED + 1))


def test_the_limits_wire_model_is_strict_and_has_exactly_the_two_fields():
    assert AttachmentLimits(max_files=8, max_file_bytes=MAX_FILE_SIZE).model_dump() == {"max_files": 8, "max_file_bytes": MAX_FILE_SIZE}
    with pytest.raises(Exception):
        AttachmentLimits(max_files="8", max_file_bytes=1)
    with pytest.raises(Exception):
        AttachmentLimits(max_files=8, max_file_bytes=1, admin=True)


# --- a real Google admin through the app: the person, not the account --------------------------------------------------------------


ADMIN = {"email": "adm@example.com", "account": "shared", "user": "adm", "scopes": ["text.read"], "roles": [], "client_staff": False,
         "admin": True}
PEER = {"email": "peer@example.com", "account": "shared", "user": "peer", "scopes": ["text.read"], "roles": [], "client_staff": False}
OTHER = {"email": "other@example.com", "account": "t1", "user": "other", "scopes": ["text.read"], "roles": [], "client_staff": False}


@pytest.mark.postgres
def test_a_google_admin_gets_8_through_the_app_and_a_peer_on_the_same_account_and_the_clients_own_account_get_4(api_db, tmp_path_factory):
    import test_admin_people as people
    tmp = tmp_path_factory.mktemp("limits-people")

    def allow(deploy):
        deploy["identity"]["google"]["allow"] = [ADMIN, PEER, OTHER]

    root = people.people_client(tmp, extra=allow)

    async def scenario():
        async with people.served(api_db, tmp, root) as api:   # the host's client id is t1: OTHER is on the deployment's own account
            for email, expected in ((ADMIN["email"], 8), (PEER["email"], 4), (OTHER["email"], 4)):
                browser = await api.browser(email)
                shown = await browser.get("/api/attachments/limits")
                assert shown.status_code == 200 and shown.json()["max_files"] == expected, (email, shown.text)
            peer = await api.browser(PEER["email"])
            sent = await peer.post("/api/sessions/peer-5/attachments", headers=people.SAFE, files=text_files(5))
            assert sent.status_code == 422 and "at most 4 files" in sent.text, sent.text
            assert await stored(api, "peer-5") == 0
            admin = await api.browser(ADMIN["email"])
            sent = await admin.post("/api/sessions/admin-g8/attachments", headers=people.SAFE, files=text_files(8))
            assert sent.status_code == 201 and len(sent.json()) == 8, sent.text

    people.run(root, scenario())


# --- the packaged nginx: a larger body for the upload route only ---------------------------------------------------------------


def test_the_packaged_nginx_gives_the_upload_route_alone_the_hosts_own_body_cap_and_only_for_post(monkeypatch):
    monkeypatch.delenv("AGENTOGAMI_MAX_BODY_BYTES", raising=False)
    conf = _nginx()
    assert re.findall(r"^    client_max_body_size (\S+);", conf, re.M) == ["10m"], "the server-wide default stays 10m"
    block = re.search(r"location ~ (\S+) \{\n\s+limit_except POST \{\n\s+deny all;\n\s+\}\n\s+client_max_body_size (\d+);", conf)
    assert block, "the upload route has its own location: POST only, with its own cap"
    pattern, cap = block.group(1), int(block.group(2))
    assert cap == _upload_body_bytes() == upload_body_cap(10_000_000) == 10_000_000 + MAX_FILES * MAX_FILE_SIZE
    assert 25 * 1024 * 1024 + 1024 * 1024 < cap < 120 * 1024 * 1024, "holds 25 MiB plus multipart overhead; a direct 210 MB body is refused"
    assert conf.count("client_max_body_size") == 2, "no other location raises its cap"
    for path in ("/api/sessions/s1/attachments", "/api/sessions/brain:ws_123456789abc/attachments", "/api/sessions/agent:ws_1/attachments"):
        assert re.fullmatch(pattern, path), path
    for path in ("/api/sessions/s1/runs", "/api/sessions/a/b/attachments", "/api/sessions/s1/attachments/x", "/api/sessions//attachments",
                 "/api/attachments/limits", "/api/workspaces/w/files/attachments", "/v1/sessions/s1/attachments"):
        assert not re.fullmatch(pattern, path), path
    assert "location /api/ {\n        proxy_pass http://app:" in conf
    upload = conf[conf.index("location ~"):conf.index("location /api/")]
    assert "proxy_pass http://app:" in upload and "add_header" not in upload   # the server-wide security headers still apply


def test_the_nginx_caps_follow_the_instances_own_body_setting(monkeypatch):
    monkeypatch.setenv("AGENTOGAMI_MAX_BODY_BYTES", "50000000")
    conf = _nginx()
    assert re.findall(r"client_max_body_size (\S+);", conf) == ["50000000", str(50_000_000 + MAX_FILES * MAX_FILE_SIZE)]
    assert _nginx(2_000_000).count("client_max_body_size 10m;") == 1
    monkeypatch.setenv("AGENTOGAMI_MAX_BODY_BYTES", "not a number")
    assert re.findall(r"client_max_body_size (\S+);", _nginx())[0] == "10m"
