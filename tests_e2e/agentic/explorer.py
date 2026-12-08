"""tests_e2e.agentic.explorer — Ring 4: an AI agent drives the real UI.

E2E-TEST-SYSTEM §3 Ring 4 (opt-in, budget-capped). The "human-like tester" the
founder asked for: a model looks at the live Studio through a real browser, and
on each step chooses the next action (click / type / done) toward a goal, while
we tail the backend + frontend logs and capture every browser error. It emits a
findings REPORT (steps, screenshots, errors, the model's own observations) and
gates ONLY on hard invariants (no pageerror, no 5xx / Traceback in a log).

Deliberately lean (founder cost/isolation rules): Playwright-Python in a project
.venv drives the browser; the model is the `anthropic` SDK on the
gateway's Anthropic wire (EXPLORER_MODEL, default claude-sonnet-4-6 — the
gateway serves Claude models only there; LEGACY_ANTHROPIC_API_KEY), called straight
through the `anthropic` SDK (no agentogami legacy import since 05.74) behind its
own small bounded retry — no browser-use / langchain tree. Budget is capped
hard in USD from the three prices below.

LIVE GATE: the explorer's own driver model is a live, paid call (and --live adds the brain's). Nothing here
makes a model call, reads .env or starts a process unless AGENTOGAMI_E2E_LIVE=1 is set (Ring 4 is live and opt-in,
tests_e2e/pytest.ini); without it `run` exits 2 with a message first, and `Model()` refuses to be built.

Backend defaults to the OFFLINE platform (05.22: the one host with a scripted model,
tests_e2e/serve_offline.py; deterministic UI, only the explorer's own tokens cost).
--live swaps in the real host (`python -m agentogami.hosts`) for a real-brain
interview (costs the brain's tokens too). It needs the flag as well as the gate.

Run (from repo root):
  .venv/Scripts/python tests_e2e/agentic/explorer.py --budget 1.0 --steps 14
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

# The owner's decision (2026-10-04, answer to the pass-4 checkpoint, 4b): Sonnet 5.5
# on the gateway's Anthropic wire. EXPLORER_MODEL overrides it.
DEFAULT_EXPLORER_MODEL = "claude-sonnet-4-6"
GATEWAY_BASE = "https://shop.example.com/api"      # the gateway's address; LEGACY_GATEWAY_BASE_URL overrides
MAX_TOKENS = 400                                # one JSON action per turn
CALL_TIMEOUT_S = 60.0                           # per attempt (the legacy loop's LLM_CALL_TIMEOUT_S)
WINDOW = 8                                      # the turns sent per call
MAX_ATTEMPTS = 3                                # one try and two retries, in all (legacy RETRY_MAX_ATTEMPTS)
BACKOFF_BASE_S, BACKOFF_FACTOR, BACKOFF_CAP_S = 2.0, 2.0, 30.0   # 2 s, 4 s ... capped (legacy errors.backoff_delay)
# USD per million tokens for DEFAULT_EXPLORER_MODEL, copied from the legacy price table
# (agentogami/llm.py:ANTHROPIC_PRICES_PER_MTOKEN at commit 9960dbc2). The gateway's input count excludes the cache.
PRICE_PER_MTOKEN = {"input": 0.40, "output": 2.00, "cache_read": 0.04}

GOAL = ("You are testing a web app that builds AI agents. Starting on the home "
        "page, create a NEW agent by describing a need in your own words, answer "
        "the designer's questions briefly, tell it to design the agent, and "
        "confirm/build it. Behave like a non-technical small-business owner. "
        "Call done when an agent has been built or you are truly stuck.")


# --------------------------------------------------------------------------- #
# tiny stdlib helpers (no deps beyond playwright, which the .venv has)
# --------------------------------------------------------------------------- #

LIVE_REFUSAL = ("Ring 4 makes live, paid model calls (the explorer's driver model" 
                "; --live adds the brain's): set AGENTOGAMI_E2E_LIVE=1 to run it. Nothing was started.")


def live_allowed() -> bool:
    return os.environ.get("AGENTOGAMI_E2E_LIVE") == "1"


def load_env() -> None:
    p = REPO / ".env"
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_http(url: str, timeout_s: float = 40.0) -> None:
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    raise TimeoutError(f"{url} not up")


def _gateway_key() -> str | None:
    """LEGACY_ANTHROPIC_API_KEY, else the old name LEGACY_VENDOR_API_KEY (pass 4)."""
    return os.environ.get("LEGACY_ANTHROPIC_API_KEY") or os.environ.get("LEGACY_VENDOR_API_KEY")


def live_host(shots: Path, port: int, token: str) -> tuple[list[str], dict[str, str]]:
    """The real host (`python -m agentogami.hosts`, 02.40) for the brain client, for --live: a copy of clients/brain
    whose deploy file serves one bearer token (the explorer's, random per run). The operator supplies the migrated
    database (AGENTOGAMI_DATABASE_URL) and the pinned task-sandbox file (AGENTOGAMI_TASK_SANDBOX_CONFIG) the brain's
    profile requires, as for any host start; the model key is the gateway key the explorer already uses."""
    import shutil
    import yaml
    from agentogami.adapters.secrets import variable_for
    from agentogami.contracts import SecretRef
    missing = [name for name in ("AGENTOGAMI_DATABASE_URL", "AGENTOGAMI_TASK_SANDBOX_CONFIG") if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"--live starts the real host: set {' and '.join(missing)} (see hosts/__main__.py)")
    client = shots / "live-client"
    shutil.rmtree(client, ignore_errors=True)
    shutil.copytree(REPO / "clients" / "brain", client, ignore=shutil.ignore_patterns("__pycache__"))
    deploy_path = client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"] = {"tokens": [{"token": {"secret": "tokens/explorer"}, "account": "ring4", "user": "explorer",
                                      "scopes": ["tools.read", "workspace.propose", "workspace.build", "tasks.read",
                                                 "tasks.write", "tools.execute", "workspace.notes",
                                                 "credentials.write"], "roles": ["client"]}]}
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    env = {**os.environ, "AGENTOGAMI_CLIENT_ID": "ring4-live", "AGENTOGAMI_CLIENT_ROOT": str(client),
           "AGENTOGAMI_ENV": "dev", "AGENTOGAMI_PORT": str(port), "AGENTOGAMI_ARTIFACTS_DIR": str(shots / "blobs"),
           "WORKSPACES_DIR": str(shots / "ws"),
           "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY": _gateway_key() or "",
           "AGENTOGAMI_SECRET_POSTGRES_DSN": os.environ["AGENTOGAMI_DATABASE_URL"],
           variable_for(SecretRef(secret="tokens/explorer")): token}
    return [sys.executable, "-m", "agentogami.hosts"], env


def window(transcript: list[dict]) -> list[dict]:
    """The turns one call sees: the system prompt and the goal ride every call,
    then the latest turns, WINDOW in all."""
    if len(transcript) <= WINDOW:
        return list(transcript)
    return transcript[:2] + transcript[-(WINDOW - 2):]


def failure_class(exc: BaseException) -> tuple[str, bool]:
    """(label, transient) of a failed call. The label is the class only, never the text, which may echo the request.
    Transient: a 429, a 5xx, no answer at all (timeout or connection)."""
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) else getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        if status == 429:
            return "rate_limit", True
        if status >= 500:
            return "server_error", True
        return {401: "auth", 403: "auth", 402: "billing"}.get(status, "bad_request"), False
    names = {c.__name__ for c in type(exc).__mro__}
    if isinstance(exc, (TimeoutError, ConnectionError)) or names & {"APITimeoutError", "APIConnectionError"}:
        return "timeout", True
    return "unknown", False


def retry_after_s(exc: BaseException) -> float | None:
    """The provider's Retry-After header, in seconds, when it sent one."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return max(0.0, min(float(headers.get("retry-after")), BACKOFF_CAP_S))
    except (TypeError, ValueError):
        return None


class Model:
    """The explorer model: the `anthropic` SDK on the gateway's Anthropic wire (built with max_retries=0), each call
    under this class's own bounded retry. Spend comes from PRICE_PER_MTOKEN."""

    def __init__(self) -> None:
        if not live_allowed():
            raise RuntimeError(LIVE_REFUSAL)
        import anthropic  # noqa: PLC0415 — lazy: a gated, live-only dependency

        self.key = _gateway_key()
        self.model = os.environ.get("EXPLORER_MODEL") or DEFAULT_EXPLORER_MODEL
        raw_base = os.environ.get("LEGACY_GATEWAY_BASE_URL")
        base_url = f"{raw_base.rstrip('/')}/anthropic" if raw_base else "https://api.anthropic.com"
        self.client = anthropic.AsyncAnthropic(api_key=self.key, base_url=base_url,
                                               max_retries=0, timeout=CALL_TIMEOUT_S)
        self.spent_usd = 0.0
        # One loop on its own thread: the async client keeps its pool on one
        # loop, and Playwright's sync API owns this thread's.
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True,
                                        name="ring4-explorer-model")
        self._thread.start()

    def act(self, messages: list[dict]) -> dict:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        # an empty reply is left out: the wire refuses an empty text block
        turns = [{"role": m["role"], "content": [{"type": "text", "text": m["content"]}]}
                 for m in messages if m["role"] in ("user", "assistant") and m["content"]]
        while turns and turns[0]["role"] != "user":     # a window may start mid-exchange
            turns.pop(0)

        async def attempt():
            return await asyncio.wait_for(
                self.client.messages.create(model=self.model, max_tokens=MAX_TOKENS, system=system, messages=turns),
                timeout=CALL_TIMEOUT_S)

        async def with_retry():
            for n in range(1, MAX_ATTEMPTS + 1):
                try:
                    return await attempt()
                except Exception as exc:  # noqa: BLE001 — classified below
                    label, transient = failure_class(exc)
                    if not transient or n == MAX_ATTEMPTS:
                        raise RuntimeError(label) from None    # the class only: never the text
                    wait = retry_after_s(exc)
                    await asyncio.sleep(BACKOFF_BASE_S * BACKOFF_FACTOR ** (n - 1) if wait is None else wait)

        try:
            reply = asyncio.run_coroutine_threadsafe(with_retry(), self._loop).result()
        except Exception as exc:  # noqa: BLE001 — the class only
            return {"content": json.dumps({"thought": f"model call failed ({exc}); waiting", "action": "wait"})}
        usage = reply.usage
        self.spent_usd += (usage.input_tokens * PRICE_PER_MTOKEN["input"]
                           + usage.output_tokens * PRICE_PER_MTOKEN["output"]
                           + (getattr(usage, "cache_read_input_tokens", 0) or 0) * PRICE_PER_MTOKEN["cache_read"]) / 1e6
        return {"content": "".join(b.text for b in reply.content if getattr(b, "type", "") == "text")}

    def close(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

def snapshot_elements(page) -> list[dict]:
    """Compact list of visible interactive elements the model can address by i."""
    return page.evaluate(
        """() => {
          const sel = 'a,button,input,textarea,[role=button],[role=link]';
          const out = [];
          document.querySelectorAll(sel).forEach((el) => {
            const r = el.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) return;
            const name = (el.getAttribute('aria-label') || el.innerText ||
                          el.value || el.placeholder || '').trim().slice(0, 80);
            out.push({ i: out.length, tag: el.tagName.toLowerCase(),
                       type: el.getAttribute('type') || '', name });
          });
          return out;
        }"""
    )


def run(budget: float, steps: int, live: bool, headed: bool) -> int:
    if not live_allowed():
        # before .env is read, a process started or a socket opened: every run pays for the driver model
        print(LIVE_REFUSAL)
        return 2
    load_env()
    if not _gateway_key():
        print("set LEGACY_ANTHROPIC_API_KEY (the explorer model) in .env")
        return 2

    from playwright.sync_api import sync_playwright

    out_dir = REPO / "docs" / "reviews" / "e2e-findings"
    shots = REPO / "tests_e2e" / "artifacts" / "ring4"
    shots.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    be_port, ui_port = free_port(), free_port()         # its own ports: a run never meets another's server
    be_log = shots / "backend.log"
    procs = []
    model = None
    try:
        # backend: the one host. Offline (default) it is serve_offline.py, a scripted model and the test Postgres
        # (AGENTOGAMI_TEST_DATABASE_URL); --live it is the real host and the real brain.
        if live:
            import secrets as _secrets
            token = "akt-ring4-" + _secrets.token_hex(24)
            be_cmd, be_env = live_host(shots, be_port, token)
        else:
            if not os.environ.get("AGENTOGAMI_TEST_DATABASE_URL"):
                print("the offline host needs AGENTOGAMI_TEST_DATABASE_URL (a Postgres database whose name ends in _test)")
                return 2
            sys.path.insert(0, str(REPO / "tests_e2e"))
            from serve_offline import OWNER_TOKEN as token
            be_cmd = [sys.executable, str(REPO / "tests_e2e" / "serve_offline.py")]
            be_env = {**os.environ, "PORT": str(be_port), "WORKSPACES_DIR": str(shots / "ws")}
        with open(be_log, "w", encoding="utf-8") as bl:
            procs.append(subprocess.Popen(be_cmd, env=be_env, cwd=str(REPO),
                                          stdout=bl, stderr=subprocess.STDOUT))
        wait_http(f"http://127.0.0.1:{be_port}/api/healthz", timeout_s=90)
        # ui: the vite dev server, its /api proxy pointed at that host
        procs.append(subprocess.Popen(
            ["npm", "run", "dev", "--", "--port", str(ui_port), "--strictPort"], cwd=str(REPO / "ui"),
            env={**os.environ, "AGENTOGAMI_API_URL": f"http://127.0.0.1:{be_port}"},
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, shell=(os.name == "nt"),
            start_new_session=(os.name != "nt")))       # npm's child, vite, ends with the group
        wait_http(f"http://localhost:{ui_port}/")

        model = Model()
        errors: list[str] = []
        transcript: list[dict] = []
        report_steps: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not headed)
            page = browser.new_page()
            page.add_init_script(f"localStorage.setItem('agentogami_token', {json.dumps(token)})")
            page.on("pageerror", lambda e: errors.append(f"[pageerror] {e.message}"))
            # Python Playwright: ConsoleMessage.type / .text are PROPERTIES
            page.on("console", lambda m: errors.append(f"[console.error] {m.text}")
                    if m.type == "error" else None)
            page.goto(f"http://localhost:{ui_port}/")
            page.wait_for_timeout(1200)

            sys_msg = {"role": "system", "content":
                       "You drive a web browser to accomplish a goal. Each turn "
                       "you get the visible interactive elements as a numbered "
                       "list. Reply with ONE json object and nothing else: "
                       '{"thought": "...", "action": "click|type|wait|done", '
                       '"index": <int for click/type>, "text": "<for type>"}. '
                       "After a 'type' the app usually needs an Enter — send a "
                       'separate {"action":"type","index":<same>,"text":"\\n"} '
                       "or the field auto-submits on Enter. Keep going until an "
                       "agent is built, then action done."}
            transcript.append(sys_msg)
            transcript.append({"role": "user", "content": f"GOAL: {GOAL}"})

            for step in range(1, steps + 1):
                if model.spent_usd >= budget:
                    report_steps.append(f"**stopped: budget ${budget} reached "
                                        f"(${model.spent_usd:.3f})**")
                    break
                els = snapshot_elements(page)
                shot = shots / f"step{step:02d}.png"
                page.screenshot(path=str(shot))
                listing = "\n".join(
                    f'{e["i"]}: <{e["tag"]}{("/"+e["type"]) if e["type"] else ""}> '
                    f'{e["name"]!r}' for e in els)
                transcript.append({"role": "user", "content":
                                   f"URL: {page.url}\nElements:\n{listing}\n"
                                   f"(errors so far: {len(errors)})"})
                msg = model.act(window(transcript))
                raw = msg.get("content", "").strip()
                transcript.append({"role": "assistant", "content": raw})
                try:
                    act = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
                except Exception:  # noqa: BLE001
                    act = {"action": "wait"}
                report_steps.append(
                    f"**step {step}** ({page.url.split(ui_port.__str__())[-1]}): "
                    f"`{act.get('action')}` idx={act.get('index')} "
                    f"{act.get('text','')!r} — {act.get('thought','')[:90]}")
                a = act.get("action")
                try:
                    if a == "done":
                        report_steps.append("_model called done._")
                        break
                    if a == "click":
                        page.query_selector_all(
                            "a,button,input,textarea,[role=button],[role=link]"
                        )[act["index"]].click(timeout=5000)
                    elif a == "type":
                        el = page.query_selector_all(
                            "a,button,input,textarea,[role=button],[role=link]"
                        )[act["index"]]
                        if act.get("text") == "\n":
                            el.press("Enter")
                        else:
                            el.fill(act.get("text", ""))
                    page.wait_for_timeout(2500)
                except Exception as exc:  # noqa: BLE001
                    report_steps.append(f"  ! action failed: {exc}")
                    page.wait_for_timeout(500)

            browser.close()

        # backend log scan (§2.3)
        be_text = be_log.read_text(encoding="utf-8", errors="replace")
        log_fail = [m for m in ("Traceback (most recent call last)", '" 500',
                                "UnicodeEncodeError") if m in be_text]

        # ask the model for a findings summary (cheap, one call)
        summary = ""
        if model.spent_usd < budget:
            s = model.act([
                {"role": "system", "content": "You just finished testing the "
                 "app. In <=8 bullet points, report UX friction, confusing/"
                 "dishonest copy, dead ends, and whether you achieved the goal."},
                {"role": "user", "content":
                 "Steps:\n" + "\n".join(report_steps) +
                 f"\nBrowser errors: {errors}\nBackend log issues: {log_fail}"}])
            summary = s.get("content", "")

        ts = time.strftime("%Y%m%d-%H%M%S")
        report = out_dir / f"{ts}.md"
        hard_fail = bool(errors) or bool(log_fail)
        report.write_text(
            f"# Ring 4 — agentic UI exploration ({ts})\n\n"
            f"- backend: {'LIVE brain' if live else 'offline scripted model'}\n"
            f"- model: {model.model} · spent: ${model.spent_usd:.3f} / ${budget}\n"
            f"- browser errors: {len(errors)} · backend log issues: {log_fail}\n"
            f"- **verdict: {'FAIL (errors present)' if hard_fail else 'PASS'}**\n\n"
            f"## Findings (model)\n{summary}\n\n"
            f"## Steps\n" + "\n".join(f"{i+1}. {s}" for i, s in enumerate(report_steps))
            + f"\n\n## Browser errors\n" + ("\n".join(errors) or "_none_")
            + f"\n\n## Backend log issues\n{log_fail or '_none_'}\n"
            f"\nScreenshots: `{shots}`\n", encoding="utf-8")
        print(f"\nRING-4 {'FAIL' if hard_fail else 'PASS'} — report: {report}")
        print(f"spent ${model.spent_usd:.3f}, {len(errors)} browser errors, "
              f"log issues {log_fail}")
        return 1 if hard_fail else 0
    finally:
        if model is not None:
            model.close()
        for p in procs:
            if os.name != "nt" and p.args[0] == "npm":
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            p.terminate()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=float, default=1.0, help="hard USD cap")
    ap.add_argument("--steps", type=int, default=14)
    ap.add_argument("--live", action="store_true", help="the real brain (costs more)")
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args()
    sys.exit(run(a.budget, a.steps, a.live, a.headed))
