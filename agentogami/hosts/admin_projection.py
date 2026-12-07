"""Operator (admin) read projections: the fixed, disclosure-filtered shapes.

Copied verbatim from `agentogami/ext/server.py` (05.73 prep) so the retained hosts
(`product_admin`, `workspace_events`, `workspace_transcripts`) stop importing
the loop layer that 05.73 deletes. `ext/server.py` keeps its own copy until it
is deleted (the product-boundary import ratchet forbids `ext` -> `hosts`, so it
cannot import this one); 05.73 drops that copy. `host` is duck-typed (a legacy
AgentHost or None).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

_log = logging.getLogger("agentogami.hosts.admin_projection")

__all__ = [
    "price_fact", "empty_usage", "admin_redact", "admin_row_bearing", "admin_safe_transcript", "admin_unavailable",
    "admin_workspace_detail", "admin_project_event",
]


def price_fact(model: Any) -> dict:
    """``{"priced": "estimate"}`` when the model has no price row of its own, so
    its cost is counted at its wire's fallback (HE's final review B5; pack b14
    ``observability`` S1: an unpriced model is flagged, never silent). Empty
    otherwise, so a priced run's result is unchanged."""
    return {"priced": "estimate"} if getattr(model, "priced", True) is False else {}


def _empty_usage() -> dict:
    return {
        "cost_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0,
        "cache_read_tokens": 0, "turns": 0, "cache_write_tokens": 0,
    }


def _admin_redact(value):
    """Recursively redact registered runtime secrets from an admin projection."""
    if isinstance(value, str):
        from agentogami.kernel.events.redact import StreamRedactor
        redactor = StreamRedactor()
        return redactor.feed(value) + redactor.flush()
    if isinstance(value, list):
        return [_admin_redact(item) for item in value]
    if isinstance(value, dict):
        return {key: _admin_redact(item) for key, item in value.items()}
    return value


def _admin_row_bearing(output: object) -> bool:
    if not isinstance(output, str) or not output.strip():
        return False
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError:
        return False
    def contains_rows(value: object) -> bool:
        if isinstance(value, dict):
            if any(key.casefold() == "rows" and isinstance(item, list)
                   for key, item in value.items()):
                return True
            return any(contains_rows(item) for item in value.values())
        if isinstance(value, list):
            if value and all(isinstance(item, dict) for item in value):
                return True
            return any(contains_rows(item) for item in value)
        return False

    return contains_rows(parsed)


def _admin_safe_transcript(messages: list[dict]) -> list[dict]:
    """Withhold tool payloads before the admin transcript crosses HTTP."""
    projected = []
    for message in messages:
        parts = []
        for source in message.get("parts", []):
            part = dict(source)
            if part.get("kind") != "tool":
                part = _admin_redact(part)
                if part.get("kind") == "reasoning":
                    part["signature"] = None
                    if "redacted_data" in part:   # opaque provider payload (G7-R1)
                        part["redacted_data"] = None
                parts.append(part)
                continue
            payload = {
                "args": part.get("args") or {},
                "output": part.get("output"),
                "error": part.get("error"),
            }
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"),
                ensure_ascii=True, default=repr).encode("utf-8")
            row_bearing = _admin_row_bearing(part.get("output"))
            part["args"] = {}
            part["output"] = None
            part["error"] = None
            part["admin_withheld"] = {
                "reason": "row_data" if row_bearing else "tool_payload",
                "sha256": "sha256:" + hashlib.sha256(canonical).hexdigest(),
                "bytes": len(canonical),
                # Phase 2A mints no reveal eligibility. Phase 2D must re-resolve
                # a producer-signed eligible class under its own policy.
                "never_reveal": True,
                "reveal_ref": None,
            }
            parts.append(_admin_redact(part))
        projected.append({
            "role": message.get("role", "assistant"), "parts": parts,
        })
    visible_parts = [
        part
        for message in projected
        for part in message["parts"]
        if part.get("kind") in {"text", "reasoning"}
        and isinstance(part.get("text"), str)
    ]
    joined = "".join(part["text"] for part in visible_parts)
    if _admin_redact(joined) != joined:
        # A registered secret can be split across adjacent wire parts. The
        # browser can reassemble those text nodes, so fail closed at the whole
        # visible transcript instead of leaking the cross-part value.
        for part in visible_parts:
            part["text"] = "[REDACTED: cross-part secret]"
    return projected


