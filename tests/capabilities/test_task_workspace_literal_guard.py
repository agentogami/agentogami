"""B2-02: the task workspace refuses a literal credential VALUE, not a variable named password.

Before, `ws_write` and `ws_edit` refused any text with a credential-named key (`password=password`, an `X-Api-Key` header
from a variable, `${VAR}`, `api_key = settings.api_key`, a PLAN.md line "password: entered by the client") and told the model
only "check the path, content and current file hash". Connector code and long-task notes could not be written. Now the
guard refuses what holds a value (a provider key, a JWT, a private key, a DSN with userinfo, an opaque string literal after
a credential-named key) and says which line; ordinary code that reads a key from a ref or a variable is accepted.
Probes: ~/agentogami-temp/review-adv/b2/probe_ws_write_guard.py and c3/probe_ws_guard_variants.py (no real secret anywhere).
"""
import pytest
from pydantic import ValidationError

from agentogami.capabilities.tasks.workspace import WorkspaceRefused, _WriteInput, _content, _credential

ORDINARY = {
    'basic auth tuple': 'resp = httpx.get(url, auth=(user, password))\n',
    'x-api-key header from a variable': 'headers = {"X-Api-Key": api_key}\n',
    'x-api-key header, spaced': 'headers = {"X-Api-Key" : key}\n',
    'psycopg password keyword': 'conn = psycopg.connect(host=host, user=user, password=password)\n',
    'yaml ${VAR}': 'auth:\n  token: ${SHOP_TOKEN}\n',
    'yaml ref name': 'auth:\n  token_ref: shop_token\n',
    'basic auth object': 'resp = httpx.get(url, auth=httpx.BasicAuth(user, pw))\n',
    'assignment from settings': 'api_key = settings.api_key\n',
    'assignment from a long attribute chain': 'password = self.config.database.password_value\n',
    'assignment from a call': 'password = prompt()\n',
    'assignment from the environment': 'api_key = os.environ["SHOP_API_KEY"]\n',
    'secret ref call': 'token = secrets.resolve("shop_token")\n',
    'bearer header f-string': 'headers = {"Authorization": f"Bearer {token}"}\n',
    'bearer header concatenation': 'headers["Authorization"] = "Bearer " + token\n',
    'raw header with an env reference': 'Authorization: Bearer ${SHOP_TOKEN}\nX-Api-Key: ${SHOP_KEY}\n',
    'dsn built from names': 'dsn = f"postgresql://{user}:{password}@{host}/{db}"\n',
    'dsn with a template': 'dsn = "postgresql://%(user)s:%(password)s@%(host)s/app"\n',
    'ssh url with a user name': 'remote = "sftp://backup-user@files.example.com/in"\n',
    'a none default': 'api_key = None\n',
    'a type annotation': 'client_secret: str\n',
    'a test fixture': 'FAKE_TOKEN = "test-token"\nassert request.headers["Authorization"] == "Bearer test-token"\n',
    'a plan note': '- password: entered by the client in the card\n- Ask for the database password in the credential card.\n',
    'a docstring': '"""Reads the access token from the credential card."""\n',
    'a password column': 'SELECT id FROM users WHERE password_hash IS NOT NULL;\n',
    'plain code': 'def total(items):\n    return sum(i.price for i in items)\n',
}


@pytest.mark.parametrize('text', ORDINARY.values(), ids=list(ORDINARY))
def test_ordinary_connector_code_and_notes_without_a_secret_are_accepted(text):
    assert _content(text) == text.encode('utf-8')
    assert _WriteInput.model_validate({'task': 'task-a', 'path': 'connector.py', 'content': text}).content == text


KEY = 'sk-' + 'a1B2c3D4' * 4

LITERALS = {
    'provider key': (f'import httpx\n\nKEY = "{KEY}"\n', 3),
    'quoted opaque value': ('import httpx\napi_key = "a1B2c3D4e5F6g7H8i9J0k1L2"\n', 2),
    'unquoted opaque env value': ('# settings\nSHOP_API_KEY=a1b2c3d4e5f6g7h8i9j0k1l2\n', 2),
    'json value': ('{\n  "name": "shop",\n  "api_key": "fixture-only-password"\n}\n', 3),
    'yaml value': ('auth:\n  password: fixture-only-password\n', 2),
    'dotted key': ('db.password=fixture-only-password\n', 1),
    'python dict': ("config = {'api_key': 'fixture-only-password'}\n", 1),
    'a key split by an invisible character': ('x = 1\nAPI_KEY=sk-' + 'a1' * 4 + '​' + 'a1' * 12 + '\n', 2),
    'zhipu key': ('token = "' + '0' * 32 + '.' + 'ReviewFixtureAb12' * 2 + '"\n', 1),
    'jwt': ('t = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcd1234"\n', 1),
    'private key': ('a\nb\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7bq98sX1w\n', 3),
    'dsn with a password': ('dsn = "postgresql://app:s3cretPassw0rd@db.example.com/app"\n', 1),
    'url with userinfo': ('see https://deploy:Tr0ub4dor3@host.example.com/x\n', 1),
    'a token as the url user': (f'git clone https://{KEY}@github.com/org/repo\n', 1),
    'an opaque token as the url user, no known prefix': ('git clone https://a1B2c3D4e5F6g7H8i9J0@github.com/org/repo\n', 1),
    'raw authorization header': ('GET /orders\nAuthorization: Bearer a1b2c3d4e5f6g7h8i9j0k1l2\n', 2),
    'quoted authorization header': ('h = {"Authorization": "Bearer a1b2c3d4e5f6g7h8i9j0k1l2"}\n', 1),
}


