"""Write agentogami/schemas/agentspec.schema.json, the JSON Schema of `AgentSpec` (the `agent.yaml`
schema; work item 01.06, spec 01 §4.1 and §5; design §12.7 "AgentSpec: schema-validated, versioned
data").

    python scripts/gen_agentspec_schema.py           # write the file
    python scripts/gen_agentspec_schema.py --check   # exit 1 when the committed file is stale

tests/contracts/test_contracts_agentspec.py fails when the committed file differs from what this
script writes, so a change to `AgentSpec` lands together with its schema. The file ships in the
wheel (pyproject `[tool.setuptools.package-data]`).
"""

# Ported from hermes-agent@0a374d167 scripts/gen_gateway_contracts.py:render_all, main, with
# changes: one JSON file instead of TypeScript and OpenRPC, written with "\n" line endings on every
# OS, and the parent folder created on the first run.

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentogami.contracts import AgentSpec  # noqa: E402

OUT = ROOT / "agentogami" / "schemas" / "agentspec.schema.json"


def render() -> str:
    return json.dumps(AgentSpec.model_json_schema(), indent=2, ensure_ascii=False) + "\n"


def render_all() -> dict[Path, str]:
    return {OUT: render()}


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    check = "--check" in args
    stale = []
    for path, text in render_all().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        if check:
            stale.append(path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.relative_to(ROOT).as_posix()}")
    if stale:
        for p in stale:
            print(f"stale: {p.relative_to(ROOT).as_posix()} - run python scripts/gen_agentspec_schema.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
