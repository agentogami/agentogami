"""One port (Docker feature step 2): the host serves the built UI files itself, with the routing and the security
headers the Compose package's nginx gives them (`hosts/package.py:_nginx`), when `AGENTOGAMI_UI_DIR` names the folder.

The agent appliance has no nginx: one process answers the port. `OnePort` is the outermost layer of the host's app and
does what that nginx does, in the same order:

| Path | nginx | Here |
|---|---|---|
| `/api/...`, `/widget/...`, `/v1/...`, `/c/...` | proxied to the app | the app |
| `/mcp` (exactly; phase 2) | proxied to the app, unbuffered | the app |
| `/chat` | `chat.html` | `chat.html` |
| `/console`, `/console/...` | (no console: the package has no owner) | `console.html`, the appliance owner's console (step 6) |
| `/widget.js` | the file, `Cache-Control: public, max-age=300` and `nosniff` only | the same |
| anything else | the file, else the folder's `index.html`, else `/index.html` (`try_files $uri $uri/ /index.html`) | the same, GET and HEAD only; without an `index.html`, `/` sends the visitor to `/console` when the folder has it, else `/chat` |

Every answer the app or this layer makes gets the server-wide `add_header` lines of that nginx (`PAGE_HEADERS`); `/widget.js`
gets its own two instead, as a `location` with its own `add_header` does in nginx. The headers are added, never
replaced, as nginx adds them: a page that sets a stricter policy of its own (the credential helper's `/c/` page) keeps
it, and the browser applies both. Only with `AGENTOGAMI_UI_DIR` set: behind the package's nginx the host adds nothing, so
no header is sent twice. One difference: Starlette's own error layer sits outside this one, so the bare 500 of an
unhandled error goes out without them (nginx's `always` would add them); it carries no page.

What this layer does not do, and nginx did: it sets no read timeouts and buffers no request, so a client that sends its
headers slowly holds a connection (uvicorn times out only an idle kept-alive one). Exposed to the internet, the appliance
belongs behind a TLS reverse proxy, which it needs for HTTPS anyway (deploy/appliance/README.md).

Files are served from inside the folder only: a path with a `..`, a dot-file or dot-folder, a link that leads outside the
folder and anything but a regular file are a 404 (nginx would serve a dot-file; nothing in a built UI is one). The
layer adds headers to the start message of each answer and passes every body chunk on as it comes, so the run events
stream through the one port unbuffered (nginx's `proxy_buffering off`).
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path

from anyio import to_thread
from starlette.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["APP_PATHS", "APP_PREFIXES", "INTERNAL_PREFIXES", "PAGE_HEADERS", "UI_DIR_VAR", "WIDGET_SCRIPT_HEADERS", "OnePort", "check_ui_dir"]

UI_DIR_VAR = "AGENTOGAMI_UI_DIR"

# `hosts/package.py:_nginx`'s server-wide `add_header` lines, and its `/widget.js` location's. tests/hosts/test_ui_files.py
# reads them out of the nginx file the package writes and compares, so the two cannot drift.
PAGE_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Security-Policy", "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' "
                                "'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
WIDGET_SCRIPT_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "public, max-age=300"),
    ("X-Content-Type-Options", "nosniff"),
)
APP_PREFIXES = ("/api/", "/widget/", "/v1/", "/c/")  # the package's proxied locations
APP_PATHS = ("/mcp",)  # and its proxied exact locations (`location = /mcp`, phase 2: the MCP server; nothing under it)
# The app's routes for the agent containers on the platform's internal network (the BYOK egress, hosts/byok_egress.py): they
# call the app's own port directly. Deliberately not proxied: the package nginx has no location for them, and on the one port
# this layer answers them as files (a 405 or the page), so they are never reachable from outside.
INTERNAL_PREFIXES = ("/internal/",)

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("font/woff2", ".woff2")


def check_ui_dir(folder: Path) -> str | None:
    """Why `folder` cannot be served (for `SettingsError`), or `None`."""
    if not folder.is_dir():
        return "must name a folder of built UI files (the output of `npm run build` in ui/)"
    if not ((folder / "chat.html").is_file() or (folder / "index.html").is_file()):
        return "names a folder with neither chat.html nor index.html: give the output of `npm run build` in ui/"
    return None


def _encoded(headers: tuple[tuple[str, str], ...]) -> list[tuple[bytes, bytes]]:
    return [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers]


_PAGE = _encoded(PAGE_HEADERS)
_WIDGET_SCRIPT = _encoded(WIDGET_SCRIPT_HEADERS)


# HTTPS and read timeouts are the owner's reverse proxy's, never this port's: the client's
# compose file carries an optional Caddy for an owner with none, and deploy/appliance/README.md says what any proxy owes.
class OnePort:
    """The outermost ASGI layer: the app for its paths, the UI files for the rest, nginx's headers on everything."""

    def __init__(self, app: ASGIApp, folder: Path) -> None:
        self.app = app
        self.folder = folder.resolve()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        extra = _WIDGET_SCRIPT if path == "/widget.js" else _PAGE

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), *extra]}
            await send(message)

        if path.startswith(APP_PREFIXES) or path in APP_PATHS:
            await self.app(scope, receive, with_headers)
            return
        # The lookup touches the disk, so it runs in a worker thread, as Starlette's StaticFiles does.
        answer = await to_thread.run_sync(self._file, scope)
        await answer(scope, receive, with_headers)

    def _file(self, scope: Scope) -> Response:
        if scope["method"] not in ("GET", "HEAD"):
            return PlainTextResponse("Method Not Allowed", status_code=405, headers={"Allow": "GET, HEAD"})
        path = scope["path"]
        if path == "/chat":
            path = "/chat.html"
        elif path == "/console" or path.startswith("/console/"):  # the owner console's page and its routes (step 6)
            path = "/console.html"
        target = self._inside(path)
        if target is not None and target.is_dir():
            target = self._inside(path.rstrip("/") + "/index.html")
        if target is not None and target.is_file():
            return FileResponse(target, media_type=mimetypes.guess_type(target.name)[0])
        index = self.folder / "index.html"
        if index.is_file():
            return FileResponse(index, media_type="text/html")
        if scope["path"] == "/" and (self.folder / "console.html").is_file():
            return RedirectResponse("/console", status_code=302)  # the appliance: its owner opens the address first
        if scope["path"] == "/" and (self.folder / "chat.html").is_file():
            return RedirectResponse("/chat", status_code=302)
        return PlainTextResponse("Not Found", status_code=404)

    def _inside(self, path: str) -> Path | None:
        """The file `path` names inside the folder, or `None`: no `..`, no dot-entry, no link that leads out."""
        parts = [part for part in path.split("/") if part]
        if any(part.startswith(".") or "\\" in part or "\x00" in part for part in parts):
            return None
        candidate = self.folder.joinpath(*parts) if parts else self.folder
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if resolved != self.folder and self.folder not in resolved.parents:
            return None
        if any(part.startswith(".") for part in resolved.relative_to(self.folder).parts):
            return None  # a link inside the folder that leads to a dot-file
        if resolved.is_file() and not os.access(resolved, os.R_OK):
            return None
        return resolved
