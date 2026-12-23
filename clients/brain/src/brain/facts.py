"""brain.facts — the facts of this build, stated once, in code (prompt p8).

Card: system_prompt_arch (snapshot b14 R3, "Generate tool advice from the sent tools":
every tool name the prompt mentions is rendered from the list the request sends; the July
card: per-tool guidance only for present tools). The brain's prompt (p8), the
``research_what_is_built`` reply (p7 on) and ``propose_spec``'s reply (p8) all read what
this build can and cannot do from here, so they cannot disagree, and no fact about the
build is typed into the prompt by hand. What each optional capability is FOR is design
guidance (the rulebook's ladder), kept beside the facts so a new card cannot be missing
from it (a test holds :data:`CAPABILITIES` to exactly ``OPTIONAL_CARDS``).
"""

from __future__ import annotations

from typing import Any, Mapping

from brain import limits
from brain.buildspec import _DIAL_DEFAULTS, OPTIONAL_CARDS, built_status

# Issue #112: a connection needs a credential, and a credential needs this scope (`test_connection` and the card's route ask for it).
# The deployment decides who holds it: `identity.google.invite_grant` for a person who signed up or was invited. Where it is left out,
# a person who may design but not connect still sees `record_connection_need` (workspace.notes) and `propose_connector`
# (workspace.propose): the first sentence below is what those tools answer.
CONNECT_SCOPE = "credentials.write"
CONNECTIONS_CLOSED = ("Connections are not open on this server, so nothing was recorded and no credential card was opened. Keep what "
                      "the client wants with record_needs, tell them once in one plain sentence, and offer the agent that answers from "
                      "their documents, their website and what they tell you. This is their own workspace: never send them to an "
                      "administrator. Never ask for a credential.")
CHANGE_SCOPE = "connectors.write"
KIND_CLOSED = ("A mail account or an SSH host cannot be connected from this account yet, so nothing was recorded and no credential card "
               "was opened. An API, a remote MCP server and a database can. Tell the client this in one plain sentence and design the "
               "agent without it.")
CUSTOM_TOOLS_CLOSED = ("Custom tools are not open for this account yet, so nothing was saved: testing one needs a sandbox this account "
                       "does not have. Design the agent with what the platform offers and tell the client this in one plain sentence.")
EXECUTE_SCOPE = "tools.execute"
# The per-turn lines (the brain's `@volatile` context, never the static prompt, which is one text for everyone: `prompt_tool_names`).
CONNECTIONS_CLOSED_RULE = ("## Connections\nConnections to other systems are not open on this server, so an agent built here cannot read "
                           "the client's database, shop or API. Do not call record_connection_need, propose_connector or "
                           "propose_named_query and do not offer a credential card. Keep the wish with record_needs. Say it once, with what "
                           "they can do now: \"I cannot connect to X on this server. I can build an agent that answers from your "
                           "documents, your website and what you tell me here.\" This is their own workspace: never send them to an "
                           "administrator for it. When the job itself needs that connection, do not ask them to approve a build of it: say "
                           "what a smaller agent could still do, and build that only after they choose it. Never call a service built-in, "
                           "connected or integrated.")
CUSTOM_TOOLS_CLOSED_RULE = ("## Custom tools\nCustom tools are not open for this account: do not call propose_domain_tool. Use a connection "
                            "or what the platform offers.")


def connections_closed(principal) -> bool:
    """Whether `principal` (the run's own, never a model's or a request's) may not save a credential."""
    return CONNECT_SCOPE not in principal.scopes


def kind_closed(principal, kind: str, destination=None) -> bool:
    """Whether `principal` may connect systems but not this kind: a mail account or an SSH host (hosts/credentials.py `check_kind`)."""
    beyond = kind in ("smtp", "ssh") or getattr(destination, "ssh", None) is not None
    return beyond and CHANGE_SCOPE not in principal.scopes


def custom_tools_closed(principal) -> bool:
    """Whether `principal` (the run's own) cannot run the sandbox test a custom tool needs (`test_scaffold`)."""
    return EXECUTE_SCOPE not in principal.scopes

__all__ = ["CAPABILITIES", "this_build", "capability_lines", "cannot_lines",
           "closing_facts", "empty_capabilities", "helper_bounds", "enhancement_gaps",
           "NOT_USABLE", "NOT_ENFORCED", "PLATFORM_FIELDS", "GATED_WORDS", "OWN_NOTES"]

