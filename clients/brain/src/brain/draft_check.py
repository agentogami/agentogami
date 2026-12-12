"""brain.draft_check — `check_spec(draft)`, the brain's dry-run check (work item 02.03; spec 02 README
row 02.03 L50; docs/refactor/clients/brain.md section 3 L64 and Q-B1; design section 12.7 L1324, "`agentogami check
--json` serves as the headless validation gate"; as amended by ).

`check_spec` is a READ tool of the brain: `kernel.py` offers it as an attribute, and 02.72's adapter makes a legacy
`read_only=True` tool a READ, never asked. It checks a draft the brain is writing through the gate of
`agentogami check --json`:

1. **Parse.** The draft is the BuildSpec as JSON text, in the shape `propose_spec` documents (tools.py:propose_spec),
   parsed as it parses it: `json.loads`, then p9's `_compiled_part`, so the compiler never sees a field only the
   platform sets or a card this build cannot use.
2. **Compile.** `to_agentspec` (02.94) with the serving client's actual main role model and output cap under the
   name and version `draft` and with no tool module, so a draft naming a registered tool is refused by the compiler.
3. **Design.** p9's `_design_refusal`: a draft that sets a platform field or turns on a card this build cannot use
   is refused as `propose_spec` refuses it, not passed because `_compiled_part` left the field out.
4. **Validate.** `check_agent` (agentogami/hosts/check.py), the code `check --json` runs: compose's `validate`
   (02.91) on the deploy file of the host serving the brain, then the composition report when nothing refused.
   That file is `<AGENTOGAMI_CLIENT_ROOT>/deploy/<AGENTOGAMI_ENV>.yaml`, read on every call through the host's settings
   and loader, never at import. No secret reference is resolved: the report has no secrets section.

The report is `SpecReport` as JSON (`render_json`): `ok`, `refusals` (the draft's own findings: rule `parse`,
`compile`, `design` or `deploy`), `validation` and `composition`. For a draft that compiles, its `ok`, `validation`
and `composition` are what `check --json` prints for the compiled spec on the same deploy file. A refusal is a
finding, never a raise: the brain reads the report and fixes the draft (errors are results, propose_spec L578-588).
An error the compiler does not define is a finding named by its type only, since its text may quote the draft.

The check writes nothing: no file, no row, no workspace change (`propose_spec` writes `design/proposed-spec.json`;
this tool does not). Unbound drafts have no tool module authority. The native proposal may supply a private
host preparation callback for exact owned inert query candidates; its explicit root never changes `sys.path`.

Pattern from hermes-agent@0a374d167 hermes_cli/plugin_dev.py:doctor_plugin (L335-395): the real load path, every
failure a finding in one report (L391-394: a load error, then any unexpected failure, become findings), run without
writing (`_doctor_runtime`, L28-66: under a temporary HERMES_HOME), with changes: the report is `check_agent`'s
record, and an unexpected failure keeps its type, not its text (Hermes keeps both). The deploy file read on every
call is the pattern of hermes_constants.py:get_hermes_home (L111-118), as kernel.py:platform_dir.
"""

from __future__ import annotations

import json
from typing import Any

from agentogami.api import (
    AgentSpec, ClientFileMissing, ClientFiles, CompileMeta, HostSettings, Refusal, SettingsError, SpecRejected,
    SpecReport, check_agent, check_environment, load_client, to_agentspec,
)
from agentogami.api import validate_buildspec_input as _validated_input
from brain.buildspec import OPTIONAL_CARDS, BuildSpecError, resolve
from brain.facts import NOT_USABLE
from brain.tools import _compiled_part, _design_refusal

__all__ = ["DRAFT_NAME", "DRAFT_VERSION", "check_draft", "draft_meta"]

DRAFT_NAME = "draft"
DRAFT_VERSION = "draft"
# What a refused draft is told to retry with: propose_spec's shape (tools.py L548-569 and its refusal L582-588), the
# usable OPTIONAL_CARDS so the hint never offers p9-refused or unbuilt cards, plus 's spend limit.
SHAPE = (
    'a JSON object: {"v": 1, "toggles": {"<card>": true}, "system_prompt": "...", "dials": {"max_cost_usd": <number>}}'
    f"; legal toggle cards: {', '.join(sorted(OPTIONAL_CARDS - NOT_USABLE.keys() - {'perception_grounding'}))}"
)


BUILT_AGENT_MAX_OUTPUT_TOKENS = 8192
"""As `agentogami.hosts.built_agent_base.DESIGN_DEFAULT_MAX_OUTPUT_TOKENS` (a client package imports no host; a test pins them equal)."""


def draft_meta(client: ClientFiles) -> CompileMeta:
    """02.02f/M-5: a draft uses the serving client's main role, never a fixture
    default or a mutable model registry. Registered tool authority remains empty."""
    main = client.spec.models.get("client", client.spec.models["main"])
    # round 17e: a draft starts at most from 8,192 (agentogami.hosts.built_agent_base), never the brain's own 32,000
    return CompileMeta(name=DRAFT_NAME, version=DRAFT_VERSION, model=main.model,
                       max_output_tokens=min(main.max_output_tokens, BUILT_AGENT_MAX_OUTPUT_TOKENS))


