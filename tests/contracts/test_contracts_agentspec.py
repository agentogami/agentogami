"""`AgentSpec`, the `agent.yaml` schema, and its committed JSON Schema (work item 01.06; spec 01
§4.1 AgentSpec row, §5 row 01.06; design §5 L500–510, §12.2 L1168–1209, §10.3 L1050, §1 row 19).

`agent.yaml` says what the agent is; `deploy/<env>.yaml` says where it runs and with which secrets
(design §1 row 19). These tests prove that AgentSpec refuses what belongs in deploy: unknown keys
at every level, secret-shaped literals, URLs and connection strings, absolute and escaping paths,
and environment references; that the design's own example parses; and that the
committed JSON Schema is what the model generates and is closed everywhere.

The design's example is transcribed as a dict (PyYAML is not a kernel dependency), with two
changes the decisions require: real `sha256:` pins in place of "…", and each skill entry gains
`hash` and `listed` (as amended by ). Its budget stays as written, in decimal
currency (design §12.2 L1206); compose converts it to `Limits.spend`'s integer micro-units (§9.1
L919) with `BudgetSpec.per_run_micro`.

Secret-shaped test values are built at run time, so this file holds no key-shaped literal.
"""

from __future__ import annotations

import ast
import difflib
import importlib.util
import json
import warnings
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

from agentogami import contracts as c

ROOT = Path(__file__).resolve().parents[2]
GENERATOR = ROOT / "scripts" / "gen_agentspec_schema.py"
FIX = "python scripts/gen_agentspec_schema.py"


def pin(char: str) -> str:
    return "sha256:" + char * 64


def design_example() -> dict[str, Any]:
    """Design §12.2 L1171–1209, transcribed (the module docstring lists the three changes)."""
    return {
        "spec_version": 1,
        "name": "acme-maintenance",
        "version": "0.3.0",
        "profile": "act",
        "models": {
            "main": {"model": "anthropic:claude-sonnet-5-5", "max_output_tokens": 4000},
            "summarizer": {"model": "anthropic:claude-haiku-4-5", "max_output_tokens": 1500},
        },
        "instructions": "prompts/system.md",
        "skills": [
            {"ref": "shared/work-order-triage@1.2.0", "hash": pin("1"), "listed": True},
            {"path": "skills/acme-safety", "hash": pin("2"), "listed": False},
        ],
        "tools": {"modules": ["acme_agent.tools"]},
        "mcp": {
            "crm": {
                "allow": {
                    "get_contact": {"effect": "read", "scopes": ["crm.read"], "schema": pin("a")},
                    "find_note_by_ref": {
                        "effect": "read", "scopes": ["crm.read"], "schema": pin("b"), "expose": False,
                    },
                    "add_note": {
                        "effect": "write_reconcilable",
                        "scopes": ["crm.write"],
                        "resource": "crm:contact:{contact_id}",
                        "lookup": "find_note_by_ref",
                        "ref_arg": "external_ref",
                        "schema": pin("c"),
                    },
                },
            },
        },
        "policy": {
            "roles": {
                "technician": ["assets.read", "workorders.read", "crm.read"],
                "supervisor": ["assets.read", "workorders.read", "workorders.write", "crm.read", "crm.write"],
            },
            "approvals": {
                "workorders.create": {
                    "reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": "24h",
                },
            },
            "max_policy_denials": 3,
        },
        "limits": {
            "per_run": {"model_requests": 40, "tool_calls": 80, "active_time_s": 600, "deadline": "72h"},
            "max_depth": 0,
        },
        "budget": {"mode": "brake", "currency": "USD", "per_run": 2.00, "per_deployment_day": 50.00},
        "capabilities": {"skills": {}, "retrieval": {"index": "maintenance-docs"}},
    }


def with_value(path: tuple[str | int, ...], value: Any) -> dict[str, Any]:
    """The design example with `value` set at `path`; a missing last key is added."""
    spec = design_example()
    node: Any = spec
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return spec


