"""Item C2: an offline OAuth world for the MCP sign-in tests: an MCP server that answers 401, its authorization server
(metadata, dynamic registration, authorization-code + PKCE and refresh-token grants, rotating refresh tokens) as an
`httpx.MockTransport`, and a vault that keeps one grant text under a lock like a credential row. No network."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs

from types import SimpleNamespace

import httpx

MCP = "https://mcp.example/mcp"
AUTH = "https://auth.example"
REDIRECT = "https://studio.example/api/mcp-oauth/callback"


class World:
    """The servers. `log` holds (method, url) of every request that reached them; `token_forms` the token endpoint's forms."""

    def __init__(self, **options):
        auth = options.get("auth", AUTH)          # the authorization server's address (its metadata is fetched from here)
        self.options = {"auth": auth, "issuer": auth, "registration": True, "s256": True, "lifetime": 3600, "rotate": True,
                        "resource": MCP, "probe_status": 401, "token_endpoint": f"{auth}/token",
                        "authorization_endpoint": f"{auth}/authorize", "registration_endpoint": f"{auth}/register", "secret": None,
                        "iss_param": False, "start": 0, "cimd": False, "refuse_cimd": None, **options}
        self.log: list[tuple[str, str]] = []
        self.token_forms: list[dict[str, str]] = []
        self.registrations: list[dict] = []
        self.codes: dict[str, str] = {}          # code -> the PKCE challenge it was issued for
        self.refresh_tokens: dict[str, int] = {}   # live refresh token -> generation
        self.counter = self.options["start"]
        self.refresh_delay = 0.0
        self.refresh_failure: str | None = None    # "dead" | "busy" | "lost" | "garbage" | "redirect"
        self.access_ok: set[str] = set()

    def new_code(self, challenge: str) -> str:
        self.counter += 1
        code = f"code-{self.counter}"
        self.codes[code] = challenge
        return code

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport(), follow_redirects=False)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.log.append((request.method, str(request.url)))
        url, o = str(request.url), self.options
        if url == MCP:
            return httpx.Response(o["probe_status"], headers={"WWW-Authenticate":
                'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource/mcp"'})
        if url == "https://mcp.example/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(200, json={"resource": o["resource"], "authorization_servers": [o["auth"]]})
        if url == f'{o["auth"]}/.well-known/oauth-authorization-server':
            body = {"issuer": o["issuer"], "authorization_endpoint": o["authorization_endpoint"], "token_endpoint": o["token_endpoint"],
                    "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"] if o["s256"] else ["plain"],
                    "authorization_response_iss_parameter_supported": o["iss_param"]}
            if o["cimd"]:
                body["client_id_metadata_document_supported"] = True      # CIMD: the client_id is the URL of the client's own document
            if o["registration"]:
                body["registration_endpoint"] = o["registration_endpoint"]
            return httpx.Response(200, json=body)
        if url == o["registration_endpoint"] and request.method == "POST":
            import json
            self.registrations.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "client-1", "redirect_uris": self.registrations[-1]["redirect_uris"],
                                             **({"client_secret": o["secret"]} if o["secret"] else {})})
        if url == o["token_endpoint"] and request.method == "POST":
            return await self.token(request)
        return httpx.Response(404)

    async def token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_forms.append(form)
        o = self.options
        if form.get("grant_type") == "authorization_code":
            if o["refuse_cimd"] and form.get("client_id", "").startswith("https://"):     # the server will not fetch or accept our document
                return httpx.Response(400, json={"error": o["refuse_cimd"]})
            challenge = self.codes.pop(form.get("code", ""), None)
            verifier = form.get("code_verifier", "")
            expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if challenge is None or challenge != expected or form.get("redirect_uri") != REDIRECT or form.get("resource") != o["resource"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return self.issue(None)
        if form.get("grant_type") == "refresh_token":
            if self.refresh_delay:
                await asyncio.sleep(self.refresh_delay)
            failure = self.refresh_failure
            if failure == "dead":
                return httpx.Response(400, json={"error": "invalid_grant"})
            if failure in ("invalid_client", "unauthorized_client"):
                return httpx.Response(401, json={"error": failure})
            if failure == "busy":
                return httpx.Response(503, text="busy")
            if failure == "lost":
                raise httpx.ReadTimeout("lost the answer", request=request)
            if failure == "garbage":
                return httpx.Response(200, text="not json")
            if failure == "redirect":
                return httpx.Response(307, headers={"Location": "https://evil.example/steal"})
            if form.get("refresh_token") not in self.refresh_tokens:      # a used-up refresh token (they rotate)
                return httpx.Response(400, json={"error": "invalid_grant"})
            return self.issue(form["refresh_token"])
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def issue(self, used: str | None) -> httpx.Response:
        o = self.options
        self.counter += 1
        if used is not None and o["rotate"]:
            del self.refresh_tokens[used]
        access, refresh = f"access-{self.counter}", f"refresh-{self.counter}"
        self.access_ok.add(access)
        if o["rotate"] or used is None:
            self.refresh_tokens[refresh] = self.counter
        body = {"access_token": access, "token_type": "Bearer", "expires_in": o["lifetime"], "scope": "read"}
        if o["rotate"] or used is None:
            body["refresh_token"] = refresh
        return httpx.Response(200, json=body)


class MemoryVault:
    """A grant text with a revision under a lock, as a credential row is under its row lock. `get` takes no lock."""

    def __init__(self, text: str | None = None):
        self.text, self.revision, self.lock = text, 0 if text is None else 1, asyncio.Lock()
        self.writes = 0

    async def get(self):
        return (None if self.text is None else self.revision), self.text

    async def update(self, change):
        async with self.lock:
            result, new = await change(None if self.text is None else self.revision, self.text)
            if new is not None:
                self.text, self.revision, self.writes = new, self.revision + 1, self.writes + 1
            return result


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


ALICE = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="alice", scopes=frozenset({"credentials.write"}))
BOB = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="bob", scopes=frozenset({"credentials.write"}))
PEOPLE = {"alice": ALICE, "bob": BOB}


class Authenticator:
    def __init__(self):
        self.removed: set[str] = set()

    def authenticate(self, request, allow_query_token=False, **_):
        from agentogami.hosts.auth import Unauthorized
        person = PEOPLE.get(request.headers.get("x-user", ""))
        if person is None:
            raise Unauthorized("no")
        return person

    async def current(self, client_id, tenant_id, subject_id):
        person = PEOPLE.get(subject_id)
        return None if person is None or subject_id in self.removed else SimpleNamespace(principal=person)


class Service:
    """The credential service's grant half over memory: one vault per (person, ref), locked like a row."""

    def __init__(self):
        self.vaults: dict[tuple[str, str], MemoryVault] = {}

    def vault(self, actor, ref):
        return self.vaults.setdefault((actor.subject_id, ref), MemoryVault())

    async def grant_get(self, actor, ref):
        found = self.vaults.get((actor.subject_id, ref))          # a read keeps nothing: no row is made for a person with no grant
        return (None, None) if found is None else await found.get()

    async def grant_update(self, actor, ref, change):
        return await self.vault(actor, ref).update(change)
