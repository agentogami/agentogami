"""The hosted BuildSpec rules of a workspace proposal (PLATFORM-CONTRACTS section 8), moved verbatim from `ext/server.py`.

The brain's build destination and its proposal tool validate a tenant-authored BuildSpec against the narrow hosted v1 contract
and bind its transcript and memory paths inside the workspace. These functions have no dependency on the legacy server, loop or
persistence, so the product keeps them after `ext/server.py` goes (05.73). `resolve_within` is the legacy sandbox's containment
check (the real, symlink-resolved path must stay inside the root), kept here as a few lines so no `agentogami.sandbox` import remains.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from brain.buildspec import BuildSpecError, resolve
from brain import limits


def resolve_within(root, candidate) -> Path:
    """Resolve `candidate` and assert it stays inside `root` after symlinks (rejects `..` and symlink escapes)."""
    root_real = Path(os.path.realpath(root))
    target = Path(candidate)
    if not target.is_absolute():
        target = root_real / target
    target_real = Path(os.path.realpath(target))
    if target_real != root_real and root_real not in target_real.parents:
        raise ValueError(f"path {os.fspath(candidate)!r} escapes the workspace root {os.fspath(root)!r} (resolved to {target_real})")
    return target_real


_HOSTED_PUBLIC_SPEC_KEYS = frozenset({"v", "toggles", "system_prompt", "research"})


_HOSTED_DURABLE_SPEC_KEYS = _HOSTED_PUBLIC_SPEC_KEYS | frozenset({
    "sandbox", "dials", "enabled_cards", "auto_enabled", "store_path",
    "registered_tools",
})


def _validate_hosted_base(spec: dict) -> None:
    version = spec.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise BuildSpecError(
            "hosted BuildSpec field 'v' must be the integer 1")
    if "toggles" in spec and not isinstance(spec["toggles"], dict):
        raise BuildSpecError(
            "hosted BuildSpec field 'toggles' must be an object of "
            "card-name to true/false")
    if "system_prompt" in spec and not isinstance(
            spec["system_prompt"], str):
        raise BuildSpecError(
            "hosted BuildSpec field 'system_prompt' must be a string")
    if "system_prompt" in spec:
        try:
            prompt_bytes = len(spec["system_prompt"].encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise BuildSpecError(
                "hosted BuildSpec system_prompt must be valid UTF-8 text"
            ) from exc
        if prompt_bytes > limits.HOSTED_SYSTEM_PROMPT_MAX_BYTES:
            raise BuildSpecError(
                "hosted BuildSpec system_prompt exceeds the "
                f"{limits.HOSTED_SYSTEM_PROMPT_MAX_BYTES // 1024} KiB "
                "public-v1 resident prompt limit")


def _kernel_hosted_budget(spec: dict, ceiling: float) -> None:
    """03.26's explicit trusted destination mode; public-v1 stays unchanged."""
    from brain.buildspec import _check_limit
    dials = spec.get("dials")
    if not isinstance(dials, dict) or set(dials) != {"max_cost_usd"}:
        raise BuildSpecError("kernel proposal dials must contain only the required max_cost_usd budget")
    _check_limit("max_cost_usd", dials["max_cost_usd"])
    if dials["max_cost_usd"] > ceiling:
        raise BuildSpecError("proposal max_cost_usd exceeds the trusted deployment/principal budget ceiling")


def _hosted_public_spec(spec: dict, *, kernel_budget_ceiling=None) -> dict:
    """Validate the tenant-authored v1 schema before generic resolution.

    The generic/local BuildSpec is deliberately broad: it can name local
    files, processes and connector endpoints.  The public hosted v1 contract
    is deliberately narrow and versioned.  Platform runtime fields are added
    only after this boundary, never accepted from tenant JSON.
    """
    if not isinstance(spec, dict):
        raise BuildSpecError("hosted BuildSpec must be a JSON object")
    allowed = _HOSTED_PUBLIC_SPEC_KEYS | ({"dials"} if kernel_budget_ceiling is not None else set())
    unknown = sorted(set(spec) - allowed)
    if unknown:
        raise BuildSpecError(
            "hosted BuildSpec v1 accepts only v, toggles, system_prompt, and "
            "research; remove platform-managed field(s): " + ", ".join(unknown))
    _validate_hosted_base(spec)
    if kernel_budget_ceiling is not None:
        _kernel_hosted_budget(spec, kernel_budget_ceiling)
    toggles = spec.get("toggles", {})
    if toggles.get("code_mode") is True:
        raise BuildSpecError(
            "code_mode is unavailable in hosted-public-v1 until the Phase-7 "
            "platform sandbox policy is approved; remove code_mode rather "
            "than supplying a tenant-controlled sandbox")
    if toggles.get("proactive_triggers") is True:
        raise BuildSpecError(
            "proactive_triggers is unavailable in hosted-public-v1 until a "
            "platform-owned scheduler is wired; remove proactive_triggers")
    return dict(spec)


