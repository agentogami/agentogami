"""T02.20, redaction: the moved `StreamRedactor` rules, and event payloads redacted with them (work item
02.20; state-events.md section 2 L22 and section 3 L30; design section 7.8 L769).

`StreamRedactor` and the rules it uses (the secret-shaped token patterns, the vault-registered values,
the secret tags) live in `agentogami.kernel.events.redact`; the legacy `agentogami.streaming` re-export retired
with that module in 05.74 (its identity test went with it). An event payload is a complete JSON object, not a stream, so
`redact_payload` applies those rules to every string in it, keys included, with no hold-back. It also
removes every NUL first (JSONB cannot hold one) and scrubs until the string stops changing, so a secret
tag spliced into a secret cannot leave it raw; and a guard keeps the redactor free of pydantic and
SQLAlchemy (the last test).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import agentogami
from agentogami.kernel.events import redact

# Secret-shaped test values, built in pieces so the source holds no literal key.
ANTHROPIC_KEY = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
VAULT_VALUE = "vault-value-" + "7f3a9c2e"  # a registered value, not secret-shaped by itself


@pytest.fixture
def vault_value() -> object:
    """`VAULT_VALUE` registered as a live secret for one test, then dropped (the registry is global)."""
    saved = list(redact._RUNTIME_VALUES)
    redact.register_secret_value(VAULT_VALUE)
    yield VAULT_VALUE
    redact._RUNTIME_VALUES[:] = saved


def test_redact_payload_scrubs_every_string_keys_included(vault_value: str) -> None:
    """Secret-shaped tokens, a registered vault value and the secret tags go, at any depth, in values
    and in keys; numbers, booleans, null and clean text stay as they are."""
    payload = {
        "reason": f"the provider rejected {ANTHROPIC_KEY}",
        "nested": {"items": ["clean", f"id={AWS_KEY_ID}", 3, 2.5, True, None]},
        "note": f"<secret>{vault_value}</secret> and <system-reminder>",
        AWS_KEY_ID: "a key used as a key",
    }
    assert redact.redact_payload(payload) == {
        "reason": "the provider rejected [REDACTED]",
        "nested": {"items": ["clean", "id=[REDACTED]", 3, 2.5, True, None]},
        "note": "[REDACTED] and ",
        "[REDACTED]": "a key used as a key",
    }
    assert payload["reason"].endswith(ANTHROPIC_KEY), "the caller's payload is not changed in place"


def test_redact_payload_uses_the_stream_redactors_rules() -> None:
    """The same rules as the stream: a whole string through `redact_payload` equals the stream's output
    for the same text, fed in two chunks that split the key."""
    text = f"prefix {ANTHROPIC_KEY} middle <secret>x</secret> suffix " + "y" * 80
    stream = redact.StreamRedactor()
    streamed = stream.feed(text[:20]) + stream.feed(text[20:]) + stream.flush()
    assert redact.redact_payload({"text": text}) == {"text": streamed}
    assert ANTHROPIC_KEY not in streamed


def test_redact_payload_refuses_two_keys_that_redact_to_one() -> None:
    """Two keys that become the same key once redacted would silently drop one value: refused."""
    with pytest.raises(ValueError, match="same key"):
        redact.redact_payload({AWS_KEY_ID: 1, "AKIA" + "QRSTUVWXYZABCDEF": 2})
    with pytest.raises(ValueError, match="same key"):
        redact.redact_payload({"tool": 1, "to\x00ol": 2})  # a NUL is removed from keys too


def test_redact_payload_removes_nul_from_every_string_and_key_before_scrubbing() -> None:
    """PostgreSQL JSONB cannot hold U+0000, and the same payload would fail the flush on every retry (reference
    `strip_nul_chars`: "PostgreSQL text cannot hold a NUL"). So a NUL goes from every value and key, at
    any depth, and goes first: a NUL spliced into a secret must not break it into two halves no pattern
    matches."""
    payload = {
        "to\x00ol": "sea\x00rch",
        "nested": {"ke\x00y": ["a\x00", {"\x00": "b", "deep": ["\x00\x00"]}, 3, None]},
        "spliced": ANTHROPIC_KEY[:12] + "\x00" + ANTHROPIC_KEY[12:],
    }
    clean = redact.redact_payload(payload)
    assert clean == {
        "tool": "search",
        "nested": {"key": ["a", {"": "b", "deep": [""]}, 3, None]},
        "spliced": "[REDACTED]",
    }
    assert "\x00" not in json.dumps(clean, ensure_ascii=False)
    assert payload["to\x00ol"] == "sea\x00rch", "the caller's payload is not changed in place"


def test_redact_payload_is_not_defeated_by_a_marker_spliced_into_a_secret(vault_value: str) -> None:
    """The secret tags are removed after the patterns run, so a tag spliced into a secret broke the token
    for the patterns and then joined it back together: stored raw. `redact_payload` scrubs until the text
    stops changing, so the joined secret is caught on the next pass; a tag nested in a tag leaves nothing."""
    spliced_key = ANTHROPIC_KEY[:12] + "<secret>" + ANTHROPIC_KEY[12:]
    spliced_vault = vault_value[:7] + "</secret>" + vault_value[7:]
    spliced_aws = AWS_KEY_ID[:6] + "<system-reminder>" + AWS_KEY_ID[6:]
    payload = {
        "key": spliced_key,
        "vault": {"items": [spliced_vault, "and " + spliced_vault]},
        "aws": spliced_aws,
        "nested_tag": "<sec<secret>ret>",
        spliced_key: "a spliced key used as a key",
    }
    clean = redact.redact_payload(payload)
    assert clean == {
        "key": "[REDACTED]",
        "vault": {"items": ["[REDACTED]", "and [REDACTED]"]},
        "aws": "[REDACTED]",
        "nested_tag": "",
        "[REDACTED]": "a spliced key used as a key",
    }
    stored = json.dumps(clean)
    for forbidden in (ANTHROPIC_KEY, vault_value, AWS_KEY_ID, *redact._MARKERS):
        assert forbidden not in stored
    assert redact.StreamRedactor._scrub(spliced_key) == ANTHROPIC_KEY, "one pass joins the key and leaves it raw"


@pytest.fixture
def scrub_passes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The texts `StreamRedactor._scrub` was called with, in order, for one test."""
    passes: list[str] = []
    real = redact.StreamRedactor._scrub

    def counting(text: str) -> str:
        passes.append(text)
        return real(text)

    monkeypatch.setattr(redact.StreamRedactor, "_scrub", staticmethod(counting))
    return passes