# card id → (the plain name the client hears, when it earns its cost). The first six
# keep the p5–p7 ladder's wording; the other four were missing from it (G7: R4 and X1
# dropped planning_tools without considering it).
CAPABILITIES: dict[str, tuple[str, str]] = {
    "rag_quality": ("answers from documents", "a body of documents exists that the agent "
                    "must answer from"),
    "external_memory": ("long-term memory", "the same person comes back and the agent must "
                        "recall facts about them across conversations"),
    "inwindow_memory": ("a task list", "long, multi-step tasks where the agent must keep "
                        "track of its own progress within one conversation"),
    "planning_tools": ("planning", "work the agent should lay out as steps, check off, and "
                       "plan before it acts (a task list plus a plan-first mode)"),
    "skills": ("skills", "many specialised procedures, each loaded only when needed"),
    "subagents": ("helpers", "ONLY genuinely parallel, separable work (each helper is "
                  "another model run, so the cost multiplies)"),
    "code_mode": ("running code", "computation or files (forces a locked sandbox)"),
    "mcp_auth": ("connected systems", "a third-party service the agent must use"),
    "proactive_triggers": ("schedules", "work done while nobody watches"),
    "perception_grounding": ("screen and browser control", "acting on screens or web pages"),
}


# p9 (HE fix plan F8; cards skills, mcp_auth, code_mode, proactive_triggers): cards this
# engine builds that a design still cannot use in this build, and why, from the code.
# propose_spec refuses them at p9; the ladder and research_what_is_built say so first.
NOT_USABLE: dict[str, str] = {
    "skills": "a BuildSpec cannot name a skills folder (the platform sets skills_roots) and "
              "the platform supplies none, so the agent would have no skill to load; give the "
              "agent skills with propose_agent_ops add_skill instead",
    # Both abilities are real for a design; only these legacy cards cannot carry them.
    "mcp_auth": "a BuildSpec card cannot connect a server; when an MCP server for that system exists, the client's own "
                "or a public one, connect it: propose_connector source mcp, the key on its card, test_connection, propose_connector "
                "source mcp_discover, then propose_agent_ops add_mcp_server (a server without a login: auth kind none, no card "
                "and no test_connection)",
    "code_mode": "a BuildSpec card cannot give it (its exec is the platform's own); give an internal "
                 "agent that works with data or files propose_agent_ops add_capability code_sandbox",
    # W11b (H2-09): schedules are real, as the trg capability; only this legacy card cannot carry them.
    "proactive_triggers": "a BuildSpec card cannot turn on schedules (its legacy check needs a "
                          "store_path, which the platform never gives a design); design them "
                          "as the schedules capability instead: propose_agent_ops "
                          "add_capability trg (internal agents only; the client approves "
                          "each schedule on its card)",
}

# p9 (HE add-on A2; card planning_tools): what a design can turn on that this build asks of
# the agent but does not enforce, from the code: exit_plan_mode only returns the plan's text
# (ext/planning.py), and nothing holds the agent to read-only work before it (the read-only
# interceptor is the frozen-loop seam, that module's DECISION-NEEDED). Said where
# proactive_triggers' "not running in this build" is, and in the closing summary when on.
NOT_ENFORCED: dict[str, str] = {
    "planning_tools": "its plan-first mode is asked of the agent but not enforced in this "
                      "build: nothing stops the agent acting before a person approves its "
                      "plan; its task list works",
}

# p9 (HE add-on A1; card hitl): what the default approval step gates, in the client's words.
# ``hitl.ApprovalPolicy`` (the one build() wires) gates the always-gated names
# (config.ALWAYS_GATED_TOOLS) and the tools marked destructive (ext/memory's forget); a test
# holds these keys to exactly those, so a new gated name or destructive tool cannot go unsaid.
GATED_WORDS: dict[str, str] = {
    "delete": "deleting", "forget": "deleting",
    "shell": "running commands", "exec": "running commands", "bash": "running commands",
    "apply_patch": "patching files", "payment": "payments", "deploy": "deployments",
}

# p9 (HE add-on A1): the tools that change only the agent's own notes and so run with no yes
# under that policy (not read-only, not destructive, no always-gated name), as the client
# hears them. Which ones a spec gives: see :func:`_asked_and_not`.
OWN_NOTES: dict[str, str] = {
    "remember": "memory", "write_todos": "task list", "save_skill_draft": "skill drafts",
}

