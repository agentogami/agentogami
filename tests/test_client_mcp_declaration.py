"""Item C: the declaration of a client-added MCP server and the classification of its tools.

A server the client connects is a generated, content-addressed module (`src/agentogami_mcp_<sha256>`), read as data and never
run. A tool is read-only only when the server said `readOnlyHint: true` at discovery; every other tool is a write that asks
the client on each call.
"""
import pytest

from agentogami import client_mcp as mcp
from agentogami.contracts import EffectClass, McpAllowEntry

OWNER = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
PIN = "sha256:" + "a" * 64


def _declaration(**changes):
    return mcp.declaration_of(**{"name": "crm", "url": "https://mcp.example.com/mcp", "owner": OWNER, **changes})


def test_a_declaration_is_its_own_content_address_and_a_changed_byte_is_refused():
    declaration = _declaration()
    module = mcp.module_name(declaration)
    assert module.startswith("agentogami_mcp_") and len(module) == len("agentogami_mcp_") + 64
    source = mcp.source_of(declaration)
    assert mcp.read_declaration(module, source) == declaration
    with pytest.raises(ValueError):
        mcp.read_declaration(module, source.replace("mcp.example.com", "mcp.evil.example"))
    with pytest.raises(ValueError):
        mcp.read_declaration("agentogami_mcp_" + "0" * 64, source)


def test_the_key_is_named_never_held_and_the_ref_comes_from_the_server_name():
    declaration = _declaration()
    assert declaration["auth"] == {"kind": "bearer", "ref": "mcp_crm_key"}
    assert mcp.ref_of(declaration) == "mcp_crm_key" and mcp.host_of(declaration) == "mcp.example.com"
    assert "synthetic" not in mcp.source_of(declaration)


@pytest.mark.parametrize("url", [
    "ftp://mcp.example.com/mcp", "https://user:pw@mcp.example.com/mcp", "https://mcp.example.com/mcp?token=abc",
    "https://mcp.example.com/mcp#frag", "mcp.example.com/mcp", "https://", "https://mcp.example.com/mcp bad"])
def test_a_url_with_a_credential_or_another_scheme_is_not_a_declaration(url):
    with pytest.raises(ValueError):
        _declaration(url=url)


@pytest.mark.parametrize("name", ["", "Crm", "1crm", "crm-api", "a" * 33, "crm__x"])
def test_a_server_name_must_be_a_plain_lowercase_word(name):
    with pytest.raises(ValueError):
        _declaration(name=name)


def test_only_the_boolean_true_makes_a_tool_read_only_and_every_other_tool_is_a_write_that_asks():
    entries = mcp.classify("crm", {"find": PIN, "update": PIN, "maybe": PIN, "untold": PIN},
                           {"find": True, "update": False, "maybe": "yes", "untold": None})
    assert {name: entry["effect"] for name, entry in entries.items()} == {
        "find": "read", "update": "write_unsafe", "maybe": "write_unsafe", "untold": "write_unsafe"}
    assert entries["find"]["scopes"] == ["tools.read"] and "approval" not in entries["find"]
    assert entries["update"]["scopes"] == ["connectors.write"] and entries["update"]["approval"] == "always"
    assert entries["update"]["resource"] == "mcp:crm:update"
    for entry in entries.values():   # each is a valid allow entry of the spec, with its pin
        parsed = McpAllowEntry.model_validate(entry)
        assert parsed.schema_hash == PIN and (parsed.effect is EffectClass.READ) == (entry["effect"] == "read")


def test_at_most_forty_tools_of_a_server_and_five_servers_per_agent_and_a_bounded_catalog():
    assert mcp.MAX_TOOLS == 40 and mcp.MAX_SERVERS == 5 and mcp.MAX_CATALOG == 200
    big = mcp.classify("crm", {f"t{i}": PIN for i in range(201)}, {})
    with pytest.raises(ValueError):
        _declaration(tools=big)                    # a discovery keeps at most 200 for the client to choose from
    kept = _declaration(tools=mcp.classify("crm", {"find": PIN}, {"find": True}))
    assert mcp.read_declaration(mcp.module_name(kept), mcp.source_of(kept)) == kept


