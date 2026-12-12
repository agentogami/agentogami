"""A live agent's sign-in to an MCP server: the platform's side (the served side is `hosts/mcp_token_relay.py`).

The grant (refresh token, registered client secret) never leaves the owner's credential custody here. Every `POLL_S` the platform
looks at the deployer's states (`email_platform.live_states`: live, for this platform's client). For each workspace whose serving
version (the platform's own snapshot of the SpecRef the deployer serves, never what the agent says) lists a signed-in MCP server
module, it reads the agent's asks through the spool (op `token_asks`: the deployer calls that agent with its staff token) and
answers each one:

1. the ask names a module, and the module must be one this workspace's serving version lists AND a signed-in server's (its name
   is the sha256 of its declaration, read from the platform's own source), else it is refused;
2. the declaration's owner must be the person who owns THIS workspace (`client_mcp.workspace_owner`), else it is refused: an
   agent of another workspace or tenant gets nothing, whatever module it names;
3. the token comes from that person's grant through `client_mcp._Custody.lease`: the same `mcp_oauth.Grants` as the platform's own
   runs, under the same lock key, so one refresh at a time in this process and, through the row lock and its marker, across
   processes: the refresh token is used once. An ask after a 401 names the refused token's digest, and the grant is renewed once;
4. the token is sealed to the deployer (`golive_seal`: bound to the answer's request id, the workspace and the ask's key) and the
   answer goes back through the spool (op `token_done`); the agent may use it for `expires_in`: never past the grant's own renewal
   point (`mcp_oauth.SKEW_S` before it expires) and at most `LEASE_S`, so a grant that ended stops every live agent within that.

A grant that is gone, ended or for another address is "sign in again" (`mcp_oauth.NeedsSignIn`), and the agent's call fails before
anything is sent. Which workspace asks is the deployer's (it called that agent), never a field of the ask. The log names the
workspace, the module and the outcome only; no token, grant or secret is in a spool message in clear, an event or a log line.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from agentogami.hosts.email_platform import POLL_S, live_states
from agentogami.hosts.golive_reads import LiveAnswer, LiveReader
from agentogami.hosts.golive_spool import STATE, ReadRequest, ServeState, TokenDone, read_request_id, utc_now

__all__ = ["LEASE_S", "NOT_NAMED", "OTHER_OWNER", "PlatformTokens", "UNAVAILABLE", "platform_tokens_for"]

logger = logging.getLogger(__name__)
LEASE_S = 300     # NET-NEW (docs/REFERENCE-PARAMETERS.md, "A sign-in on a live agent"): the longest a live agent keeps one token
NOT_NAMED = "this version of the agent does not use that MCP server, so it gets no sign-in for it"
OTHER_OWNER = "that MCP server was signed in to by another person, so this agent cannot use it"
UNAVAILABLE = "the sign-in of this MCP server could not be renewed just now, so nothing was sent to it; try again in a moment"


class PlatformTokens:
    """`modules_of(state)` gives {module: declaration} of the signed-in servers the version a state serves lists; `custody_of(
    declaration)` the owner's custody for that declaration (`client_mcp._Custody`); `owner_of(wid)` the (client, tenant, subject)
    who owns a workspace or None; `reader` the spool's `LiveReader`."""

    def __init__(self, *, root: Path, reader: LiveReader, client_id: str,
                 modules_of: Callable[[ServeState], Awaitable[dict[str, dict]]], custody_of: Callable[[dict], Any],
                 owner_of: Callable[[str], tuple[str, str, str] | None], clock: Callable[[], float] = time.time) -> None:
        self.root, self.reader, self.client_id = Path(root), reader, client_id
        self.modules_of, self.custody_of, self.owner_of, self.clock = modules_of, custody_of, owner_of, clock

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.pass_once()
            except Exception as error:   # noqa: BLE001 - one bad pass never ends the loop; only the kind is logged
                logger.warning("mcp sign-in relay: a pass failed (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), POLL_S)
            except asyncio.TimeoutError:
                pass

    async def pass_once(self) -> int:
        """One look at the asks of every live agent with a signed-in server. Returns how many asks were answered."""
        states = await asyncio.to_thread(live_states, self.root, self.client_id)
        return sum(await asyncio.gather(*(self._agent(state) for state in states)))

    async def _agent(self, state: ServeState) -> int:
        try:
            modules = await self.modules_of(state)
        except Exception:   # noqa: BLE001 - a version this platform cannot read gets no token
            modules = {}
        if not modules:
            return 0
        from agentogami.hosts.mcp_token_relay import TokenAsks
        wid = state.workspace_id
        answer = await self._ask(wid, "token_asks")
        if answer.reason is not None or answer.status != 200:
            return 0
        try:
            asks = TokenAsks.model_validate(answer.body or {})
        except ValidationError:
            # an ask with any other field (a workspace, an owner, an address) is refused whole, and no token is given
            logger.warning("mcp sign-in relay: the asks of %s are not a list of asks; nothing was answered", wid)
            return 0
        handled = 0
        for ask in asks.asks:
            done = await self._answer(wid, modules, ask)
            handled += 1
            logger.info("mcp sign-in relay for %s, ask %s (%s): %s (answer %s)", wid, ask.key, ask.module, done[0],
                        done[1].reason or done[1].status)
        return handled

    async def _ask(self, wid: str, op: str, **fields) -> LiveAnswer:
        request = ReadRequest(request_id=fields.pop("request_id", None) or read_request_id(), client_id=self.client_id,
                              workspace_id=wid, op=op, requested_at=utc_now(), **fields)
        return await self.reader.read(request)

    async def _answer(self, wid: str, modules: dict[str, dict], ask) -> tuple[str, LiveAnswer]:
        """Check one ask, get its token, seal it to the deployer and hand it back. Returns (outcome word, the spool's answer)."""
        rid = read_request_id()
        outcome, done = await self.decide(wid, modules, ask, rid)
        return outcome, await self._ask(wid, "token_done", request_id=rid, token_key=ask.key, token=done)

    async def decide(self, wid: str, modules: dict[str, dict], ask, rid: str) -> tuple[str, TokenDone]:
        """(outcome word, the answer) for one ask of workspace `wid`'s agent, sealed for the spool request `rid`."""
        from agentogami.hosts import mcp_oauth
        from agentogami.hosts.golive_seal import TOKEN_KIND, TOKEN_REF, SealRefused, Sealer, deployer_key, token_binding

        def refused(word: str, message: str) -> tuple[str, TokenDone]:
            logger.warning("mcp sign-in relay for %s: the ask for %s was refused (%s)", wid, ask.module, word)
            return word, TokenDone(outcome="refused", message=message)
        declaration = modules.get(ask.module)
        if declaration is None:
            return refused("not_named", NOT_NAMED)
        owner = tuple(declaration["owner"][key] for key in ("client_id", "tenant_id", "subject_id"))
        if self.owner_of(wid) != owner:
            return refused("other_owner", OTHER_OWNER)
        public = await asyncio.to_thread(deployer_key, self.root / STATE)
        if public is None:
            return refused("no_deployer_key", UNAVAILABLE)
        try:
            token, expiry, known = await self.custody_of(declaration).lease(ask.rejected)
        except mcp_oauth.NeedsSignIn:
            return refused("sign_in", mcp_oauth.SIGN_IN_AGAIN)
        except Exception:   # noqa: BLE001 - a busy server, a lock wait, an authority that is gone: no token, nothing sent
            return refused("unavailable", UNAVAILABLE)
        if not known:          # another process renewed the grant after our token was read: it may have only the margin left
            life = min(LEASE_S, int(mcp_oauth.SKEW_S))
        else:
            life = LEASE_S if expiry is None else min(LEASE_S, int(expiry - mcp_oauth.SKEW_S - self.clock()))
        if life < 1:
            return refused("unavailable", UNAVAILABLE)
        try:
            sealer = Sealer(public, request_id=rid, workspace_id=wid, export_sha256=token_binding(ask.key))
            sealer.add(TOKEN_REF, TOKEN_KIND, token.reveal())     # no await while the token is out of the grant
            sealed = sealer.dump().decode("ascii")
        except SealRefused:
            return refused("unavailable", UNAVAILABLE)
        return "token", TokenDone(outcome="token", sealed=sealed, expires_in=life)


def platform_tokens_for(*, products, composer, credentials, authority, client_id: str, client_root, environ=None,
                        client_factory=None, clock: Callable[[], float] = time.time) -> PlatformTokens | None:
    """The platform's token relay, or None on a server that serves no agents (no `AGENTOGAMI_GOLIVE_DIR`)."""
    from agentogami import client_mcp
    from agentogami.hosts.client_mcp import custody_for, workspace_owner
    from agentogami.hosts.golive import GOLIVE_VAR
    from agentogami.kernel.compose.kept_queries import _module_text
    value = (os.environ if environ is None else environ).get(GOLIVE_VAR) or None
    if not value:
        return None
    found: dict[str, dict[str, dict]] = {}

    async def modules_of(state: ServeState) -> dict[str, dict]:
        ref = state.serving or state.spec_ref
        if ref.spec_hash not in found:
            try:
                spec = await composer._snapshot(ref)
                names = [name for name in spec.tools.modules if str(name).startswith(client_mcp.PREFIX)]
                read = {name: client_mcp.read_declaration(name, await asyncio.to_thread(_module_text, client_root, name))
                        for name in names}
            except Exception:   # noqa: BLE001 - not readable now (a database blip, a module): no token this pass, read again next
                return {}
            found[ref.spec_hash] = {name: item for name, item in read.items() if item["auth"]["kind"] == "oauth"}
        return found[ref.spec_hash]

    def custody_of(declaration: dict):
        custody = custody_for(credentials, authority, declaration).for_declaration(
            declaration, allow_private=False, client_factory=client_factory)     # Our platform: public addresses only
        custody._clock = clock
        return custody

    def owner_of(wid: str):
        who = workspace_owner(products, wid)
        return None if who is None else (client_id, *who)
    return PlatformTokens(root=Path(value), reader=LiveReader(Path(value)), client_id=client_id, modules_of=modules_of,
                          custody_of=custody_of, owner_of=owner_of, clock=clock)
