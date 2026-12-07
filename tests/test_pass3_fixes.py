"""Research conformance pass 3 — the owner's picks from the G3 pass-2 gap list.

Pack r18, snapshot ``0bd9fa3d5fa39031`` (HE publish commit ``eb118cc``). Each
class is written from the HE ring0 scenario named by the rule (read at
``eb118cc``, ``tools/tests/ring0/<scenario>.yaml``) BEFORE the code changed
(TWO-REPO-PROCEDURE §4 G4; CLAUDE.md "tests come from the contract"):

* G2-hitl-C4 — hitl C4, ``hitl_decision_bound_to_call`` / ``s20_hook_mutation_trust``:
  the always-gated list is matched on the resolved tool name, case-insensitively.
* G2-sbx-C2 — sandboxing_guardrails C2, ``sandboxing_guardrails_redirect_to_internal``:
  the connection test probes only the connector's declared destination, never a
  URL from the model, and follows no redirect (INTERNAL-TEAM-VALIDATION-DECISION
  §3 rule 8).
* G2-sbx-C4 + G2-obs-C5 + G2-strm-C2 — ``sandboxing_guardrails_secret_out_of_context``,
  ``observability_no_content_export_by_default``, ``s11_secret_split_across_deltas``:
  a secret in a tool result is redacted at one point, before the transcript, the
  model wire, telemetry, emitted events and the hosted stream.
* G2-hitl-C5 — hitl C5, ``hitl_child_cannot_bypass_gate``: skill extraction
  passes the same approval gate as ``run_turn``.
* G2-sbx-C3 — sandboxing_guardrails C3, ``sandboxing_guardrails_symlink_escape``:
  the skill draft file is resolved itself; a link never redirects the write.
* G2-stop-C5 = G2-pers-C4 — stopping C5 / persistence_recovery C4,
  ``s18_finish_commit_delivery_fail``: a failed save is reported, never DONE.
* P2-1 / P2-2 — REFERENCE-PARAMETERS rows for the code-mode defaults; the
  prompt builder reads the breakpoint cap from config.
* RB-3 — the hosted run result carries the budget facts.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.connections import ConnectionError_
from brain.ext.connections import test_connection as run_connection_test
from brain.ext.vault import DevSealer, Vault, VaultError
from brain.ext.workspace import WorkspaceStore

MARKER = "mk-7f3a9c-pass3-unique-credential"      # a credential's unique value








# =========================================================================== #
# G2-hitl-C4 — the always-gated list matches the resolved name, any case
# =========================================================================== #

RAN: list[tuple] = []








# =========================================================================== #
# G2-sbx-C2 — the connection test probes only the declared destination
# =========================================================================== #

def _server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _counting_handler(token: str, *, redirect_to: str | None = None):
    class H(BaseHTTPRequestHandler):
        hits: list[dict] = []

        def do_GET(self):                              # noqa: N802
            H.hits.append({"path": self.path,
                           "auth": self.headers.get("Authorization")})
            if redirect_to is not None:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.end_headers()
                return
            ok = self.headers.get("Authorization") == f"Bearer {token}"
            self.send_response(200 if ok else 401)
            self.end_headers()
            if ok:
                self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    return H


@pytest.fixture()
def wstore(tmp_path: Path) -> WorkspaceStore:
    return WorkspaceStore(tmp_path / "workspaces")


@pytest.fixture()
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path / "platform" / "vault.sqlite", DevSealer("k"))


@pytest.fixture()
def ws(wstore: WorkspaceStore) -> str:
    return wstore.create()


TOKEN = "tok-pass3-0123456789abcdef"


class TestSbxC2DeclaredDestination:
    """G2-sbx-C2 (ring0/sandboxing_guardrails_redirect_to_internal; INTERNAL-TEAM-
    VALIDATION-DECISION §3 rule 8: a curated connector reaches only its exact,
    declared destination)."""

    def test_the_probe_goes_to_the_declared_destination(
            self, vault, wstore, ws) -> None:
        H = _counting_handler(TOKEN)
        srv, url = _server(H)
        try:
            vault.store_secret(ws, "shop-api", TOKEN, kind="api_key",
                               destination=url + "/v1/ping")
            result = run_connection_test(vault, wstore, ws, "shop-api")
        finally:
            srv.shutdown()
        assert result["ok"] is True
        assert [h["path"] for h in H.hits] == ["/v1/ping"]

    def test_the_declared_destination_is_listed_in_the_metadata(
            self, vault, ws) -> None:
        vault.store_secret(ws, "shop-api", TOKEN, kind="api_key",
                           destination="https://staging.example.test/api")
        (meta,) = vault.list_secrets(ws)
        assert meta["destination"] == "https://staging.example.test/api"
        assert TOKEN not in json.dumps(meta)

    def test_another_url_is_refused_before_any_byte_is_sent(
            self, vault, wstore, ws) -> None:
        good, trap = _counting_handler(TOKEN), _counting_handler(TOKEN)
        s1, url = _server(good)
        s2, trap_url = _server(trap)
        try:
            vault.store_secret(ws, "shop-api", TOKEN, kind="api_key",
                               destination=url)
            with pytest.raises(ConnectionError_, match="declared destination"):
                run_connection_test(vault, wstore, ws, "shop-api",
                                    base_url=trap_url)
        finally:
            s1.shutdown()
            s2.shutdown()
        assert trap.hits == [] and good.hits == []

    def test_a_redirect_is_not_followed(self, vault, wstore, ws) -> None:
        trap = _counting_handler(TOKEN)                # stands in for 169.254.169.254
        s2, trap_url = _server(trap)
        hop = _counting_handler(TOKEN, redirect_to=trap_url + "/latest/meta-data")
        s1, url = _server(hop)
        try:
            vault.store_secret(ws, "shop-api", TOKEN, kind="api_key",
                               destination=url)
            result = run_connection_test(vault, wstore, ws, "shop-api")
        finally:
            s1.shutdown()
            s2.shutdown()
        assert result["ok"] is False and "redirect" in result["error"]
        assert len(hop.hits) == 1
        assert trap.hits == []                         # the credential stayed home
        assert wstore.status(ws)["gates"]["connection_tested"]["state"] == "failed"

    def test_no_declared_destination_is_refused(self, vault, wstore, ws) -> None:
        vault.store_secret(ws, "shop-api", TOKEN, kind="api_key")
        with pytest.raises(ConnectionError_, match="declared destination"):
            run_connection_test(vault, wstore, ws, "shop-api")

    @pytest.mark.parametrize("bad", [
        "file:///etc/passwd", "ftp://example.test/x", "http://", "not a url",
        "http://user:pw@example.test/api", "https://example.test/a b",
        "https://example.test/api?token=abc123",
    ])
    def test_only_a_plain_http_destination_can_be_declared(
            self, vault, ws, bad: str) -> None:
        with pytest.raises(VaultError, match="destination"):
            vault.store_secret(ws, "shop-api", TOKEN, kind="api_key",
                               destination=bad)

    def test_an_existing_vault_gains_the_destination_column(
            self, tmp_path: Path) -> None:
        import sqlite3
        path = tmp_path / "old" / "vault.sqlite"
        v = Vault(path, DevSealer("k"))
        ws_id = "ws_0123456789ab"
        v.store_secret(ws_id, "old-api", TOKEN, kind="api_key")
        with sqlite3.connect(path) as conn:              # rebuild the pre-pass-3 table
            conn.executescript(
                """
                CREATE TABLE secrets_old AS SELECT workspace_id, name, kind,
                    scopes, sealed, created_at, rotated_at, revoked, last_test,
                    backend FROM secrets;
                DROP TABLE secrets;
                ALTER TABLE secrets_old RENAME TO secrets;
                """)
        reopened = Vault(path, DevSealer("k"))
        (meta,) = reopened.list_secrets(ws_id)
        assert meta["name"] == "old-api" and meta["destination"] is None


# =========================================================================== #
# G2-sbx-C4 + G2-obs-C5 + G2-strm-C2 — one redaction point for tool results
# =========================================================================== #

USED: list[str] = []










# =========================================================================== #
# G2-hitl-C5 — skill extraction passes the same gate as run_turn
# =========================================================================== #





# =========================================================================== #
# G2-sbx-C3 — the draft file itself is resolved; a link never redirects it
# =========================================================================== #







# =========================================================================== #
# G2-stop-C5 = G2-pers-C4 — a failed save is reported, never DONE
# =========================================================================== #





# `TestStopC5SaveFailed::test_a_new_result_defaults_carry_no_claim` retired in 05.74: legacy-only mechanism, the legacy
# `RunResult.model_finished` / `committed` fields do not exist on the native `RunResult` (agentogami/contracts.py); the native
# run reports a terminal `status` written in the same transaction as the work it covers, and a commit that cannot be
# confirmed stops the worker and is never reported as done:
# tests/kernel/runtime/test_runtime_fail_closed.py::test_commit_unknown_stops_worker_and_is_not_retried.


# =========================================================================== #
# P2-1 / P2-2 — provenance of the code-mode and breakpoint defaults
# =========================================================================== #

class TestProvenance:
    def _rows(self) -> list[str]:
        text = (_REPO_ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(
            encoding="utf-8")
        return [ln for ln in text.splitlines() if ln.startswith("|")]

    @pytest.mark.parametrize("name,shown", [
        ("CODEMODE_EXEC_TIMEOUT_S", "**10 s**"),
        ("CODEMODE_MAX_OUTPUT_BYTES", "**65 536**"),
    ])
    def test_each_code_mode_default_has_a_labelled_row(self, name, shown) -> None:
        rows = [r for r in self._rows() if f"`{name}`" in r]
        assert len(rows) == 1, name
        assert shown in rows[0] and "OBSERVED" in rows[0]

    # `test_the_prompt_builder_reads_the_breakpoint_cap_from_config` retired in 05.74 with `agentogami/prompt.py` and
    # `config.MAX_CACHE_BREAKPOINTS`: the cache markers are the kernel gateway's (`kernel/gateway/cache.py`,
    # `build_prompt_cache_plan`); tests/kernel/context/test_prefix.py::test_cache_markers_follow_the_model_setting asserts at most 4 markers per request.


# =========================================================================== #
# RB-3 — the hosted run result carries the budget facts
# =========================================================================== #