@pytest.mark.parametrize('text,line', LITERALS.values(), ids=list(LITERALS))
def test_a_literal_credential_value_is_refused_and_the_reason_names_its_line(text, line):
    with pytest.raises(WorkspaceRefused) as caught:
        _content(text)
    reason = caught.value.model_reason
    assert reason == f'line {line} looks like a credential value; read it from a credential ref instead'
    assert 'a1b2c3' not in reason and 'fixture-only' not in reason and 'sk-' not in reason


def test_the_reason_reaches_the_model_through_the_write_input_without_the_secret():
    content = f'import httpx\nKEY = "{KEY}"\n'
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate({'task': 'task-a', 'path': 'connector.py', 'content': content})
    shown = caught.value.json(include_context=False, include_url=False)
    assert 'line 2 looks like a credential value; read it from a credential ref instead' in shown
    assert KEY not in shown and all(item.get('input') is None for item in caught.value.errors())
    assert 'Workspace request refused' not in shown       # not the fixed sentence that told the model nothing


def test_a_refusal_for_another_reason_names_that_reason_not_the_fixed_sentence():
    """(was: the fixed sentence "Workspace request refused; check the path, content and current file hash." for any
    other bad input; lean8-uc09-p14 call 68 met it with no cause): the cause is named, by field name, never the value."""
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate({'task': 'task-a', 'path': 'notes.txt', 'content': 'safe', 'unknown': 1})
    shown = caught.value.json(include_context=False, include_url=False)
    assert 'ws_write has no field unknown' in shown and 'Workspace request refused' not in shown


def test_ws_edit_names_the_line_of_the_new_text_and_never_the_old_texts():
    from agentogami.capabilities.tasks.coding_files import EditInput
    with pytest.raises(ValidationError) as caught:
        EditInput.model_validate({'task': 'task-a', 'path': 'connector.py', 'old': 'KEY = None',
                                  'new': f'x = 1\nKEY = "{KEY}"'})
    shown = caught.value.json(include_context=False, include_url=False)
    assert 'line 2 of the new text looks like a credential value; read it from a credential ref instead' in shown
    assert KEY not in shown
    ok = EditInput.model_validate({'task': 'task-a', 'path': 'connector.py', 'old': 'KEY = None',
                                   'new': 'KEY = settings.api_key'})
    assert ok.new == 'KEY = settings.api_key'


def test_dispatch_shows_the_model_the_reason_not_the_fixed_authorization_sentence():
    from agentogami.kernel.dispatch.capability import _named_reason
    with pytest.raises(WorkspaceRefused) as caught:
        _content(f'KEY = "{KEY}"\n')
    assert _named_reason(caught.value) == 'line 1 looks like a credential value; read it from a credential ref instead'
    with pytest.raises(WorkspaceRefused) as other:
        _content(b'not text')
    assert _named_reason(other.value) is None


def test_the_strict_guard_is_still_there_for_memory_and_for_masking_sandbox_output():
    from agentogami.capabilities.tasks.workspace import mask_credentials
    assert _credential('api_key = None') and _credential('password: entered by the client')
    with pytest.raises(WorkspaceRefused):
        _content('password: entered by the client', strict=True)
    assert mask_credentials('ok\napi_key = None\n').split('\n')[1].startswith('[line withheld')


def test_a_skill_proposal_keeps_the_stricter_guard():
    """The skill scan (capabilities/skills/proposal.py) reuses `_content`; B2-02 loosened the task workspace only."""
    from agentogami.capabilities.skills.proposal import scan_skill
    skill = '---\nname: report\ndescription: Report\n---\nReport steps.\n'
    assert scan_skill('report', {'SKILL.md': skill, 'scripts/ok.py': 'x = 1\n'})
    with pytest.raises(ValueError):
        scan_skill('report', {'SKILL.md': skill, 'scripts/call.py': 'password = prompt()\n'})


