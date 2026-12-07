# clients/brain: the brain's client folder

- `agent.yaml` is generated, never edited by hand: `python tests/kernel/compose/brain_client_writer.py --write`
  (`--check` exits 1 on drift). It is the default prompt's (p13). `rollback/agent.p12.yaml` is the p12 rollback file and
  `rollback/agent.p11.yaml` the older p11 one, each generated the same way with `AGENTOGAMI_BRAIN_PROMPT=p12 ... --write --out
  rollback/agent.p12.yaml` (see "Prompt version and rollback").
- `skills/` holds the brain's playbooks, pinned in `agent.yaml` by content hash. Editing a playbook changes its
  pin: regenerate `agent.yaml` (and the rollback files, when it is a playbook p12 or p11 pins: a test fails until you do).
- `deploy/dev.yaml`, `deploy/prod.yaml`: the deployments (`cache: on`, checked by the operator's probe of
  2026-10-17).

## Prompt version and rollback

**Since (Issue #172) the default is p13** (stamp `v0-p13-scaffold1`; what it changes is in `docs/refactor/decisions.md`
to ). `AGENTOGAMI_BRAIN_PROMPT=p12` rolls back to p12 with the committed `rollback/agent.p12.yaml`, exactly as the p11
steps below say for p11 (read p12 for p11 in them). A test stack flips between the two with the variable and the file, nothing
else: `AGENTOGAMI_BRAIN_PROMPT=p12` in the environment of every process that imports the brain, and `rollback/agent.p12.yaml` as the
client's `agent.yaml`; the host refuses to start when the two disagree. The text below is from the p12 era and stays as written.

**p13l, a trial arm:** p13 with lazy tool families. The same core text, tools and tool texts; only 19 tools are offered from
the first request (`brain/kernel.py:P13L_CORE`), and each other family waits behind its skill (`skills/p13l/`). Run it the
same way: `AGENTOGAMI_BRAIN_PROMPT=p13l` and the committed `rollback/agent.p13l.yaml` as the client's `agent.yaml`. It is never the
default and not a rollback.

**The lean trial profile p14** is switched on the same way: `AGENTOGAMI_BRAIN_PROMPT=p14` and the committed
`rollback/agent.p14.yaml` as the client's `agent.yaml`. It is a second profile beside p13, not a rollback: a short agent-designer
prompt (`src/brain/prompt_p14.py`), a fixed list of about 25 tools (`tool_text.P14_TOOLS`), a facts block in place of the Next move (every profile from p12 on has it now),
and notes as a workbench file (`work/notes/PROJECT.md`). Regenerate its file with `AGENTOGAMI_BRAIN_PROMPT=p14 python
tests/kernel/compose/brain_client_writer.py --write --out clients/brain/rollback/agent.p14.yaml`.

