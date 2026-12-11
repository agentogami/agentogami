"""The command lines in the docs are commands the CLI accepts.

Every line that starts with the ``agentogami`` command (by name or by its path) in ``docs/`` and in every
README under ``examples/`` is parsed with the CLI's own parser. A documented option the CLI does not
have, or a missing argument, fails here instead of at a developer's first try.
"""

from __future__ import annotations

import contextlib
import io
import re
import shlex
from pathlib import Path

import pytest

from agentogami.hosts.cli import _parser

ROOT = Path(__file__).resolve().parents[1]
# a command line: the program by its name, or by a path to it such as .venv/bin/agentogami or ../../.venv/bin/agentogami
COMMAND_LINE = re.compile(r"^(\S*/)?agentogami\s")


def _documented_commands() -> list[tuple[str, int, str]]:
    files = sorted((ROOT / "docs").rglob("*.md")) + sorted((ROOT / "examples").rglob("README.md"))
    found: list[tuple[str, int, str]] = []
    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        index = 0
        while index < len(lines):
            text = lines[index].strip()
            start = index
            index += 1
            if not COMMAND_LINE.match(text):
                continue
            # a command continued with a trailing backslash is read as one line
            while text.endswith("\\") and index < len(lines):
                text = text[:-1].rstrip() + " " + lines[index].strip()
                index += 1
            found.append((str(path.relative_to(ROOT)), start + 1, text))
    return found


COMMANDS = _documented_commands()


def test_the_docs_name_commands_to_check():
    assert len(COMMANDS) >= 5, "the scan found too few documented commands to mean anything"


@pytest.mark.parametrize("where, line, command", COMMANDS, ids=[f"{w}:{n}" for w, n, _ in COMMANDS])
def test_a_documented_command_is_accepted_by_the_cli(where, line, command):
    args = shlex.split(command)[1:]  # the first word is the program name, whichever path it was called by
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
        try:
            _parser().parse_args(args)
        except SystemExit:
            pass
    assert not errors.getvalue().strip(), f"{where}:{line} documents `{command}`, which the CLI rejects:\n{errors.getvalue()}"
