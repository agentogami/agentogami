"""04.85 / connections-knowledge 4-6 / I14: one fixed, bounded render job.

Runs only in its pinned network-none image. Host policy arrives once on stdin;
content never receives that channel, the broker control socket or credentials.
NET-NEW caps follow the reviewed adoption packet: 30s wall / 15s navigation,
256 requests, 8MiB combined tunnel bytes and 1MiB UTF8 result, no truncation.
"""
import asyncio
import json
import sys
import time

from agentogami.adapters.renderer_policy import RenderPolicy, canonical_resource
from agentogami.adapters.renderer_proxy import BrokerSocksProxy
from agentogami.adapters.renderer_service import PlaywrightService

RESULT_LIMIT = 1024 * 1024


def parse_job(job):
    if type(job) is not dict or set(job) not in ({"url", "documents", "resources", "expires_at"},
            {"url", "documents", "resources", "expires_at", "public_resources"}):
        raise ValueError("invalid fixed renderer job")
    if type(job["documents"]) is not list or type(job["resources"]) is not list:
        raise ValueError("invalid renderer manifest")
    policy = RenderPolicy(tuple(job["documents"]), tuple(job["resources"]), job["expires_at"], job.get("public_resources", False))
    return policy.authorize(job["url"], document=True), policy


class RenderGuard:
    def __init__(self, policy):
        self.policy, self.count, self.failed = policy, 0, False

    def request(self, url, method, document, headers):
        self.count += 1
        if self.count > 256:
            raise ValueError("renderer request limit exceeded")
        if method not in {"GET", "HEAD"}:
            raise ValueError("renderer writes are unsupported")
        self.policy.authorize(url, document=document)
        # Chromium ignores route.continue_ overrides of Cookie. A cookie-bearing
        # request must be refused before send, never labelled sanitized.
        if any(key.lower() == "cookie" and value for key, value in headers.items()):
            raise ValueError("renderer cookies are unsupported")
        return {key: value for key, value in headers.items()
            if key.lower() not in {"authorization", "cookie", "proxy-authorization"}}


class HostGrants:
    """Private stdin/stdout protocol; the page cannot grant broker scope."""
    def __init__(self, reader, *, emit=None):
        self.reader, self.sequence, self._lock = reader, 0, asyncio.Lock()
        self.emit = emit or (lambda message: print(json.dumps(message), flush=True))

    async def authorize(self, url, method, document):
        async with self._lock:
            self.sequence += 1
            if self.sequence > 256:
                raise ValueError("renderer grant limit exceeded")
            self.emit({"authorize": url, "method": method, "document": document, "sequence": self.sequence})
            reply = await asyncio.wait_for(self.reader.readline(), 2)
            if len(reply) > 256 or json.loads(reply) != {"authorized": self.sequence}:
                raise ValueError("renderer host grant differs")


async def render_page(url, policy, *, _open_broker=None, _grants=None):
    """Private transport injection supports controlled local browser fixtures only."""
    url = policy.authorize(url, document=True)
    guard = RenderGuard(policy)
    proxy = BrokerSocksProxy(policy, **({} if _open_broker is None else {"open_broker": _open_broker}))
    service = await PlaywrightService.create()
    try:
        async with proxy:
            await service.start_browser()
            context = await service.new_context(proxy={"server": f"socks5://127.0.0.1:{proxy.port}"},
                service_workers="block", accept_downloads=False, user_agent="agentogami-crawler")

            async def route_request(route):
                request = route.request
                try:
                    headers = guard.request(request.url, request.method, request.is_navigation_request(),
                        await request.all_headers())
                    if _grants is not None:
                        await _grants.authorize(request.url, request.method, request.is_navigation_request())
                        proxy.approved(request.url)
                    elif policy.public_resources:
                        raise ValueError("public rendering requires host acknowledgement")
                except Exception:
                    guard.failed = True
                    await route.abort("blockedbyclient")
                    return
                await route.continue_(headers=headers)

            async def refuse_websocket(socket):
                guard.failed = True
                await socket.close()

            await context.route("**/*", route_request)
            await context.route_web_socket("**/*", refuse_websocket)
            # Register every route before page creation, including popup requests.
            page = await context.new_page()

            async def refuse_popup(popup):
                if popup != page:
                    guard.failed = True
                    await popup.close()
            context.on("page", refuse_popup)
            response = await page.goto(url, wait_until="networkidle", timeout=15000)
            if response is None or response.status != 200:
                raise ValueError("selected renderer page is unavailable")
            final = policy.authorize(page.url, document=True)
            html = await page.content()
            if guard.failed or proxy.failed:
                raise ValueError("renderer request was refused")
            result = {"url": final, "html": html}
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > RESULT_LIMIT:
                raise ValueError("renderer result byte limit exceeded")
            return result
    finally:
        await service.stop()


async def main():
    reader = asyncio.StreamReader(limit=131072)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    try:
        line = await asyncio.wait_for(reader.readline(), 5)
        if len(line) > 131072:
            raise ValueError("renderer input limit exceeded")
        url, policy = parse_job(json.loads(line))
        seconds = min(30, policy.expires_at-time.time())
        result = await asyncio.wait_for(render_page(url, policy, _grants=HostGrants(reader)), seconds)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    except Exception:
        # Content, proxy and browser diagnostics are never host result data.
        print('{"refused":true}', flush=True)
        raise SystemExit(1)
    finally:
        transport.close()


if __name__ == "__main__":
    # Dedicated fixed Linux worker, never the async application host.
    asyncio.run(main())