The brain runs prompt **p12** by default (the owner's decision of 2026-11-19; stamp `v0-p12-scaffold1`). The rule set for that
(p12 becomes the default only if a live comparison on the same cases shows it at least as good) was **not formally met**: the fair
p11 comparison run was not obtained; the evidence is two live kits on Sonnet 5.5 with p12 (`docs/use-cases/BRAIN-P12-CORE.md`), and
the owner decided knowing this. `AGENTOGAMI_BRAIN_PROMPT=p11` rolls back to **p11**, byte for byte what the default was before; `p10` is
the older rollback. The variable is read when the
brain's modules import, and it selects the tool list, the tool descriptions, the playbooks and the per-turn part; the instructions
themselves come from `agent.yaml`. So a rollback needs both, the variable and the matching file, and a restart.

**Roll back to p11 in production (three lines):**

1. In the client folder the host runs, replace `agent.yaml` with the committed p11 file `rollback/agent.p11.yaml`
   (`cp <client>/rollback/agent.p11.yaml <client>/agent.yaml`; or write it: `AGENTOGAMI_BRAIN_PROMPT=p11 python
   tests/kernel/compose/brain_client_writer.py --write --out <client>/agent.yaml`; both give the same bytes, which a test holds).
2. Set `AGENTOGAMI_BRAIN_PROMPT=p11` in the environment of **every process that imports the brain** (Docker Compose: the app service's
   `environment:`, and any worker, scanner or script service that runs the brain's modules). The host-start check refuses a
   mismatch only in a process that runs it; a process without the variable would run p12's tools and texts beside the p11 file.
3. Restart the app. Undo it the other way: remove the variable, restore the shipped `agent.yaml`, restart.

The host refuses to start, naming `AGENTOGAMI_BRAIN_PROMPT` (exit 2, one line, before any database), when the variable and the file's
prompt disagree, in both directions: `p11` with the shipped p12 file, and no variable with the p11 file; so a half-done rollback
never runs as a mix of the two prompts. Playbooks are pinned in the file by content hash, so the `skills/` folder must be this
release's (a pin that does not match is refused when the skills load).

**What a restart does to what is open.** A conversation and its workspace carry over: the history, the needs, the project record
and every note file are the same records under both prompts, and a rollback keeps what p12 wrote (tried lines and archived
reasons stay in `project/notes.json`; p11 reads and rewrites them). A run that is open when the host restarts (a turn running, or
waiting for an approval card) is pinned to the spec it began under: it finishes with that prompt's instructions (the old core)
beside the new host's lines, and only the conversation's next turn runs the new prompt. To avoid that, drain first: let open runs
finish, or decide the pending cards, as for any release that changes the brain's spec (`agentogami inspect` lists them).

The prompts are all under automatic checks: the writers' `--check` for the shipped (p13) files, and, for each rollback, `--check
--out rollback/agent.<p12|p11>.yaml` (and the goldens `tests/kernel/compose/golden/brain_<p12|p11>/brain.json`), run by
`tests/clients/brain/test_prompt_p13.py`; the tests that assert a rollback prompt carry `@pytest.mark.prompt_p12` or
`@pytest.mark.prompt_p11` and run in a process started with that variable (`tests/test_brain_prompt_variants.py`).

### Other variants (p10, a stack on p11)

For p10, or to write a p11 file elsewhere, write the file into the client copy the host runs, never into this folder:

    AGENTOGAMI_BRAIN_PROMPT=p10 python tests/kernel/compose/brain_client_writer.py --write --out <client>/agent.yaml
    AGENTOGAMI_BRAIN_PROMPT=p10 python tests/kernel/compose/brain_client_writer.py --check --out <client>/agent.yaml

and start the host with the same variable (`AGENTOGAMI_BRAIN_PROMPT=p10 python -m agentogami.hosts`). At a prompt that is not the
default both writers refuse `--write` without `--out`, so the committed files are never written for it. The BuildSpec goldens of
the other prompt: `AGENTOGAMI_BRAIN_PROMPT=p11 python tests/kernel/compose/buildspec_golden_writer.py --write --out <dir>` writes
them to a copy; only `brain.json` differs from the committed ones.

### What p12 is (RF-23)

p12 is the method-first core (`docs/use-cases/BRAIN-P12-CORE.md`): p11's tools plus the project tree's two reads
(`project_list`, `project_read`; WS-A, `src/brain/project_files.py`, with a per-request pointer line), `try_draft` (RF-18b,
`src/brain/trial_tools.py`: a trial of the unbuilt draft in the made-up test world, staff only), a shorter core, short
tool descriptions (TD-1: `src/brain/tool_text.py:P12_DESCRIPTIONS`, whose dropped sentences live in the tool's schema, a refusal,
a playbook or the core; `tests/clients/brain/test_prompt_p12.py:TOOL_MOVED`), read_agent_quality's p12 addition, three more
playbooks (`skills/after-a-self-test`, `skills/reading-client-material`, `skills/shaping-the-draft`, pinned only at p12), the
host's `## Platform facts` block in place of the status line (no scripted Next move in any profile), the Resume block after a reset, the tail budget and the workspace rules
(`project/tried.md`, `project/why-archive.md`, one current step in the plan). At p11 none of these exists: the host renders its p12
lines only when the process runs p12.

## The package (05.49)

Client 1 is its own package in the agentogami repo: `pyproject.toml` (`agentogami-brain`, one exact core release), `agent.yaml`,
`deploy/{dev,prod}.yaml`, `app.py` and the source in `src/brain/` (it was `agentogami/ext/`, `agentogami/buildspec.py` and the
engine table). It imports only `agentogami.api` (and `agentogami.testing` from `brain.tests`): `.importlinter` here is the rule,
`tests/test_client_boundary.py` holds it at zero, and `agentogami check`'s client scan reads the whole folder.

- Develop: `pip install -e ../.. -e .` (the core from this checkout, then this package). The suite and the scripts find
  `src/` from a checkout without an install.
- Run: `python app.py` (the core's host for this folder; `AGENTOGAMI_CLIENT_ROOT` defaults to it).
- Test: `agentogami test --env dev` here (conformance on Postgres), `pytest tests/clients tests/kernel/compose` at the repo root.
- Pin: `agentogami[kernel,service]==X.Y.Z` where X.Y.Z is `agentogami/_version.py`; only a pin-bump moves it.
- The move: `tools/move_0549.py` (re-runnable; its header lists the hand fixes). The core hosts and test kit still import
  `brain.*` (the list is `tests/fixtures/core_imports_brain.txt`; it only shrinks).
