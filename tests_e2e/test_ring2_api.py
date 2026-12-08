"""Ring 2 — assembled-stack API smoke (E2E-TEST-SYSTEM §3, offline default).

05.22: the stack is the one host (serve_offline.py), so every call is `/api/...` with a bearer token. The retired
`/v1` serving layer (ext/server.py) is gone with its tests: the brain-model dropdown (`/v1/admin/model`, no route
on the host: see the 05.22 report), the 410 brain-turn stub and the `/v1` 404s; the rest moved here as they were.

The application is UP AND RUNNING (a real spawned HTTP server process); these
tests are the smoke driven against it: the exact sequence the Studio browser
performs, the SSE wire, and the attack paths — plus the logs-are-assertions
closing check. No agentogami imports in the test bodies: everything goes over
the wire, exactly like the UI.
"""

from __future__ import annotations

import hashlib
import json
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest

from serve_offline import REPLY

pytestmark = pytest.mark.ring2


def call(base, method, path, payload=None, headers=None, timeout=30):
    """One JSON call. A host error body is FastAPI's `{"detail": ...}`."""
    data = json.dumps(payload or {}).encode() if method in ("POST", "PUT") else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def why(body):
    """The refusal's words: a product refusal is `{"error": ...}`, a route's own is FastAPI's `{"detail": ...}`."""
    return str(body.get("error") or body.get("detail"))


def sse_collect(base, path, want, *, headers, timeout_s=10.0, last_id="0"):
    """Minimal SSE client: attach with Last-Event-ID so the ring replays from
    the start (PLATFORM-CONTRACTS §5.2), collect the first payload per wanted
    event name, stop when all are seen or the deadline passes."""
    import http.client
    u = urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=3)
    got, event_name = {}, None
    try:
        conn.request("GET", path, headers={"Accept": "text/event-stream",
                                           "Last-Event-ID": last_id, **headers})
        resp = conn.getresponse()
        deadline = time.time() + timeout_s
        while time.time() < deadline and not set(want) <= set(got):
            try:
                line = resp.readline()
            except socket.timeout:
                continue
            if not line:
                break
            line = line.decode("utf-8", "replace").strip()
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:") and event_name in want \
                    and event_name not in got:
                got[event_name] = json.loads(line[len("data:"):].strip())
    finally:
        conn.close()
    return got


# --------------------------------------------------------------------------- #
# the journey — what the browser does, end to end
# --------------------------------------------------------------------------- #

class TestJourney:
    def test_platform_is_up(self, platform, owner) -> None:
        base, _ = platform
        code, body = call(base, "GET", "/api/healthz")       # no token: the container's health check
        assert code == 200 and body == {"status": "ok"}
        code, home = call(base, "GET", "/api/home", headers=owner)
        assert code == 200 and "agents" in home
        code, _ = call(base, "GET", "/api/home")             # the host serves no one without a token
        assert code == 401

    def test_designer_turn_runs_on_the_one_host_and_the_workspace_wire_serves(self, platform, owner) -> None:
        """The interview, the proposal and the build run on the kernel host: a turn posted to the workspace's
        brain session is claimed by the worker, answered by the scripted model and stored in the canonical
        transcript. A forged confirmation builds nothing (no such route), and the workspace routes (files,
        status) serve their contract shapes."""
        base, _ = platform
        code, out = call(base, "POST", "/api/workspaces", headers=owner)
        ws = out["workspace_id"]
        assert code == 201 and ws.startswith("ws_")

        # -- a designer turn: admitted, claimed, answered, stored --------------
        code, run = call(base, "POST", f"/api/sessions/brain:{ws}/runs", headers=owner,
                         payload={"input": "I run a small shop; answer my emails", "request_key": "e2e-turn-1"})
        assert code in (200, 201, 202) and run["run_id"].startswith("run_")
        deadline = time.time() + 30
        messages = []
        while time.time() < deadline:
            code, transcript = call(base, "GET", f"/api/workspaces/{ws}/brain/transcript", headers=owner)
            messages = transcript.get("messages", []) if code == 200 else []
            if any(m["role"] == "assistant" for m in messages):
                break
            time.sleep(0.25)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[1]["parts"][0]["text"] == REPLY

        # -- a forged confirmation: there is no such route, nothing is built or gated
        code, _ = call(base, "POST", f"/api/workspaces/{ws}/confirmations", headers=owner,
                       payload={"subject": "spec", "subject_ref": "sha256:" + "0" * 64,
                                "decision": "confirm", "request_id": "e2e-retired"})
        assert code in (404, 405)
        code, st = call(base, "GET", f"/api/workspaces/{ws}/status", headers=owner)
        assert code == 200 and not st.get("spec_current")
        assert "user_confirmed" not in json.dumps(st["gates"])

        # -- a brain-authority file write lands and reads back verbatim -------
        spec = json.dumps({"note": "client-written bytes; the kernel host reviews and builds"})
        code, _ = call(base, "PUT", f"/api/workspaces/{ws}/files/design/proposed-spec.json",
                       {"content": spec}, headers=owner)
        assert code == 200
        code, f = call(base, "GET", f"/api/workspaces/{ws}/files/design/proposed-spec.json", headers=owner)
        assert code == 200 and f["content"] == spec
        code, st = call(base, "GET", f"/api/workspaces/{ws}/status", headers=owner)
        assert "spec_valid" not in st["gates"]   # writing bytes proves nothing