_ADMIN_DOCUMENTS = (
    "progress-briefing.md",
    "decision-log.md",
    "needs/user-needs.md",
    "needs/client-business.md",
    "resources/knowledge-manifest.md",
    "connections.md",
    "design/system-prompt.md",
    "design/proposed-spec.json",
    # RF-22: the designer's part of PROJECT.md (update_project) replaces decision-log.md and progress-briefing.md; support sees it
    # as it saw those two, through the same read and redaction. The platform's part is derived from records support already sees.
    "project/notes.json",
)

_ADMIN_EVENT_DATA_FIELDS = {
    "gate_update": ("gate", "state", "verified_by", "event_id"),
    "status_changed": ("stage",),
    "dirty_cascade": ("flags",),
    "spec_version_created": ("version",),
    "spec_current_changed": ("version", "reason"),
    "eval_report": (
        "report", "report_ref", "spec_version", "passed", "of", "total",
    ),
    "feedback_recorded": ("id", "rating"),
    "feedback_promoted": ("id",),
    "tool_registry_changed": ("tools",),
    "file_changed": ("path", "authority", "consumed_by"),
    "authority_violation": ("path", "caller", "required"),
    # Reserved for the existing Admin UI subscription. No current producer
    # emits this event, and future producers get no payload authority beyond
    # these progress counters without changing this explicit projection.
    "ingest_progress": ("phase", "completed", "total", "state"),
}


def _admin_unavailable(ws_id: str, section: str, exc: BaseException) -> dict:
    """Return a bounded failure marker without reflecting exception text."""
    _log.warning(
        "admin detail section unavailable workspace=%s section=%s error_type=%s",
        ws_id, section, type(exc).__name__,
    )
    return {
        "state": "unavailable",
        "data": None,
        "reason": f"{section} evidence is unavailable",
    }


def _admin_section(ws_id: str, section: str, loader) -> dict:
    try:
        return {"state": "available", "data": _admin_redact(loader())}
    except Exception as exc:  # noqa: BLE001 - isolate one corrupt authority
        return _admin_unavailable(ws_id, section, exc)


def _admin_eval_summary(workspaces, ws_id: str) -> dict | None:
    """Project only normal-privacy aggregate evidence for one workspace."""
    reports = workspaces.eval_reports(ws_id, repair=False)
    if not reports:
        return None
    latest = reports[-1]
    judge = latest.get("judge") or {}
    judge_model = judge.get("model")
    normal_case_ids = {
        case.get("id") for case in workspaces.golden_set(ws_id).get("cases", [])
        if case.get("privacy") == "normal"
    }
    calibration = (
        workspaces.judge_calibration_status(
            ws_id, judge_model, repair=False, case_ids=normal_case_ids,
        )
        if isinstance(judge_model, str) and judge_model else {
            "model": None,
            "sample_count": 0,
            "agreement": None,
            "calibrated": False,
        }
    )
    normal_results = [
        case for case in latest.get("cases", [])
        if case.get("id") in normal_case_ids
    ]
    return {
        "report_ref": latest["report_ref"],
        "spec_version": latest.get("spec_version"),
        "at": latest.get("at"),
        "normal_only": True,
        "totals": {
            "passed": sum(
                case.get("result") == "passed" for case in normal_results),
            "failed": sum(
                case.get("result") == "failed" for case in normal_results),
            "ungraded": sum(
                case.get("result") == "ungraded" for case in normal_results),
            "of": len(normal_results),
        },
        "still_failing_count": sum(
            case.get("result") == "failed" for case in normal_results),
        "regression_count": sum(
            case.get("baseline") == "passed"
            and case.get("result") != "passed"
            for case in normal_results
        ),
        "judge": {
            "model": judge_model,
            "calibrated": bool(calibration.get("calibrated")),
            "sample_count": int(calibration.get("sample_count", 0)),
            "agreement": calibration.get("agreement"),
            "decision_needed": calibration.get("decision_needed"),
        },
    }


def _admin_document_projection(workspaces, ws_id: str) -> list[dict]:
    from brain.ext.workspace import WorkspaceError

    documents = []
    for rel in _ADMIN_DOCUMENTS:
        try:
            content = workspaces.read_file(ws_id, rel)
        except WorkspaceError as exc:
            if str(exc).startswith("no such file"):
                documents.append({"path": rel, "state": "missing"})
            else:
                _log.warning(
                    "admin document unavailable workspace=%s path=%s "
                    "error_type=%s", ws_id, rel, type(exc).__name__,
                )
                documents.append({
                    "path": rel,
                    "state": "unavailable",
                    "reason": "document evidence is unavailable",
                })
        except Exception as exc:  # noqa: BLE001 - isolate this fixed document
            _log.warning(
                "admin document unavailable workspace=%s path=%s error_type=%s",
                ws_id, rel, type(exc).__name__,
            )
            documents.append({
                "path": rel,
                "state": "unavailable",
                "reason": "document evidence is unavailable",
            })
        else:
            documents.append({
                "path": rel,
                "state": "available",
                "content": _admin_redact(content),
            })
    return documents


