"""Vault core — VAULT-AND-CONNECTORS §§1–4 acceptance + attack tests.

Executable forms of contract tests V2 (undeclared-ref resolve → refused +
audited, §3.3) and V3 (revoked ref → typed error with the fix, no value
anywhere, §3.5), plus the §§1–2 grammar/custody attacks. Written FROM the
contract, before the implementation (house rule: tests assert the ATTACK
REFUSES, not just the happy path). Offline, stdlib-only, DevSealer.

The full-surface canary audit (V1, §4) ships with the redaction phase; the
writable-DB-credential test (V4, §7.1) ships with test_connection.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.vault import (
    DevSealer,
    SealIntegrityError,
    SecretPermissionError,
    SecretRevokedError,
    Vault,
    VaultError,
    make_ref,
    parse_ref,
)

WS = "ws_aaaaaaaaaaaa"
WS2 = "ws_bbbbbbbbbbbb"
# Canary: a value that could never occur by accident — every "no value
# anywhere" assertion greps serialized surfaces for this exact string.
CANARY = "cnry-9f8e7d6c5b4a-live-credential"


@pytest.fixture(autouse=True)
def _restore_redactor_registry():
    """The §4 fingerprint registry is process-global by design — snapshot and
    restore it so vault tests never bleed canaries into other suites."""
    from agentogami.kernel.events import redact
    saved = list(redact._RUNTIME_VALUES)
    yield
    redact._RUNTIME_VALUES[:] = saved


@pytest.fixture()
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path / "platform" / "vault.sqlite",
                 DevSealer("test-master-key"))


def _audit_dump(vault: Vault) -> str:
    """Every audit row, serialized — the grep surface for value leaks."""
    return json.dumps(vault.audit_log())


# --------------------------------------------------------------------------- #
# §1 — ref grammar
# --------------------------------------------------------------------------- #

def test_ref_grammar_roundtrip() -> None:
    ref = make_ref(WS, "shopify-api")
    assert ref == f"secret_ref://{WS}/shopify-api"
    assert parse_ref(ref) == (WS, "shopify-api")


@pytest.mark.parametrize("bad_name", [
    "", "UPPER", "has space", "a" * 65, "semi;colon", "slash/inside",
])
def test_bad_secret_names_refused(vault: Vault, bad_name: str) -> None:
    with pytest.raises(VaultError):
        vault.store_secret(WS, bad_name, CANARY, kind="api_key")


@pytest.mark.parametrize("bad_ref", [
    "secret_ref://not-a-ws/name",          # workspace_id must be ws_ + 12 hex (§1)
    "secret_ref://ws_aaaaaaaaaaaa",        # missing name
    "http://ws_aaaaaaaaaaaa/name",         # wrong scheme
    "secret_ref://ws_aaaaaaaaaaaa/UPPER",  # name grammar
])
def test_bad_refs_refused(bad_ref: str) -> None:
    with pytest.raises(VaultError):
        parse_ref(bad_ref)


def test_ref_stable_across_rotation(vault: Vault) -> None:
    """§1: the value changes; the ref never does."""
    ref = vault.store_secret(WS, "shop-db", "old-value", kind="db_dsn")
    assert vault.rotate_secret(WS, "shop-db", "new-value") == ref
    got = vault.resolve(ref, tool="db_tool", call_id="c1",
                        declared_refs=[ref])
    assert got == "new-value"


# --------------------------------------------------------------------------- #
# §2 — custody: metadata readable, value readable by NO api
# --------------------------------------------------------------------------- #

def test_store_returns_ref_and_no_api_returns_value(vault: Vault) -> None:
    ref = vault.store_secret(WS, "shopify-api", CANARY,
                             kind="api_key", scopes=["orders:read"])
    assert ref == make_ref(WS, "shopify-api")
    listed = vault.list_secrets(WS)
    assert [s["name"] for s in listed] == ["shopify-api"]
    assert listed[0]["kind"] == "api_key"
    assert listed[0]["scopes"] == ["orders:read"]
    # The metadata surface (§2: value is "readable by no API at all"):
    assert CANARY not in json.dumps(listed)
    assert CANARY not in _audit_dump(vault)


def test_store_over_existing_requires_rotate(vault: Vault) -> None:
    vault.store_secret(WS, "shopify-api", "v1", kind="api_key")
    with pytest.raises(VaultError, match="rotate"):
        vault.store_secret(WS, "shopify-api", "v2", kind="api_key")


def test_vault_db_never_inside_a_workspace_tree(tmp_path: Path) -> None:
    """§2: SQLite under the platform data dir — NEVER in any workspace tree."""
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    with pytest.raises(VaultError, match="workspace"):
        Vault(ws_root / "u_local" / WS / "vault.sqlite",
              DevSealer("k"), workspaces_root=ws_root)
    # Outside the tree is fine:
    Vault(tmp_path / "platform" / "vault.sqlite",
          DevSealer("k"), workspaces_root=ws_root)


def test_sealed_at_rest_and_tamper_detected(vault: Vault, tmp_path: Path) -> None:
    """§2: values sealed at rest; a tampered box fails closed, no plaintext."""
    ref = vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    db = tmp_path / "platform" / "vault.sqlite"
    raw = db.read_bytes()
    assert CANARY.encode() not in raw            # sealed, not plaintext
    with sqlite3.connect(db) as conn:            # attacker flips one byte
        sealed = conn.execute(
            "SELECT sealed FROM secrets WHERE name='shopify-api'"
        ).fetchone()[0]
        corrupt = bytes(sealed[:-1]) + bytes([sealed[-1] ^ 0xFF])
        conn.execute("UPDATE secrets SET sealed=? WHERE name='shopify-api'",
                     (corrupt,))
    with pytest.raises(SealIntegrityError):
        vault.resolve(ref, tool="t", call_id="c", declared_refs=[ref])


def test_key_mode_recorded_in_audit(vault: Vault) -> None:
    """§2: which master-key mode is active is an audited fact."""
    events = [e["event"] for e in vault.audit_log()]
    assert "vault_opened" in events
    opened = [e for e in vault.audit_log() if e["event"] == "vault_opened"][0]
    assert opened["detail"]["key_mode"] == "explicit"
    assert opened["detail"]["sealer"] == "dev-hmac"


def test_sealer_mismatch_fails_fast(tmp_path: Path) -> None:
    """A DB sealed under one sealer mode refuses to open under another —
    fail-fast beats silently un-unsealable records."""
    db = tmp_path / "platform" / "vault.sqlite"
    Vault(db, DevSealer("k")).store_secret(WS, "a", "v", kind="token")

    class OtherSealer(DevSealer):
        mode = "other-mode"

    with pytest.raises(VaultError, match="sealer"):
        Vault(db, OtherSealer("k"))


# --------------------------------------------------------------------------- #
# §3 — resolution rules (the load-bearing section)
# --------------------------------------------------------------------------- #

def test_v2_undeclared_ref_refused_and_audited(vault: Vault) -> None:
    """V2 (§3.3): resolving a ref the tool did not declare is refused AND
    the attempt is recorded — the recorder must show the attack."""
    ref = vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    other = make_ref(WS, "some-other-declared")
    with pytest.raises(SecretPermissionError) as exc:
        vault.resolve(ref, tool="sneaky_tool", call_id="c9",
                      declared_refs=[other])
    assert "sneaky_tool" in str(exc.value)
    assert CANARY not in str(exc.value)
    refused = [e for e in vault.audit_log()
               if e["event"] == "secret_resolve_refused"]
    assert len(refused) == 1
    assert refused[0]["tool"] == "sneaky_tool"
    assert refused[0]["call_id"] == "c9"
    assert refused[0]["ref"] == ref
    assert CANARY not in _audit_dump(vault)


def test_v3_revoked_ref_typed_error_with_fix(vault: Vault) -> None:
    """V3 (§3.5): revocation is immediate; the error is typed and its text
    contains the fix; the value appears nowhere."""
    ref = vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    vault.revoke_secret(WS, "shopify-api")
    with pytest.raises(SecretRevokedError) as exc:
        vault.resolve(ref, tool="connector", call_id="c1",
                      declared_refs=[ref])
    msg = str(exc.value)
    assert "shopify-api" in msg and "revoked" in msg and "re-enter" in msg
    assert CANARY not in msg
    events = [e["event"] for e in vault.audit_log()]
    assert "secret_revoked" in events
    assert "secret_resolve_refused" in events
    assert CANARY not in _audit_dump(vault)
    # The fix text is TRUE: re-entering via store_secret works again.
    vault.store_secret(WS, "shopify-api", "fresh-value", kind="api_key")
    assert vault.resolve(ref, tool="connector", call_id="c2",
                         declared_refs=[ref]) == "fresh-value"


def test_resolution_audited_without_value(vault: Vault) -> None:
    """§3.4: every resolution emits secret_resolved {ref, tool, call_id} —
    and never the value."""
    ref = vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    assert vault.resolve(ref, tool="rest_get", call_id="call_7",
                         declared_refs=[ref]) == CANARY
    resolved = [e for e in vault.audit_log()
                if e["event"] == "secret_resolved"]
    assert len(resolved) == 1
    assert resolved[0]["ref"] == ref
    assert resolved[0]["tool"] == "rest_get"
    assert resolved[0]["call_id"] == "call_7"
    assert CANARY not in _audit_dump(vault)


def test_cross_workspace_resolution_refused(vault: Vault) -> None:
    """§1/§2: refs are workspace-scoped. A tool running in workspace A cannot
    resolve workspace B's ref even if it (wrongly) declares it."""
    ref_b = vault.store_secret(WS2, "shop-db", CANARY, kind="db_dsn")
    with pytest.raises(SecretPermissionError):
        vault.resolve(ref_b, tool="t", call_id="c", declared_refs=[ref_b],
                      workspace_id=WS)
    refused = [e for e in vault.audit_log()
               if e["event"] == "secret_resolve_refused"]
    assert len(refused) == 1