def test_scrub_until_stable_stops_at_the_first_pass_that_changes_nothing(scrub_passes: list[str]) -> None:
    """Text a single pass leaves as it is costs one pass and is returned as it came; text a pass changes
    costs one more to see it is stable, and each further change costs another."""
    for text, expected, count in [
        ("plain text, nothing to hide", "plain text, nothing to hide", 1),
        ("[REDACTED] stays", "[REDACTED] stays", 1),
        (f"id {AWS_KEY_ID} here", "id [REDACTED] here", 2),
        (ANTHROPIC_KEY[:12] + "<secret>" + ANTHROPIC_KEY[12:], "[REDACTED]", 3),
    ]:
        scrub_passes.clear()
        assert redact._scrub_until_stable(text) == expected
        assert len(scrub_passes) == count, text


def _nested_tags(depth: int) -> str:
    """`<secret>` wrapped in `depth` layers of `<sec` ... `ret>`: each pass removes one tag, so it takes
    `depth + 1` passes to remove them all and one more to see the text is stable."""
    return "<sec" * depth + "<secret>" + "ret>" * depth


def test_redact_payload_fails_closed_when_the_text_still_changes_after_eight_passes(
    scrub_passes: list[str],
) -> None:
    """Eight passes at most. Text that has not settled by then is refused, never stored half scrubbed: the
    error reaches `emit`'s caller and nothing is queued. Its message does not repeat the text."""
    assert redact.redact_payload({"v": _nested_tags(6)}) == {"v": ""}  # 7 changing passes and 1 stable one
    for payload in ({"v": _nested_tags(7)}, {_nested_tags(7): 1}, {"deep": [{"v": _nested_tags(7) + "x"}]}):
        with pytest.raises(ValueError, match="8 redaction passes") as raised:
            redact.redact_payload(payload)
        assert "<sec" not in str(raised.value) and "ret>" not in str(raised.value)
    scrub_passes.clear()
    with pytest.raises(ValueError, match="8 redaction passes"):
        redact._scrub_until_stable(_nested_tags(50))
    assert len(scrub_passes) == 8, "it gives up after eight passes, however deep the nesting"


def test_importing_the_redactor_loads_neither_pydantic_nor_sqlalchemy() -> None:
    """The redactor has no runtime dependency (the vault and `agentogami.api` use it), so the two `__init__` files
    on the way to `agentogami.kernel.events.redact` (`agentogami/kernel/__init__.py` and
    `agentogami/kernel/events/__init__.py`) must stay import-free. A fresh interpreter, because this process has
    long loaded both libraries. It starts in the folder of the `agentogami` this process imported, so it imports
    that same package."""
    code = (
        "import json, sys\n"
        "import agentogami, agentogami.kernel.events.redact\n"
        "reached = 'agentogami.kernel.events.redact' in sys.modules\n"
        "loaded = [name for name in ('pydantic', 'sqlalchemy') if name in sys.modules]\n"
        "print(json.dumps({'reached': reached, 'loaded': loaded}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(agentogami.__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["reached"], "the redactor module did not load: the guard guards nothing"
    assert report["loaded"] == [], "importing the redactor loads a library it must not need"
