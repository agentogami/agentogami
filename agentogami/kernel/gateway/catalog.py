"""Dynamic model & capability catalog (WP1 F1; docs/REFERENCE-PARAMETERS.md "Model capability catalog").

Ported from hermes-agent@0a374d167 agent/models_dev.py (ModelInfo, PROVIDER_TO_MODELS_DEV, ETag conditional
refresh, 5-minute failure backoff, corrupt-cache quarantine, and `allow_network=False` hot-path invariant), with
changes:
- Bundled offline snapshot (`catalog_data/models_dev_snapshot.json`, MIT-licensed models.dev schema) plus curated
  overrides (`catalog_data/overrides.json`) ship inside the wheel so air-gapped installs and offline pytest runs
  make zero network calls.
- All runtime discovery (`discover_ollama`, `discover_openrouter`, `discover_openai_compat`) and opt-in ETag refresh
  (`refresh_models_dev`) use async `httpx.AsyncClient(follow_redirects=False)` so the event loop never blocks.
- Logical model slugs (`ollama:qwen3-14b`) map deterministically to exact wire IDs (`qwen3:14b`), so the
  spec's model-name grammar is unchanged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import httpx

from agentogami.kernel.gateway.provider_types import THINKING_LEVELS, ThinkingLevel

__all__ = [
    "CATALOG_REFRESH_TTL_S",
    "CATALOG_RETRY_DELAY_S",
    "DEFAULT_CUSTOM_WINDOW",
    "MIN_DESIGNER_WINDOW",
    "MODELS_DEV_URL",
    "OLLAMA_MIN_WINDOW",
    "ModelCapabilities",
    "ModelCatalogEntry",
    "ReasoningCapability",
    "clear_runtime_discovered",
    "discover_ollama",
    "discover_openai_compat",
    "discover_openrouter",
    "discovered_models",
    "list_catalog",
    "logical_model_slug",
    "refresh_models_dev",
    "register_runtime_entries",
    "resolve_model",
]

logger = logging.getLogger(__name__)

# Ported from hermes-agent@0a374d167 agent/models_dev.py:MODELS_DEV_URL and _MODELS_DEV_RETRY_DELAY, with TTL set to
# 86,400 s (daily ETag conditional refresh; docs/REFERENCE-PARAMETERS.md "Model capability catalog").
MODELS_DEV_URL = "https://models.dev/api.json"
CATALOG_REFRESH_TTL_S = 86_400
CATALOG_RETRY_DELAY_S = 300
OLLAMA_MIN_WINDOW = 16_384
MIN_DESIGNER_WINDOW = 32_768
DEFAULT_CUSTOM_WINDOW = 128_000
DISCOVERY_TIMEOUT_S = 10.0

ModelKind = Literal["llm", "embedding", "rerank"]
CatalogWire = Literal["anthropic", "openai", "gemini", "rerank"]

# Ported from hermes-agent@0a374d167 agent/models_dev.py:PROVIDER_TO_MODELS_DEV (L110-131), trimmed to our providers.
PROVIDER_TO_MODELS_DEV: Mapping[str, str] = {
    "anthropic": "anthropic",
    "managed": "anthropic",
    "openai": "openai",
    "google": "google",
    "gemini": "google",
    "openrouter": "openrouter",
    "cohere": "cohere",
    "jina": "jina",
    "ollama": "ollama",
    "local": "ollama",
    "vllm": "vllm",
    "infinity": "infinity",
    "bedrock": "anthropic",
    "foundry": "anthropic",
}

_PROVIDER_WIRE: Mapping[str, CatalogWire] = {
    "anthropic": "anthropic",
    "managed": "anthropic",
    "bedrock": "anthropic",
    "foundry": "anthropic",
    "google": "gemini",
    "gemini": "gemini",
    "cohere": "rerank",
    "jina": "rerank",
}

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._/-]+")


@dataclass(frozen=True)
class ReasoningCapability:
    efforts: tuple[ThinkingLevel, ...]
    default_effort: ThinkingLevel = "low"
    mandatory: bool = False


@dataclass(frozen=True)
class ModelCapabilities:
    temperature: bool = True
    reasoning: ReasoningCapability | None = None
    tools: bool = True
    vision: bool = False
    structured_output: bool = True
    prompt_caching: bool = False
    num_ctx: bool = False


@dataclass(frozen=True)
class ModelCatalogEntry:
    id: str
    wire_model_id: str
    display_name: str
    provider: str
    kind: ModelKind
    wire: CatalogWire
    context_window: int | None = None
    max_output_tokens: int | None = None
    dimensions: int | None = None
    matryoshka_dims: tuple[int, ...] | None = None
    input_usd_per_mtok: float | None = None
    output_usd_per_mtok: float | None = None
    cache_read_usd_per_mtok: float | None = None
    cache_write_usd_per_mtok: float | None = None
    per_1k_searches_usd: float | None = None
    capabilities: ModelCapabilities = ModelCapabilities()
    verified_for_designer: bool = False
    custom: bool = False


_LOCK = threading.Lock()
_BUNDLED_RAW: dict[str, Any] | None = None
_OVERRIDES_RAW: dict[str, Any] | None = None
_DISK_CACHE_RAW: dict[str, Any] | None = None
_DISK_CACHE_LOADED_AT: float = 0.0
_RETRY_AFTER_TS: float = 0.0
_RUNTIME_DISCOVERED: dict[str, dict[str, ModelCatalogEntry]] = {}
_CATALOG_UPDATED_AT: float = 0.0


def logical_model_slug(wire_model_id: str) -> str:
    """Convert an arbitrary wire model ID (such as `qwen3:14b` or `nomic-embed-text:latest`) into a deterministic
    deploy-safe logical slug matching `deploy._Name` (`^[A-Za-z0-9][A-Za-z0-9._/-]*$`)."""
    raw = wire_model_id.strip()
    if not raw:
        raise ValueError("model id cannot be empty")
    slug = raw.replace(":", "-")
    slug = _SAFE_SLUG_RE.sub("-", slug).strip("-")
    if not slug or not slug[0].isalnum():
        slug = f"m-{slug}" if slug else "model"
    return slug[:200]


def _load_packaged_json(filename: str) -> dict[str, Any]:
    text = resources.files("agentogami.kernel.gateway.catalog_data").joinpath(filename).read_text(encoding="utf-8")
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else {}


def _bundled_snapshot() -> dict[str, Any]:
    global _BUNDLED_RAW
    if _BUNDLED_RAW is None:
        _BUNDLED_RAW = _load_packaged_json("models_dev_snapshot.json")
    return _BUNDLED_RAW


def _overrides() -> dict[str, Any]:
    global _OVERRIDES_RAW
    if _OVERRIDES_RAW is None:
        _OVERRIDES_RAW = _load_packaged_json("overrides.json")
    return _OVERRIDES_RAW


def _cache_dir() -> Path | None:
    raw = (os.environ.get("AGENTOGAMI_CACHE_DIR") or "").strip()
    return Path(raw) if raw else None


def _quarantine_corrupt_cache(path: Path) -> None:
    # Ported from hermes-agent@0a374d167 agent/models_dev.py (corrupt/empty disk cache quarantine: never serve {}).
    try:
        quarantined = path.with_suffix(f".corrupt.{int(time.time())}")
        path.replace(quarantined)
    except OSError:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_disk_cache() -> dict[str, Any] | None:
    cache_root = _cache_dir()
    if cache_root is None:
        return None
    cache_file = cache_root / "models_dev.json"
    if not cache_file.is_file():
        return None
    try:
        parsed = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("empty catalog")
        return parsed
    except (OSError, ValueError, TypeError):
        logger.warning("quarantining unreadable models.dev cache at %s", cache_file)
        _quarantine_corrupt_cache(cache_file)
        (cache_root / "models_dev.etag").unlink(missing_ok=True)
        return None


def _raw_registry() -> dict[str, Any]:
    """Pure in-memory/local-file registry loader (`allow_network=False`). Never performs network I/O."""
    global _DISK_CACHE_RAW, _DISK_CACHE_LOADED_AT
    base = dict(_bundled_snapshot())
    with _LOCK:
        if _DISK_CACHE_RAW is None and _DISK_CACHE_LOADED_AT == 0.0:
            _DISK_CACHE_RAW = _read_disk_cache()
            _DISK_CACHE_LOADED_AT = time.time()
        cached = _DISK_CACHE_RAW
    if isinstance(cached, dict):
        for prov_id, prov_data in cached.items():
            if not isinstance(prov_data, dict):
                continue
            if prov_id not in base or not isinstance(base.get(prov_id), dict):
                base[prov_id] = prov_data
            else:
                merged_models = dict(base[prov_id].get("models") or {})
                if isinstance(prov_data.get("models"), dict):
                    merged_models.update(prov_data["models"])
                base[prov_id] = {**base[prov_id], **prov_data, "models": merged_models}
    return base


async def refresh_models_dev(
    *,
    http_client: httpx.AsyncClient | None = None,
    url: str = MODELS_DEV_URL,
    force: bool = False,
) -> bool:
    """Opt-in ETag conditional GET refresh of `models.dev/api.json`. Disabled automatically when
    `AGENTOGAMI_OFFLINE=1` or under pytest unless an explicit `http_client` transport is supplied."""
    global _DISK_CACHE_RAW, _DISK_CACHE_LOADED_AT, _RETRY_AFTER_TS, _CATALOG_UPDATED_AT
    if os.environ.get("AGENTOGAMI_OFFLINE") == "1":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ and http_client is None:
        return False
    now = time.time()
    with _LOCK:
        if not force and _RETRY_AFTER_TS > now:
            return False
        if not force and _DISK_CACHE_LOADED_AT and (now - _DISK_CACHE_LOADED_AT) < CATALOG_REFRESH_TTL_S and _DISK_CACHE_RAW:
            return True

    cache_root = _cache_dir()
    etag_path = (cache_root / "models_dev.etag") if cache_root else None
    cache_path = (cache_root / "models_dev.json") if cache_root else None
    headers: dict[str, str] = {}
    if etag_path and etag_path.is_file() and ((cache_path and cache_path.is_file()) or _DISK_CACHE_RAW):
        etag_val = etag_path.read_text(encoding="utf-8").strip()
        if etag_val:
            headers["If-None-Match"] = etag_val

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT_S, follow_redirects=False)
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code == 304:
            with _LOCK:
                _DISK_CACHE_LOADED_AT = now
                _CATALOG_UPDATED_AT = now
            return True
        if resp.status_code != 200:
            with _LOCK:
                _RETRY_AFTER_TS = now + CATALOG_RETRY_DELAY_S
            return False
        data = resp.json()
        if not isinstance(data, dict) or not data:
            with _LOCK:
                _RETRY_AFTER_TS = now + CATALOG_RETRY_DELAY_S
            return False
        if cache_root and cache_path:
            cache_root.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(cache_path)
            new_etag = (resp.headers.get("ETag") or "").strip()
            if new_etag and etag_path:
                etag_path.write_text(new_etag, encoding="utf-8")
        with _LOCK:
            _DISK_CACHE_RAW = data
            _DISK_CACHE_LOADED_AT = now
            _RETRY_AFTER_TS = 0.0
            _CATALOG_UPDATED_AT = now
        return True
    except (httpx.HTTPError, ValueError, OSError):
        with _LOCK:
            _RETRY_AFTER_TS = now + CATALOG_RETRY_DELAY_S
        return False
    finally:
        if owns_client:
            await client.aclose()


def _infer_kind(model_id: str, raw: Mapping[str, Any]) -> ModelKind:
    explicit = raw.get("kind")
    if explicit in ("llm", "embedding", "rerank"):
        return explicit  # type: ignore[return-value]
    lowered = model_id.lower()
    if "rerank" in lowered:
        return "rerank"
    if "embed" in lowered or "bge-m3" in lowered or "bge-large" in lowered:
        return "embedding"
    return "llm"


def _infer_wire(provider: str, kind: ModelKind) -> CatalogWire:
    if kind == "rerank":
        return "rerank"
    return _PROVIDER_WIRE.get(provider, "openai")


def _parse_reasoning(raw_reasoning: Any, *, default_mandatory: bool = False) -> ReasoningCapability | None:
    if raw_reasoning is None or raw_reasoning is False:
        return None
    if isinstance(raw_reasoning, Mapping):
        raw_efforts = raw_reasoning.get("efforts")
        efforts = tuple(
            lvl for lvl in (raw_efforts if isinstance(raw_efforts, (list, tuple)) else THINKING_LEVELS)
            if lvl in THINKING_LEVELS
        )
        mandatory = bool(raw_reasoning.get("mandatory", default_mandatory))
        if mandatory:
            efforts = tuple(lvl for lvl in efforts if lvl != "off")
        if not efforts:
            return None
        default_eff = raw_reasoning.get("default_effort", "medium" if mandatory else "low")
        if default_eff not in efforts and default_eff != "off":
            default_eff = efforts[0]
        return ReasoningCapability(efforts=efforts, default_effort=default_eff, mandatory=mandatory)  # type: ignore[arg-type]
    if raw_reasoning is True:
        efforts = ("low", "medium", "high") if default_mandatory else THINKING_LEVELS
        return ReasoningCapability(efforts=efforts, default_effort="medium" if default_mandatory else "low", mandatory=default_mandatory)
    return None


def _build_entry(provider: str, wire_model_id: str, raw: Mapping[str, Any], *, custom: bool = False) -> ModelCatalogEntry:
    slug = logical_model_slug(wire_model_id)
    full_id = f"{provider}:{slug}"
    kind = _infer_kind(wire_model_id, raw)
    wire = _infer_wire(provider, kind)
    limits = raw.get("limit") if isinstance(raw.get("limit"), Mapping) else {}
    costs = raw.get("cost") if isinstance(raw.get("cost"), Mapping) else {}
    modalities = raw.get("modalities") if isinstance(raw.get("modalities"), Mapping) else {}
    in_mods = modalities.get("input") if isinstance(modalities.get("input"), list) else []

    window = raw.get("context_window", limits.get("context"))
    context_window = int(window) if isinstance(window, int) and window > 0 else None
    max_out = raw.get("max_output_tokens", limits.get("output"))
    max_output = int(max_out) if isinstance(max_out, int) and max_out > 0 else None

    dims = raw.get("dimensions")
    dimensions = int(dims) if isinstance(dims, int) and dims > 0 else None
    raw_mat = raw.get("matryoshka_dims")
    matryoshka = tuple(int(d) for d in raw_mat if isinstance(d, int)) if isinstance(raw_mat, (list, tuple)) else None

    def _price(key: str, alt: str | None = None) -> float | None:
        val = costs.get(key) if key in costs else (raw.get(alt) if alt else None)
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    is_ollama = provider in ("ollama", "local")
    tools = bool(raw.get("tool_call", True)) if kind == "llm" else False
    vision = bool(raw.get("attachment") or ("image" in in_mods)) if kind == "llm" else False
    temp_ok = bool(raw.get("temperature", True)) if kind == "llm" else False
    struct_ok = bool(raw.get("structured_output", True)) if kind == "llm" else False
    caching = bool(raw.get("prompt_caching", wire == "anthropic" or costs.get("cache_read") is not None)) if kind == "llm" else False
    reasoning = _parse_reasoning(raw.get("reasoning")) if kind == "llm" else None

    # Apply curated Agentogami overrides (exact `provider:slug` or `provider:wire_model_id` or `*:wire_model_id`).
    ovr_map = _overrides()
    canonical = PROVIDER_TO_MODELS_DEV.get(provider, provider)
    ovr = (ovr_map.get(full_id) or ovr_map.get(f"{provider}:{wire_model_id}")
           or ovr_map.get(f"{canonical}:{wire_model_id}"))
    if ovr is None and provider == "managed":
        ovr = ovr_map.get(f"anthropic:{wire_model_id}") or ovr_map.get(f"openai:{wire_model_id}") or ovr_map.get(f"google:{wire_model_id}")
    if isinstance(ovr, Mapping):
        if "kind" in ovr and ovr["kind"] in ("llm", "embedding", "rerank"):
            kind = ovr["kind"]
            wire = _infer_wire(provider, kind)
        if isinstance(ovr.get("context_window"), int):
            context_window = ovr["context_window"]
        if isinstance(ovr.get("max_output_tokens"), int):
            max_output = ovr["max_output_tokens"]
        if isinstance(ovr.get("dimensions"), int):
            dimensions = ovr["dimensions"]
        if isinstance(ovr.get("matryoshka_dims"), list):
            matryoshka = tuple(int(d) for d in ovr["matryoshka_dims"] if isinstance(d, int))
        if isinstance(ovr.get("temperature"), bool):
            temp_ok = ovr["temperature"]
        if isinstance(ovr.get("prompt_caching"), bool):
            caching = ovr["prompt_caching"]
        if "reasoning" in ovr:
            reasoning = _parse_reasoning(ovr["reasoning"])

    caps = ModelCapabilities(
        temperature=temp_ok,
        reasoning=reasoning,
        tools=tools,
        vision=vision,
        structured_output=struct_ok,
        prompt_caching=caching,
        num_ctx=is_ollama and kind == "llm",
    )
    verified_designer = kind == "llm" and tools and (context_window is None or context_window >= MIN_DESIGNER_WINDOW)

    return ModelCatalogEntry(
        id=full_id,
        wire_model_id=wire_model_id,
        display_name=str(raw.get("name") or wire_model_id),
        provider=provider,
        kind=kind,
        wire=wire,
        context_window=context_window,
        max_output_tokens=max_output,
        dimensions=dimensions,
        matryoshka_dims=matryoshka,
        input_usd_per_mtok=_price("input", "input_usd_per_mtok"),
        output_usd_per_mtok=_price("output", "output_usd_per_mtok"),
        cache_read_usd_per_mtok=_price("cache_read", "cache_read_usd_per_mtok"),
        cache_write_usd_per_mtok=_price("cache_write", "cache_write_usd_per_mtok"),
        per_1k_searches_usd=_price("per_1k_searches", "per_1k_searches_usd"),
        capabilities=caps,
        verified_for_designer=verified_designer,
        custom=custom,
    )


def register_runtime_entries(provider: str, entries: list[ModelCatalogEntry]) -> None:
    """Store live-discovered entries (Ollama, OpenRouter, vLLM) in memory."""
    global _CATALOG_UPDATED_AT
    with _LOCK:
        bucket = _RUNTIME_DISCOVERED.setdefault(provider, {})
        for entry in entries:
            bucket[entry.wire_model_id] = entry
            bucket[logical_model_slug(entry.wire_model_id)] = entry
        _CATALOG_UPDATED_AT = time.time()


def discovered_models(provider: str) -> list[ModelCatalogEntry]:
    """What live discovery found on `provider` in this process, each model once."""
    with _LOCK:
        found = (_RUNTIME_DISCOVERED.get(provider) or {}).values()
        return sorted({entry.id: entry for entry in found}.values(), key=lambda entry: (entry.kind, entry.display_name.lower()))


def clear_runtime_discovered(provider: str | None = None) -> None:
    with _LOCK:
        if provider is None:
            _RUNTIME_DISCOVERED.clear()
        else:
            _RUNTIME_DISCOVERED.pop(provider, None)


def list_catalog(
    *,
    providers: tuple[str, ...] | None = None,
    kind: ModelKind | None = None,
) -> list[ModelCatalogEntry]:
    """Pure in-memory (`allow_network=False`) catalog listing across bundled snapshot, disk cache, and runtime discovery."""
    reg = _raw_registry()
    target_providers = providers or tuple(dict.fromkeys([*reg.keys(), *_RUNTIME_DISCOVERED.keys()]))
    out: dict[str, ModelCatalogEntry] = {}

    for prov in target_providers:
        mdev_key = PROVIDER_TO_MODELS_DEV.get(prov, prov)
        prov_block = reg.get(mdev_key) if isinstance(reg.get(mdev_key), Mapping) else {}
        models_map = prov_block.get("models") if isinstance(prov_block.get("models"), Mapping) else {}
        for wire_id, raw_model in models_map.items():
            if not isinstance(raw_model, Mapping):
                continue
            entry = _build_entry(prov, str(wire_id), raw_model)
            if kind is None or entry.kind == kind:
                out[entry.id] = entry

        with _LOCK:
            discovered = list((_RUNTIME_DISCOVERED.get(prov) or {}).values())
        for entry in discovered:
            if kind is None or entry.kind == kind:
                out[entry.id] = entry

    return sorted(out.values(), key=lambda item: (item.provider, item.kind, item.display_name.lower()))


def resolve_model(
    provider: str,
    model_id: str,
    *,
    custom_window: int | None = None,
    custom_max_output: int | None = None,
) -> ModelCatalogEntry:
    """Resolve `(provider, model_id)` purely in-memory (`allow_network=False`). Unknown custom IDs return a safe
    conservative `ModelCatalogEntry(custom=True)` escape hatch without network calls."""
    prov = provider.strip()
    clean_model = model_id.strip()
    if ":" in clean_model and clean_model.split(":", 1)[0] == prov:
        clean_model = clean_model.split(":", 1)[1]

    with _LOCK:
        runtime_bucket = _RUNTIME_DISCOVERED.get(prov) or {}
        if clean_model in runtime_bucket:
            return runtime_bucket[clean_model]

    reg = _raw_registry()
    mdev_key = PROVIDER_TO_MODELS_DEV.get(prov, prov)
    prov_block = reg.get(mdev_key) if isinstance(reg.get(mdev_key), Mapping) else {}
    models_map = prov_block.get("models") if isinstance(prov_block.get("models"), Mapping) else {}
    if clean_model in models_map and isinstance(models_map[clean_model], Mapping):
        return _build_entry(prov, clean_model, models_map[clean_model])

    slug_target = logical_model_slug(clean_model)
    for wire_id, raw_model in models_map.items():
        if logical_model_slug(str(wire_id)) == slug_target and isinstance(raw_model, Mapping):
            return _build_entry(prov, str(wire_id), raw_model)

    # Custom Model ID escape hatch (Day-0 release support).
    fallback_raw: dict[str, Any] = {
        "name": clean_model,
        "tool_call": True,
        "temperature": True,
        "structured_output": True,
        "reasoning": {"efforts": ["off", "low", "medium", "high"], "default_effort": "off", "mandatory": False},
        "limit": {
            "context": custom_window or (OLLAMA_MIN_WINDOW if prov in ("ollama", "local") else DEFAULT_CUSTOM_WINDOW),
            "output": custom_max_output or 8192,
        },
    }
    return _build_entry(prov, clean_model, fallback_raw, custom=True)


def _ollama_root(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    return re.sub(r"/v1$", "", cleaned)


async def discover_ollama(
    base_url: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    provider_id: str = "ollama",
) -> list[ModelCatalogEntry]:
    """Query Ollama `/api/tags` and `/api/show` to discover installed `:tag` models, context windows, and tool/thinking
    capabilities, clamping default window to at least `OLLAMA_MIN_WINDOW` when supported."""
    root = _ollama_root(base_url)
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT_S, follow_redirects=False)
    discovered: list[ModelCatalogEntry] = []
    try:
        tags_resp = await client.get(f"{root}/api/tags")
        if tags_resp.status_code != 200:
            return []
        payload = tags_resp.json()
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return []

        for item in models[:50]:
            if not isinstance(item, Mapping):
                continue
            wire_name = str(item.get("name") or item.get("model") or "").strip()
            if not wire_name:
                continue
            show_data: dict[str, Any] = {}
            try:
                show_resp = await client.post(f"{root}/api/show", json={"model": wire_name})
                if show_resp.status_code == 200 and isinstance(show_resp.json(), dict):
                    show_data = show_resp.json()
            except (httpx.HTTPError, ValueError):
                show_data = {}

            caps_list = show_data.get("capabilities") if isinstance(show_data.get("capabilities"), list) else []
            model_info = show_data.get("model_info") if isinstance(show_data.get("model_info"), Mapping) else {}
            detected_ctx = None
            detected_dim = None
            for k, v in model_info.items():
                if isinstance(v, int) and v > 0:
                    if k.endswith(".context_length"):
                        detected_ctx = v
                    elif k.endswith(".embedding_length"):
                        detected_dim = v

            is_embed = "embedding" in caps_list or "embed" in wire_name.lower()
            has_tools = ("tools" in caps_list) if caps_list else (not is_embed)
            has_thinking = ("thinking" in caps_list) or any(fam in wire_name.lower() for fam in ("qwen3", "deepseek-r1", "qwq"))
            has_vision = ("vision" in caps_list)

            ctx = detected_ctx or (8192 if is_embed else OLLAMA_MIN_WINDOW)
            if not is_embed and detected_ctx and detected_ctx >= OLLAMA_MIN_WINDOW:
                ctx = max(OLLAMA_MIN_WINDOW, min(detected_ctx, 65536))

            raw_entry: dict[str, Any] = {
                "name": f"{wire_name} (Ollama)",
                "kind": "embedding" if is_embed else "llm",
                "tool_call": has_tools,
                "attachment": has_vision,
                "temperature": not is_embed,
                "reasoning": has_thinking and not is_embed,
                "dimensions": detected_dim if is_embed and detected_dim in (768, 1024, 1536) else (768 if is_embed else None),
                "limit": {"context": ctx, "output": 1 if is_embed else 8192},
                "cost": {"input": 0.0, "output": 0.0},
            }
            entry = _build_entry(provider_id, wire_name, raw_entry)
            if not has_tools and entry.kind == "llm":
                entry = replace(entry, verified_for_designer=False)
            discovered.append(entry)

        if discovered:
            register_runtime_entries(provider_id, discovered)
        return discovered
    finally:
        if owns_client:
            await client.aclose()


async def discover_openrouter(
    base_url: str = "https://openrouter.ai/api/v1",
    *,
    api_key: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[ModelCatalogEntry]:
    """Discover live OpenRouter models from `GET {base_url}/models`."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT_S, follow_redirects=False)
    discovered: list[ModelCatalogEntry] = []
    try:
        resp = await client.get(f"{base_url.rstrip('/')}/models", headers=headers)
        if resp.status_code != 200:
            return []
        body = resp.json()
        rows = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(rows, list):
            return []
        for row in rows[:200]:
            if not isinstance(row, Mapping) or not row.get("id"):
                continue
            wire_id = str(row["id"]).strip()
            params = set(row.get("supported_parameters") or []) if isinstance(row.get("supported_parameters"), list) else set()
            arch = row.get("architecture") if isinstance(row.get("architecture"), Mapping) else {}
            in_mods = arch.get("input_modalities") if isinstance(arch.get("input_modalities"), list) else []
            pricing = row.get("pricing") if isinstance(row.get("pricing"), Mapping) else {}

            def _per_mtok(field: str) -> float | None:
                raw_val = pricing.get(field)
                try:
                    return round(float(raw_val) * 1_000_000, 4) if raw_val is not None else None
                except (TypeError, ValueError):
                    return None

            ctx = row.get("context_length")
            top_prov = row.get("top_provider") if isinstance(row.get("top_provider"), Mapping) else {}
            max_out = top_prov.get("max_completion_tokens")
            raw_entry: dict[str, Any] = {
                "name": str(row.get("name") or wire_id),
                "tool_call": ("tools" in params) if params else True,
                "temperature": ("temperature" in params) if params else True,
                "reasoning": ("reasoning" in params or "include_reasoning" in params),
                "structured_output": ("structured_outputs" in params or "response_format" in params),
                "modalities": {"input": in_mods},
                "limit": {
                    "context": int(ctx) if isinstance(ctx, int) and ctx > 0 else DEFAULT_CUSTOM_WINDOW,
                    "output": int(max_out) if isinstance(max_out, int) and max_out > 0 else 8192,
                },
                "cost": {
                    "input": _per_mtok("prompt"),
                    "output": _per_mtok("completion"),
                },
            }
            discovered.append(_build_entry("openrouter", wire_id, raw_entry))
        if discovered:
            register_runtime_entries("openrouter", discovered)
        return discovered
    finally:
        if owns_client:
            await client.aclose()


async def discover_openai_compat(
    provider_id: str,
    base_url: str,
    *,
    api_key: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[ModelCatalogEntry]:
    """Discover models from a vLLM / Infinity / OpenAI-compatible `GET {base_url}/models` endpoint."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT_S, follow_redirects=False)
    discovered: list[ModelCatalogEntry] = []
    try:
        resp = await client.get(f"{base_url.rstrip('/')}/models", headers=headers)
        if resp.status_code != 200:
            return []
        body = resp.json()
        rows = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(rows, list):
            return []
        for row in rows[:100]:
            if not isinstance(row, Mapping) or not row.get("id"):
                continue
            wire_id = str(row["id"]).strip()
            ctx = row.get("max_model_len") or row.get("context_length") or DEFAULT_CUSTOM_WINDOW
            discovered.append(_build_entry(provider_id, wire_id, {
                "name": f"{wire_id} ({provider_id})",
                "limit": {"context": int(ctx) if isinstance(ctx, int) and ctx > 0 else DEFAULT_CUSTOM_WINDOW, "output": 8192},
                "cost": {"input": 0.0, "output": 0.0},
            }))
        if discovered:
            register_runtime_entries(provider_id, discovered)
        return discovered
    finally:
        if owns_client:
            await client.aclose()