# p9 (HE fix plan F8): spec fields only the platform sets (paths, processes, connections, the
# sandbox); a design that sets one is refused, never stripped. A local design confirmed
# through the files API keeps its own, as before (tests/test_honesty_memory.py).
PLATFORM_FIELDS = ("memory_path", "store_path", "skills_roots", "skills_user_root", "mcp",
                   "sandbox")


def plain(card: str) -> str:
    return CAPABILITIES[card][0]


def this_build(*, intake: bool, connections: bool, p9: bool = False) -> dict:
    """The facts ``research_what_is_built`` adds at p7 and on (honesty round items a, c,
    d, i): what is not running, how documents arrive, which channels exist, where the
    model runs, what the memory store holds — the code's truth, not the research's.
    Moved here unchanged from ``tools._this_build`` (p7's reply is byte for byte). At p9,
    also the cards a design cannot use in this build (:data:`NOT_USABLE`)."""
    facts = {
        "not_running_in_this_build": {
            "proactive_triggers": "not running in this build: nothing in this build "
                                  "starts its scheduler, so no scheduled or unattended "
                                  "work happens; the agent acts only when someone sends "
                                  "it a message"},
        "documents": ("the client pastes a document's text in the chat and you call "
                      "ingest_document, or approves the pages crawl_website found; there "
                      "is no file upload" if intake else
                      "this build has no way to load documents or websites"),
        "channels": ("the agent reaches people outside its chat only through a tool "
                     "registered for it" if connections else
                     "none: no channel to customers, a website, email, phone or staff; the "
                     "agent answers only messages sent to it on this platform"),
        "model": "the client's messages and the agent's data are processed by the outside "
                 "AI model service this platform uses",
        "memory": "with external_memory the agent gets remember / recall / forget over this "
                  "workspace's memory store and keeps only the facts it saves with them",
    }
    if p9:
        facts["not_usable_in_this_build"] = dict(NOT_USABLE)
        if connections:
            facts["not_usable_in_this_build"]["mcp_auth"] += (
                "; this is NOT how the agent reads the client's own database or API, which goes through "
                "record_connection_need and is possible")
        facts["not_enforced_in_this_build"] = dict(NOT_ENFORCED)
    return facts


def capability_lines(tools: frozenset[str], *, p9: bool = False) -> list[str]:
    """The ladder's rung 2: every optional capability, plain name and id, when it earns its
    cost, and — from ``built_status()`` — whether this build can run it. For one it can
    run, what it needs to give the agent anything, from the sent tools and what
    ``build()`` wires: the facts :func:`empty_capabilities` checks after the choice, said
    where the choice is made. At p9, a card a design cannot use (:data:`NOT_USABLE`) is
    marked so, and helpers on with none listed are refused (HE fix plan F8)."""
    status = built_status()
    needs = {
        "skills": "the agent loads skills only from a skills folder the spec names "
                  "(skills_roots); with none it has none",
        "subagents": "list each helper in the spec's \"subagents\", or the agent has none",
    }
    if p9:
        needs["subagents"] = (f"list each helper in the spec's \"subagents\" (at most "
                              f"{limits.HELPERS_MAX}); turned on with none listed "
                              "is refused")
    if "ingest_document" not in tools:
        needs["rag_quality"] = ("NOT USABLE in this build: no way to load documents, so it "
                                "would have nothing to search")
    lines = []
    for card in sorted(OPTIONAL_CARDS, key=lambda c: list(CAPABILITIES).index(c)):
        name, when = CAPABILITIES[card]
        line = f"- {name} ({card}) ⇢ {when}"
        if card in status["host_managed"]:
            line += " — NOT RUNNING in this build: never choose it to do work"
        elif card in status["declared_not_built"]:
            line += " — NOT BUILT: a design cannot use it"
        elif p9 and card in NOT_USABLE:
            line += f" — NOT USABLE in this build: {NOT_USABLE[card]}"
            if card == "mcp_auth" and "record_connection_need" in tools:
                line += ("; this is NOT how the agent reads the client's own database or API, which goes through "
                         "record_connection_need and is possible")
        elif p9 and card in NOT_ENFORCED:
            line += f" — {NOT_ENFORCED[card]}"
        elif card in needs:
            line += f" — {needs[card]}"
        lines.append(line)
    return lines