# A combined-suite hang (batch 1): the sandbox's stdout, promoted into the workspace through this guard, was 5 MB of one
# repeated letter (tests/kernel/runtime/test_run_code.py, the spill case). The userinfo pattern started a scheme at every
# letter of the run and read to its end, so one long line cost time in proportion to its length squared and the event loop
# spun for hours. Code output with a long line (minified JSON, a base64 blob) is ordinary.
@pytest.mark.parametrize('line', ['x' * 100_000, 'a1' * 50_000, '0123456789abcdef' * 6_250, 'a.a.' * 25_000],
                         ids=['letters', 'letters-and-digits', 'hex', 'dotted'])
def test_one_very_long_line_is_checked_in_time_proportional_to_its_length_and_accepted(line):
    import time
    started = time.monotonic()
    assert _content(line) == line.encode('utf-8')
    assert time.monotonic() - started < 2.0


def test_a_long_run_before_a_userinfo_url_does_not_hide_it():
    text = 'x' * 50_000 + '://deploy:Tr0ub4dor3@host.example.com/x\n'
    with pytest.raises(WorkspaceRefused) as caught:
        _content(text)
    assert caught.value.model_reason == 'line 1 looks like a credential value; read it from a credential ref instead'


# Review of the batch-1 fix: a second pattern hung the same two paths. `_PATH_OR_VAR_VALUE_RE` (contracts.py, copied from
# Hermes agent/redact.py:337-338) let `$Name` be split between a variable reference and the plain characters after it, so a
# value of path and variable parts that ended in an odd character cost time that doubled (about eight times) with each part,
# and `${name` with no closing brace cost time in proportion to the length squared. `_should_redact_assignment` reaches it
# from both the workspace guard and the sandbox-output mask.
SPLIT_VARIABLES = 'password="/' + '$Ab1cdefg' * 8 + '!"\n'       # 8 parts: 3.7 s in _content, 7.4 s masked, before the fix
UNCLOSED_BRACE = 'password=/${' + 'a' * 64_000 + '\n'            # no closing brace: 3.1 s before the fix


@pytest.mark.parametrize('line', [SPLIT_VARIABLES, UNCLOSED_BRACE], ids=['split-variables', 'unclosed-brace'])
def test_a_value_of_variable_parts_is_checked_and_masked_in_bounded_time(line):
    import time
    from agentogami.capabilities.tasks.workspace import mask_credentials
    started = time.monotonic()
    try:
        _content(line)
    except WorkspaceRefused:
        pass          # whether it is refused is not this test's question
    guard = time.monotonic() - started
    started = time.monotonic()
    mask_credentials(line)
    assert guard < 1.0 and time.monotonic() - started < 1.0


def test_the_variable_pattern_means_what_it_did():
    """The replacement reads the same strings: a path or variable value is not a secret unless the key says so."""
    from agentogami.contracts import _PATH_OR_VAR_VALUE_RE as pattern
    for value in ('$HOME', '${HOME}', '$HOME/bin', '${A_b1:-x}/y', '/usr/local/bin', '~/x', '$(pwd', '/$A$B', '$a1$b2/c.d'):
        assert pattern.match(value), value
    for value in ('$1', '${1a}', '${a', '$', 'plain', '$HOME!', '/a b', '/' + '$Ab1cdefg' * 3 + '!'):
        assert not pattern.match(value), value


# P1-02: the mask must leave nothing the workspace refuses, or the run it was meant to save still ends unknown when the output
# is promoted. `promote` stores through `_content`, whose literal-value guard knows more URL schemes than the older guard the
# mask tested with (`ssh://`, `smtp://`, `git+ssh://`, an opaque token as the user).
UNMASKED_URLS = {
    'ssh with a password': 'ssh://deploy:Tr0ub4dor3@host.example.com/x',
    'smtp with a password': 'smtp://mailer:Tr0ub4dor3@mail.example.com:587',
    'git over ssh with a password': 'git+ssh://builder:Tr0ub4dor3@git.example.com/org/repo.git',
    'an opaque token as the url user': 'git clone https://a1B2c3D4e5F6g7H8i9J0@github.com/org/repo',
}


@pytest.mark.parametrize('text', UNMASKED_URLS.values(), ids=list(UNMASKED_URLS))
def test_the_mask_leaves_no_url_the_workspace_would_refuse(text):
    from agentogami.capabilities.tasks.workspace import mask_credentials
    output = f'build started\n{text}\nbuild done\n'
    masked = mask_credentials(output)
    assert 'Tr0ub4dor3' not in masked and 'a1B2c3D4e5F6g7H8i9J0' not in masked
    assert masked.split('\n')[0] == 'build started' and masked.split('\n')[2] == 'build done'     # only the one line is withheld
    _content(masked)                                                                               # and storing it is not refused


@pytest.mark.parametrize('text', [text for text, _ in LITERALS.values()], ids=list(LITERALS))
def test_what_the_workspace_refuses_is_stored_after_the_mask(text):
    from agentogami.capabilities.tasks.workspace import mask_credentials
    _content(mask_credentials(text))
