"""The ladder's scripted model gateway (05.39): one rules file, two places it runs.

A rung's agent must answer the same way while it is self-tested in the design session (an httpx transport in the test
process) and while it runs in the packaged Compose stack (this file, mounted into the stand-in gateway service of
`agentogami package --up`). Both read the same JSON rules, so a rung's expected answer is written once.

No model is called and no key is read: every reply comes from `rules`, in the wire's own shape through agentogami's own
test wire encoder (`agentogami.testing.census.models`). This file imports nothing but the standard library, httpx,
starlette/uvicorn (only to serve) and that encoder, because the container has exactly those.

Rules (first match wins):

    {"rules": [{"if": {"user_has": "text", "tool_result_has": "text", "judge": true, "path_has": "embeddings"},
                "say": "text"  |  "judge": "pass"  |  "tool": {"name": "x", "args": {}},
                "input_tokens": 100, "output_tokens": 20}],
     "default": "text"}

`user_has` looks only at the LAST user message (never the system prompt or earlier turns), `tool_result_has` at the tool
result that message carries, `judge` at the 04.98 judge request (`<untrusted-evaluation>`), whose `pass` verdict quotes the
answer it judged (a passing verdict that quotes nothing is read as cannot_tell). For an expected-answer case the judge
passes only an answer equal to the expected one, so a wrong answer fails its case instead of being waved through.
"""
from __future__ import annotations

import json
import os
import re
import sys

import httpx

from agentogami.testing.census.models import CensusTransport, Text, ToolCall

JUDGE_BLOCK = re.compile(r"<untrusted-evaluation>\s*(.*?)\s*</untrusted-evaluation>", re.S)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or ():
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts)


def _tool_result_of(content) -> str:
    parts = []
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "tool_result":
            inner = block.get("content")
            parts.append(inner if isinstance(inner, str) else _text_of(inner))
    return "\n".join(parts)


def read_request(body: bytes) -> dict:
    """The few facts of a request the rules look at (works on both wires)."""
    try:
        data = json.loads(body)
    except ValueError:
        return {"user": "", "tool_result": "", "judge": None}
    messages = data.get("messages") or []
    user = tool_result = ""
    for message in reversed(messages):
        role, content = message.get("role"), message.get("content")
        if role == "tool":                      # openai wire
            tool_result = tool_result or _text_of(content)
            continue
        if role == "user":
            tool_result = tool_result or _tool_result_of(content)
            user = _text_of(content)
            if user or not tool_result:
                break
        elif role == "assistant" and user:
            break
    found = JUDGE_BLOCK.search(user)
    judge = None
    if found:
        try:
            judge = json.loads(found.group(1))
        except ValueError:
            judge = {}
    return {"user": user, "tool_result": tool_result, "judge": judge}


def _matches(condition: dict, facts: dict, path: str) -> bool:
    if "user_has" in condition and (condition["user_has"] not in facts["user"] or facts["judge"] is not None):
        return False
    if "tool_result_has" in condition and condition["tool_result_has"] not in facts["tool_result"]:
        return False
    if "judge" in condition and (facts["judge"] is not None) is not condition["judge"]:
        return False
    if "path_has" in condition and condition["path_has"] not in path:
        return False
    return True


def reply_for(rules: dict, body: bytes, path: str = ""):
    """The scripted reply (`Text` or `ToolCall`) for one request."""
    facts = read_request(body)
    for rule in rules["rules"]:
        if not _matches(rule.get("if", {}), facts, path):
            continue
        usage = {key: rule[key] for key in ("input_tokens", "output_tokens") if key in rule}
        if "tool" in rule:
            return ToolCall(rule["tool"]["name"], rule["tool"].get("args", {}), **usage)
        if "judge" in rule:
            judged = facts["judge"] or {}
            answer = str(judged.get("answer") or "")
            expected = judged.get("expected") or {}
            verdict = "passed" if rule["judge"] == "pass" else rule["judge"]
            if "answer" in expected and answer.strip().casefold() != str(expected["answer"]).strip().casefold():
                verdict = "failed"          # a judge that passes everything proves nothing: an answer case needs its answer
            # S1 (bakery run 2): the platform criteria follow an expected answer, which is criterion 1
            criteria = [None] * (("answer" in expected) + len(expected.get("criteria") or ())) or [None]
            return Text(json.dumps({"criteria": [{"result": verdict, "reason": f'The answer says "{answer}"'}
                                                 for _ in criteria]}), **usage)
        return Text(rule["say"], **usage)
    return Text(rules["default"])


