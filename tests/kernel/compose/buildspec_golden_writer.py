"""Writes the BuildSpec compile goldens: one JSON file per shipped archetype and one for the brain (work
item 02.94; spec 01 section 4.5; compose-context.md T02.94).

    python tests/kernel/compose/buildspec_golden_writer.py --write    # write golden/buildspec/*.json
    python tests/kernel/compose/buildspec_golden_writer.py --check    # exit 1 on any drift, write nothing
    AGENTOGAMI_BRAIN_PROMPT=p11 python tests/kernel/compose/buildspec_golden_writer.py --write --out <copy>   # the p11 rollback's brain (the default is p12 since 2026-11-19)

Each case compiles a real BuildSpec with `agentogami.buildspec_compile.to_agentspec`:

- `assistant`, `browser`, `coding`, `research`: the shipped presets (`agentogami/data/archetypes/*.json`), with
  the meta the hand-written 01.19 fixtures name (`tests/contracts/golden/archetypes/*.agent.yaml`): the
  archetype's name, version "0.1.0" and `models.main` from design section 12.2 L1176. Its profile and audience are
  a person's record, not the preset's (05.18): `STACKS` says, for each archetype, the smallest stack where it
  validates (`assistant`: act, because memory's tools write; `research`: research, for delegation;
  `coding`: research and internal, for exec beside delegation), and the trusted deployment configuration it needs
  (`TRUSTED`);
- `brain`: the brain's own BuildSpec and meta, `clients/brain/src/brain/kernel.py:brain_buildspec` and `brain_meta`
  (work item 02.02 part c), the pair `brain_client_writer.py` compiles into `clients/brain/agent.yaml`: pack v0 and
  the default prompt version, the prompt's static part (`render_static_prompt`; the stage, the research rule, the
  briefing and the needs are the per-turn part, which the brain sends in layer 7: 02.02 part e), the
  `max_cost_usd` dial, the registered tools `research_read` and `check_spec` and their module. Its profile is
  `assist`, as work item 02.02 compiles it.

A case is written as ``<name>.json`` in ``golden/buildspec/``: ``{"agentspec": ..., "report": ...}``, each
the record's ``model_dump(mode="json")``, then ``json.dumps(indent=2, sort_keys=True, ensure_ascii=False)``
and a final newline. ``test_buildspec_compile.py`` runs the check in-process.

"""

from __future__ import annotations

import sys as _sys0549  # 05.49: the brain package is a separate distribution; from a checkout, find its src/
from pathlib import Path as _Path0549
_sys0549.path.insert(0, str(next(p for p in _Path0549(__file__).resolve().parents if (p / "clients" / "brain" / "src" / "brain").is_dir()) / "clients" / "brain" / "src"))
import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agentogami.buildspec_schema import BuildSpecError, load_archetype
from agentogami.buildspec_compile import CompileMeta, MappingReport, to_agentspec
from agentogami.contracts import AgentSpec, Profile, SpecRef

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "buildspec"
REGENERATE = "python tests/kernel/compose/buildspec_golden_writer.py --write"

ARCHETYPES = ("assistant", "browser", "coding", "research")
MODEL = "anthropic:claude-sonnet-4-6"  # design section 12.2 L1176, as the 01.19 fixtures write it
MAX_OUTPUT_TOKENS = 4000
ARCHETYPE_VERSION = "0.1.0"

BRAIN = "brain"


# 05.18: where each archetype validates. The compiler never picks a profile or an audience (
# the default is customer, and no BuildSpec key sets it), so this is what a person's recorded choices say for the
# preset, passed in `CompileMeta`; `validate` (and assembly) refuse anything lower. `env` is the only
# environment where it validates: delegation's positive depth is dev-only.
STACKS = {
    "assistant": {"profile": Profile.ACT, "audience": "customer", "env": "dev"},  # memory_write/memory_edit are writes
    "browser": {"profile": Profile.ASSIST, "audience": "customer", "env": "dev"},
    "research": {"profile": Profile.RESEARCH, "audience": "customer", "env": "dev"},
    # exec needs an internal audience and a profile that admits approvals plus the host's isolated backend; delegation
    # needs research itself (validate and `_ResearchPlan`), which the operator stack includes but is not.
    "coding": {"profile": Profile.RESEARCH, "audience": "internal", "env": "dev"},
}
# The deployment's trusted capability configuration (its own agent.yaml, `_candidate_meta`): never a BuildSpec key's.
CHILD = SpecRef(client_id="probe-client", name="helper", version="1", spec_hash="2" * 64)
TRUSTED = {
    "memory": {},
    "retrieval": {"index": "manuals"},
    "delegation": {"allowed_specs": [CHILD.model_dump(mode="json")], "max_concurrent": 2, "timeout_s": 30.0,
                   "sublimit": {"model_requests": 10, "tool_calls": 10, "active_time_s": 60.0,
                                "policy_denials": 1, "spend": 300000}},
    "tasks": {"idempotency_window_s": 600.0, "max_active_tasks_per_principal": 2, "max_task_runs_per_deployment": 3},
    "exec": {"timeout_s": 600.0},
}
SKILL_PIN = {"path": "skills/manual", "hash": "sha256:" + "1" * 64, "listed": True}