def refused(spec: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as caught:
        c.AgentSpec.model_validate(spec)
    return str(caught.value)


# The reasons AgentSpec gives, as the tests expect to read them.
UNKNOWN = "Extra inputs are not permitted"
PATTERN = "String should match pattern"
SECRET = "holds a secret-shaped literal"
NAMED = "names a secret or an environment binding"
URL = "is a URL or connection string"
HOST_PORT = "is a host and port"
ABSOLUTE = "is an absolute or home path"
ESCAPES = "reaches outside the project"
ENV = "reads the environment"

OPENAI_KEY = "sk-" + "Ab3dEf6hIj9kLm2nOp5qRs8t"
GITHUB_PAT = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
PRIVATE_KEY = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIBOgIBAAJBAK\n"
OPAQUE = "Zx9Yw8Vu7" + "Ts6Rq5Po4Nm3Lk2"  # a credential with no vendor prefix
DB_URL = "postgresql://agent:" + "hunter2@db.acme.internal:5432/docs"
TELEGRAM = "bot" + "123456789:" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"

CAP = ("capabilities", "retrieval")
INDEX = (*CAP, "index")

FORBIDDEN = [
    # Unknown keys at every level: the deploy file's top-level keys (design §12.2 L1215–1224) and
    # §4.5's never-in-AgentSpec keys, then one per record.
    pytest.param(("environment",), "prod", [UNKNOWN], id="unknown-top-environment"),
    pytest.param(("state",), {"postgres_dsn": {"secret": "acme/prod/postgres-dsn"}}, [UNKNOWN], id="unknown-top-state"),
    pytest.param(("secrets",), {"anthropic_api_key": {"secret": "acme/prod/anthropic"}}, [UNKNOWN], id="unknown-top-secrets"),
    pytest.param(("identity",), {"audience": "acme-agent"}, [UNKNOWN], id="unknown-top-identity"),
    pytest.param(("hosting",), {"workers_in_process": 2}, [UNKNOWN], id="unknown-top-hosting"),
    pytest.param(("tenant",), "acme", [UNKNOWN], id="unknown-top-tenant"),
    pytest.param(("store_path",), "data/store", [UNKNOWN], id="unknown-top-store_path"),
    pytest.param(("models", "main", "api_key"), "acme", [UNKNOWN], id="unknown-model-api_key"),
    pytest.param(("models", "main", "base_url"), "acme", [UNKNOWN], id="unknown-model-base_url"),
    pytest.param(("skills", 0, "url"), "acme", [UNKNOWN], id="unknown-skill-url"),
    pytest.param(("tools", "paths"), ["acme_agent"], [UNKNOWN], id="unknown-tools-paths"),
    pytest.param(("mcp", "crm", "url"), "acme", [UNKNOWN], id="unknown-mcp-server-url"),
    pytest.param(("mcp", "crm", "auth"), {"secret": "acme/prod/crm-token"}, [UNKNOWN], id="unknown-mcp-server-auth"),
    pytest.param(("mcp", "crm", "allow", "add_note", "token"), "acme", [UNKNOWN], id="unknown-mcp-entry-token"),
    pytest.param(("mcp", "crm", "allow", "get_contact", "schema_hash"), pin("d"), [UNKNOWN], id="unknown-mcp-entry-field-name"),
    pytest.param(("policy", "grants"), {"technician": ["crm.write"]}, [UNKNOWN], id="unknown-policy-grants"),
    pytest.param(("policy", "approvals", "workorders.create", "reviewers", "user"), "alice", [UNKNOWN], id="unknown-reviewers-user"),
    pytest.param(("policy", "approvals", "workorders.create", "grant"), True, [UNKNOWN], id="unknown-approval-grant"),
    pytest.param(("limits", "per_run", "spend"), 1, [UNKNOWN], id="unknown-per-run-spend"),
    pytest.param(("limits", "per_session"), {"tool_calls": 1}, [UNKNOWN], id="unknown-limits-per_session"),
    pytest.param(("budget", "api_key"), "acme", [UNKNOWN], id="unknown-budget-api_key"),
    # Secret-shaped literals, anywhere (design §10.3 L1050).
    pytest.param(("instructions",), f"Call the API with {OPENAI_KEY} when asked.", [SECRET, "instructions"], id="secret-in-prose"),
    pytest.param(INDEX, GITHUB_PAT, [SECRET, "capabilities.retrieval.index"], id="secret-in-config"),
    pytest.param(("models", "main", "model"), OPENAI_KEY, [SECRET, "models.main.model"], id="secret-as-model"),
    pytest.param(INDEX, JWT, [SECRET], id="secret-jwt"),
    pytest.param(("instructions",), PRIVATE_KEY, [SECRET], id="secret-private-key"),
    pytest.param((*CAP, "replicas"), [{"id": AWS_KEY_ID}], [SECRET, "capabilities.retrieval.replicas.0.id"], id="secret-nested"),
    # Hermes's credential shapes (agent/redact.py), refused in prose too (review F3).
    pytest.param(("instructions",), f"Read the notes from {DB_URL} when asked.", [SECRET, "instructions"], id="secret-dsn-in-prose"),
    pytest.param(("instructions",), f"Clone https://{OPAQUE}@github.com/acme/agent.git first.", [SECRET], id="secret-url-token-in-prose"),
    pytest.param(("instructions",), "Open https://agent:" + "hunter2@crm.acme.example/ to look.", [SECRET], id="secret-url-userinfo-in-prose"),
    pytest.param(("instructions",), f"Send Authorization: Bearer {OPAQUE} with each call.", [SECRET], id="secret-auth-header-in-prose"),
    pytest.param(("instructions",), f"Send x-api-key: {OPAQUE} with each call.", [SECRET], id="secret-api-key-header-in-prose"),
    pytest.param(("instructions",), f"Run it with OPENAI_API_KEY={OPAQUE} set.", [SECRET], id="secret-env-assignment-in-prose"),
    pytest.param(("instructions",), f"Run it with openai_key={OPAQUE} set.", [SECRET], id="secret-lowercase-env-assignment-in-prose"),
    pytest.param(("instructions",), f"Post with {TELEGRAM} to the channel.", [SECRET], id="secret-telegram-bot-token"),
    # A password in a connection string with no scheme: config only, as prose may say "password=".
    pytest.param(INDEX, "host=db.acme.internal dbname=docs user=agent password=" + "hunter2", [SECRET, "capabilities.retrieval.index"], id="secret-libpq-password"),
    pytest.param(INDEX, "Server=db.acme.internal;Database=docs;User Id=agent;Password=" + "hunter2;", [SECRET], id="secret-ado-net-password"),
    # Capability config keys that name a secret or an environment binding: a secret reference
    # lives in deploy/<env>.yaml (spec 01 §4.1 SecretResolver row; design §12.2 L1215–1223).
    pytest.param((*CAP, "api_key"), "acme/prod/retrieval", [NAMED, "capabilities.retrieval.api_key"], id="named-api_key"),
    pytest.param((*CAP, "acme_api_key"), "acme", [NAMED, "capabilities.retrieval.acme_api_key"], id="named-api-key-suffix"),
    pytest.param((*CAP, "key"), "acme", [NAMED], id="named-key"),
    pytest.param((*CAP, "access_key"), "acme", [NAMED], id="named-access-key"),
    pytest.param((*CAP, "secret_key"), "acme", [NAMED], id="named-secret-key"),
    pytest.param((*CAP, "stripe_secret_key"), "acme", [NAMED], id="named-secret-key-suffix"),
    pytest.param((*CAP, "private_key"), "acme", [NAMED], id="named-private-key"),
    pytest.param((*CAP, "headers"), {"Authorization": "Bearer abc"}, [NAMED, "capabilities.retrieval.headers.Authorization"], id="named-header"),
    pytest.param((*CAP, "apiKey"), "acme", [NAMED], id="named-camel-case"),
    pytest.param((*CAP, "auth"), {"secret": "acme/prod/retrieval"}, [NAMED, "capabilities.retrieval.auth"], id="named-secret-ref"),
    pytest.param((*CAP, "db_password"), "acme", [NAMED], id="named-suffix"),
    pytest.param((*CAP, "url"), "maintenance", [NAMED], id="named-url"),
    pytest.param((*CAP, "dsn"), "maintenance", [NAMED], id="named-dsn"),
    pytest.param((*CAP, "baseURL"), "maintenance", [NAMED], id="named-base-url"),
    # DSNs and URLs: where a thing runs is deploy's (design §1 row 19).
    pytest.param(INDEX, "postgresql://db.acme.internal:5432/docs", [URL, "capabilities.retrieval.index"], id="dsn-in-config"),
    pytest.param(INDEX, DB_URL, [SECRET, "capabilities.retrieval.index"], id="dsn-with-password-in-config"),
    pytest.param(INDEX, "maintenance at redis://cache.acme.internal:6379", [URL], id="url-inside-a-value"),
    pytest.param(("instructions",), "https://prompts.acme.example/system.md", [URL, "instructions"], id="url-as-instructions"),
    pytest.param(("models", "main", "model"), "https://llm.acme.internal/v1", [URL], id="url-as-model"),
    pytest.param(("mcp", "crm", "allow", "add_note", "resource"), "https://crm.acme.internal/{contact_id}", [URL], id="url-as-resource"),
    pytest.param(INDEX, "db.acme.internal:5432", [HOST_PORT], id="host-and-port"),
    pytest.param(INDEX, "localhost:5432", [HOST_PORT], id="host-and-port-localhost"),
    pytest.param(INDEX, "agent:" + "hunter2@db:5432/docs", [URL], id="dsn-without-scheme"),
    # Filesystem paths outside the client package (spec 04 README L28: `resolve_path(rel)`).
    pytest.param(("instructions",), "/etc/agentogami/system.md", [ABSOLUTE, "instructions"], id="path-absolute-instructions"),
    pytest.param(("skills", 1, "path"), "C:\\agents\\acme\\skills\\acme-safety", [ABSOLUTE, "skills.1.path"], id="path-windows-drive"),
    pytest.param(("skills", 1, "path"), "~/skills/acme-safety", [ABSOLUTE], id="path-home"),
    pytest.param(("skills", 1, "path"), "../other-client/skills/acme-safety", [ESCAPES, "skills.1.path"], id="path-parent"),
    pytest.param(("skills", 1, "path"), "skills/../../other-client", [ESCAPES], id="path-parent-inside"),
    pytest.param(INDEX, "/var/lib/agentogami/index", [ABSOLUTE], id="path-absolute-config"),
    pytest.param(INDEX, "\\\\fileserver\\share\\index", [ABSOLUTE], id="path-unc"),
    pytest.param(INDEX, "file:/var/lib/agentogami/index", [URL], id="path-file-uri"),
    pytest.param(("tools", "modules"), ["acme_agent/tools.py"], [PATTERN], id="path-as-module"),
    # Environment references (opencode `{env:}` and `{file:}`, shell `${}` and `$`, Windows `%%`,
    # code lookups): the value would differ by environment.
    pytest.param(INDEX, "${INDEX_NAME}", [ENV, "capabilities.retrieval.index"], id="env-braced"),
    pytest.param(INDEX, "$INDEX_NAME", [ENV], id="env-shell"),
    pytest.param(INDEX, "%INDEX_NAME%", [ENV], id="env-windows"),
    pytest.param(INDEX, "{env:INDEX_NAME}", [ENV], id="env-opencode"),
    pytest.param(("instructions",), "{file:~/prompts/system.md}", [ENV], id="env-opencode-file"),
    pytest.param(("instructions",), "You serve the tenant ${TENANT_NAME}.", [ENV, "instructions"], id="env-in-prose"),
    pytest.param(INDEX, "os.environ['INDEX_NAME']", [ENV], id="env-lookup"),
    pytest.param(("models", "main", "model"), "${MAIN_MODEL}", [ENV], id="env-as-model"),
    pytest.param((*CAP, "env"), {"INDEX": "maintenance"}, [NAMED], id="env-key"),
    pytest.param((*CAP, "environment"), "prod", [NAMED], id="env-key-environment"),
]


@pytest.mark.parametrize(("path", "value", "expected"), FORBIDDEN)
def test_agentspec_schema_forbids_secrets_and_env(path: tuple[str | int, ...], value: Any, expected: list[str]) -> None:
    """T01.06: unknown keys at every level, a secret-shaped literal, a DSN or URL, a filesystem path
    and an environment reference are refused, and the error says where and why."""
    message = refused(with_value(path, value))
    missing = [text for text in expected if text not in message]
    assert not missing, f"{missing} not in:\n{message}"


def test_the_design_example_parses() -> None:
    spec = c.AgentSpec.model_validate(design_example())

    assert spec.spec_version == 1
    assert spec.profile is c.Profile.ACT
    assert spec.models["main"].max_output_tokens == 4000
    assert spec.models["main"].fallback == ()  # Empty means off
    assert spec.skills[0] == c.SharedSkillSpec(ref="shared/work-order-triage@1.2.0", hash=pin("1"), listed=True)
    assert spec.skills[1] == c.LocalSkillSpec(path="skills/acme-safety", hash=pin("2"), listed=False)
    assert spec.skill_search is True  # On by default
    assert spec.tools.modules == ("acme_agent.tools",)
    add_note = spec.mcp["crm"].allow["add_note"]
    assert add_note.effect is c.EffectClass.WRITE_RECONCILABLE
    assert (add_note.resource, add_note.lookup, add_note.ref_arg) == ("crm:contact:{contact_id}", "find_note_by_ref", "external_ref")
    assert add_note.expose is True and spec.mcp["crm"].allow["find_note_by_ref"].expose is False
    assert spec.policy.approvals["workorders.create"] == c.PolicyApprovalSpec(
        reviewers=c.ReviewersSpec(role="supervisor", not_requester=True), expires_after="24h"
    )
    assert spec.policy.max_policy_denials == 3
    assert spec.limits.per_run == c.RunLimitsSpec(model_requests=40, tool_calls=80, active_time_s=600.0, deadline="72h")
    assert spec.limits.max_depth == 0
    assert spec.budget == c.BudgetSpec(
        mode=c.BudgetMode.BRAKE, currency="USD", per_run=Decimal("2.00"), per_deployment_day=Decimal("50.00")
    )
    # Design §12.2 L1206 writes dollars; `Limits.spend` counts micro-units (§9.1 L919).
    assert (spec.budget.per_run_micro, spec.budget.per_deployment_day_micro) == (2_000_000, 50_000_000)
    assert spec.capabilities == {"skills": {}, "retrieval": {"index": "maintenance-docs"}}


def test_the_design_example_round_trips_through_dict_and_json() -> None:
    spec = c.AgentSpec.model_validate(design_example())
    dumped = spec.model_dump(mode="json")

    assert dumped["mcp"]["crm"]["allow"]["get_contact"]["schema"] == pin("a")  # the key, not the field name
    assert c.AgentSpec.model_validate(dumped) == spec
    assert c.AgentSpec.model_validate_json(spec.model_dump_json()) == spec
    assert c.AgentSpec.model_validate_json(spec.model_dump_json()).budget.per_run_micro == 2_000_000


def test_a_spec_revalidates_from_its_own_records() -> None:
    """Review F1: the `schema` key is read by its field name too, so the spec itself, a server built
    from entries and a changed copy all validate again."""
    spec = c.AgentSpec.model_validate(design_example())
    entry = spec.mcp["crm"].allow["get_contact"]

    assert c.AgentSpec.model_validate(spec) == spec
    assert c.McpServerSpec(allow={"get_contact": entry}).allow["get_contact"] == entry
    assert c.McpAllowEntry.model_validate(entry.model_copy(update={"expose": False})).expose is False
    assert c.AgentSpec.model_validate(spec.model_copy(update={"name": "other"})).name == "other"


def test_every_map_in_a_spec_is_read_only() -> None:
    """Review F2: a frozen record only stops reassignment, so every map is a read-only view and
    capability config is read-only all the way down (01.03's freeze). The spec still hashes, dumps
    plain dicts with the `schema` key, and dumps without a serializer warning."""
    spec = c.AgentSpec.model_validate(with_value((*CAP, "fields"), ["title", {"name": "body"}]))
    maps = {
        "models": spec.models, "mcp": spec.mcp, "allow": spec.mcp["crm"].allow, "roles": spec.policy.roles,
        "approvals": spec.policy.approvals, "capabilities": spec.capabilities,
        "config": spec.capabilities["retrieval"], "nested": spec.capabilities["retrieval"]["fields"][1],
        "default": c.PolicySpec().roles,
    }
    mutable = []
    for name, mapping in maps.items():
        try:
            mapping["added"] = None  # type: ignore[index]
        except TypeError:
            continue
        mutable.append(name)
    assert mutable == []
    assert spec.capabilities["retrieval"]["fields"][0] == "title"
    assert type(spec.capabilities["retrieval"]["fields"]) is tuple

    assert hash(spec) == hash(c.AgentSpec.model_validate(spec.model_dump(mode="json")))
    assert len({spec, c.AgentSpec.model_validate(spec.model_dump())}) == 1

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        dumped = spec.model_dump()
        text = spec.model_dump_json()
    assert dumped["mcp"]["crm"]["allow"]["get_contact"]["schema"] == pin("a")
    assert json.loads(text)["mcp"]["crm"]["allow"]["get_contact"]["schema"] == pin("a")
    assert type(dumped["policy"]["roles"]) is dict and type(dumped["capabilities"]["retrieval"]) is dict


MONEY = [
    pytest.param(2.00, "2.000000", 2_000_000, id="yaml-number"),  # YAML reads 2.00 as the float 2.0
    pytest.param("2.00", "2.000000", 2_000_000, id="decimal-string"),
    pytest.param(2, "2.000000", 2_000_000, id="whole-number"),
    pytest.param(0.1, "0.100000", 100_000, id="float-without-binary-error"),
    pytest.param(0.3, "0.300000", 300_000, id="float-0.3"),
    pytest.param("0.000001", "0.000001", 1, id="one-micro-unit"),
    pytest.param(1234.567891, "1234.567891", 1_234_567_891, id="six-places"),
    pytest.param(0, "0.000000", 0, id="zero"),
]


@pytest.mark.parametrize(("written", "text", "micros"), MONEY)
def test_budget_amounts_are_decimal_currency_and_convert_exactly_to_micro_units(
    written: Any, text: str, micros: int
) -> None:
    """Money is written as the design writes it, in currency (§12.2 L1206), and converted exactly to
    the integer micro-units `Limits.spend` counts (§9.1 L919). A float goes through `str`, so 0.1 is
    one tenth, never 0.1000000000000000055…; every amount is kept with six places."""
    budget = c.AgentSpec.model_validate(with_value(("budget", "per_run"), written)).budget

    assert budget.per_run == Decimal(text) and str(budget.per_run) == text
    assert budget.per_run_micro == micros and type(budget.per_run_micro) is int
    assert c.BudgetSpec.model_validate_json(budget.model_dump_json()) == budget


def test_an_amount_has_one_form() -> None:
    """Review F7: however `agent.yaml` writes two dollars, the spec dumps it one way, so two specs
    that mean the same thing dump, compare and digest alike; a negative zero is zero."""
    dumps = {
        c.AgentSpec.model_validate(with_value(("budget", "per_run"), written)).model_dump_json()
        for written in (2.0, 2, "2.00", "2.000000", "2E0", "+2")
    }
    assert len(dumps) == 1 and '"per_run":"2.000000"' in dumps.pop()

    zero = c.BudgetSpec(currency="USD", per_run="-0")  # type: ignore[arg-type]
    assert str(zero.per_run) == "0.000000" and zero.model_dump(mode="json")["per_run"] == "0.000000"


def test_an_absent_amount_has_no_micro_units() -> None:
    assert (c.BudgetSpec().per_run_micro, c.BudgetSpec().per_deployment_day_micro) == (None, None)


def test_a_minimal_spec_takes_the_defaults() -> None:
    spec = c.AgentSpec.model_validate(
        {
            "spec_version": 1,
            "name": "helper",
            "version": "0.1.0",
            "profile": "assist",
            "models": {"main": {"model": "anthropic:claude-haiku-4-5", "max_output_tokens": 1000}},
            "instructions": "You answer questions about the manual.",
        }
    )

    assert (spec.skills, spec.skill_search, spec.tools.modules, spec.mcp, spec.capabilities) == ((), True, (), {}, {})
    assert spec.policy == c.PolicySpec(roles={}, approvals={}, max_policy_denials=None)
    assert spec.limits == c.LimitsSpec(per_run=c.RunLimitsSpec(), max_depth=None)
    assert spec.budget == c.BudgetSpec(mode=c.BudgetMode.BRAKE, currency=None, per_run=None, per_deployment_day=None)


def test_reviewers_may_include_the_requester() -> None:
    """The brain's build is approved by the client role, the requester included, so
    `not_requester` may be left out."""
    spec = c.AgentSpec.model_validate(
        with_value(("policy", "approvals", "workorders.create", "reviewers"), {"role": "supervisor"})
    )
    assert spec.policy.approvals["workorders.create"].reviewers.not_requester is False


@pytest.mark.parametrize(
    "text",
    [
        "Answer from the manual (https://docs.acme.example/manual) and never write under /etc.",
        "Keep MAX_TOKENS=4096 for long answers.",  # Hermes's gate: a token count is not a credential
        "Get authorization: the supervisor must approve each work order.",
        "Ask for the password=reset form when a user is locked out.",
    ],
)
def test_prose_instructions_may_mention_a_url_a_path_and_a_setting(text: str) -> None:
    assert c.AgentSpec.model_validate(with_value(("instructions",), text)).instructions == text


@pytest.mark.parametrize(
    "value",
    ["09:00", "16:9", "1:2", "queue:1", "surveyJourneyStage", "sort_key=updated_at", "maintenance-docs"],
)
def test_ordinary_config_values_pass(value: str) -> None:
    """Review F8 and F9: a time, a ratio or a queue index is not a host and port, and a camelCase
    name holding `eyJ` is not a JWT; Hermes's gate keeps a data key assignment."""
    assert c.AgentSpec.model_validate(with_value(INDEX, value)).capabilities["retrieval"]["index"] == value


LAX_NUMBERS = [
    pytest.param(("budget", "per_run"), True, id="budget-bool"),
    pytest.param(("budget", "per_run"), "two dollars", id="budget-word"),
    pytest.param(("budget", "per_run"), 0.0000001, id="budget-seven-places"),
    pytest.param(("budget", "per_run"), "2.0000001", id="budget-seven-places-string"),
    pytest.param(("budget", "per_run"), float("nan"), id="budget-nan"),
    pytest.param(("budget", "per_run"), "NaN", id="budget-nan-string"),
    pytest.param(("budget", "per_run"), float("inf"), id="budget-inf"),
    pytest.param(("budget", "per_deployment_day"), -1, id="budget-negative"),
    pytest.param(("budget", "per_deployment_day"), "-0.01", id="budget-negative-string"),
    pytest.param(("budget", "per_run"), "1e22", id="budget-beyond-decimal-precision"),
    pytest.param(("limits", "per_run", "model_requests"), "40", id="count-string"),
    pytest.param(("limits", "per_run", "model_requests"), True, id="count-bool"),
    pytest.param(("limits", "per_run", "model_requests"), 40.0, id="count-float"),
    pytest.param(("limits", "per_run", "active_time_s"), True, id="seconds-bool"),
    pytest.param(("limits", "per_run", "active_time_s"), "600", id="seconds-string"),
    pytest.param(("limits", "per_run", "active_time_s"), float("nan"), id="seconds-nan"),
    pytest.param(("limits", "per_run", "active_time_s"), float("inf"), id="seconds-inf"),
    pytest.param(("limits", "max_depth"), -1, id="depth-negative"),
    pytest.param(("policy", "max_policy_denials"), 3.0, id="denials-float"),
    pytest.param(("models", "main", "max_output_tokens"), 0, id="output-limit-zero"),
    pytest.param(("spec_version",), True, id="spec-version-bool"),
    pytest.param(("spec_version",), "1", id="spec-version-string"),
    pytest.param(("spec_version",), 1.0, id="spec-version-float"),
    pytest.param(("spec_version",), 2, id="spec-version-unknown"),
    pytest.param(("skill_search",), "on", id="flag-string"),
    pytest.param(("mcp", "crm", "allow", "get_contact", "expose"), 0, id="flag-int"),
    pytest.param((*CAP, "top_k"), float("nan"), id="config-nan"),
]


@pytest.mark.parametrize(("path", "value"), LAX_NUMBERS)
def test_numbers_and_flags_are_strict(path: tuple[str | int, ...], value: Any) -> None:
    """Money is a finite, non-negative amount with at most six decimal places, so it converts
    exactly to micro-units. Counters are ints, seconds finite, flags real booleans."""
    assert ".".join(map(str, path)) in refused(with_value(path, value))


def test_a_numeric_version_says_to_quote_it() -> None:
    """Review F13: YAML reads `version: 1.0` as a number; the version stays text, and the error says
    how to write it."""
    assert 'quote it in YAML, such as version: "1.0"' in refused(with_value(("version",), 1.0))


@pytest.mark.parametrize(
    "key",
    ["sort_key", "cache_key", "partition_key", "primary_key", "group_key", "sortKey", "keywords", "token_budget", "observer"],
)
def test_ordinary_key_names_pass_in_capability_config(key: str) -> None:
    """Data names are not credentials: Hermes's `*_key` suffix exempts the names of data keys, and a
    name only ending in `server` (`observer`) is not a server."""
    spec = c.AgentSpec.model_validate(with_value((*CAP, key), "title"))
    assert spec.capabilities["retrieval"][key] == "title"


@pytest.mark.parametrize(
    "key",
    [
        # Review F4: Hermes's `*_key` suffix, credential words and cookies.
        "signing_key", "encryption_key", "master_key", "hmac_key", "ssh_key", "license_key", "client_key",
        "consumer_key", "subscription_key", "account_key", "gcp_credentials", "credentials_json", "basic_auth",
        "passphrase", "pwd", "cookie",
        # Review F10: where something runs.
        "db_port", "server", "smtp_server", "smtpServer", "proxy", "http_proxy", "socket", "unix_socket",
    ],
)
def test_credential_and_deploy_key_names_are_refused_in_capability_config(key: str) -> None:
    assert f"capabilities.retrieval.{key}: {NAMED}" in refused(with_value((*CAP, key), "title"))


def test_a_refusal_never_echoes_the_secret() -> None:
    """The error says where and why, never the value, so a `SpecRejected` report or a log line does
    not carry the key it refused."""
    for spec in (with_value(INDEX, GITHUB_PAT), with_value(("models", "main", "api_key"), OPENAI_KEY)):
        message = refused(spec)
        assert GITHUB_PAT not in message and OPENAI_KEY not in message and "input_value" not in message


def leaking_key_cases() -> list[Any]:
    return [
        pytest.param(c.AgentSpec, with_value(CAP, {OPENAI_KEY: "maintenance"}), id="config-key"),
        pytest.param(c.AgentSpec, with_value(("models",), {OPENAI_KEY: {"model": "m", "max_output_tokens": 0}}), id="model-role"),
        pytest.param(c.AgentSpec, with_value(("policy", "roles"), {GITHUB_PAT: ["crm read"]}), id="policy-role"),
        pytest.param(c.AgentSpec, with_value(("mcp",), {GITHUB_PAT: {"allow": {"t": {"effect": "read"}}}}), id="mcp-server"),
        pytest.param(c.PolicySpec, {"roles": {GITHUB_PAT: ["crm read"]}}, id="policy-alone"),
        pytest.param(c.McpServerSpec, {"allow": {OPENAI_KEY: {"effect": "read"}}}, id="mcp-tool-alone"),
    ]


def error_outputs(error: ValidationError) -> list[str]:
    """What a report or a log line may carry. `errors()` and `json()` hold the raw input by pydantic's
    design (`hide_input_in_errors` covers `str()` only), so a report built from them passes
    `include_input=False`, as spec 02's `SpecRejected` will."""
    return [str(error), repr(error.errors(include_input=False)), error.json(include_input=False)]


@pytest.mark.parametrize(("record", "data"), leaking_key_cases())
def test_a_secret_used_as_a_key_is_never_echoed(record: type[Any], data: dict[str, Any]) -> None:
    """Review F5: keys are checked before any field, so no error location carries a secret-shaped
    key, and the refusal names it `<redacted key>`."""
    with pytest.raises(ValidationError) as caught:
        record.model_validate(data)

    outputs = error_outputs(caught.value)
    assert [out for out in outputs if OPENAI_KEY in out or GITHUB_PAT in out] == []
    assert "<redacted key>" in str(caught.value) and SECRET in str(caught.value)


@pytest.mark.parametrize(
    ("record", "data"),
    [
        pytest.param(c.AgentSpec, with_value(("models", "main", "max_output_tokens"), OPENAI_KEY), id="agentspec"),
        pytest.param(c.McpAllowEntry, {"effect": "read", "scopes": [], "schema": OPENAI_KEY}, id="mcp-entry-alone"),
        pytest.param(c.BudgetSpec, {"currency": GITHUB_PAT}, id="budget-alone"),
        pytest.param(c.ModelRoleSpec, {"model": "m", "max_output_tokens": OPENAI_KEY}, id="model-role-alone"),
    ],
)
def test_no_error_output_carries_a_refused_value(record: type[Any], data: dict[str, Any]) -> None:
    """Review F6: every spec record hides its input, validated alone as well as inside AgentSpec."""
    with pytest.raises(ValidationError) as caught:
        record.model_validate(data)

    assert [out for out in error_outputs(caught.value) if OPENAI_KEY in out or GITHUB_PAT in out] == []


def test_every_spec_record_hides_its_input() -> None:
    assert [name for name in AGENTSPEC_NAMES if not getattr(c, name).model_config.get("hide_input_in_errors")] == []


@pytest.mark.parametrize("effect", ["write_idempotent", "write_reconcilable", "write_unsafe", "execute", "unknown"])
def test_only_a_read_may_skip_approval(effect: str) -> None:
    """Design §10.3 L1053, `approval: never` is for a read; a write, an execute or
    an unknown effect keeps its approval."""
    entry = {"effect": effect, "scopes": ["crm.write"], "schema": pin("c"), "approval": "never"}
    message = refused(with_value(("mcp", "crm", "allow", "add_note"), entry))
    assert "mcp.crm.allow.add_note" in message and "approval: never" in message


@pytest.mark.parametrize("effect", [effect.value for effect in c.EffectClass])
def test_a_read_may_skip_approval_and_any_tool_may_require_it(effect: str) -> None:
    always = {"effect": effect, "scopes": ["crm.read"], "schema": pin("c"), "approval": "always"}
    assert c.McpAllowEntry.model_validate(always).approval == "always"
    if effect == "read":
        assert c.McpAllowEntry.model_validate({**always, "approval": "never"}).approval == "never"


SKILL_ENTRIES = [
    pytest.param({"ref": "shared/a@1.0.0", "path": "skills/a", "hash": pin("1"), "listed": True}, id="both"),
    pytest.param({"hash": pin("1"), "listed": True}, id="neither"),
    pytest.param({"ref": "shared/a@1.0.0", "listed": True}, id="no-hash"),
    pytest.param({"ref": "shared/a@1.0.0", "hash": pin("1")}, id="no-listed"),
    pytest.param({"ref": "shared/a", "hash": pin("1"), "listed": True}, id="no-version"),
    pytest.param({"ref": "shared/a@1.0.0", "hash": "sha256:…", "listed": True}, id="placeholder-hash"),
]


@pytest.mark.parametrize("entry", SKILL_ENTRIES)
def test_a_skill_is_shared_or_local_and_pinned(entry: dict[str, Any]) -> None:
    """A skill is `ref` or `path`, never both, with a content pin (as amended by ) and an
    explicit `listed`."""
    assert "skills.0" in refused(with_value(("skills",), [entry]))


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param({"per_run": 2_000_000}, id="amount-without-currency"),
        pytest.param({"currency": "usd", "per_run": 2_000_000}, id="lowercase-currency"),
        pytest.param({"mode": "ceiling", "currency": "USD"}, id="ceiling-not-built"),
    ],
)
def test_budget_amounts_need_their_currency(budget: dict[str, Any]) -> None:
    assert "budget" in refused(with_value(("budget",), budget))


