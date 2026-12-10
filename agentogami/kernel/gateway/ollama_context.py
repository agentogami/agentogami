"""The context window an Ollama server gives a model, read from the server.

The engine cannot set it. Ollama's OpenAI-compatible chat endpoint (`/v1/chat/completions`, the one the gateway uses)
takes no context setting from a request: its own page says "The OpenAI API does not have a way of setting the context
size for a model" (https://docs.ollama.com/api/openai-compatibility, "Setting the local context size", read
2026-12-10), and its request type builds the chat options from `stop`, `max_tokens`, `temperature`, `seed`, the two
penalties and `top_p` only, so a request's `options.num_ctx` is dropped (`openai/openai.go:ChatCompletionRequest` and
`fromChatRequest`, v0.40.21). A model runs with the server's own context: `OLLAMA_CONTEXT_LENGTH` (since v0.5.13), the
app's slider, the model's Modelfile `PARAMETER num_ctx`, else a default from the machine's VRAM (4k under 24 GiB;
https://docs.ollama.com/context-length). A chat prompt longer than that is shortened without an error, the oldest
messages first (`server/prompt.go:chatPrompt`). So the gateway sends no `num_ctx`, and a deployment's `window` is a
declaration: what Ollama must be set up to give the model. This module reads what it gave, to compare with it.

Two reads, both on the server's native API, at the address without its `/v1`:

1. `GET /api/ps`: the models loaded now, each with the `context_length` it runs with (Ollama v0.10.0 and later). It is the
   one figure that says what the requests of the OpenAI endpoint got, and a model is listed only once it has been used.
2. `POST /api/show`: `serving_context_length`, which Ollama sets only when explicit configuration (the environment
   variable or the Modelfile) makes the figure known without loading the model; absent otherwise, and on a server before
   v0.40.21 (https://github.com/ollama/ollama/blob/v0.40.21/api/types.go).

A server that answers neither with a figure (an older one, a model not loaded under the default context, a proxy that
hides the native API) is `None`: not known, never a guess. Nothing here is read from a body's text: a status and a
JSON field's type decide.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import httpx

__all__ = ["ollama_context", "ollama_root"]


def ollama_root(base_url: str) -> str:
    """The server's address without the `/v1` of its OpenAI-compatible endpoint (its native API is under `/api`)."""
    return re.sub(r"/v1$", "", base_url.strip().rstrip("/"))


def _count(value: object) -> int | None:
    """A positive whole number the server reported (a bool is not one), else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


async def _json(client: httpx.AsyncClient, method: str, url: str, headers: Mapping[str, str], body: dict | None) -> object:
    try:
        answer = await client.request(method, url, headers=headers, json=body)
        return answer.json() if answer.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


async def ollama_context(base_url: str, model: str, client: httpx.AsyncClient, headers: Mapping[str, str] | None = None) -> int | None:
    """The tokens of context the server gives `model` (the name a request carries), or None when it does not say."""
    root, sent = ollama_root(base_url), dict(headers or {})
    loaded = await _json(client, "GET", f"{root}/api/ps", sent, None)
    names = {model, model if ":" in model else f"{model}:latest"}   # `ollama ps` lists an untagged name as `<name>:latest`
    rows = loaded.get("models") if isinstance(loaded, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and names & {row.get("name"), row.get("model")} and _count(row.get("context_length")):
            return row["context_length"]
    shown = await _json(client, "POST", f"{root}/api/show", sent, {"model": model})
    return _count(shown.get("serving_context_length")) if isinstance(shown, dict) else None