def embed_text(text: str, dimensions: int = 1536) -> list[float]:
    """A deterministic bag-of-words vector (hashed words, unit length): texts that share words are near each other, so a
    scripted retrieval ranks the passage that talks about the question first. No model; the same in every process."""
    import hashlib
    vector = [0.0] * dimensions
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vector[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % dimensions] += 1.0
    norm = sum(v * v for v in vector) ** 0.5 or 1.0
    return [v / norm for v in vector]


def embeddings_body(body: bytes) -> dict:
    """The openai-wire embeddings response for a request (`input` is a string or a list; `dimensions` is optional)."""
    data = json.loads(body)
    texts = data["input"] if isinstance(data["input"], list) else [data["input"]]
    # A fixed-size model (bge-m3, 1,024) is asked for no size; it answers its own, as the real route does
    dimensions = int(data.get("dimensions") or (1024 if str(data.get("model", "")).endswith("bge-m3") else 1536))
    return {"object": "list", "model": data.get("model", "embed"), "usage": {"prompt_tokens": 7, "total_tokens": 7},
            "data": [{"object": "embedding", "index": n, "embedding": embed_text(str(text), dimensions)}
                     for n, text in enumerate(texts)]}


class GatewayTransport(httpx.AsyncBaseTransport):
    """The in-process gateway: embeddings from `embed_text`, every other request from `rules` through the census wire."""

    def __init__(self, rules: dict, wire: str = "anthropic", count: int = 400):
        async def reply(sent):
            return reply_for(rules, sent.body, sent.url)
        self.census = CensusTransport(wire, [reply] * count)
        self.embedded: list[list[str]] = []

    @property
    def requests(self):
        return self.census.requests

    async def handle_async_request(self, request):
        if request.url.path.endswith("/embeddings"):
            body = await request.aread()
            payload = json.loads(body)
            self.embedded.append(payload["input"] if isinstance(payload["input"], list) else [payload["input"]])
            return httpx.Response(200, json=embeddings_body(body), request=request)
        return await self.census.handle_async_request(request)


def transport(rules: dict, wire: str = "anthropic", count: int = 400) -> GatewayTransport:
    """An httpx transport answering from `rules` (the design session's target agent and judge, and its embeddings)."""
    return GatewayTransport(rules, wire, count)


# ---- the Compose service ---------------------------------------------------------------------------------------------

RULES_FILE = os.environ.get("LADDER_RULES", "/smoke/rules.json")


def build_app(rules: dict):
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, StreamingResponse
    from starlette.routing import Route

    async def handle(request):
        if request.method == "GET":
            return JSONResponse({"ok": True})
        if request.url.path.endswith("/embeddings"):
            return JSONResponse(embeddings_body(await request.body()))
        wire = "openai" if "/openai" in request.url.path else "anthropic"
        body = await request.body()
        scripted = reply_for(rules, body, request.url.path)
        sent = CensusTransport(wire, [scripted])
        req = httpx.Request("POST", str(request.url), headers=dict(request.headers), content=body)
        resp = await sent.handle_async_request(req)
        if resp.headers.get("content-type", "").startswith("text/event-stream"):
            return StreamingResponse(resp.aiter_raw(), media_type="text/event-stream")
        return JSONResponse(resp.json())

    return Starlette(routes=[Route("/{path:path}", handle, methods=["GET", "POST"])])


if __name__ == "__main__":  # pragma: no cover - runs in the container
    import uvicorn

    with open(RULES_FILE, encoding="utf-8") as handle:
        uvicorn.run(build_app(json.load(handle)), host="0.0.0.0", port=9000, log_level="warning")
    sys.exit(0)