# --------------------------------------------------------------------------- #
# the attacks — the forbidden thing REFUSES, over the real wire
# --------------------------------------------------------------------------- #

class TestAttacks:
    """Each attack makes its own workspace: none depends on another test's state."""

    @staticmethod
    def _workspace(base, headers) -> str:
        code, out = call(base, "POST", "/api/workspaces", headers=headers)
        assert code == 201
        return out["workspace_id"]

    def test_another_user_cannot_see_the_workspace(self, platform, owner, ops) -> None:
        """Tenancy at the wire: the operator of the same account is another user, and a workspace it does not own
        is `not found`, on every read, write and stream (S7), exactly as one that does not exist."""
        base, _ = platform
        ws = self._workspace(base, owner)
        for method, path in (("GET", f"/api/workspaces/{ws}/status"),
                             ("GET", f"/api/workspaces/{ws}/files/design/proposed-spec.json"),
                             ("GET", f"/api/workspaces/{ws}/brain/transcript")):
            code, _ = call(base, method, path, headers=ops)
            assert code == 404, (method, path)
        code, _ = call(base, "PUT", f"/api/workspaces/{ws}/files/design/proposed-spec.json",
                       {"content": "{}"}, headers=ops)
        assert code == 404
        _, mine = call(base, "GET", "/api/workspaces", headers=ops)
        assert ws not in json.dumps(mine)

    def test_engine_authority_never_grantable_over_http(self, platform, owner) -> None:
        base, _ = platform
        ws = self._workspace(base, owner)
        code, out = call(base, "PUT", f"/api/workspaces/{ws}/files/status.json",
                         {"content": "{}"}, headers={**owner, "X-Authority": "engine"})
        assert code == 403 and "not grantable" in why(out)

    def test_machine_truth_write_refused_and_recorded(self, platform, owner) -> None:
        """A brain-authority PUT to status.json: 403 AND an
        authority_violation event lands on the workspace stream — the attempt
        is recorded, not just refused (PLATFORM-CONTRACTS §2.2/T1)."""
        base, _ = platform
        ws = self._workspace(base, owner)
        code, out = call(base, "PUT", f"/api/workspaces/{ws}/files/status.json",
                         {"content": "{}"}, headers=owner)     # default authority: brain
        assert code == 403 and "refused" in why(out)
        got = sse_collect(base, f"/api/workspaces/{ws}/events", want={"authority_violation"}, headers=owner)
        assert got["authority_violation"]["data"]["path"] == "status.json"

    def test_flight_recorder_not_writable_over_http(self, platform, owner) -> None:
        """The brain must not be able to falsify its own recorder via the
        files wire either (constitution rule 7 at the HTTP seam)."""
        base, _ = platform
        ws = self._workspace(base, owner)
        code, out = call(base, "PUT", f"/api/workspaces/{ws}/files/transcripts/brain.jsonl",
                         {"content": "[]"}, headers=owner)
        assert code == 403


# --------------------------------------------------------------------------- #
# the vault surface (Sprint 4 — VAULT-AND-CONNECTORS §§2-7 over the wire)
# --------------------------------------------------------------------------- #