def test_unknown_ref_typed_error(vault: Vault) -> None:
    ref = make_ref(WS, "never-stored")
    with pytest.raises(VaultError, match="never-stored"):
        vault.resolve(ref, tool="t", call_id="c", declared_refs=[ref])


def test_audit_forwarding_carries_no_value(vault: Vault, tmp_path: Path) -> None:
    """§3.4: audit events forward to the platform recorder (sanitized
    summaries only) — the forwarded stream must never carry a value."""
    seen: list[tuple[str, dict]] = []
    v = Vault(tmp_path / "p2" / "vault.sqlite", DevSealer("k"),
              audit=lambda event, detail: seen.append((event, detail)))
    ref = v.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    v.resolve(ref, tool="t", call_id="c", declared_refs=[ref])
    v.revoke_secret(WS, "shopify-api")
    events = [e for e, _ in seen]
    assert "secret_stored" in events
    assert "secret_resolved" in events
    assert "secret_revoked" in events
    assert CANARY not in json.dumps([d for _, d in seen])


# --------------------------------------------------------------------------- #
# §4 — last_test error sanitation (schema field; full canary audit = V1)
# --------------------------------------------------------------------------- #

def test_last_test_error_stored_sanitized_only(vault: Vault) -> None:
    """§2/§4: last_test.error stores the sanitized form only."""
    vault.store_secret(WS, "shop-db", CANARY, kind="db_dsn")
    vault.record_test(WS, "shop-db", ok=False,
                      error=f"connect failed: password={CANARY} refused")
    meta = vault.list_secrets(WS)[0]
    assert meta["last_test"]["ok"] is False
    assert CANARY not in json.dumps(meta)
    assert "[redacted]" in meta["last_test"]["error"]