def _hosted_durable_spec(spec: dict, *, kernel_budget_ceiling=None) -> dict:
    """Validate an engine-persisted hosted spec before rebuild/rehydration."""
    if not isinstance(spec, dict):
        raise BuildSpecError("durable hosted BuildSpec must be a JSON object")
    unknown = sorted(set(spec) - _HOSTED_DURABLE_SPEC_KEYS)
    if unknown:
        raise BuildSpecError(
            "durable hosted BuildSpec contains non-platform runtime field(s): "
            + ", ".join(unknown))
    _validate_hosted_base(spec)
    sandbox = spec.get("sandbox", {})
    if not isinstance(sandbox, dict) or set(sandbox) - {"tier"}:
        raise BuildSpecError(
            "durable hosted sandbox may contain only the platform-resolved "
            "tier; host workspace configuration is refused")
    tier = sandbox.get("tier", "none")
    if tier != "none":
        raise BuildSpecError(
            "durable hosted sandbox tier must remain 'none' until an "
            "explicit Phase-7 runtime-policy capability supplies the "
            "sandbox; persisted tier metadata is never execution authority")
    if "dials" in spec and not isinstance(spec["dials"], dict):
        raise BuildSpecError("durable hosted dials must be an object")
    if kernel_budget_ceiling is not None:
        _kernel_hosted_budget(spec, kernel_budget_ceiling)
    elif spec.get("dials"):
        raise BuildSpecError(
            "durable hosted dials must be empty until the platform supplies "
            "an allowlisted, range-checked runtime budget policy")
    for field in ("enabled_cards", "auto_enabled"):
        if field in spec and (
                not isinstance(spec[field], list)
                or any(not isinstance(item, str) for item in spec[field])):
            raise BuildSpecError(f"durable hosted {field} must be a string list")
    if "store_path" in spec and not isinstance(spec["store_path"], str):
        raise BuildSpecError("durable hosted store_path must be a string")
    tools = spec.get("registered_tools", [])
    if not isinstance(tools, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str) or not item["name"]
            or isinstance(item.get("version"), bool)
            or not isinstance(item.get("version"), int)
            or item["version"] < 1
            for item in tools):
        raise BuildSpecError(
            "durable hosted registered_tools must contain engine-owned "
            "name/positive-version records")
    if tools:
        raise BuildSpecError(
            "durable hosted registered_tools must remain empty until the "
            "Phase-7 production invocation factory is wired")
    toggles = spec.get("toggles", {})
    if toggles.get("code_mode") is True:
        raise BuildSpecError(
            "durable hosted code_mode is unavailable until an explicit "
            "Phase-7 runtime-policy capability is supplied")
    if toggles.get("proactive_triggers") is True:
        raise BuildSpecError(
            "durable hosted proactive_triggers is unavailable until a "
            "platform-owned scheduler is supplied")
    return dict(spec)


_WORKSPACE_MEMORY_PATH = ("memory", "client-memory.jsonl")


def _workspace_memory_path(workspaces, ws_id: str) -> str:
    """The workspace's client-memory store, contained in the workspace root.

    Given to the build only (``AgentHost.prepare``/``rehydrate`` ``memory_path``), never
    written into the spec, so the confirmed content, its hash and its stored version are
    unchanged. A final file that is a link is refused like the client transcript."""
    # Anchored first: resolve_within joins a relative candidate onto the RESOLVED root,
    # so a relative store root ("./workspaces") would be counted twice (G7 re-run, R1).
    root_lexical = Path(workspaces.brain_transcript_path(ws_id)).absolute().parent.parent
    lexical = root_lexical.joinpath(*_WORKSPACE_MEMORY_PATH)
    try:
        root = resolve_within(workspaces.root, root_lexical)
        contained = resolve_within(root, lexical)
    except Exception as exc:  # noqa: BLE001 - any escape is a refusal
        raise BuildSpecError(
            "the workspace memory store must stay inside the workspace") from exc
    if lexical.is_symlink() or contained != root.joinpath(*_WORKSPACE_MEMORY_PATH):
        raise BuildSpecError(
            "the workspace memory store must be a regular file inside the "
            "workspace, not a link")
    return str(contained)