class TestVault:
    def test_store_test_introspect_journey(self, platform, owner, tmp_path) -> None:
        """The §6 sequence exactly as the UI drives it: value enters ONCE via
        the direct-to-vault field; test_connection flips the gate; metadata
        and introspection never echo the value or any row data."""
        import sqlite3
        base, _ = platform
        canary = "cnry-ring2-e5d4c3b2a1-dsn"
        db = tmp_path / "shop.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY,"
                         " who TEXT)")
            conn.execute("INSERT INTO orders (who) VALUES (?)", (canary,))
            conn.commit()
        _, out = call(base, "POST", "/api/workspaces", headers=owner)
        ws = out["workspace_id"]
        code, out = call(base, "POST", f"/api/workspaces/{ws}/vault/secrets", headers=owner,
                         payload={"name": "shop-db", "kind": "db_dsn",
                                  "value": f"sqlite:///{db.as_posix()}?mode=ro"})
        assert code == 201 and out["ref"].startswith(f"secret_ref://{ws}/")
        code, verdict = call(base, "POST", f"/api/workspaces/{ws}/connections/test", headers=owner,
                             payload={"name": "shop-db"})
        assert code == 200 and verdict["ok"] is True
        _, status = call(base, "GET", f"/api/workspaces/{ws}/status", headers=owner)
        gate = status["gates"]["connection_tested"]
        assert gate["state"] == "passed" \
            and gate["verified_by"] == "connection_test_passed"
        code, listed = call(base, "GET", f"/api/workspaces/{ws}/vault", headers=owner)
        assert code == 200 and listed["secrets"][0]["last_test"]["ok"] is True
        assert "mode=ro" not in json.dumps(listed)      # the DSN never echoes
        code, schema = call(base, "POST", f"/api/workspaces/{ws}/connections/introspect", headers=owner,
                            payload={"name": "shop-db"})
        assert code == 200
        assert schema["schemas"][0]["tables"][0]["name"] == "orders"
        assert canary not in json.dumps(schema)         # counts, NO row data

    def test_writable_credential_refused_with_fix(self, platform, owner, tmp_path) -> None:
        """V4 over the wire: a writable DSN fails with the read-only fix."""
        import sqlite3
        base, _ = platform
        db = tmp_path / "rw.sqlite"
        sqlite3.connect(db).close()
        _, out = call(base, "POST", "/api/workspaces", headers=owner)
        ws = out["workspace_id"]
        call(base, "POST", f"/api/workspaces/{ws}/vault/secrets", headers=owner,
             payload={"name": "rw-db", "kind": "db_dsn", "value": f"sqlite:///{db.as_posix()}"})
        code, verdict = call(base, "POST", f"/api/workspaces/{ws}/connections/test", headers=owner,
                             payload={"name": "rw-db"})
        assert code == 200 and verdict["ok"] is False
        assert "read-only" in why(verdict)
        _, status = call(base, "GET", f"/api/workspaces/{ws}/status", headers=owner)
        assert status["gates"]["connection_tested"]["state"] == "failed"

    def test_revoked_ref_refuses_with_fix_over_wire(self, platform, owner) -> None:
        """V3 over the wire: a revoked reference is refused with a 400 (§7.2)."""
        base, _ = platform
        _, out = call(base, "POST", "/api/workspaces", headers=owner)
        ws = out["workspace_id"]
        # A secret declares its destination since pass 3 (G2-sbx-C2), and the test
        # probes only it, so declare one: without it the refusal is "no declared
        # destination", before the revoked check this test is about
        call(base, "POST", f"/api/workspaces/{ws}/vault/secrets", headers=owner,
             payload={"name": "tg", "kind": "token", "value": "tok-0123456789",
                      "destination": "http://127.0.0.1:1"})
        call(base, "POST", f"/api/workspaces/{ws}/vault/secrets/tg/revoke", headers=owner, payload={})
        code, out = call(base, "POST", f"/api/workspaces/{ws}/connections/test", headers=owner,
                         payload={"name": "tg", "base_url": "http://127.0.0.1:1"})
        # The host names what to check and never quotes the refusal's detail (I11), so the "re-enter" words of the
        # retired /v1 wire are gone: the refusal is a 400, and the list says the secret is revoked.
        assert code == 400 and "refused" in why(out)
        code, listed = call(base, "GET", f"/api/workspaces/{ws}/vault", headers=owner)
        assert code == 200 and "revoked" in json.dumps(listed["secrets"][0]).lower()


# --------------------------------------------------------------------------- #
# the moat surface (Queue 6 — EVAL-CONTRACT §7 feedback + telemetry over wire)
# --------------------------------------------------------------------------- #

class TestMoat:
    def test_feedback_and_telemetry(self, platform, owner) -> None:
        base, _ = platform
        _, out = call(base, "POST", "/api/workspaces", headers=owner)
        ws = out["workspace_id"]
        code, fb = call(base, "POST", f"/api/workspaces/{ws}/feedback", headers=owner,
                        payload={"rating": "down", "comment": "wrong order answered"})
        assert code == 201 and fb["feedback_id"].startswith("fb_")
        code, listing = call(base, "GET", f"/api/workspaces/{ws}/feedback", headers=owner)
        assert code == 200 and listing["feedback"][0]["rating"] == "down"
        # a bad rating is refused (the host's body schema names the field):
        code, err = call(base, "POST", f"/api/workspaces/{ws}/feedback", headers=owner,
                         payload={"rating": "meh"})
        assert code == 422 and "rating" in json.dumps(err)
        # telemetry summarizes counts (no built agent yet → usage null):
        code, tele = call(base, "GET", f"/api/workspaces/{ws}/telemetry", headers=owner)
        assert code == 200
        assert tele["feedback"]["down"] == 1 and tele["feedback"]["total"] == 1
        assert tele["golden_cases"] == 0


# --------------------------------------------------------------------------- #
# logs are assertions (§2.3) — runs last in this module by name ordering
# --------------------------------------------------------------------------- #

class TestZZLogs:
    def test_backend_log_has_no_failure_marks(self, platform) -> None:
        _, st = platform
        st.assert_clean_logs("backend")