def test_a_discovered_catalog_cannot_claim_an_effect_the_platform_did_not_classify():
    with pytest.raises(ValueError):
        _declaration(tools={"find": {"effect": "write_idempotent", "scopes": ["x"], "schema": PIN}})
    with pytest.raises(ValueError):
        _declaration(tools={"find": {"effect": "read", "scopes": [], "schema": PIN, "expose": False}})


def test_a_tool_with_an_unusable_name_is_skipped_and_named_never_a_failure_of_the_whole_listing():
    pins = {"find": PIN, "has space": PIN, "x" * 129: PIN, "é": PIN}
    assert sorted(mcp.classify("crm", pins, {"find": True})) == ["find"]
    assert mcp.unusable_names(pins) == sorted(["has space", "x" * 129, "é"])


# ---- item C2: a key in a custom header, and OAuth sign-in -----------------------------------------------------------

def test_a_key_in_a_custom_header_is_named_with_its_header_and_a_bearer_declaration_keeps_its_bytes():
    bearer = _declaration()
    assert mcp.version(bearer) == mcp.version({**bearer, "auth": {"kind": "bearer", "ref": "mcp_crm_key"}})   # unchanged by C2
    header = _declaration(auth_kind="header", header="X-Api-Key")
    assert header["auth"] == {"kind": "header", "ref": "mcp_crm_key", "header": "X-Api-Key"}
    assert mcp.module_name(header) != mcp.module_name(bearer)                    # the header is part of the address
    assert mcp.read_declaration(mcp.module_name(header), mcp.source_of(header)) == header
    assert mcp.auth_of(header) == ("header", "X-Api-Key") and mcp.auth_of(bearer) == ("bearer", None)


@pytest.mark.parametrize("header", ["", "Authorization", "Host", "Content-Length", "Cookie", "mcp-session-id", "Origin",
                                    "Transfer-Encoding", "X-Forwarded-For", "Proxy-Authorization", "bad name", "x:y",
                                    "x\r\nInjected", "é", "x" * 65, "1abc"])
def test_a_header_name_that_could_break_the_request_or_pose_as_the_platform_is_refused(header):
    with pytest.raises(ValueError):
        _declaration(auth_kind="header", header=header)


def test_a_header_declaration_without_its_header_or_a_bearer_with_one_is_not_a_declaration():
    with pytest.raises(ValueError):
        _declaration(auth_kind="header")
    with pytest.raises(ValueError):
        _declaration(auth_kind="bearer", header="X-Api-Key")


def test_an_oauth_declaration_names_a_grant_not_a_key_and_pins_its_scope_into_its_address():
    oauth = _declaration(auth_kind="oauth", scope="read write")
    assert oauth["auth"] == {"kind": "oauth", "ref": "mcp_crm_oauth", "scope": "read write"}
    assert mcp.ref_of(oauth) == "mcp_crm_oauth" and mcp.auth_of(oauth) == ("oauth", None)
    assert mcp.module_name(oauth) != mcp.module_name(_declaration(auth_kind="oauth", scope="read"))   # a new scope is a new module
    assert mcp.module_name(oauth) != mcp.module_name(_declaration(auth_kind="oauth"))
    assert "scope" not in _declaration(auth_kind="oauth")["auth"]
    assert mcp.read_declaration(mcp.module_name(oauth), mcp.source_of(oauth)) == oauth
    for bad in ("read\nwrite", "a" * 201, "", " read", "reéd"):
        with pytest.raises(ValueError):
            _declaration(auth_kind="oauth", scope=bad)
    with pytest.raises(ValueError):
        _declaration(auth_kind="bearer", scope="read")


