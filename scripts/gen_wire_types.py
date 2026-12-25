"""05.12 current host wire exports (product-ux; design 4.4).

Only current public models are catalogued. Dict/JSONResponse-only product answers
and legacy Studio callers remain migration work; this is not an OpenAPI substitute.
Run from the repository with its Python: scripts/gen_wire_types.py [--check].
"""
from __future__ import annotations

import sys as _sys0549  # 05.49: the brain package is a separate distribution; from a checkout, find its src/
from pathlib import Path as _Path0549
_sys0549.path.insert(0, str(next(p for p in _Path0549(__file__).resolve().parents if (p / "clients" / "brain" / "src" / "brain").is_dir()) / "clients" / "brain" / "src"))
import argparse
from collections import OrderedDict
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import get_args

from pydantic import TypeAdapter
from pydantic.json_schema import models_json_schema

from agentogami.buildspec_schema import spec_diff
from agentogami.contracts import Approval, Event, RunResult
from agentogami.hosts.api import FreshBody, StartBody, TryOutBody
from agentogami.hosts.approval_routes import PendingApprovalView, approval_router
from agentogami.hosts.attachments import AttachmentCatalog, AttachmentLimits
from agentogami.hosts.unknown_routes import ResolveBody, UnknownOperation
from agentogami.hosts.policy_routes import ControlsBody
from agentogami.hosts.product_admin import AdminWorkspaceDetail
from agentogami.hosts.product_wire import (
    ConnectionVerdict, CurrentSpec, ScaffoldedToolList, SpecDiff, SpecDiffIds, SpecVersion, VaultSecretList)
from agentogami.hosts.product_routes import ConnectionBody, ConnectionTestBody, FeedbackBody, FileBody, ProductBody
from agentogami.hosts.session_mode import SessionMode, SessionModeBody
from agentogami.hosts.task_control_routes import BackgroundTasks, TaskControlled, TaskStateBody
from agentogami.hosts.home_digest import HomeDigest
from agentogami.hosts.live_inbox import LiveDecision, LiveDecisionBody, LiveInbox, LiveResolutionBody, LiveRuleBody, LiveRuleOutcome, LiveRules
from agentogami.hosts.staff_desk import DeskRuleChange
from agentogami.hosts.studio_conversations import ConversationImportBody, ConversationImported, RaisedFileBody, RaisedFileImported, StudioCalls, StudioConversations, StudioDetail, StudioNumbers
from agentogami.hosts.buildspec_validation import BuildAudienceChoice, BuildAudienceRecord, BuildAutopilotChoice, BuildAutopilotRecord, BuildSpecValidationReport, BuildProfileChoice, BuildProfileRecord, ConversationTagsChoice, ConversationTagsRecord
from agentogami.hosts.autopilot import AutopilotView
from agentogami.hosts.question_context import QuestionContext
from agentogami.hosts.workspace_transcripts import BrainTranscript
from agentogami.hosts.work_result import WorkspaceRunResult
from agentogami.hosts.inbox import PrincipalInbox
from agentogami.hosts.agent_home import AgentHome, AgentName, AgentNameBody
from agentogami.hosts.home_conversation import HomeConversation, HomeNewBody, HomeStartBody, HomeTranscript
from agentogami.hosts.blueprint import Blueprint
from agentogami.hosts.report_card_routes import QualityStarters, QualityView
from agentogami.hosts.case_list_routes import CaseList
from agentogami.hosts.brain_activity_routes import BrainActivity
from agentogami.hosts.purpose_confirmation import PurposeDecision, PurposeState
from agentogami.hosts.brain_designer import ApprovalBody, DeliverBody, ReceiptBody, ReviewCard, RiskBody, WaiveBody
from agentogami.hosts.brain_knowledge_cards import KnowledgeState, PagePlan, PagesBody, SourceText
from agentogami.hosts.brain_page_choice import PageChoice
from agentogami.hosts.brain_improvement import ImprovementState, RoundBody, RoundStarted, VersionDecision, WeeklyResult
from agentogami.hosts.improvement_history import ImprovementHistory
from agentogami.hosts.brain_sample_world import SampleWorld
from agentogami.hosts.quality_version import VersionReview
from agentogami.capabilities.quality.triggers import WeeklyAlert
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.events.deltas import Delta, DeltaGap
from agentogami.kernel.events.sse import delta_frame
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted
from agentogami.kernel.runtime.admin_reads import AdminInbox, AdminTenants
from agentogami.kernel.runtime.inspection import RunInspection
from agentogami.hosts.project_record import ProjectView
from agentogami.hosts.agent_next import AgentNext