def _admin_vault_projection(vault, ws_id: str) -> dict:
    if vault is None:
        return {"configured": False, "secrets": []}
    secrets = []
    for source in vault.list_secrets(ws_id):
        last_test = source.get("last_test")
        if isinstance(last_test, dict):
            last_test = {
                key: last_test.get(key) for key in ("ok", "at", "error")
            }
        else:
            last_test = None
        secrets.append({
            key: source.get(key) for key in (
                "workspace_id", "name", "kind", "scopes", "created_at",
                "rotated_at", "revoked", "backend", "ref",
            )
        } | {"last_test": last_test})
    return {"configured": True, "secrets": secrets}


def _admin_tool_projection(workspaces, ws_id: str) -> dict:
    from brain.ext.scaffold import list_scaffolded

    tools = []
    manifest_fields = (
        "name", "version", "purpose", "side_effects", "secret_refs",
        "egress", "dependencies", "reads", "writes", "traces_to",
    )
    for source in list_scaffolded(workspaces, ws_id):
        manifest = source.get("manifest") or {}
        report = source.get("sandbox_report")
        if isinstance(report, dict):
            report = {
                key: report.get(key)
                for key in ("ok", "exit_code", "stdout", "stderr", "at")
                if key in report
            }
        else:
            report = None
        tools.append({
            key: source.get(key) for key in (
                "name", "version", "versions", "code", "tests", "code_diff",
                "approval_hash", "tests_passed", "approved", "registered",
            )
        } | {
            "manifest": {key: manifest.get(key) for key in manifest_fields},
            "sandbox_report": report,
        })
    return {"tools": tools}


def _admin_feedback_projection(
    host: Any | None, workspaces, status: dict, feedback: list[dict],
) -> dict:
    ws_id = status["workspace_id"]
    account_id = status.get("user_id") or "u_local"
    agent_id = status.get("client_agent_id")
    hosted = None if host is None else dict(host._agent_items()).get(agent_id)
    bound = bool(
        hosted is not None
        and hosted.workspace_id == ws_id
        and hosted.account_id == account_id
        and hosted.retired is None
        and hosted.supersession is None
    )
    try:
        telemetry = {
            "workspace_id": ws_id,
            "client_agent_id": agent_id,
            "spec_current": status.get("spec_current"),
            "usage": host.usage(agent_id) if bound else None,
            "golden_cases": len(
                workspaces.golden_set(ws_id).get("cases", [])),
            "feedback": {
                "total": len(feedback),
                "up": sum(item.get("rating") == "up" for item in feedback),
                "down": sum(item.get("rating") == "down" for item in feedback),
                "promoted": sum(bool(item.get("promoted")) for item in feedback),
            },
            "eval_reports": len(workspaces.eval_reports(ws_id, repair=False)),
        }
    except Exception as exc:  # optional aggregate must not hide feedback
        _log.warning(
            "admin feedback telemetry unavailable workspace=%s error_type=%s",
            ws_id, type(exc).__name__,
        )
        telemetry = None
    projected_feedback = [
        {key: item.get(key) for key in (
            "id", "rating", "comment", "run_ref", "at", "promoted",
        )}
        for item in feedback
    ]
    return {"feedback": projected_feedback, "telemetry": telemetry}