def cannot_lines(tools: frozenset[str], *, p9: bool = True) -> list[str]:
    """What this build cannot do, from the tools the brain is sent and the card status. `p9` False is the p8 prompt,
    kept byte for byte (tests/test_brain_p9.py): (item P) keys W's web clause to p9, which restored that pin."""
    lines = []
    if "ingest_document" in tools:
        pages = (" or pages they approve from crawl_website" if "crawl_website" in tools
                 else "")
        lines.append(
            "take a file upload: documents reach the agent's knowledge base only as text "
            f"the client pastes in the chat (you call ingest_document){pages}. Never tell "
            "the client to load documents any other way.")
    else:
        lines.append(
            "load documents or websites: there is no way to add a file, a page or a link, "
            "and you cannot open one. Never tell the client to load, upload or add them on "
            "their own. Offer to put the facts they tell you (hours, prices, policies) into "
            "the agent's instructions; the agent answers from those instructions and the "
            f"chat. Do not choose {plain('rag_quality')} (rag_quality): it would have "
            "nothing to search.")
    if "record_connection_need" not in tools:
        lines.append(
            "connect to other systems: record the need with record_needs (you have no tool "
            "for the connections file), never take a credential, never turn on "
            f"{plain('mcp_auth')} (mcp_auth), and never call a service built-in, connected "
            "or integrated — say \"this build cannot connect to X; the agent answers from "
            "what you give it\".")
    if "record_connection_need" not in tools and "propose_domain_tool" not in tools:
        lines.append(
            "give the agent a channel to customers, a website, email, phone or staff: it "
            "answers only the messages sent to it on this platform (the client tries it in "
            "the run console). Never say it will reach, notify or hand anything to anyone.")
    if "propose_domain_tool" not in tools:
        lines.append("write a custom tool for the agent.")
    if "run_agent_test" not in tools:
        lines.append("run the built agent: only the client can try it, in the run console, "
                     "after they confirm.")
    status = built_status()
    for card in status["host_managed"]:
        lines.append(
            f"do work on a schedule or while nobody watches: {plain(card)} ({card}) is not "
            "running in this build; the agent acts only when someone sends it a message. "
            "Never promise reminders, follow-ups or unattended work.")
    lines.append("search the web, unless its design includes the web capability (add_capability web)." if p9 else "search the web.")
    return lines


def helper_bounds() -> str:
    """What the engine does to every helper (``agentogami/ext/subagents.py`` module
    docstring and ``make_spawn_tool``; values from ``ext/brain/limits.py``, copies of ``agentogami/config.py``). Nothing here
    claims a sandbox of the helper's own: it uses the agent's tools, so it runs where
    they run."""
    return (
        "each helper runs under the agent's own approval step, never a looser one; its "
        "spending and time are capped by what the agent's run has left; it stops after "
        f"{limits.HELPER_MAX_TURNS} turns or {int(limits.HELPER_TIMEOUT_S)} seconds; "
        "it can use only the tools listed for it, a subset of the agent's; it cannot start "
        "helpers of its own; its answer comes back to the agent capped at "
        f"{limits.HELPER_RETURN_TOKEN_CAP} tokens. It has no separate sandbox: it uses "
        "the agent's tools, so it runs where they run")