ROOT = Path(__file__).resolve().parents[1]
TS_OUT = ROOT / "ui/src/api/generated.ts"
SCHEMA_OUT = ROOT / "tests/contracts/golden/wire/schema.json"
GOLDEN_OUT = ROOT / "tests/contracts/golden/wire/serialized.json"


def decision_body_model():
    """Read the actual route-local model, without executing a handler or I/O.

    The router constructs metadata using these attributes. None of the sentinels
    implements a runtime operation; generation cannot start a run or query state.
    """
    kernel = SimpleNamespace(host=SimpleNamespace(units=None), root_scope=SimpleNamespace(tools=()),
                             clock=None, runtime=None)
    router = approval_router(kernel, None)
    route = next(route for route in router.routes if route.path == "/api/approvals/{approval_id}")
    return get_args(route.endpoint.__annotations__["decision"])[0]


def wire_models():
    # Explicit public allowlist: never scan contracts/settings/auth for models.
    # Vault secret submission bodies and internal token/deployment models are excluded.
    return [(model, "validation") for model in (
        StartBody, TryOutBody, HomeStartBody, HomeNewBody, FreshBody, decision_body_model(), ControlsBody, ProductBody,
        FileBody, FeedbackBody, ConnectionBody, ConnectionTestBody, SessionModeBody, TaskStateBody, BuildProfileChoice, BuildAudienceChoice, BuildAutopilotChoice, ConversationTagsChoice, AgentNameBody, PurposeDecision,
        ApprovalBody, DeliverBody, RiskBody, WaiveBody, ReceiptBody, PagesBody, VersionDecision, RoundBody, ConversationImportBody, RaisedFileBody,
        LiveDecisionBody, LiveResolutionBody, LiveRuleBody, DeskRuleChange, ResolveBody,
    )] + [(model, "serialization") for model in (
        RunResult, Event, Approval, RunInspection, AdminInbox, AdminTenants, AdminWorkspaceDetail, SessionMode,
        BackgroundTasks, TaskControlled,
        BuildSpecValidationReport, BuildProfileRecord, BuildAudienceRecord, BuildAutopilotRecord, ConversationTagsRecord, AutopilotView,
        QuestionAnswer, QuestionContext,
        PendingApprovalView, PrincipalInbox,
        BrainTranscript, HomeTranscript, HomeConversation, WorkspaceRunResult,
        AgentHome, AgentName, AttachmentCatalog, AttachmentLimits, Blueprint, PurposeState, QualityView, QualityStarters, ReviewCard, KnowledgeState, SourceText, PagePlan, PageChoice,
        SampleWorld, ImprovementState, ImprovementHistory, VersionReview, RoundStarted, WeeklyAlert, WeeklyResult,
        CaseList, BrainActivity, ProjectView, StudioConversations, StudioDetail, StudioCalls, StudioNumbers, HomeDigest, ConversationImported, RaisedFileImported, LiveInbox, LiveDecision,
        LiveRules, LiveRuleOutcome, UnknownOperation,
        VaultSecretList, ConnectionVerdict, ScaffoldedToolList, CurrentSpec, SpecVersion, SpecDiffIds, SpecDiff,
        AgentNext,
    )]


def exported_schema():
    models = wire_models()
    tops, shared = models_json_schema(models, by_alias=True, ref_template="#/$defs/{model}")
    definitions = shared["$defs"]
    roots = {model.__name__: tops[(model, mode)] for model, mode in models}
    live = {}
    for event, model in (("delta", Delta), ("delta.gap", DeltaGap),
                         ("tool.started", ToolStarted), ("tool.completed", ToolCompleted)):
        schema = TypeAdapter(model).json_schema(mode="serialization")
        # sse.delta_frame projects Delta instead of dumping the dataclass: text
        # omits tool identity, tool_args requires it. No wire model is invented.
        if model is Delta:
            variants = []
            for kind in ("text", "tool_args"):
                names = ("kind", "index", "text") + (() if kind == "text" else ("tool_call_id", "tool_name"))
                props = {key: schema["properties"][key].copy() for key in names}
                props["kind"] = {"const": kind, "type": "string"}
                if kind == "tool_args":
                    for key in ("tool_call_id", "tool_name"):
                        props[key] = {"type": "string"}
                variants.append({"type": "object", "properties": props, "required": list(names),
                                 "additionalProperties": False})
            schema = {"oneOf": variants, "discriminator": {"propertyName": "kind"}}
        name = model.__name__
        if name in definitions:
            raise ValueError(f"duplicate wire definition: {name}")
        definitions[name] = schema
        roots[name] = {"$ref": f"#/$defs/{name}"}
        live[event] = roots[name]
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$defs": definitions,
            "models": roots, "liveFrames": live}