def check_draft(draft: str, *, messages: tuple[Any, ...] | None = None, _notes=None, _prepare=None) -> SpecReport:
    """The report on `draft` (the module docstring): parsed, compiled, its design checked and validated on the
    host's deploy file as it is now. Never raises for a draft: every refusal is in the report."""
    try:
        parsed = json.loads(draft)
    except ValueError as error:  # includes JSONDecodeError and the integer digit limit; no input text
        return _refused("parse", f"the draft is not valid JSON ({type(error).__name__})")
    except RecursionError:  # json.loads on a draft nested deeper than the interpreter's stack
        return _refused("parse", "the draft is nested too deeply to read")
    if not isinstance(parsed, dict):
        return _refused("compile", "a BuildSpec is a JSON object")
    try:
        _validated_input(_compiled_part(parsed))
    except BuildSpecError as error:  # same literal-first compiler policy, without host metadata
        return _refused("compile", str(error))
    except Exception as error:
        return _refused("compile", f"the compiler could not read the draft ({type(error).__name__})")
    # This callable comes only from the authenticated native destination, never
    # from a draft/tool argument. Keep parsing, literal and design checks here.
    prepared = None
    if _prepare is not None:
        try:
            prepared = _prepare(draft, parsed)
        except Exception as error:
            return _refused('compile', f'the owned draft could not compile ({type(error).__name__})')
    client = _host_client() if prepared is None else prepared[1]
    if isinstance(client, Refusal):
        return SpecReport(refusals=(client,), validation=None, composition=None)
    spec, refused = (_compiled(parsed, client) if prepared is None
                     else _compiled(parsed, client, _prepared=prepared[0]))
    if spec is None:
        return SpecReport(refusals=refused, validation=None, composition=None)
    if messages is not None:
        from brain.kernel import _PLATFORM
        from brain.records import brain_state, design_refusal
        try:
            problem = (_notes.problem if _notes is not None else "") or design_refusal(
                brain_state(messages) if _notes is None else _notes.with_history(messages),
                resolve(_compiled_part(parsed)), _PLATFORM)
        except Exception as error:
            # 02.03: errors expose types only, never draft/private pack contents.
            problem = f"the conversation research check could not run ({type(error).__name__})"
        if problem:
            refused = (*refused, _finding("research", problem.removeprefix("REFUSED: ")))
    return (check_agent(spec, client.deploy, refused) if prepared is None
            else check_agent(spec, client.deploy, refused, _client_root=client.root))


def _compiled(parsed: Any, client: ClientFiles, *, _prepared=None) -> tuple[AgentSpec | None, tuple[Refusal, ...]]:
    """The draft compiled, with its design finding when it sets what this build cannot honour; or no spec and the
    compiler's finding."""
    compiled_part = _compiled_part(parsed)
    try:
        meta = draft_meta(client)
        if _prepared is None:
            assert not meta.tool_modules  # never reach legacy build() and TemporaryDirectory
            spec, _ = to_agentspec(compiled_part, meta)
        else:
            if not isinstance(_prepared, AgentSpec):
                raise TypeError('host draft preparation must return an AgentSpec')
            spec = _prepared
    except BuildSpecError as error:  # the compiler's own refusals (BuildSpecCompileError is one): a literal key is
        return None, (_finding("compile", str(error)),)  # refused before resolve() can quote it
    except Exception as error:  # a shape the compiler does not read (`toggles` a list): the type only
        return None, (_finding("compile", f"the compiler could not read the draft ({type(error).__name__})"),)
    def tool_names():
        """The agent's tools as the composer lists them (the report of `check_agent`), helpers aside: a helper's tools are a
        declared subset of these. None when the draft has no composition to list."""
        own = spec
        if _prepared is None:
            plain = {key: value for key, value in compiled_part.items() if key != "subagents"}
            plain["toggles"] = {card: on for card, on in (compiled_part.get("toggles") or {}).items() if card != "subagents"}
            own, _ = to_agentspec(plain, meta)
        report = check_agent(own, client.deploy, ())
        return None if report.composition is None else frozenset(item.name for item in report.composition.tools)
    try:
        problem = _design_refusal(parsed, resolve(compiled_part), tool_names)
    except Exception as error:
        problem = f"the design check could not read the draft ({type(error).__name__})"
    if problem is None:
        return spec, ()
    return spec, (_finding("design", problem.removeprefix("REFUSED: ")),)


def _host_client() -> ClientFiles | Refusal:
    """Read the serving client's two files once through its existing settings and
    loader. Missing/unresolved main models are platform configuration, with no
    private model names or paths exposed. No secret is resolved or agent built."""
    where = "the host's deploy file"
    try:
        settings = HostSettings.from_env()
        where = f"deploy/{settings.env}.yaml"
        client = load_client(settings.client_root, settings.env)
        check_environment(client)
    except SettingsError as error:  # names the variable, never its value
        return _deploy_problem(where, str(error))
    except ClientFileMissing as error:  # the file as the operator names it; the folder's path stays on the server
        return _deploy_problem(where, f"{error.file} is not in the client's root")
    except SpecRejected:
        return _deploy_problem(where, "the host's client files do not load (agentogami check names why)")
    except Exception as error:  # host path/settings failures can carry a private path in their text
        return _deploy_problem(where, f"the host's deploy could not be read ({type(error).__name__})")
    main = client.spec.models.get("main")
    if main is None:
        return _deploy_problem("agent.yaml models.main", "the host has no main model role")
    provider_name, _, model_name = main.model.partition(":")
    provider = client.deploy.providers.get(provider_name)
    if provider is None or model_name not in provider.models:
        return _deploy_problem(where, "the host's main model is not available in its deployment")
    return client


def _deploy_problem(where: str, message: str) -> Refusal:
    return Refusal(
        rule="deploy",
        where=where,
        message=f"the draft cannot be validated: {message}",
        hint=("this is the platform's setup, not the draft: the draft itself is unchanged and changing it does not help; "
              "tell the client plainly that this installation cannot check a design right now"),
    )




def _finding(rule: str, message: str) -> Refusal:
    return Refusal(rule=rule, where="draft", message=message, hint=f"retry with {SHAPE}")


def _refused(rule: str, message: str) -> SpecReport:
    return SpecReport(refusals=(_finding(rule, message),), validation=None, composition=None)