def _workspace_bound_spec(
    workspaces, ws_id: str, spec: dict, *, hosted: bool,
    public: bool = False, kernel_budget_ceiling=None,
) -> dict:
    """Bind hosted persistence to the engine-owned client transcript.

    ``identity=None`` returns the local/exported spec unchanged, preserving
    the P3 compatibility invariant.  Hosted public input is checked against
    the tenant schema; stored input is checked against the stricter set of
    fields the engine itself can persist.
    """
    if not hosted:
        return dict(spec)
    bounded = (_hosted_public_spec(spec, kernel_budget_ceiling=kernel_budget_ceiling) if public
               else _hosted_durable_spec(spec, kernel_budget_ceiling=kernel_budget_ceiling))
    store_path = bounded.get("store_path")
    # Anchored first, as in _workspace_memory_path: a relative store root would
    # otherwise be joined onto the resolved root a second time.
    brain_transcript = Path(workspaces.brain_transcript_path(ws_id)).absolute()
    workspace_root_lexical = brain_transcript.parent.parent
    expected_lexical = brain_transcript.with_name("client.jsonl")
    candidate = expected_lexical if store_path is None else Path(store_path)
    try:
            # Canonicalize the configured store root so a legitimate root-level
        # mount/junction remains usable. Account/workspace and transcript
        # symlink escapes are still resolved and refused inside that trust
        # boundary; the canonical final filename itself may never be a link.
        workspace_root = resolve_within(
            workspaces.root, workspace_root_lexical)
        expected = workspace_root / "transcripts" / "client.jsonl"
        if expected_lexical.is_symlink():
            raise BuildSpecError(
                "hosted client transcript must not be a symbolic link")
        contained = resolve_within(workspace_root, candidate)
    except Exception as exc:
        if isinstance(exc, BuildSpecError):
            raise
        raise BuildSpecError(
            "store_path must stay inside the owning workspace; use a relative "
            "path such as 'transcripts/client.jsonl'") from exc
    if contained != expected:
        raise BuildSpecError(
            "hosted store_path must be exactly "
            "'transcripts/client.jsonl'; workspace machine truth, brain "
            "history, and arbitrary files are not transcript stores")
    # Relative paths must be replaced with the resolved absolute path before
    # build(), otherwise JsonlTranscriptStore would reopen them from the
    # process working directory rather than the tenant boundary checked here.
    return {**bounded, "store_path": str(contained)}


def _compile_workspace_proposal(ws, ws_id: str, content: str, *, hosted: bool,
                                kernel_budget_ceiling=None) -> tuple[dict, dict]:
    """The confirmation and connector share the same proposal precautions."""
    try:
        proposed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise BuildSpecError("proposed BuildSpec must be valid JSON; fix design/proposed-spec.json and retry") from exc
    prepared = _workspace_bound_spec(ws, ws_id, proposed, hosted=hosted, public=hosted,
                                     kernel_budget_ceiling=kernel_budget_ceiling)
    resolved = _workspace_bound_spec(ws, ws_id, resolve(prepared), hosted=hosted,
                                    kernel_budget_ceiling=kernel_budget_ceiling)
    from brain.buildspec import not_built_cards
    not_built = not_built_cards(resolved)
    if not_built:
        raise BuildSpecError(
            f"card(s) {', '.join(not_built)} are declared but not built in this engine; "
            "a design may use only built cards — remove them and propose the design again")
    from brain.ext.research import unknown_recommendations
    checked, unknown = unknown_recommendations(resolved, platform_dir=ws.root / ".platform")
    if unknown:
        raise BuildSpecError(
            f"the design cites research recommendation id(s) {', '.join(unknown)} that snapshot "
            f"{checked} does not carry; remove them or cite ids the research shows, then propose the design again")
    return proposed, resolved


def _empty_usage() -> dict:
    return {
        "cost_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0,
        "cache_read_tokens": 0, "turns": 0, "cache_write_tokens": 0,
    }