@pytest.mark.parametrize("deadline", ["72", "72 h", 72, "1w", "-1h", "1.5h"])
def test_durations_need_a_unit(deadline: Any) -> None:
    assert "limits.per_run.deadline" in refused(with_value(("limits", "per_run", "deadline"), deadline))


def test_records_are_frozen() -> None:
    spec = c.AgentSpec.model_validate(design_example())
    with pytest.raises(ValidationError):
        spec.name = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        spec.budget.per_run = 1  # type: ignore[misc]


AGENTSPEC_NAMES = (
    "AgentSpec",
    "BudgetSpec",
    "LimitsSpec",
    "LocalSkillSpec",
    "McpAllowEntry",
    "McpServerSpec",
    "ModelRoleSpec",
    "PolicyApprovalSpec",
    "PolicySpec",
    "ReviewersSpec",
    "RunLimitsSpec",
    "SharedSkillSpec",
    "ToolModulesSpec",
)


def test_agentspec_records_are_exported() -> None:
    assert [name for name in AGENTSPEC_NAMES if name not in c.__all__] == []


def test_all_closes_the_module() -> None:
    """`__all__` is the module's last statement, so every section, AgentSpec's included, sits above
    it."""
    module = ast.parse(Path(c.__file__).read_text(encoding="utf-8"))
    last = module.body[-1]
    assert isinstance(last, ast.Assign) and [t.id for t in last.targets if isinstance(t, ast.Name)] == ["__all__"]