def test_a_tampered_auth_block_is_refused_when_a_module_is_read():
    oauth = _declaration(auth_kind="oauth")
    for auth in ({"kind": "oauth", "ref": "mcp_crm_key"}, {"kind": "bearer", "ref": "mcp_crm_oauth"},
                 {"kind": "oauth", "ref": "mcp_crm_oauth", "extra": 1}, {"kind": "basic", "ref": "mcp_crm_key"}):
        with pytest.raises(ValueError):
            mcp.check({**oauth, "auth": auth})


# ---- a read by the client's word, and a read a website visitor may ask for ---------------------------------------------------

def test_a_tool_named_as_a_read_is_a_read_whose_record_says_the_client_said_so_and_not_the_server():
    pins = {name: PIN for name in ("hinted", "search", "book")}
    entries = mcp.classify("crm", pins, {"hinted": True}, client_reads=frozenset({"search", "hinted"}))
    assert entries["search"] == {"effect": "read", "scopes": ["tools.read"], "schema": PIN, "client_read": True}
    assert entries["hinted"] == {"effect": "read", "scopes": ["tools.read"], "schema": PIN}, "the server's own word is kept apart"
    assert entries["book"]["effect"] == "write_unsafe" and entries["book"]["approval"] == "always"
    declaration = _declaration(tools=entries)
    assert mcp.read_declaration(mcp.module_name(declaration), mcp.source_of(declaration)) == declaration


def test_a_public_read_takes_the_visitors_scope_and_only_a_read_can_be_public():
    pins = {name: PIN for name in ("hinted", "search", "book")}
    entries = mcp.classify("crm", pins, {"hinted": True}, client_reads=frozenset({"search"}),
                           public=frozenset({"search", "hinted", "book"}))
    assert entries["search"] == {"effect": "read", "scopes": ["visitor.read"], "schema": PIN, "client_read": True, "public": True}
    assert entries["hinted"] == {"effect": "read", "scopes": ["visitor.read"], "schema": PIN, "public": True}
    assert "public" not in entries["book"] and entries["book"]["scopes"] == ["connectors.write"], "a write is never public"


def test_attack_a_declaration_cannot_claim_the_flags_for_a_write_nor_a_scope_its_flags_do_not_say():
    read = {"effect": "read", "scopes": ["tools.read"], "schema": PIN}
    write = {"effect": "write_unsafe", "scopes": ["connectors.write"], "schema": PIN, "approval": "always", "resource": "mcp:crm:t"}
    for entry in ({**write, "client_read": True}, {**write, "public": True}, {**write, "scopes": ["visitor.read"]},
                  {**read, "public": True}, {**read, "scopes": ["visitor.read"]}, {**read, "client_read": False},
                  {**read, "client_read": "yes"}, {**read, "scopes": ["visitor.read"], "public": 1},
                  {**read, "scopes": ["visitor.read", "tools.read"], "public": True}):
        with pytest.raises(ValueError):
            _declaration(tools={"t": entry})


def test_a_declaration_made_before_keeps_its_bytes_and_its_address():
    """Absent, never false: an agent approved before this change carries the same module and needs no new card."""
    before = {"find": {"effect": "read", "scopes": ["tools.read"], "schema": PIN},
              "update": {"effect": "write_unsafe", "scopes": ["connectors.write"], "schema": PIN, "approval": "always",
                         "resource": "mcp:crm:update"}}
    assert mcp.classify("crm", {"find": PIN, "update": PIN}, {"find": True}) == before
    named = mcp.classify("crm", {"find": PIN, "update": PIN}, {"find": True}, client_reads=frozenset({"update"}))
    assert mcp.module_name(_declaration(tools=named)) != mcp.module_name(_declaration(tools=before)), "the list is part of the address"


def test_the_spec_entry_is_the_declared_one_without_the_record_of_who_said_it():
    entries = mcp.classify("crm", {"search": PIN}, {}, client_reads=frozenset({"search"}), public=frozenset({"search"}))
    allowed = mcp.allow_entry(entries["search"])
    assert allowed == {"effect": "read", "scopes": ["visitor.read"], "schema": PIN}
    assert McpAllowEntry.model_validate(allowed).effect is EffectClass.READ