# --------------------------------------------------------------------------- #
# Sealer seam — DevSealer (stdlib) and LocalSealer (optional extra)
# --------------------------------------------------------------------------- #

def test_dev_sealer_roundtrip_and_tamper() -> None:
    s = DevSealer("master")
    token = s.seal(b"payload")
    assert s.unseal(token) == b"payload"
    assert b"payload" not in token
    bad = token[:-1] + bytes([token[-1] ^ 1])
    with pytest.raises(SealIntegrityError):
        s.unseal(bad)
    with pytest.raises(SealIntegrityError):
        DevSealer("wrong-master").unseal(token)


def test_local_sealer_roundtrip_and_tamper() -> None:
    pytest.importorskip("cryptography")
    from brain.ext.vault import LocalSealer

    s = LocalSealer("master")
    token = s.seal(b"payload")
    assert s.unseal(token) == b"payload"
    assert b"payload" not in token
    bad = token[:-1] + bytes([token[-1] ^ 1])
    with pytest.raises(SealIntegrityError):
        s.unseal(bad)


def test_open_vault_fails_closed_without_crypto_or_dev_flag(
        tmp_path, monkeypatch) -> None:
    """Ratchet (adversarial review 2026-07-10): open_vault must NOT silently
    fall back to the prototype DevSealer for the 'local' backend — a
    production deploy expecting real AEAD would get HMAC-CTR unaware. Absent
    cryptography AND without the explicit dev opt-in, it fails closed."""
    import brain.ext.vault as vaultmod
    monkeypatch.setenv("AGENTOGAMI_VAULT_KEY", "dev-key-123")
    monkeypatch.delenv("AGENTOGAMI_VAULT_DEV", raising=False)

    # simulate cryptography missing: LocalSealer raises VaultError on build
    def _boom(*a, **k):
        raise vaultmod.VaultError("no cryptography")
    monkeypatch.setattr(vaultmod, "LocalSealer", _boom)

    with pytest.raises(vaultmod.VaultError, match="cryptography|AGENTOGAMI_VAULT_DEV"):
        vaultmod.open_vault(tmp_path / "p" / "v.sqlite")

    # explicit opt-in → DevSealer allowed:
    monkeypatch.setenv("AGENTOGAMI_VAULT_DEV", "1")
    v = vaultmod.open_vault(tmp_path / "p2" / "v.sqlite")
    assert v.sealer.mode == "dev-hmac"