# Ported from hermes-agent@0a374d167 scripts/gen_gateway_contracts.py:Renderer
# with changes: readonly output, validated refs/keywords, JSON-safe literals and
# parenthesized arrays/records. Unsupported composition must never become `any`.
class Renderer:
    def __init__(self, defs: dict[str, dict]):
        self.defs = defs
        self.emitted: OrderedDict[str, str] = OrderedDict()

    def ref_name(self, ref: str) -> str:
        if not ref.startswith("#/$defs/") or ref[8:] not in self.defs:
            raise ValueError(f"unsupported JSON-Schema reference: {ref}")
        name = ref[8:]
        if not _IDENT.fullmatch(name):
            raise ValueError(f"invalid TypeScript definition name: {name}")
        return name

    def type_of(self, schema: dict) -> str:
        # These are the current Pydantic constructs; scalar validation metadata
        # stays in schema.json (TypeScript cannot express lengths/ranges/formats).
        supported = {"$ref", "const", "enum", "anyOf", "oneOf", "type", "items", "prefixItems",
                     "properties", "additionalProperties", "required", "discriminator", "title", "description",
                     "default", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                     "multipleOf", "minLength", "maxLength", "pattern", "minItems", "maxItems", "readOnly"}
        if set(schema) - supported:
            raise ValueError(f"unsupported JSON-Schema construct: {sorted(set(schema) - supported)}")
        if "$ref" in schema:
            if set(schema) - {"$ref", "title", "description", "default", "readOnly"}:
                raise ValueError("unsupported constrained JSON-Schema reference")
            name = self.ref_name(schema["$ref"])
            self.ensure(name)
            return name
        if "const" in schema:
            return _lit(schema["const"])
        if "enum" in schema:
            return " | ".join(_lit(value) for value in schema["enum"])
        if "anyOf" in schema or "oneOf" in schema:
            if set(schema) - {"anyOf", "oneOf", "title", "description", "default", "discriminator", "readOnly"}:
                raise ValueError("unsupported constrained JSON-Schema union")
            if "anyOf" in schema and "oneOf" in schema:
                raise ValueError("unsupported combined JSON-Schema unions")
            variants = schema.get("anyOf") or schema.get("oneOf")
            if not variants:
                raise ValueError("empty JSON-Schema union")
            return " | ".join(dict.fromkeys(self.type_of(variant) for variant in variants))
        kind = schema.get("type")
        if isinstance(kind, list):
            return " | ".join(self.type_of({**schema, "type": part}) for part in kind)
        if kind in ("string", "boolean", "null"):
            return kind
        if kind in ("integer", "number"):
            return "number"
        if kind == "array":
            if "prefixItems" in schema:
                if schema.get("items") is not False and schema.get("maxItems") != len(schema["prefixItems"]):
                    raise ValueError("unsupported variadic JSON-Schema tuple")
                return "readonly [" + ", ".join(self.type_of(part) for part in schema["prefixItems"]) + "]"
            return f"ReadonlyArray<{self.type_of(schema.get('items', {}))}>"
        if kind == "object" or "properties" in schema or "additionalProperties" in schema:
            return self.object_literal(schema)
        if not schema or set(schema) <= {"title", "description", "default", "readOnly"}:
            return "unknown"
        raise ValueError(f"unsupported JSON-Schema construct: {json.dumps(schema)[:200]}")

    def object_literal(self, schema: dict) -> str:
        props = schema.get("properties")
        extra = schema.get("additionalProperties")
        if not props:
            if extra is False:
                return "Readonly<Record<string, never>>"
            value = "unknown" if extra is None or extra is True else self.type_of(extra)
            return f"Readonly<Record<string, {value}>>"
        required = set(schema.get("required", ()))
        lines = ["{"]
        for key, sub in props.items():
            opt = "" if key in required else "?"
            lines.append(f"  readonly {_prop(key)}{opt}: {self.type_of(sub)}")
        if extra is not None and extra is not False:
            # A typed index signature with heterogeneous properties is unsafe.
            if extra is not True:
                raise ValueError("unsupported typed additionalProperties alongside properties")
            lines.append("  readonly [key: string]: unknown")
        lines.append("}")
        return "\n".join(lines)

    def ensure(self, name: str) -> None:
        if name in self.emitted:
            return
        self.emitted[name] = ""  # cycle guard
        self.emitted[name] = f"export type {name} = {self.type_of(self.defs[name])}\n"


