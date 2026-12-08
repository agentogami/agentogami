"""Writes the golden of `agentogami check --json` on the assist example (work item 02.46; runtime-hosts.md
section 2 row 02.46 "the template client's report matches its golden file", section 6 T02.45-T02.48).

    python tests/hosts/check_golden_writer.py --write    # write golden/check_assist_minimal.json
    python tests/hosts/check_golden_writer.py --check    # exit 1 on any drift, write nothing

The case is a temporary copy of `examples/assist_minimal`, the client the golden run uses, checked from its
own folder with the two variables its secret references name set to planted values. The golden is the exact
text `check --json` prints (``json.dumps(indent=2, sort_keys=True)`` and a final newline). It holds no path
of the machine and no secret value: a reference is reported by its name and its status only. A run that does
not exit 0 is never written as a golden.

"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

from agentogami.hosts.cli import main

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "assist_minimal"
GOLDEN = Path(__file__).resolve().parent / "golden" / "check_assist_minimal.json"
REGENERATE = "python tests/hosts/check_golden_writer.py --write"

# The variables of the two references in the example's deploy/dev.yaml, written out by hand (the env adapter's
# rule: `AGENTOGAMI_SECRET_` and the name upper-cased, every other character turned into `_`), so the test does
# not compute them the way the code does.
DSN_VARIABLE = "AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_POSTGRES_DSN"
KEY_VARIABLE = "AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_ANTHROPIC"
PLANTED_DSN = "postgresql://planted-user:Zk9fQ2-planted-dsn-81c4d7@db.invalid/planted"
PLANTED_KEY = "sk-planted-Hq7w3n-planted-key-5e0a92"
PLANTED = (PLANTED_DSN, PLANTED_KEY)


def copy_example(destination: Path) -> Path:
    """The example client, copied to `destination` without its bytecode."""
    return Path(shutil.copytree(EXAMPLE, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")))


@contextlib.contextmanager
def _in_directory(folder: Path) -> Iterator[None]:
    # `contextlib.chdir` is Python 3.11; the project supports 3.10.
    before = Path.cwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(before)


def render() -> tuple[int, str]:
    """The exit code and the stdout of `check --json` on a fresh copy of the example."""
    with tempfile.TemporaryDirectory(prefix="agentogami-check-golden-") as folder:
        client = copy_example(Path(folder) / "client")
        planted = {DSN_VARIABLE: PLANTED_DSN, KEY_VARIABLE: PLANTED_KEY}
        stdout = io.StringIO()
        with _in_directory(client), mock.patch.dict(os.environ, planted), contextlib.redirect_stdout(stdout):
            code = main(["check", "--json"])
    return code, stdout.getvalue()


def check() -> list[str]:
    """What differs between the golden and a fresh run (empty when it is current)."""
    code, text = render()
    problems = [] if code == 0 else [f"check --json exited {code} on the example, not 0"]
    if not GOLDEN.is_file():
        return problems + [f"{GOLDEN.name}: missing"]
    if GOLDEN.read_text(encoding="utf-8") != text:
        problems.append(f"{GOLDEN.name}: differs from what check --json prints")
    return problems


def write() -> None:
    code, text = render()
    if code != 0:
        raise SystemExit(f"check --json exited {code} on the example: it is not written as a golden")
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(text, encoding="utf-8", newline="\n")


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the check golden, or check that it is current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if the golden is missing or changed; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the golden from a fresh run")
    args = parser.parse_args(argv)
    if args.write:
        write()
        print(f"wrote {GOLDEN}")
        return 0
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"the check golden is out of date: run `{REGENERATE}`", file=sys.stderr)
        return 1
    print("the check golden is current")
    return 0


if __name__ == "__main__":
    sys.exit(run())
