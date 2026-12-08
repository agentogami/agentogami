"""Writes tests/fixtures/prompt_p11_nodeids.txt: the exact set of tests that assert the brain's p11 rollback prompt; with
AGENTOGAMI_BRAIN_PROMPT=p12, tests/fixtures/prompt_p12_nodeids.txt, the same for the p12 rollback (p13 is the default).

    AGENTOGAMI_BRAIN_PROMPT=p11 python tests/fixture_writers/prompt_p11_nodeids_writer.py --write
    AGENTOGAMI_BRAIN_PROMPT=p11 python tests/fixture_writers/prompt_p11_nodeids_writer.py --check     # exit 1 on drift
    AGENTOGAMI_BRAIN_PROMPT=p12 python tests/fixture_writers/prompt_p11_nodeids_writer.py --write

A test marked `prompt_p11` runs only in a process started with AGENTOGAMI_BRAIN_PROMPT=p11 (tests/conftest.py); the default process
(p12) deselects it. tests/test_brain_prompt_variants.py runs the p11 process and compares what ran with this list, so a deleted or
misspelt marker, or a test that moved, fails by name instead of shrinking the set unseen. One line per node id; a line ends with
" postgres" when the test needs the database (it is skipped, never failed, where none is configured). Sorted.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROLLBACK = os.environ.get("AGENTOGAMI_BRAIN_PROMPT", "").strip() or "p11"
if ROLLBACK not in ("p11", "p12", "p14"):   # P14, the lean trial profile, has its own process too
    raise SystemExit(f"AGENTOGAMI_BRAIN_PROMPT={ROLLBACK!r}: the variants are p11, p12 and p14")
LIST = REPO / "tests" / "fixtures" / f"prompt_{ROLLBACK}_nodeids.txt"


def collect(expression: str) -> list[str]:
    env = {**os.environ, "AGENTOGAMI_BRAIN_PROMPT": ROLLBACK}
    done = subprocess.run([sys.executable, "-m", "pytest", "tests", "-m", expression, "--collect-only", "-q", "-p", "no:cacheprovider"],
                          capture_output=True, text=True, env=env, cwd=str(REPO), timeout=900)
    if done.returncode not in (0, 5):
        raise SystemExit(f"collection failed ({done.returncode}):\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
    return [line.strip() for line in done.stdout.splitlines() if "::" in line and line.startswith("tests/")]


def render() -> str:
    every, postgres = collect(f"prompt_{ROLLBACK}"), set(collect(f"prompt_{ROLLBACK} and postgres"))
    return "".join(f"{node}{' postgres' if node in postgres else ''}\n" for node in sorted(every))


def main(argv: list[str]) -> int:
    if argv[:1] not in (["--write"], ["--check"]):
        print(__doc__)
        return 2
    text = render()
    if argv[0] == "--write":
        LIST.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {len(text.splitlines())} node ids to {LIST}")
        return 0
    if LIST.read_text(encoding="utf-8") != text:
        print(f"{LIST.name} is out of date: run `AGENTOGAMI_BRAIN_PROMPT={ROLLBACK} python {Path(__file__).relative_to(REPO)} --write`", file=sys.stderr)
        return 1
    print(f"{LIST.name} is current ({len(text.splitlines())} node ids)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
