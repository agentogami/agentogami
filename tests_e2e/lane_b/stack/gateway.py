"""Lane B offline model gateway: scripted by DIRECTIVES the test types into its own message, stateless, no model, no key.

Why directives: the brain and the delivered agent are driven through the real UI, and the next model reply must depend
on what the test just typed, with arguments the test knows (a workspace id, a spec hash). So the reply is read from the
last HUMAN message of the request, the way a person's words steer a model:

    [[tool NAME {json args}]]   call this tool (several: called one per model request, in order)
    [[par NAME {json args}]]    call this tool in ONE model turn together with the other `par` calls (parallel tool calls)
    [[lead TEXT]]               text said before the first tool call of the turn
    [[say TEXT]]                the final text, after the last tool result (default: "Done. NAME returned: <result head>")
    [[long N]]                  the final text is N characters of numbered lines (very long output)
    [[chunk N]]                 characters per streamed delta (default 6)
    [[slow SECONDS]]            pause between deltas (default 0.05)
    [[ttft SECONDS]]            pause before the first byte
    [[hold NAME]]               stream two deltas, then wait until POST /__e2e/release {"name": NAME}   (max 300 s)
    [[wait NAME]]               answer nothing until POST /__e2e/release {"name": NAME}, then read the script again (so a script
                                registered while the run waits is the one that answers)
    [[cut]]                     stream three deltas, then drop the connection
    [[error STATUS]]            answer this HTTP status instead of a reply
    [[usage IN OUT]]            tokens the reply reports (default: an estimate from the request size)

A request with no directive is answered from the optional rules file (`E2E_RULES`, the ladder's rule shape: `if.user_has`,
`if.tool_result_has`, `say` | `tool` | `judge`), then with `Offline reply to: <what you said>`. The 04.98 judge request
(`<untrusted-evaluation>`) is answered like the ladder's gateway: a pass only for an answer that equals the expected one.

It also simulates the provider's prompt cache so the host's cache log lines are meaningful: the part of this request that is
byte-identical to the previous request of the same conversation (tools, then system, then each message) is reported as a
cache read, the rest as a cache write. `GET /__e2e/requests` returns what the gateway saw: tool names in order, how much of
the previous prefix survived (`prefix_common` of `prefix_len`), and the cache numbers.

Admin (no auth; the port is bound to 127.0.0.1 and holds nothing but this log):
    GET  /__e2e/requests[?since=N]  ({total, entries[N:]})      POST /__e2e/reset
    POST /__e2e/mode {"down": true, "status": 503, "latency_s": 0, "drop": false}   (every model call fails / is slow)
    POST /__e2e/release {"name": "x"}   GET  /__e2e/health   GET /__e2e/body?n=<request number> (the raw request)
    POST /__e2e/script {"when": "words", "plan": "[[tool ...]] [[say ...]]"}   a script for a natural message (or {"clear": true}); or
         {"when": "words", "steps": [{"tool": "x", "args": {...}}], "par": [...], "say": "text", "lead": "text", "opts": {"slow": 0.1}}
Embeddings (`/embeddings`) are a deterministic bag-of-words vector, so a scripted retrieval ranks the passage that shares words.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

DIRECTIVE = re.compile(r"\[\[(\w+)(?:[ \t]+(.*?))?\]\]", re.S)
JUDGE_BLOCK = re.compile(r"<untrusted-evaluation>\s*(.*?)\s*</untrusted-evaluation>", re.S)
RULES: dict = {"rules": [], "default": None}
if os.environ.get("E2E_RULES") and os.path.isfile(os.environ["E2E_RULES"]):
    with open(os.environ["E2E_RULES"], encoding="utf-8") as handle:
        RULES = json.load(handle)

LOG: list[dict] = []
BODIES: dict[int, bytes] = {}      # the last 400 raw request bodies by request number (GET /__e2e/body?n=): evidence for the tail and the tool list (ten crowd runs plus the task runs of their tasks need more than a dozen)
SCRIPTS: list[dict] = []           # POST /__e2e/script {"when": "words the person types", "plan": "[[tool ...]] [[say ...]]"}
MODE: dict[str, Any] = {"down": False, "status": 503, "latency_s": 0.0, "drop": False}
RELEASES: dict[str, asyncio.Event] = {}
LAST_PREFIX: dict[str, list[tuple[str, int]]] = {}
COUNTER = {"n": 0}


def _tokens(value: Any) -> int:
    return max(1, len(json.dumps(value, ensure_ascii=False, sort_keys=True)) // 4)


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or () if isinstance(b, dict) and b.get("type") == "text")


def human_message(messages: list) -> tuple[int, str]:
    """The last user message that is not a tool result: the person's words."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            continue
        return index, _text_of(content)
    return -1, ""


