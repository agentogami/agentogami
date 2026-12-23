"""Current kernel facts from the compiler and the actual check/catalog, not legacy build().

Pattern from hermes-agent@0a374d167 hermes_cli/plugin_dev.py:doctor_plugin:
report the real load/check path and keep a refused implementation unavailable.
"""

from __future__ import annotations

import json
import os
from typing import Any

from brain.buildspec import OPTIONAL_CARDS, built_status
from agentogami.api import CARD_CAPABILITIES, capability_catalog

CATALOG = capability_catalog()
from brain.draft_check import check_draft


_NEEDS_BINDING = "requires trusted deployment configuration"
# The capabilities whose binding a design OPERATION supplies (retrieval: add_knowledge). Every other capability's binding is
# the operator's deployment, which a design cannot supply.
_DESIGN_SUPPLIED = frozenset({"retrieval"})


def _probe(report, capability=None) -> dict[str, str]:
    """A bare toggle is refused when the capability needs a binding. If a design operation supplies it (add_knowledge for
    retrieval) that is "needs_configuration", not "unavailable" (D3: the brain read the old blanket "unavailable" and designed
    prompt-only, no connected data). Every refusal is classified; any other keeps its real reason, and a binding only the
    installation can give says it is not available here, and what the designer can do instead."""
    if report.ok:
        return {"status": "usable", "reason": "check_spec accepts this deployment"}
    refusals = list(report.refusals)
    if not refusals:
        return {"status": "unavailable", "reason": "check_spec refuses this composition or deployment"}
    binding = [r for r in refusals if r.rule == "compile" and _NEEDS_BINDING in r.message]
    if capability in _DESIGN_SUPPLIED and len(binding) == len(refusals):
        return {"status": "needs_configuration", "reason": "; ".join(f"{r.rule}: {r.message}" for r in refusals) +
                ". A design operation supplies the binding (add_knowledge); check_spec on the complete draft decides"}
    reason = "; ".join(f"{r.rule}: {r.message}" for r in refusals)
    if binding:
        reason += (". It is not available on this installation and a design cannot supply it: plan the agent without it, or, "
                   "if the agent cannot do its job without it, tell the client plainly that this installation does not offer it")
    return {"status": "unavailable", "reason": reason}


# W11b (H2-09): a card whose capability a design selects by operation, not by the BuildSpec toggle the probe
# below compiles (the legacy proactive_triggers check needs a store_path no design has). The served host runs it.
_BY_OPERATION = {
    "proactive_triggers": ("trg", (
        "propose_agent_ops add_capability trg selects schedules (internal agents only). In the delivered agent a person "
        "asks it for a schedule and approves it on a card; each scheduled request then runs by itself in every delivery "
        "(Go live, the appliance, the export). An agent with tasks cannot go live at all, so it has no scheduled tasks there.")),
    # The four abilities of the Hermes-class batch a design selects by operation, in every delivery door.
    # The legacy card toggles stay refused (facts.NOT_USABLE); these lines say what does work.
    "code_mode": ("code_sandbox", (
        "propose_agent_ops add_capability code_sandbox gives an internal staff agent its own locked code sandbox (no "
        "network, no keys) for data and files, never a customer agent and never beside exec.")),
    "external_memory": ("memory", (
        "propose_agent_ops add_capability memory: each signed-in person keeps their own notes across conversations; "
        "anonymous visitors get none. {\"agent_notes\": true} adds shared notes that staff approve, act only.")),
    "skills": (None, (
        "propose_agent_ops add_skill writes a skill the agent loads when a request matches; scripts only for an internal "
        "agent with code_sandbox.")),
    "mcp_auth": (None, (
        "An MCP server that already exists for the system the agent must use, the client's own or a public one (otherwise connect "
        "their API through the connections playbook): propose_connector source mcp, the key on its card, test_connection, "
        "propose_connector source mcp_discover, then propose_agent_ops add_mcp_server. A server without a login: auth kind none, "
        "no card and no test_connection.")),
}


# The settings the host binds a code sandbox from (`agentogami.hosts.code_sandbox.configured_code_sandbox`; a host whose file
# is invalid does not start). Without either, the build refuses `code_sandbox` for want of a backend, so the fact says so.
_SANDBOX_SETTINGS = ("AGENTOGAMI_CODE_SANDBOX_SOCKET", "AGENTOGAMI_CODE_SANDBOX_CONFIG")
_NO_SANDBOX = ("code_sandbox is not available on this installation: it has no code sandbox to run an agent's code, so a "
               "build with it is refused here and no design can supply one. Plan the agent without running code; if it "
               "cannot do its job without it, tell the client plainly that this installation does not offer it.")


def _has_backend(capability: str | None) -> bool:
    return capability != "code_sandbox" or any(os.environ.get(name) for name in _SANDBOX_SETTINGS)


def current_build() -> dict[str, Any]:
    status = built_status()
    availability = {}
    for card in sorted(OPTIONAL_CARDS):
        capability = CARD_CAPABILITIES.get(card)
        if card in _BY_OPERATION and _BY_OPERATION[card][0] in CATALOG and not _has_backend(_BY_OPERATION[card][0]):
            availability[card] = {"status": "unavailable", "capability": _BY_OPERATION[card][0], "reason": _NO_SANDBOX}
            continue
        if card in _BY_OPERATION and (_BY_OPERATION[card][0] is None or _BY_OPERATION[card][0] in CATALOG):
            selected, reason = _BY_OPERATION[card]
            availability[card] = {"status": "usable", "capability": selected, "reason": reason}
            continue
        if capability is not None and capability not in CATALOG:
            availability[card] = {"status": "planned", "capability": capability,
                                  "reason": "the current kernel catalog has no descriptor"}
            continue
        report = check_draft(json.dumps({"v": 1, "toggles": {card: True}, "system_prompt": "Answer honestly.",
                                        "dials": {"max_cost_usd": 5.0}}))
        availability[card] = {"capability": capability, **_probe(report, capability)}
    core = check_draft(json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer honestly.",
                                 "dials": {"max_cost_usd": 5.0}}))
    return {"kernel_availability": availability, "legacy_built": status["built"],
            "catalog": [item.model_dump(mode="json") for item in core.catalog],
            "legacy_always_on": status["always_on"],
            "core_check": {"ok": core.ok, "composition": core.composition.model_dump(mode="json") if core.composition is not None else None},
            "legacy_host_managed": status["host_managed"],
            "rule": "Legacy implementation does not establish kernel availability. Governed capability assembly requires "
                    "enabled descriptors in the current kernel catalog and a deployment whose complete draft passes check_spec. "
                    "Planned or missing parts are unavailable. needs_configuration is not unavailable: the bare capability lacks a binding "
                    "a design operation supplies. In catalog, status disabled only means the capability is not selected in the "
                    "empty draft this catalog was read from; it does not say it is unavailable. propose_agent_ops add_capability "
                    "selects it (woocommerce is the WooCommerce shop connector), and check_spec on the complete draft says "
                    "whether this deployment can serve it."}
