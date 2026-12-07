"""P1-02: sandbox output that looks like a credential is stored masked, never refused.

The code has already run when its output is stored, so a refusal there used to make the whole EXECUTE operation
unknown. `ws_write` and `ws_edit` keep their refusal (the model can fix its own text); only the runner's spill is masked.
Ported in idea from hermes-agent@0a374d167 tools/code_execution_tool.py:_clean_output: mask, never refuse the run.
"""
import pytest

from agentogami.capabilities.tasks.workspace import WorkspaceRefused, _content, _credential, mask_credentials

# Ordinary, secret-free output from the review's probes and C1's guard check.
ORDINARY = [
    "AssertionError: assert {'password': 'abc'} == {'password': 'xyz'}",
    '{"api_key": null}',
    "api_key = None",
    "  File \"app.py\", line 3, in <module>\n    API_KEY = get_key()",
    "client_secret: str",
    "postgresql://user:pw123@db.example.com/app",
]


@pytest.mark.parametrize("line", ORDINARY)
def test_the_guard_dislikes_these_lines_and_the_mask_makes_them_storable(line):
    text = f"collected 3 items\n{line}\nFAILED test_login - see above\n"
    assert _credential(text)  # the premise: the workspace guard refuses this text
    masked = mask_credentials(text)
    assert not _credential(masked)
    _content(masked)  # the workspace accepts what the mask leaves
    assert "collected 3 items\n" in masked and masked.endswith("FAILED test_login - see above\n")
    assert "withheld" in masked


def test_only_the_lines_that_look_like_credentials_are_withheld():
    text = "line one\napi_key = None\nline three\npassword=hunter2\nline five\n"
    assert mask_credentials(text).split("\n") == [
        "line one", "[line withheld: it looked like a credential]", "line three",
        "[line withheld: it looked like a credential]", "line five", ""]


def test_a_text_the_guard_accepts_is_returned_unchanged():
    text = "the password field is required\nself.token = token\n‍ keep this\n"
    assert not _credential(text) and mask_credentials(text) is text


def test_a_provider_key_in_the_output_does_not_survive_the_mask():
    key = "sk-" + "a1B2c3D4" * 4
    masked = mask_credentials(f"calling the API with {key} now\nok\n")
    assert key not in masked and masked.endswith("ok\n")


def test_a_private_key_block_is_withheld_whole_not_line_by_line():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7bq98sX1w\nZm9vYmFy\n-----END RSA PRIVATE KEY-----\n"
    masked = mask_credentials("before\n" + pem + "after\n")
    assert "MIIEow" not in masked and "Zm9vYmFy" not in masked
    assert not _credential(masked)


def test_the_placeholders_themselves_pass_the_guard():
    assert not _credential("[line withheld: it looked like a credential]")
    assert not _credential(mask_credentials("-----BEGIN PRIVATE KEY-----\nabc\n"))


def test_the_workspace_still_refuses_what_a_model_writes_itself():
    """ws_write and ws_edit still refuse a credential VALUE the model writes: it can fix its own text. B2-02 narrowed
    what counts: `api_key = None` is a variable, not a value (tests/capabilities/test_task_workspace_literal_guard.py)."""
    with pytest.raises(WorkspaceRefused):
        _content('api_key = "' + "a1B2c3D4" * 4 + '"')
    assert _content("api_key = None") == b"api_key = None"


def test_the_sandbox_output_mask_is_bytes_in_bytes_out_and_always_valid_utf8():
    from agentogami.hosts.sandbox_outputs import SandboxOutputs
    assert SandboxOutputs.mask("ok é\n".encode()) == "ok é\n".encode()
    assert SandboxOutputs.mask(b"api_key = None\n") == b"[line withheld: it looked like a credential]\n"
    # Binary-looking output (a latin-1 file name, a PNG header) used to fail the strict decode and end the run unknown.
    assert SandboxOutputs.mask(b"caf\xe9\n").decode("utf-8") == "caf�\n"


def test_two_harmless_neighbours_that_read_as_one_credential_are_masked_not_the_whole_output():
    """The guard strips newlines, so 'token: abc123' + 'actual token: abc124' on adjacent lines joins into a credential
    shape although neither line is one. Only that pair goes; the rest of the output is kept."""
    text = "expected token: abc123\nactual token: abc124\nFAILED test_auth\n"
    assert _credential(text) and not any(_credential(line) for line in text.split("\n"))
    masked = mask_credentials(text)
    assert not _credential(masked)
    assert masked == "[line withheld: it looked like a credential]\n[line withheld: it looked like a credential]\nFAILED test_auth\n"


def test_neighbours_far_from_the_pair_are_untouched():
    text = "collected 2 items\nexpected token: abc123\nactual token: abc124\n\nFAILED test_auth\n2 failed\n"
    masked = mask_credentials(text)
    assert not _credential(masked)
    assert masked.startswith("collected 2 items\n") and masked.endswith("FAILED test_auth\n2 failed\n")