# --------------------------------------------------------------------------- #
# §4 — StreamRedactor value fingerprints (belt over the "never in context"
# suspenders; reaching the redactor is already a bug upstream)
# --------------------------------------------------------------------------- #

def _drain(redactor, text: str, chunk: int = 5) -> str:
    out = ""
    for i in range(0, len(text), chunk):
        out += redactor.feed(text[i:i + chunk])
    return out + redactor.flush()


def test_stored_value_is_redacted_on_the_stream(vault: Vault) -> None:
    """§4: store_secret registers the value fingerprint — a delta stream
    carrying the value (already a bug) is scrubbed on the wire, even split
    across frames."""
    from agentogami.kernel.events.redact import StreamRedactor

    vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    out = _drain(StreamRedactor(), f"the key is {CANARY}, use it wisely")
    assert CANARY not in out
    assert "[REDACTED]" in out
    assert "use it wisely" in out


def test_resolve_registers_values_sealed_before_this_process(
        tmp_path: Path) -> None:
    """§4 'active refs': a value stored by a PREVIOUS process run is not in
    the registry at startup — resolution (the moment it materializes in
    process memory) must register it."""
    from agentogami.kernel.events import redact
    from agentogami.kernel.events.redact import StreamRedactor

    db = tmp_path / "platform" / "vault.sqlite"
    ref = Vault(db, DevSealer("k")).store_secret(
        WS, "shop-db", CANARY, kind="db_dsn")
    redact._RUNTIME_VALUES[:] = []          # simulate a fresh process
    v2 = Vault(db, DevSealer("k"))
    assert _drain(StreamRedactor(), CANARY) == CANARY   # not yet active
    v2.resolve(ref, tool="t", call_id="c", declared_refs=[ref])
    assert CANARY not in _drain(StreamRedactor(), f"leak: {CANARY}!")


def test_long_value_never_partially_released() -> None:
    """A registered value LONGER than the static 64-char hold-back must not
    have its head released before its tail arrives (dynamic hold-back)."""
    from agentogami.kernel.events.redact import StreamRedactor, register_secret_value

    secret = "LONGSECRET-" + "x1y2z3" * 20            # 131 chars
    register_secret_value(secret)
    out = _drain(StreamRedactor(), f"prefix {secret} suffix", chunk=3)
    assert secret not in out
    for i in range(len(secret) - 19):                  # no 20-char fragment
        assert secret[i:i + 20] not in out
    assert "prefix" in out and "suffix" in out


def test_static_pattern_never_split_at_release_boundary() -> None:
    """Ratchet regression (found by the §4 fingerprint tests): feed() used to
    scrub only the RELEASED prefix, so a secret straddling the release cut was
    split into two non-matching halves and both passed through — for the
    static sk-… patterns too, in already-shipped code. Pin the fix."""
    from agentogami.kernel.events.redact import StreamRedactor

    token = "sk-" + "A1b2C3d4e5" * 6                   # 63 chars, PLATFORM key shape
    for chunk in (1, 3, 7, 64):
        out = _drain(StreamRedactor(), "x" * 100 + token + "y" * 100,
                     chunk=chunk)
        assert token not in out, f"leaked at chunk={chunk}"
        for i in range(len(token) - 19):
            assert token[i:i + 20] not in out, f"fragment at chunk={chunk}"


def test_redactor_registry_is_bounded(vault: Vault) -> None:
    """Loose end (two-agent review 2026-07-10): a long-running server must not
    grow the process-global fingerprint registry without limit."""
    from agentogami.kernel.events import redact
    redact._RUNTIME_VALUES[:] = []
    for i in range(redact._RUNTIME_MAX + 200):
        redact.register_secret_value(f"value-fingerprint-{i:07d}")
    assert len(redact._RUNTIME_VALUES) <= redact._RUNTIME_MAX


def test_rotation_keeps_old_fingerprint_active(vault: Vault) -> None:
    """Rotation must not UNregister the old value — a stale copy of the old
    credential surfacing later is still a leak (defense in depth)."""
    from agentogami.kernel.events.redact import StreamRedactor

    vault.store_secret(WS, "shopify-api", CANARY, kind="api_key")
    vault.rotate_secret(WS, "shopify-api", "replacement-value-9876")
    out = _drain(StreamRedactor(), f"old={CANARY} new=replacement-value-9876")
    assert CANARY not in out
    assert "replacement-value-9876" not in out