# --- The committed JSON Schema --------------------------------------------------------------------


@pytest.fixture(scope="module")
def gen() -> ModuleType:
    # Ported from hermes-agent@0a374d167 tests/tui_gateway/contracts/test_generated.py:gen.
    spec = importlib.util.spec_from_file_location("gen_agentspec_schema", GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def committed_schema_text() -> str:
    # Read from the installed package, where the wheel ships it (pyproject package-data).
    return files("agentogami").joinpath("schemas", "agentspec.schema.json").read_text(encoding="utf-8")


def test_the_committed_schema_matches_the_model(gen: ModuleType) -> None:
    """The committed file is `AgentSpec.model_json_schema()`, as JSON and byte for byte (newlines
    normalised). Ported from hermes-agent@0a374d167
    tests/tui_gateway/contracts/test_generated.py:test_generated_files_are_current and
    codex@a956835d0 codex-rs/core/src/config/schema_tests.rs:config_schema_matches_fixture."""
    committed = committed_schema_text()
    generated = gen.render()

    assert generated == json.dumps(c.AgentSpec.model_json_schema(), indent=2, ensure_ascii=False) + "\n"
    if json.loads(committed) != c.AgentSpec.model_json_schema() or committed != generated:
        diff = "".join(difflib.unified_diff(
            committed.splitlines(keepends=True), generated.splitlines(keepends=True), "committed", "generated"
        ))
        pytest.fail(f"agentogami/schemas/agentspec.schema.json is stale: run `{FIX}`\n\n{diff}")
    assert gen.main(["--check"]) == 0


def test_the_generator_check_names_the_fix(
    gen: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = tmp_path / "agentspec.schema.json"
    stale.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    monkeypatch.setattr(gen, "OUT", stale)

    assert gen.main(["--check"]) == 1
    assert FIX in capsys.readouterr().err
    assert stale.read_text(encoding="utf-8") == "{}\n"  # --check never writes


def object_schemas(node: Any, where: str = "#") -> list[tuple[str, dict[str, Any]]]:
    """Every object-shaped schema in `node`, with its JSON pointer. An `if`/`then` condition tests a
    record that its schema already closes, so it is not one."""
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node or "additionalProperties" in node:
            found.append((where, node))
        for key, child in node.items():
            if key in ("if", "then"):
                continue
            found += object_schemas(child, f"{where}/{key}")
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found += object_schemas(child, f"{where}/{index}")
    return found


# The one object that is open by design, with its reason: a typed answer's schema is any JSON Schema object (its keys are
# keywords and the client's own property names). `OutputSpec` checks it at load (its root, references, depth, size, the
# key and value leak checks) and `compose.validate` checks it against the JSON Schema meta-schema.
OPEN_BY_DESIGN = ("#/$defs/OutputSpec/properties/schema",)


def test_the_schema_forbids_additional_properties_everywhere() -> None:
    """Every record is closed (`additionalProperties: false`); every map constrains its keys
    (`propertyNames`); nothing is left open but `OPEN_BY_DESIGN`, which must be there."""
    schema = json.loads(committed_schema_text())
    objects = object_schemas(schema)
    assert len(objects) > 10

    open_ = [
        where for where, node in objects
        if not (node.get("additionalProperties") is False
                or (isinstance(node.get("additionalProperties"), dict) and "propertyNames" in node))
    ]
    assert open_ == list(OPEN_BY_DESIGN), f"open objects in the AgentSpec schema: {open_}"


# The deploy file's keys (design §12.2 L1215–1224), the secret keys and §4.5's never-in-AgentSpec
# keys. Pattern from codex@a956835d0 codex-rs/core/src/config/schema_tests.rs:
# config_schema_hides_unsupported_inline_mcp_bearer_token (no inline credential in the schema).
DEPLOY_OR_SECRET_KEYS = {
    "api_key", "token", "secret", "secrets", "password", "auth", "authorization", "dsn", "url", "uri",
    "endpoint", "host", "port", "env", "environment", "state", "identity", "hosting", "artifacts",
    "postgres_dsn", "store_path", "memory_path", "skills_user_root", "tenant",
}


def property_names(node: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        names |= set(node.get("properties", {}))
        for child in node.values():
            names |= property_names(child)
    elif isinstance(node, list):
        for child in node:
            names |= property_names(child)
    return names


def test_the_schema_has_no_field_for_a_secret_or_an_environment() -> None:
    schema = json.loads(committed_schema_text())
    assert sorted(property_names(schema) & DEPLOY_OR_SECRET_KEYS) == []


def test_the_schema_takes_the_design_example_and_mirrors_the_approval_rule() -> None:
    """An editor that checks `agent.yaml` against the committed schema refuses `approval: never` on a
    write, as the model does (`if`/`then`). `jsonschema` comes with the `mcp` SDK."""
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(committed_schema_text()))

    def never(effect: str) -> dict[str, Any]:
        entry = {"effect": effect, "scopes": ["crm.write"], "schema": pin("c"), "approval": "never"}
        return with_value(("mcp", "crm", "allow", "add_note"), entry)

    assert [error.message for error in validator.iter_errors(design_example())] == []
    assert validator.is_valid(never("read"))
    assert not validator.is_valid(never("write_unsafe"))


def test_answer_signals_is_off_by_default_and_an_older_spec_keeps_its_bytes_and_hash() -> None:
    """`answer_signals` is left out of the dump when off, so a spec written before it has the same bytes, the same hash
    and so the same pins; on, it is in the dump and the hash changes; it is a strict bool."""
    from agentogami.kernel.compose.load import spec_hash
    older = c.AgentSpec.model_validate(design_example())
    assert older.answer_signals is False and "answer_signals" not in older.model_dump(mode="json")
    off = c.AgentSpec.model_validate({**design_example(), "answer_signals": False})
    assert spec_hash(off) == spec_hash(older)
    on = c.AgentSpec.model_validate({**design_example(), "answer_signals": True})
    assert on.model_dump(mode="json")["answer_signals"] is True and spec_hash(on) != spec_hash(older)
    with pytest.raises(ValidationError):
        c.AgentSpec.model_validate({**design_example(), "answer_signals": "yes"})


def test_trim_on_return_is_off_by_default_and_an_older_spec_keeps_its_bytes_and_hash() -> None:
    """As `answer_signals`: left out of the dump when off, so a spec written before it, and every agent that does not ask, has the
    same bytes and hash; a strict bool."""
    from agentogami.kernel.compose.load import spec_hash
    older = c.AgentSpec.model_validate(design_example())
    assert older.trim_on_return is False and "trim_on_return" not in older.model_dump(mode="json")
    off = c.AgentSpec.model_validate({**design_example(), "trim_on_return": False})
    assert spec_hash(off) == spec_hash(older)
    on = c.AgentSpec.model_validate({**design_example(), "trim_on_return": True})
    assert on.model_dump(mode="json")["trim_on_return"] is True and spec_hash(on) != spec_hash(older)
    with pytest.raises(ValidationError):
        c.AgentSpec.model_validate({**design_example(), "trim_on_return": "yes"})


def test_conversation_tags_are_left_out_when_none_and_a_tag_is_an_id_a_one_line_label_and_a_meaning() -> None:
    """The client's closed tag list. Left out of the dump when empty, so a spec from before keeps its bytes and hash; each
    tag has a well-formed unique id, a one-line label and a one-line meaning, within pilot_client's limits (30 tags, 60 and 300)."""
    from agentogami.kernel.compose.load import spec_hash
    older = c.AgentSpec.model_validate(design_example())
    assert older.conversation_tags == () and "conversation_tags" not in older.model_dump(mode="json")
    assert spec_hash(c.AgentSpec.model_validate({**design_example(), "conversation_tags": []})) == spec_hash(older)
    tag = {"id": "billing", "label": "صورت‌حساب", "meaning": "Questions about an invoice or a payment"}
    tagged = c.AgentSpec.model_validate({**design_example(), "conversation_tags": [tag]})
    assert tagged.model_dump(mode="json")["conversation_tags"] == [tag] and spec_hash(tagged) != spec_hash(older)
    assert c.AgentSpec.model_validate({**design_example(), "conversation_tags": [{"id": "a", "label": "A"}]}).conversation_tags[0].meaning == ""
    for wrong in ([tag, tag], [{**tag, "id": "Billing"}], [{**tag, "id": "9x"}], [{**tag, "label": ""}],
                  [{**tag, "label": "two\nlines"}], [{**tag, "meaning": "x" * 301}], [{**tag, "label": "x" * 61}],
                  [{**tag, "id": f"t{n}"} for n in range(31)], [{**tag, "extra": 1}]):
        with pytest.raises(ValidationError):
            c.AgentSpec.model_validate({**design_example(), "conversation_tags": wrong})
