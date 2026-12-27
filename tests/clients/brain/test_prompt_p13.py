"""(Issue #172; the brain scan of 16 live build conversations, section 3):
prompt p13, the brain's default. p12 is the rollback, held byte for byte by test_prompt_p12.py in a p12 process of its own
(tests/test_brain_prompt_variants.py); p11 is the older rollback (test_prompt_p11.py).

What these tests hold:
- the switch: p13 by default, p12 and p11 by the variable, anything else refused;
- the rollback procedure (clients/brain/README.md): the writer makes the p12 and p11 agent.yaml copies byte for byte as committed,
  and the host refuses to start when the variable and the file disagree, in both directions;
- the BuildSpec goldens of every variant: only the brain case differs, and p12's and p11's are the committed ones.
Offline: no model, no database."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from brain import kernel, prompt, tool_text

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"
WRITER = REPO / "tests" / "kernel" / "compose" / "brain_client_writer.py"
GOLDEN_WRITER = REPO / "tests" / "kernel" / "compose" / "buildspec_golden_writer.py"
ROLLBACKS = {"p12": BRAIN / "rollback" / "agent.p12.yaml", "p11": BRAIN / "rollback" / "agent.p11.yaml"}
GOLDEN_DIR = REPO / "tests" / "kernel" / "compose" / "golden"


def test_the_switch_names_p13_and_refuses_anything_else():
    assert tool_text.DEFAULT_BRAIN_PROMPT == "p13" and tool_text.brain_prompt_version({}) == "p13"
    for version in ("p14", "p13", "p12", "p11", "p10"):   # P14 is the lean trial profile
        assert tool_text.brain_prompt_version({"AGENTOGAMI_BRAIN_PROMPT": version}) == version
    assert tool_text.brain_prompt_version({"AGENTOGAMI_BRAIN_PROMPT": ""}) == "p13", "an empty variable is unset"
    with pytest.raises(ValueError):
        tool_text.brain_prompt_version({"AGENTOGAMI_BRAIN_PROMPT": "p15"})
    assert tool_text.prompt_drift("v0-p12-scaffold1").startswith("selects p13, but the brain's agent.yaml was written for p12")
    assert tool_text.prompt_drift("v0-p13-scaffold1") is None
    assert tool_text.PROMPT == kernel.PROMPT_VERSION == "p13" and tool_text.at_p13() and not tool_text.at_p14()


def _env(tmp_path, prompt_value):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENTOGAMI_")}
    env.update(PYTHONPATH=os.pathsep.join([str(REPO), os.environ.get("PYTHONPATH", "")]), AGENTOGAMI_CLIENT_ROOT=str(BRAIN),
               AGENTOGAMI_CLIENT_ID="brain-p13", AGENTOGAMI_ENV="dev", AGENTOGAMI_DATABASE_URL="postgresql+psycopg://nobody@127.0.0.1:9/none",
               AGENTOGAMI_ARTIFACTS_DIR=str(tmp_path / "artifacts"))
    if prompt_value:
        env["AGENTOGAMI_BRAIN_PROMPT"] = prompt_value
    return env


def _run(*args, env, cwd=None):
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, env=env, cwd=cwd, timeout=180)


def _host_start(tmp_path, prompt_value, client_root):
    """`python -m agentogami.hosts` with the variable and a client folder: refuses before any database (exit 2) when they disagree."""
    env = _env(tmp_path, prompt_value)
    env["AGENTOGAMI_CLIENT_ROOT"] = str(client_root)
    return _run("-m", "agentogami.hosts", env=env, cwd=str(tmp_path))


@pytest.mark.slow
@pytest.mark.parametrize("rollback", sorted(ROLLBACKS))
def test_the_default_is_p13_and_each_rollback_procedure_works_in_both_directions(tmp_path, rollback):
    """The default (the variable unset) is p13 and the shipped files are p13's; a rollback is the variable AND its committed file.
    (1) the committed files are current for the default and for the rollback (the writer's --check); (2) the rollback's writer run
    copies its committed file byte for byte, and the drift checks of that process accept it; (3) the host refuses to start in each
    half-done state, naming the variable; (4) the writers never write a committed default file for a rollback (no --out)."""
    path = ROLLBACKS[rollback]
    default_env, back_env = _env(tmp_path, None), _env(tmp_path, rollback)
    default = _run(str(WRITER), "--check", env=default_env)
    assert default.returncode == 0 and "current" in default.stdout, default.stderr[-2000:]
    both = _run(str(WRITER), "--check", "--out", str(path), env=back_env)
    assert both.returncode == 0 and "current" in both.stdout, both.stderr[-2000:]
    assert _run(str(WRITER), "--check", "--out", str(path), env=default_env).returncode == 1, "p13's check refuses the rollback file"
    assert _run(str(WRITER), "--check", env=back_env).returncode == 1, "the rollback's check refuses the shipped p13 file"
    copy = tmp_path / "agent.yaml"
    wrote = _run(str(WRITER), "--write", "--out", str(copy), env=back_env)
    assert wrote.returncode == 0, wrote.stderr[-2000:]
    assert copy.read_bytes() == path.read_bytes(), "the rollback's writer builds its committed file byte for byte"
    spec = yaml.safe_load(copy.read_text(encoding="utf-8"))
    assert spec["version"] == f"v0-{rollback}-scaffold1"
    assert [entry["path"] for entry in spec["skills"]] == [f"skills/{name}" for name in kernel.playbooks_for(rollback)]
    drift = _run("-c", "import sys, yaml; from brain import kernel, tool_text; spec = yaml.safe_load(open(sys.argv[1])); "
                       "print(kernel.instructions_drift(spec['instructions']), tool_text.prompt_drift(spec['version']))",
                 str(copy), env=back_env)
    assert drift.returncode == 0 and drift.stdout.strip() == "None None", (drift.stdout, drift.stderr[-2000:])
    shipped = (BRAIN / "agent.yaml").read_bytes()
    over = _run(str(WRITER), "--write", env=back_env)
    assert over.returncode == 2 and "pass --out" in over.stderr and (BRAIN / "agent.yaml").read_bytes() == shipped, over.stderr
    golden = GOLDEN_DIR / "buildspec" / "brain.json"
    before = golden.read_bytes()
    over = _run(str(GOLDEN_WRITER), "--write", env=back_env)
    assert over.returncode == 2 and "pass --out" in over.stderr and golden.read_bytes() == before, over.stderr
    refused = _host_start(tmp_path, rollback, BRAIN)
    assert refused.returncode == 2, refused.stderr[-2000:]
    assert (f"agentogami: cannot start: AGENTOGAMI_BRAIN_PROMPT selects {rollback}, but the brain's agent.yaml was written for p13 "
            "(version v0-p13-scaffold1)") in refused.stderr, refused.stderr[-2000:]
    client = tmp_path / f"client-with-the-{rollback}-file"
    shutil.copytree(BRAIN, client, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(path, client / "agent.yaml")
    refused = _host_start(tmp_path, None, client)
    assert refused.returncode == 2, refused.stderr[-2000:]
    assert (f"agentogami: cannot start: AGENTOGAMI_BRAIN_PROMPT selects p13, but the brain's agent.yaml was written for {rollback} "
            f"(version v0-{rollback}-scaffold1)") in refused.stderr, refused.stderr[-2000:]


@pytest.mark.slow
@pytest.mark.parametrize("rollback", sorted(ROLLBACKS))
def test_the_buildspec_goldens_hold_every_brain_variant_and_only_the_brain_case_differs(tmp_path, rollback):
    """The golden writer's --out: at a rollback it writes the goldens to a copy, --check on the copy passes, only brain.json differs
    from the committed (p13) goldens (no built agent moves), and that brain.json is the rollback's committed golden."""
    out = tmp_path / "goldens"
    env = _env(tmp_path, rollback)
    wrote = _run(str(GOLDEN_WRITER), "--write", "--out", str(out), env=env)
    assert wrote.returncode == 0, wrote.stderr[-2000:]
    assert _run(str(GOLDEN_WRITER), "--check", "--out", str(out), env=env).returncode == 0
    committed = GOLDEN_DIR / "buildspec"
    assert sorted(path.name for path in out.iterdir()) == sorted(path.name for path in committed.iterdir())
    differ = sorted(path.name for path in out.iterdir() if path.read_bytes() != (committed / path.name).read_bytes())
    assert differ == ["brain.json"], differ
    assert (out / "brain.json").read_bytes() == (GOLDEN_DIR / f"brain_{rollback}" / "brain.json").read_bytes()
    assert json.loads((committed / "brain.json").read_text(encoding="utf-8"))["agentspec"]["version"] == "v0-p13-scaffold1"
    assert _run(str(GOLDEN_WRITER), "--check", env=_env(tmp_path, None)).returncode == 0


def test_the_shipped_file_is_the_p13_core():
    shipped = yaml.safe_load((BRAIN / "agent.yaml").read_text(encoding="utf-8"))
    assert shipped["version"] == "v0-p13-scaffold1"
    assert shipped["instructions"] == prompt.render_static_prompt(prompt_version="p13", tools=kernel.prompt_tool_names())
    assert [entry["path"] for entry in shipped["skills"]] == [f"skills/{name}" for name in kernel.P13_PLAYBOOKS]


# ---- to what p13 changes, and the sizes it is held to --------------------------------------------------------------

from brain.phases import render_phase_block  # noqa: E402

OLD_ASK = "Ask only what only the client can know: which system holds the live records the agent reads (never assume it works"
NEW_DECIDE = ("A fix for a failing case and a rebuild for material you hold are yours: do it and report; the build card is the "
              "client's approval, and a stale case is retired on its own client card.")


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_d625_how_you_work_replaces_the_ask_only_sentence_and_never_assumes_a_system_detail():
    p12 = prompt.render_static_prompt(prompt_version="p12", tools=kernel.prompt_tool_names())
    p13 = prompt.render_static_prompt(prompt_version="p13", tools=kernel.prompt_tool_names())
    assert OLD_ASK in p12 and OLD_ASK not in p13
    assert NEW_DECIDE in _flat(p13) and NEW_DECIDE not in _flat(p12)
    assert _flat(p13).count("Ask only what only the client can know") == 1, "replaced, not added"
    assert "A detail of their system (an address, a login) has no default and stays an open need" in _flat(p13)
    from agentogami.api import capability_catalog
    from brain.module_map import module_map
    without_map = p13.replace("\n\n" + module_map(capability_catalog()), "")
    # 's addition (now the facts of Go live after the build) is measured apart; the rest still fits
    assert prompt.P13_GO_LIVE_ADD in p13 and prompt.P13_GO_LIVE_ADD not in p12
    # what the core says about the MCP server a client names, and the three kinds of read, are measured apart too: they are new
    assert prompt.P13_READS_ADD in p13 and prompt.P13_READS_ADD not in p12
    apart = without_map.replace(prompt.P13_GO_LIVE_ADD, "").replace(prompt.P13_READS_ADD, "")
    assert len(apart) <= len(p12), "the replacement is no longer than what it replaces ('s map and 's sentence apart)"
    assert "Otherwise decide, show it, and let them correct it." not in p13
    # nothing else of the core moved but 's module map, 's method paragraph, 's quality fact, 's Go live place and the two lines on
    # the MCP server a client names:
    # every other line of p12's is p13's
    expected = p12
    for old, new in (prompt._P13_METHOD, prompt._P13_TRY_TEST, prompt._P13_QUALITY, prompt._P13_GO_LIVE_PLACE,
                     prompt._P13_MCP_ABILITY, prompt._P13_CONNECTIONS):
        expected = expected.replace(old, new)
    assert without_map.replace(_flat_bullet(without_map), "") == expected.replace(_flat_bullet(expected), "")
    # the hard rules are p12's (p11's) word for word; the turn's ending after them names the Go live card's place
    assert p13[p13.index("## Hard rules"):] == p12[p12.index("## Hard rules"):].replace(*prompt._P13_GO_LIVE_PLACE)


def test_d780_p13_states_go_live_after_the_build_as_facts_and_p12_keeps_its_text():
    """A built agent is tried and taken live when the client chooses; the self-test is a report beside
    it. No sentence says a gate opens Go live; p12, a frozen rollback, keeps its words."""
    p12 = _flat(prompt.render_static_prompt(prompt_version="p12", tools=kernel.prompt_tool_names()))
    p13 = _flat(prompt.render_static_prompt(prompt_version="p13", tools=kernel.prompt_tool_names()))
    for words in ("the client may go live when they choose", "you tell them what it found and propose the improvement, which they "
                  "take or leave; it is never a condition",
                  "they see the agent is built and being improved", "Go live: the client's click, any time once built"):
        assert words in p13, words
    for words in ("platform's gate", "opened Go live", "recommend going live", "after the self-test gate"):
        assert words not in p13, words
    assert "Whether the agent may go live is the platform's gate" in p12


def test_the_core_says_that_a_question_without_a_grade_is_no_reason_to_change_the_agent():
    """The Brain read a question that could not be tried or graded as a failure of the agent and began to change it. Both prompts that report a
    self-test beside Go live say it on every turn; the rollbacks keep their text."""
    from brain.prompt_p14 import p14_static
    said = ("A question that got no grade (it could not be tried or graded) says nothing about the agent: do not change the agent "
            "because of it.")
    tools = kernel.prompt_tool_names()
    assert _flat(prompt.render_static_prompt(prompt_version="p13", tools=tools)).count(said) == 1
    assert _flat(p14_static()).count(said) == 1
    assert said not in _flat(prompt.render_static_prompt(prompt_version="p12", tools=tools))


def test_d701_p13_opens_a_database_card_without_asking_for_its_address_and_p12_reads_what_it_read():
    """(live ra2-uc08-r1): "for a database, its exact destination" sent the brain to ask a non-technical client for the host,
    port, database and schema in chat for nine turns, and no card opened. At p13 the tool and its playbook say the card takes the
    address with the login; p12's and p11's texts stay as they were, and p13's is no longer than p12's."""
    p13 = tool_text.P13_DESCRIPTIONS["record_connection_need"]
    p12 = tool_text.P12_DESCRIPTIONS["record_connection_need"]
    assert "its exact destination" in p12 and "its exact destination" in tool_text.P11_DESCRIPTIONS["record_connection_need"]
    assert "its exact destination" not in p13
    assert "leave destination out: on a database's card the client enters its address with the login" in p13
    assert len(p13) <= len(p12)
    playbook = _flat((BRAIN / "skills" / "connections" / "SKILL.md").read_text("utf-8"))
    assert "its exact destination" not in playbook
    assert "A database's card also takes its address, so open it at once, never asking for the address in chat." in playbook


def _flat_bullet(core: str) -> str:
    start = core.index("- A fix for a failing case") if "- A fix for a failing case" in core else core.index("- Ask only what")
    return core[start:core.index("- When the client changes their mind")]



def test_d625_the_status_line_names_the_open_system_needs_at_p13_only():
    from clients.brain.host_states import BUILT, phases
    report = phases(**BUILT)["report"]
    assert "name no tool yet" not in render_phase_block(report)
    line = render_phase_block(report, open_needs=("S3", "S5"))
    assert line.endswith("Needs of live data or actions that name no tool yet: S3, S5.")
    many = render_phase_block(report, open_needs=tuple(f"S{n}" for n in range(2, 14)))
    assert "S9 and 4 more." in many



def test_review_1_the_bullet_says_a_stale_case_is_retired_on_its_own_card():
    """Review 1 of p13 (minor): transition_quality_case asks the client on its own card, so retiring a stale case is not covered by
    the build card."""
    p13 = _flat(prompt.render_static_prompt(prompt_version="p13", tools=kernel.prompt_tool_names()))
    assert "a stale case is retired on its own client card" in p13
    assert "retiring a stale case are yours" not in p13




def test_d788_p13_tells_the_designer_a_typed_answer_reticks_the_page_card_and_p11_p12_keep_their_text():
    """Both tester builds stopped at the page-choice card. The person typed "everything except the
    blog", the brain said the typed words could not stand in for the card, and told them to reload the page. At p13 the tool's
    text says what the tool does in a later turn (the card on screen re-ticks; only the person's press reads), without telling the
    brain when to call it (the owner's rule: a general tool that explains itself, no prescribed step); p11's and p12's are unchanged."""
    p11 = tool_text.P11_DESCRIPTIONS["suggest_pages"]
    p13 = tool_text.P13_DESCRIPTIONS["suggest_pages"]
    assert "answer the card in words" not in p11 and "suggest_pages" not in tool_text.P12_DESCRIPTIONS
    assert "in a later turn too: the card re-ticks under that reply" in p13
    assert "only the client's press of its button reads" in p13 and "It reads nothing" in p13 and "records nothing" in p13
    assert "An address not on the card refuses the call" in p13 and len(p13) <= len(p11), "no longer than p11's"