_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


def _lit(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def _prop(key):
    return key if _IDENT.fullmatch(key) else _lit(key)


def render_ts(schema):
    renderer = Renderer(schema["$defs"])
    for name in sorted(schema["$defs"]):
        renderer.ensure(name)
    result = ["// GENERATED by scripts/gen_wire_types.py -- DO NOT EDIT.\n",
              "// Current host models only: the public models the host serves (dict-only answers are not catalogued).\n",
              "// Regenerate from the repo: <venv-python> scripts/gen_wire_types.py\n\n"]
    result.extend(renderer.emitted.values())
    result.append("\nexport interface LiveFrameMap {\n")
    for event, ref in schema["liveFrames"].items():
        result.append(f"  readonly {_lit(event)}: {renderer.type_of(ref)}\n")
    result.append("}\n")
    return "".join(result)


def serialized_examples():
    examples = {"AttachmentCatalog": AttachmentCatalog(
                    artifact_ref="a" * 32, name="notes.txt", tokens=6).model_dump(mode="json"),
                "StartBody": StartBody(input="Hello", request_key="request-1").model_dump(mode="json"),
                "RunResult": RunResult.model_validate({
                    "run_id": "run-1", "status": "completed", "output": {"answer": "Hello"},
                    "partial": None, "limit_reason": None, "verification_status": "not_requested",
                    "pending_approvals": [], "unresolved_operations": [],
                    "usage": {"settled": {"amount": 0, "currency": "USD"},
                              "held": {"amount": 0, "currency": "USD"}},
                }).model_dump(mode="json"),
                "AdminWorkspaceDetail": AdminWorkspaceDetail.model_validate({
                    "schema": 1, "workspace_id": "workspace-1", "status": {}, "documents": [],
                    **{name: {"state": "unavailable", "data": None} for name in (
                        "spec", "usage", "eval", "vault", "tools", "feedback")},
                }).model_dump(mode="json", by_alias=True, exclude_unset=True)}
    examples["SpecDiff"] = SpecDiff.model_validate({"from": 1, "to": 2, **spec_diff(
        {"enabled_cards": ["skills"], "dials": {"max_turns": 5}},
        {"enabled_cards": ["skills", "subagents"], "dials": {"max_turns": 8}, "system_prompt": "x"},
        evidence={"driven_by": "event-1"})}).model_dump(mode="json", by_alias=True, exclude_unset=True)
    examples["VaultSecretList"] = VaultSecretList.model_validate({"secrets": [{
        "workspace_id": "workspace-1", "name": "crm", "kind": "api_key", "scopes": ["read"],
        "created_at": "2026-10-17T00:00:00Z", "rotated_at": None, "revoked": False,
        "last_test": {"ok": True, "at": "2026-10-17T00:01:00Z", "error": None}, "backend": "local",
        "destination": "https://crm.example/api", "ref": "vault://workspace-1/crm"}]}
    ).model_dump(mode="json", by_alias=True, exclude_unset=True)
    items = (Delta("text", 0, "Hello\nworld"), Delta("tool_args", 1, '{"x":', "call-1", "lookup"),
             DeltaGap(2), ToolStarted("call-1", "lookup", "Searching"),
             ToolCompleted("call-1", "lookup", 1.23456, False, "Found"))
    examples["liveFrames"] = [delta_frame(item).decode("utf-8") for item in items]
    return examples


def render_all():
    schema = exported_schema()
    return {TS_OUT: render_ts(schema), SCHEMA_OUT: json.dumps(schema, indent=2, sort_keys=True) + "\n",
            GOLDEN_OUT: json.dumps(serialized_examples(), indent=2, sort_keys=True) + "\n"}


# Ported from hermes-agent@0a374d167 scripts/gen_gateway_contracts.py:main with changes.
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on stale artifacts without writing")
    args = parser.parse_args(argv)
    stale = []
    for path, content in render_all().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            continue
        if args.check:
            stale.append(path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8", newline="\n") as output:
                output.write(content)
            print(f"wrote {path.relative_to(ROOT)}")
    for path in stale:
        print(f"stale: {path.relative_to(ROOT)} -- run scripts/gen_wire_types.py", file=sys.stderr)
    return int(bool(stale))


if __name__ == "__main__":
    raise SystemExit(main())