def tool_result_text(messages: list) -> str:
    if not messages or messages[-1].get("role") != "user" or not isinstance(messages[-1].get("content"), list):
        return ""
    parts = []
    for block in messages[-1]["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            inner = block.get("content")
            parts.append(inner if isinstance(inner, str) else _text_of(inner))
    return "\n".join(parts)


def tools_called_since(messages: list, index: int) -> int:
    count = 0
    for message in messages[index + 1:]:
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            count += sum(1 for b in message["content"] if isinstance(b, dict) and b.get("type") == "tool_use")
    return count


def parse(text: str) -> dict:
    plan: dict[str, Any] = {"tools": [], "par": [], "opts": {}}
    for name, argument in DIRECTIVE.findall(text):
        argument = (argument or "").strip()
        if name in ("tool", "par"):
            tool, _, raw = argument.partition(" ")
            target = plan["tools"] if name == "tool" else plan["par"]
            try:
                target.append((tool, json.loads(raw) if raw.strip() else {}))
            except ValueError:
                target.append((tool, {"__bad_json__": raw[:200]}))
        else:
            plan["opts"][name] = argument
    return plan


def floats(value: Any) -> Any:
    """JSON from a JavaScript test cannot write 900.0: a number the platform types as seconds (a key ending in `_s`) is sent as a float,
    so a tool's arguments are canonically equal to what the host re-reads from its own typed request."""
    if isinstance(value, dict):
        return {k: (float(v) if k.endswith("_s") and isinstance(v, int) and not isinstance(v, bool) else floats(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [floats(v) for v in value]
    return value


def plan_for(human: str) -> dict:
    """The plan for a human message: a registered script (structured or directive text), then the directives typed in the message."""
    script = next((s for s in SCRIPTS if s["when"] and s["when"] in human), None)
    plan = parse(((script or {}).get("plan") or "") + " " + human)
    if script:
        for key, target in (("steps", "tools"), ("par", "par")):
            for item in script.get(key) or ():
                plan[target].append((item["tool"], floats(item.get("args", {}))))
        if script.get("say") is not None:
            plan["opts"]["say"] = script["say"]
        if script.get("lead") is not None:
            plan["opts"]["lead"] = script["lead"]
        for k, v in (script.get("opts") or {}).items():
            plan["opts"][k] = str(v)
    return plan


def rule_reply(human: str, result: str, judged: dict | None, delivered: bool = False) -> dict | None:
    for rule in RULES.get("rules", []):
        cond = rule.get("if", {})
        if "user_has" in cond and (cond["user_has"] not in human or judged is not None):
            continue
        if "tool_result_has" in cond and cond["tool_result_has"] not in result:
            continue
        if "judge" in cond and (judged is not None) is not cond["judge"]:
            continue
        usage = {k: rule[k] for k in ("input_tokens", "output_tokens") if k in rule}
        if "tool" in rule:
            return {"tool": (rule["tool"]["name"], rule["tool"].get("args", {})), "usage": usage}
        if "judge" in rule and "say" not in rule:
            answer = str((judged or {}).get("answer") or "")
            expected = (judged or {}).get("expected") or {}
            verdict = "passed" if rule["judge"] == "pass" else rule["judge"]
            if "answer" in expected and answer.strip().casefold() != str(expected["answer"]).strip().casefold():
                verdict = "failed"
            # S1 (bakery run 2): the platform criteria follow an expected answer, which is criterion 1
            criteria = [None] * (("answer" in expected) + len(expected.get("criteria") or ())) or [None]
            return {"text": json.dumps({"criteria": [{"result": verdict, "reason": f'The answer says "{answer}"'} for _ in criteria]}), "usage": usage}
        return {"text": rule["say"], "usage": usage}
    if RULES.get("default") and delivered:     # the rules' default is the delivered cafe agent's; the brain (64 tools) keeps "Offline reply to:"
        return {"text": RULES["default"]}
    return None


def long_text(n: int) -> str:
    out, i = [], 0
    while sum(len(x) + 1 for x in out) < n:
        i += 1
        out.append(f"Line {i}: the quick brown fox jumps over the lazy dog, again and again, to make a very long answer.")
    return "\n".join(out)[:n]


def embed(text: str, dimensions: int = 1536) -> list[float]:
    vector = [0.0] * dimensions
    for word in re.findall(r"\w+", text.lower()):
        vector[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % dimensions] += 1.0
    norm = sum(v * v for v in vector) ** 0.5 or 1.0
    return [v / norm for v in vector]


def sse(name: str, payload: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def pieces(text: str, size: int) -> list[str]:
    size = max(1, size)
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


TAIL_STARTS = ("## Workspace records", "## Design phases", "[System:")


def stable(value: Any) -> Any:
    """What the provider's cache sees as the same prefix: the kernel's volatile tail (layer 7: records, phases, the note on tools a mode cannot use) is appended to the LAST user message and moves on every request, and the cache
    marker moves to the newest block, so both are left out of the comparison."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [stable(v) for v in value if not (isinstance(v, dict) and v.get("type") == "text"
                                                  and str(v.get("text", "")).startswith(TAIL_STARTS))]
    return value


def cache_numbers(body: dict, tools: list, system: Any, messages: list) -> tuple[dict, dict]:
    messages = stable(messages)
    system = stable(system)
    entries = [(_sha(tools), _tokens(tools)), (_sha(system), _tokens(system))] + [(_sha(m), _tokens(m)) for m in messages]
    key = _sha([system, messages[:1]])
    previous = LAST_PREFIX.get(key)
    common = 0
    if previous:
        for (a, _), (b, _) in zip(previous, entries):
            if a != b:
                break
            common += 1
    LAST_PREFIX[key] = entries
    read = sum(t for _, t in entries[:common]) if previous else 0
    write = sum(t for _, t in entries[common:])
    info = {"conversation": key, "prefix_len": len(previous or []), "prefix_common": common if previous else None,
            "first_changed": (common if previous and common < len(previous) else None), "entries": len(entries)}
    return {"cache_read_input_tokens": read, "cache_creation_input_tokens": write}, info


async def wait_release(name: str) -> None:
    event = RELEASES.setdefault(name, asyncio.Event())
    try:
        await asyncio.wait_for(event.wait(), timeout=300)
    except asyncio.TimeoutError:
        pass


async def messages_route(request: Request) -> Response:
    raw = await request.body()
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": "bad json"}}, status_code=400)
    COUNTER["n"] += 1
    number = COUNTER["n"]
    BODIES[number] = raw
    BODIES.pop(number - 400, None)
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    system = body.get("system")
    index, human = human_message(messages)
    result = tool_result_text(messages)
    # a registered script (POST /__e2e/script) speaks for the person's own natural words: the screenshots then show a real
    # conversation, not directives. The first script whose `when` is inside the human message is used; directives typed in
    # the message itself still apply.
    plan = plan_for(human)
    opts = plan["opts"]
    if "wait" in opts:
        # hold the whole answer until the test releases it, then read the script AGAIN: it may have been filled in meanwhile
        await wait_release(opts["wait"])
        plan = plan_for(human)
        opts = plan["opts"]
    judged_match = JUDGE_BLOCK.search(human)
    judged = None
    if judged_match:
        try:
            judged = json.loads(judged_match.group(1))
        except ValueError:
            judged = {}
    entry = {"n": number, "ts": time.time(), "path": request.url.path, "model": body.get("model"), "stream": bool(body.get("stream")),
             "tools": [t.get("name") for t in tools], "tools_sha": _sha(tools), "system_sha": _sha(system),
             "system_head": _text_of(system)[:160] if system else "", "n_messages": len(messages), "human": human[:300],
             "has_tool_result": bool(result), "kind": None, "tool": None}
    cache, info = cache_numbers(body, tools, system, messages)
    entry.update(info)
    entry["cache"] = cache
    LOG.append(entry)

    if MODE["latency_s"]:
        await asyncio.sleep(float(MODE["latency_s"]))
    if MODE["down"]:
        entry["kind"] = "down"
        if MODE["drop"]:
            raise ConnectionError("gateway is down (dropped)")
        return JSONResponse({"type": "error", "error": {"type": "api_error", "message": "gateway down for the test"}},
                            status_code=int(MODE["status"]))
    if "error" in opts:
        status = int(opts["error"] or 500)
        entry["kind"] = f"error{status}"
        return JSONResponse({"type": "error", "error": {"type": "api_error", "message": "scripted failure"}}, status_code=status)

    reply: dict[str, Any]
    done = tools_called_since(messages, index)
    if plan["par"] and done == 0:
        reply = {"calls": plan["par"], "lead": opts.get("lead", "")}
    elif plan["tools"] and done - len(plan["par"]) < len(plan["tools"]) and not (plan["par"] and done == 0):
        name, args = plan["tools"][done - len(plan["par"])]
        reply = {"calls": [(name, args)], "lead": opts.get("lead", "") if done == 0 else ""}
    elif plan["tools"] or plan["par"] or opts.get("say") is not None or "long" in opts:
        if "long" in opts:
            text = long_text(int(opts["long"] or 4000))
        elif "say" in opts:
            text = opts["say"]
        else:
            text = f"Done. {(plan['tools'] or plan['par'])[-1][0]} returned: {result[:400]}"
        reply = {"text": text}
    else:
        ruled = rule_reply(human, result, judged, delivered=len(tools) < 12)
        if ruled and "tool" in ruled:
            ruled = {"calls": [ruled["tool"]], "usage": ruled.get("usage") or {}}
        reply = ruled or {"text": f"Offline reply to: {human[:160]}"}
    estimated_in = _tokens(messages) + _tokens(tools) + _tokens(system)
    in_tokens, out_tokens = estimated_in, 20
    if "usage" in opts:
        parts = opts["usage"].split()
        in_tokens, out_tokens = int(parts[0]), int(parts[1])
    elif reply.get("usage"):            # the rules file says what the provider reports (the ladder's budget case needs 100 000)
        in_tokens = int(reply["usage"].get("input_tokens", in_tokens))
        out_tokens = int(reply["usage"].get("output_tokens", out_tokens))
    # The provider counts cache reads and writes out of the prompt: input_tokens is only the uncached remainder.
    usage_in = {"input_tokens": max(1, in_tokens - cache["cache_read_input_tokens"] - cache["cache_creation_input_tokens"]), **cache}
    model = body.get("model", "model")
    chunk = int(opts.get("chunk", "6") or 6)
    delay = float(opts.get("slow", "0.05") or 0.05)
    ttft = float(opts.get("ttft", "0") or 0)
    hold = opts.get("hold")
    cut = "cut" in opts
    entry["kind"] = "tool" if "calls" in reply else "text"
    entry["tool"] = ",".join(c[0] for c in reply["calls"]) if "calls" in reply else None
    entry["tool_args"] = json.dumps(reply["calls"][0][1], ensure_ascii=False)[:300] if "calls" in reply else None

    if not body.get("stream"):
        blocks: list[dict] = []
        if "calls" in reply:
            if reply.get("lead"):
                blocks.append({"type": "text", "text": reply["lead"]})
            for k, (cname, cargs) in enumerate(reply["calls"]):
                blocks.append({"type": "tool_use", "id": f"toolu_e2eb_{number}_{k}", "name": cname, "input": cargs})
        else:
            blocks.append({"type": "text", "text": reply["text"]})
        return JSONResponse({"id": f"msg_e2eb_{number}", "type": "message", "role": "assistant", "model": model, "content": blocks,
                             "stop_reason": "tool_use" if "calls" in reply else "end_turn", "stop_sequence": None,
                             "usage": {**usage_in, "output_tokens": out_tokens}})

    async def stream():
        if ttft:
            await asyncio.sleep(ttft)
        yield sse("message_start", {"type": "message_start", "message": {
            "id": f"msg_e2eb_{number}", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {**usage_in, "output_tokens": 1}}})
        block = 0
        sent = 0

        async def text_block(text: str):
            nonlocal block, sent
            yield sse("content_block_start", {"type": "content_block_start", "index": block, "content_block": {"type": "text", "text": ""}})
            for piece in pieces(text, chunk):
                if sent:
                    await asyncio.sleep(delay)
                yield sse("content_block_delta", {"type": "content_block_delta", "index": block, "delta": {"type": "text_delta", "text": piece}})
                sent += 1
                if hold and sent == 2:
                    await wait_release(hold)
                if cut and sent == 3:
                    raise ConnectionError("scripted cut")
            yield sse("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1

        if "calls" in reply:
            if reply.get("lead"):
                async for event in text_block(reply["lead"]):
                    yield event
            for k, (name, args) in enumerate(reply["calls"]):
                yield sse("content_block_start", {"type": "content_block_start", "index": block, "content_block": {
                    "type": "tool_use", "id": f"toolu_e2eb_{number}_{k}", "name": name, "input": {}}})
                for piece in pieces(json.dumps(args, ensure_ascii=False), 40):
                    yield sse("content_block_delta", {"type": "content_block_delta", "index": block,
                                                      "delta": {"type": "input_json_delta", "partial_json": piece}})
                yield sse("content_block_stop", {"type": "content_block_stop", "index": block})
                block += 1
            stop = "tool_use"
        else:
            async for event in text_block(reply["text"]):
                yield event
            stop = "end_turn"
        yield sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                    "usage": {"output_tokens": out_tokens}})
        yield sse("message_stop", {"type": "message_stop"})

    return StreamingResponse(stream(), media_type="text/event-stream")


async def embeddings_route(request: Request) -> Response:
    data = json.loads(await request.body())
    texts = data["input"] if isinstance(data["input"], list) else [data["input"]]
    # A fixed-size model (bge-m3, 1,024) is asked for no size; it answers its own, as the real route does
    dimensions = int(data.get("dimensions") or (1024 if str(data.get("model", "")).endswith("bge-m3") else 1536))
    LOG.append({"n": -1, "ts": time.time(), "path": request.url.path, "kind": "embeddings", "count": len(texts)})
    return JSONResponse({"object": "list", "model": data.get("model", "embed"), "usage": {"prompt_tokens": 7, "total_tokens": 7},
                         "data": [{"object": "embedding", "index": n, "embedding": embed(str(t), dimensions)} for n, t in enumerate(texts)]})


async def requests_route(request: Request) -> Response:
    since = int(request.query_params.get("since", "0"))
    return JSONResponse({"total": len(LOG), "entries": LOG[since:since + 5000]})


async def body_route(request: Request) -> Response:
    number = int(request.query_params.get("n", "0")) or max(BODIES, default=0)
    raw = BODIES.get(number)
    if raw is None:
        return JSONResponse({"error": "no such request body kept"}, status_code=404)
    return Response(raw, media_type="application/json")


async def script_route(request: Request) -> Response:
    data = await request.json()
    if data.get("clear"):
        SCRIPTS.clear()
    if data.get("when"):
        entry = {"when": data["when"], "plan": data.get("plan", ""), "steps": data.get("steps"), "par": data.get("par"),
                 "say": data.get("say"), "lead": data.get("lead"), "opts": data.get("opts") or {}}
        for existing in SCRIPTS:
            if existing["when"] == data["when"]:
                existing.update(entry)
                break
        else:
            SCRIPTS.append(entry)
    return JSONResponse({"scripts": len(SCRIPTS)})


async def mode_route(request: Request) -> Response:
    MODE.update(await request.json())
    return JSONResponse(MODE)


async def release_route(request: Request) -> Response:
    name = (await request.json())["name"]
    RELEASES.setdefault(name, asyncio.Event()).set()
    return JSONResponse({"released": name})


async def reset_route(request: Request) -> Response:
    LOG.clear()
    LAST_PREFIX.clear()
    RELEASES.clear()
    SCRIPTS.clear()
    BODIES.clear()
    MODE.update({"down": False, "status": 503, "latency_s": 0.0, "drop": False})
    return JSONResponse({"ok": True})


async def health_route(request: Request) -> Response:
    return JSONResponse({"ok": True, "seen": len(LOG)})


async def other_route(request: Request) -> Response:
    if request.method == "GET":
        return JSONResponse({"ok": True})
    return JSONResponse({"error": {"message": "no such route on the lane B gateway", "path": request.url.path}}, status_code=404)


def build_app() -> Starlette:
    return Starlette(routes=[
        Route("/__e2e/requests", requests_route), Route("/__e2e/mode", mode_route, methods=["POST"]),
        Route("/__e2e/release", release_route, methods=["POST"]), Route("/__e2e/reset", reset_route, methods=["POST"]),
        Route("/__e2e/health", health_route), Route("/__e2e/body", body_route),
        Route("/__e2e/script", script_route, methods=["POST"]),
        Route("/{path:path}/embeddings", embeddings_route, methods=["POST"]),
        Route("/{path:path}/v1/messages", messages_route, methods=["POST"]),
        Route("/{path:path}", other_route, methods=["GET", "POST"]),
    ])


app = build_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000, log_level="warning")