def _admin_workspace_detail(
    host: Any | None, workspaces, ws_id: str, *, usage_ledger=None, vault=None,
) -> dict:
    """Build the fixed operator projection without granting tenant authority."""
    status = workspaces.status_projection(ws_id)
    account_id = status.get("user_id") or "u_local"
    raw_agent_id = status.get("client_agent_id")
    agent_id = raw_agent_id if isinstance(raw_agent_id, str) else None
    hosted = None if host is None else dict(host._agent_items()).get(agent_id)
    resident = bool(
        hosted is not None
        and hosted.workspace_id == ws_id
        and hosted.account_id == account_id
        and hosted.retired is None
        and hosted.supersession is None
    )

    def spec_projection() -> dict:
        version = status.get("spec_current")
        current = (
            None if version is None else workspaces.spec_version(ws_id, version)
        )
        if resident:
            source = "resident"
            resolved = hosted.resolved
        elif current is not None:
            source = "durable_current"
            resolved = current
        else:
            source = "none"
            resolved = None
        return {
            "current": {
                "resolved": current,
                "version": version,
            },
            "diffs": workspaces.list_spec_diffs(ws_id),
            "buildspec": {
                "agent_id": agent_id,
                "resident": resident,
                "source": source,
                "resolved": resolved,
            },
            "provenance": provenance_projection(version),
        }

    def provenance_projection(version) -> dict:
        """RB-2: the engine's stamp beside the current version
        (``design/spec-provenance/v{n}.json``, RESEARCH-BRIDGE G5 — engine
        commit, resolved defaults, cited research, stale flag, corrections
        consulted), as its own ``{state, data[, reason]}`` so the ``resolved``
        wire above stays exact. The stamp is its own authority: a version
        saved before the bridge has none, and a damaged stamp fails only this
        part, never the spec section. Nothing is guessed."""
        from brain.ext.workspace import WorkspaceError
        if version is None:
            return {"state": "unavailable", "data": None,
                    "reason": "no current spec version"}
        try:
            stamp = workspaces.spec_provenance(ws_id, version)
        except WorkspaceError:
            return {"state": "unavailable", "data": None,
                    "reason": "no provenance stamp for this spec version "
                              "(saved before the research bridge)"}
        except (OSError, ValueError) as exc:      # unreadable or not JSON
            _log.warning(
                "admin detail provenance unreadable workspace=%s version=%s "
                "error_type=%s", ws_id, version, type(exc).__name__)
            return {"state": "unavailable", "data": None,
                    "reason": "provenance stamp is unreadable"}
        return {"state": "available", "data": stamp}

    def usage_projection() -> dict:
        if agent_id is None:
            return {"agent_id": None, "source": "none", "usage": None}
        if usage_ledger is not None:
            totals = usage_ledger.usage_totals(workspace_id=ws_id)
            usage = _empty_usage()
            for row in totals.get("by_agent", []):
                if row.get("agent_id") != agent_id:
                    continue
                for field_name in usage:
                    value = (row.get("usage") or {}).get(field_name, 0)
                    if isinstance(value, (int, float)):
                        usage[field_name] += value
            return {
                "agent_id": agent_id,
                "source": "durable_ledger",
                "usage": usage,
                **(price_fact(hosted.agent.model) if resident else {}),
            }
        return {
            "agent_id": agent_id,
            "source": "resident" if resident else "none",
            "usage": host.usage(agent_id) if resident else None,
            **(price_fact(hosted.agent.model) if resident else {}),
        }

    def feedback_projection() -> dict:
        feedback = workspaces.feedback(ws_id)
        return _admin_feedback_projection(host, workspaces, status, feedback)

    return {
        "schema": 1,
        "workspace_id": ws_id,
        "status": _admin_redact(status),
        "documents": _admin_document_projection(workspaces, ws_id),
        "spec": _admin_section(ws_id, "spec", spec_projection),
        "usage": _admin_section(ws_id, "usage", usage_projection),
        "eval": _admin_section(
            ws_id, "eval", lambda: _admin_eval_summary(workspaces, ws_id)),
        "vault": _admin_section(
            ws_id, "vault", lambda: _admin_vault_projection(vault, ws_id)),
        "tools": _admin_section(
            ws_id, "tools", lambda: _admin_tool_projection(workspaces, ws_id)),
        "feedback": _admin_section(ws_id, "feedback", feedback_projection),
    }


def _admin_project_event(
    envelope: dict, *, workspace_id: str | None = None,
) -> dict | None:
    try:
        if not isinstance(envelope, dict) or envelope.get("v") != 1:
            return None
        if workspace_id is not None \
                and envelope.get("workspace_id") != workspace_id:
            return None
        seq = envelope.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            return None
        event = envelope.get("event")
        fields = _ADMIN_EVENT_DATA_FIELDS.get(event)
        if fields is None:
            return None
        source_data = envelope.get("data")
        if not isinstance(source_data, dict):
            source_data = {}
        projected = {
            "v": 1,
            "event": event,
            "workspace_id": envelope.get("workspace_id"),
            "seq": seq,
            "data": {
                key: source_data[key] for key in fields if key in source_data
            },
        }
        return _admin_redact(projected)
    except Exception as exc:  # malformed data is dropped, never reflected
        _log.warning(
            "admin event projection dropped error_type=%s",
            type(exc).__name__,
        )
        return None


admin_safe_transcript = _admin_safe_transcript
admin_unavailable = _admin_unavailable
admin_workspace_detail = _admin_workspace_detail
admin_project_event = _admin_project_event
empty_usage = _empty_usage
admin_redact = _admin_redact
admin_row_bearing = _admin_row_bearing