def archetype_meta(name: str) -> CompileMeta:
    # Pure compiler fixtures only. Actual pinned-file verification/native host
    # acceptance lives in tests/hosts/test_buildspec_catalog_native.py and
    # test_every_archetype_compiles_and_validates.
    stack = STACKS.get(name, STACKS["browser"])
    return CompileMeta(name=name, version=ARCHETYPE_VERSION, model=MODEL, max_output_tokens=MAX_OUTPUT_TOKENS,
        profile=stack["profile"], audience=stack["audience"], capability_configs=TRUSTED, skill_pins=(SKILL_PIN,))


def brain_buildspec() -> dict[str, Any]:
    """The brain's BuildSpec: the kernel module's (see the module docstring), defined once."""
    from brain import kernel

    return kernel.brain_buildspec()


def brain_meta() -> CompileMeta:
    from brain import kernel

    return kernel.brain_meta()


def build_cases() -> dict[str, tuple[AgentSpec, MappingReport] | str]:
    cases = {}
    for name in ARCHETYPES:
        try:
            cases[name] = to_agentspec(load_archetype(name), archetype_meta(name))
        except BuildSpecError as error:
            cases[name] = str(error)
    cases[BRAIN] = to_agentspec(brain_buildspec(), brain_meta())
    return cases


def render(spec: AgentSpec, report: MappingReport) -> str:
    document = {"agentspec": spec.model_dump(mode="json"), "report": report.model_dump(mode="json")}
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def file_name(case: str) -> str:
    return f"{case}.json"


def expected_files() -> dict[str, str]:
    """File name -> content, for every case."""
    return {file_name(case): (json.dumps({"refused": compiled}, indent=2, sort_keys=True) + "\n"
                             if isinstance(compiled, str) else render(*compiled))
            for case, compiled in build_cases().items()}


def check(directory: Path = GOLDEN_DIR) -> list[str]:
    """What differs between `directory` and what the cases render: a missing file, a changed file and a
    file no case builds, one line each (empty when the folder is exactly the cases')."""
    expected = expected_files()
    present = {path.name: path for path in directory.iterdir() if path.is_file()} if directory.is_dir() else {}
    problems = [f"{name}: missing" for name in sorted(expected.keys() - present.keys())]
    problems += [
        f"{name}: differs from what the writer builds"
        for name in sorted(expected.keys() & present.keys())
        if present[name].read_text(encoding="utf-8") != expected[name]
    ]
    problems += [f"{name}: no case builds it" for name in sorted(present.keys() - expected.keys())]
    return problems


def write(directory: Path = GOLDEN_DIR) -> int:
    """Write every case and remove the files no case builds; the number written."""
    directory.mkdir(parents=True, exist_ok=True)
    expected = expected_files()
    for stale in sorted(path for path in directory.iterdir() if path.is_file() and path.name not in expected):
        stale.unlink()
        print(f"removed {stale.name}")
    for name, text in expected.items():
        (directory / name).write_text(text, encoding="utf-8", newline="\n")
    return len(expected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the BuildSpec compile goldens, or check that they are current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if any golden is missing, stale or changed; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the goldens from the cases")
    # RF-23: a prompt other than the default (AGENTOGAMI_BRAIN_PROMPT=p11) compiles another brain case; its goldens go to a copy,
    # never over the committed ones (clients/brain/README.md, "Prompt version and rollback").
    parser.add_argument("--out", type=Path, default=GOLDEN_DIR, help="the golden folder to write or check (default: the committed one)")
    args = parser.parse_args(argv)
    from brain.tool_text import DEFAULT_BRAIN_PROMPT, PROMPT
    if args.write and args.out.resolve() == GOLDEN_DIR.resolve() and PROMPT != DEFAULT_BRAIN_PROMPT:
        print(f"AGENTOGAMI_BRAIN_PROMPT selects {PROMPT}, not the default {DEFAULT_BRAIN_PROMPT}: the committed goldens are never "
              "written for it; pass --out <folder>", file=sys.stderr)
        return 2
    if args.write:
        print(f"wrote {write(args.out)} BuildSpec goldens to {args.out}")
        return 0
    problems = check(args.out)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"{len(problems)} BuildSpec golden(s) out of date: run `{REGENERATE}`", file=sys.stderr)
        return 1
    print(f"{len(expected_files())} BuildSpec goldens are current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