def empty_capabilities(resolved: Mapping[str, Any], *, intake: bool) -> list[str]:
    """Capabilities a spec turns on that give the agent nothing, as ``build()`` wires them
    (``clients/brain/src/brain/buildspec.py``): helpers with no helper listed, skills with no skills
    folder, document search with no way to load documents."""
    enabled = set(resolved.get("enabled_cards") or ())
    notes = []
    if "subagents" in enabled and not resolved.get("subagents"):
        notes.append(
            "helpers (subagents) are on but the spec lists none, so the agent gets no helper "
            "tool: list each in the spec's \"subagents\" field ({\"name\", \"description\", "
            "\"system_prompt\", \"tools\": [a subset of the agent's tools]}) or tell the "
            "client this design has no helpers")
    if "skills" in enabled and not resolved.get("skills_roots"):
        notes.append("skills are on but the spec names no skills folder, so the agent has "
                     "no skill to load; tell the client so")
    if "rag_quality" in enabled and not intake:
        notes.append("answers from documents (rag_quality) is on, but this build cannot load "
                     "documents, so its search has nothing to search; tell the client so")
    return notes


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _asked_and_not(resolved: Mapping[str, Any]) -> str:
    """p9 (HE add-on A1): what needs a person's yes (:data:`GATED_WORDS`), and the agent's
    own notes this spec gives it (:data:`OWN_NOTES`, as ``buildspec.build`` registers
    them), which are saved without asking."""
    enabled = set(resolved.get("enabled_cards") or ())
    notes = []
    if "external_memory" in enabled:
        notes.append(OWN_NOTES["remember"])
    if enabled & {"inwindow_memory", "planning_tools"}:
        notes.append(OWN_NOTES["write_todos"])
    if ("skills" in enabled and resolved.get("skills_self_authoring")
            and resolved.get("skills_user_root")):
        notes.append(OWN_NOTES["save_skill_draft"])
    out = (f"{_and(list(dict.fromkeys(GATED_WORDS.values())))} need a person's yes, and with "
           "no one to ask they do not run")
    if notes:
        out += f"; the agent's own notes ({_and(notes)}) are saved without asking"
    return out


def closing_facts(resolved: Mapping[str, Any], *,
                  p9: bool = False) -> list[tuple[str, str]]:
    """The facts a closing summary carries (next round items d and e), for this spec:
    who can reach the agent, where messages go, what is always on, and the helpers'
    limits when helpers are on; at p9, what the design turns on that this build does not
    enforce (:data:`NOT_ENFORCED`), and "Always on" says what the approval step gates and
    what it does not (HE add-on A1). ``(part, sentence)`` pairs, in summary order."""
    enabled = set(resolved.get("enabled_cards") or ())
    mcp = resolved.get("mcp") if isinstance(resolved.get("mcp"), Mapping) else {}
    outward = bool(resolved.get("registered_tools")) or ("mcp_auth" in enabled
                                                         and mcp.get("servers"))
    facts = this_build(intake=False, connections=bool(outward))
    reach = ("people reach it only by sending it messages on this platform (the client "
             "tries it on the \"Try it here\" card in Talk); it reaches others only through its registered "
             "or connected tools, and only when such a tool's result confirms it"
             if outward else
             "only people who send it messages on this platform can reach it (the client "
             "tries it on the \"Try it here\" card in Talk); customers cannot reach it, and it has no "
             "channel to customers, a website, email, phone or staff")
    cap = (resolved.get("dials") or {}).get("max_cost_usd", _DIAL_DEFAULTS["max_cost_usd"])
    asked = (_asked_and_not(resolved) if p9 else
             "before any tool that can change or delete something runs, a person must say "
             "yes, and with no one to ask it does not run")
    out = [
        ("Who can reach it", reach),
        ("Where messages go", facts["model"]),
        ("Always on", f"{asked}; every run stops at its spending cap (${float(cap):.2f} a run)"),
    ]
    if "subagents" in enabled:
        out.append(("Helpers' limits", helper_bounds()))
    if p9:
        out += [(f"{plain(card)[0].upper()}{plain(card)[1:]} ({card})", NOT_ENFORCED[card])
                for card in NOT_ENFORCED if card in enabled]
    return out


def enhancement_gaps(tools: frozenset[str]) -> dict[str, str]:
    """The generic gaps an enhancement request may name (next round item f): a closed set,
    so the platform's shared list can never carry a client's words. From the card status
    and the tools this brain is sent; "other" holds anything else (its details stay in
    the client's workspace)."""
    status = built_status()
    gaps: dict[str, str] = {}
    for card in status["declared_not_built"]:
        gaps[f"card:{card}"] = f"{plain(card)} ({card}) is declared but not built"
    for card in status["host_managed"]:
        gaps[f"card:{card}"] = f"{plain(card)} ({card}) is not running in this build"
    if "ingest_document" in tools:
        gaps["documents:upload"] = "no file upload for documents"
    else:
        gaps["documents:load"] = "no way to load documents or websites"
    if "record_connection_need" not in tools:
        gaps["connections"] = "no connection to other systems"
    gaps["channels:outbound"] = ("no channel to customers, a website, email, phone or staff "
                                 "without a registered tool")
    gaps["other"] = "a need outside this list (its details stay in the client's workspace)"
    return gaps
