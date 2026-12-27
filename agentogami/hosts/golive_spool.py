"""The spool between the platform app and the host's Go live deployer (design/go-live-d353.md).

Two folders, two writers:

| Folder | Written by | Read by | Holds |
|---|---|---|---|
| `requests/` | the platform app (its container mounts it read-write) | the deployer | `<id>.json` (a `ServeRequest`) and, for a serve, `<id>.zip` (the 05.44 export of the exact build) |
| `requests/done/` | the deployer, after the final state is written | the app (to match its own request) | the same files, moved |
| `state/` | the deployer (the app's container mounts it read-only) | the app | `<workspace>.json` (a `ServeState`) and `deployer.json` (the heartbeat) |

Nothing here holds a secret: a request is ids, a SpecRef, an audience, website origins and the export (which carries
references only); a state names the files that hold the identity secret and the staff token, never their values. A credential
value and a live agent's sign-in token (`TokenDone`) travel only sealed to the deployer (`golive_seal`).

**Conversation reads (05.58).** A live agent's conversations are read through the same spool, because the staff token
that the served routes need never leaves the deployer's home. The app writes `requests/cv-<32 hex>.json` (a `ReadRequest`:
ids and filters only); the deployer, which holds the token and dials the served API on its own loopback, answers with
`state/cv-<id>.json` (a `ReadResult`, the served route's already redacted JSON, written 0640 in the deployer's primary group: the app's
container reads it as a member of that group, `group_add` in its Compose service). The app mounts `state/` read-only,
so it says "read" by writing an empty `requests/cv-<id>.ack`; the deployer then deletes the result at once, and sweeps any result,
request or ack older than `RESULT_TTL_S` on every pass.

The JSON write is Hermes's (`hermes-agent@0a374d16 utils.py:_atomic_write` L289, `atomic_json_write` L379: a temp file
beside the target, fsync, `os.replace`, then the folder's fsync), reduced to what the spool needs. The heartbeat and its
staleness are Hermes's `gateway_state.json` (`gateway/status.py` L34, L1303, `_RUNTIME_STATUS_STALE_TTL_S = 120` L1345).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from agentogami.contracts import SpecRef
from agentogami.kernel.events.registry import ShownFailureReason
from agentogami.hosts.email_relay import RelayAnswer
from agentogami.kernel.policy.approval_rules import RuleAdd

__all__ = ['ACK', 'BUILD', 'BUILDER_FILE', 'BuildRequest', 'BuildState', 'GroupNotHeld', 'DEPLOYER_FILE', 'DEPLOYER_STALE_S',
           'ERASE', 'ERASERS', 'EraseAnswer', 'EraseRequest', 'erase_answer_name', 'erase_request_id', 'files_of',
           'MAX_BUILD_REQUEST_BYTES', 'MAX_READ_REQUEST_BYTES', 'MAX_RESULT_BYTES', 'READ', 'READ_FILE',
           'REQUESTS', 'RESULT_TTL_S', 'STATE', 'TokenDone', 'UPSTREAM', 'ByokServe', 'ReadQuery', 'ReadRequest', 'ReadResult', 'ServeRequest', 'ServeState',
           'alive', 'atomic_write', 'build_request_id', 'deployer_alive', 'read_json', 'read_reply', 'read_request_id',
           'request_id_for', 'utc_now']

REQUESTS, STATE, DONE = 'requests', 'state', 'done'
DEPLOYER_FILE = 'deployer.json'
# OBSERVED: hermes-agent@0a374d16 gateway/status.py:_RUNTIME_STATUS_STALE_TTL_S (L1345, 2x its 60 s housekeeping tick).
DEPLOYER_STALE_S = 120
MAX_ORIGINS = 8          # NET-NEW: a client names a few websites; the widget file itself allows 20 (WidgetConfig)
MAX_STATE_BYTES = 65536  # NET-NEW: a state is a few hundred bytes; a bigger file is not a state

# 05.58: conversation reads. Both sides are short-lived by design: a person is waiting, and a result holds customer text.
READ = re.compile(r'^cv-[0-9a-f]{32}$')
READ_FILE, ACK = '.json', '.ack'
RESULT_TTL_S = 60                    # NET-NEW: a result, a request or an ack older than this is nobody's; the deployer deletes it
MAX_RESULT_BYTES = 1_000_000         # NET-NEW: a page of 50 rows or 200 turns; a bigger answer is refused, never cut
MAX_READ_REQUEST_BYTES = 4096        # NET-NEW: ids and filters (a search text is at most 200 characters)

# Docker feature step 7: a download build. The app asks for one and reads how it went; the builder
# (`appliance_builder.py`) runs beside the deployer with the Docker group, builds the image and writes the archive the
# app streams. A build takes minutes, so, unlike a conversation read, its state is written as it goes and kept.
BUILD = re.compile(r'^dl-[0-9a-f]{32}$')
BUILDER_FILE = 'builder.json'
MAX_BUILD_REQUEST_BYTES = 4096       # NET-NEW: ids and a SpecRef, as a serve request is

# The erasure of a workspace on this server. When the workspace is erased the app writes `requests/er-<32 hex>.json` (an
# `EraseRequest`: two ids). The deployer and the download builder each remove what they hold of that workspace and answer
# `state/er-<id>.<deployer|builder>.json` (an `EraseAnswer`: the ids and counts). The app removes the request once the answers it
# needs are there. A deployer older than this ignores the file (it reads `gl-*`), so the erasure stays unfinished, never "done".
ERASE = re.compile(r'^er-[0-9a-f]{32}$')
ERASERS = ('deployer', 'builder')

UPSTREAM = re.compile(r'^http://[a-z][a-z0-9-]{0,62}:8080$')     # The one shape of an agent's address on the ingress network
WORKSPACE = re.compile(r'^ws_[0-9a-f]{12}$')
REQUEST = re.compile(r'^gl-[0-9a-f]{32}$')
_Workspace = Annotated[str, StringConstraints(strict=True, pattern=WORKSPACE.pattern)]
_Request = Annotated[str, StringConstraints(strict=True, pattern=REQUEST.pattern)]
_M = TypeVar('_M', bound=BaseModel)
_Sha = Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{64}$')]
_Line = Annotated[str, StringConstraints(max_length=400)]


def read_reply(model: type[_M], data: Any) -> _M:
    """Read a reply another of our processes wrote, which may run another release: a served agent's answer (through the
    deployer) or the deployer's own answer or state file. Keys this build does not know are ignored at every depth and dropped;
    known keys are validated exactly as strictly as the model says. The model itself stays strict, so what a person or a client
    sends, and what a writer checks before it writes, is still refused on an unknown key. `tests/hosts/
    test_served_replies_read_tolerantly.py` pins that every reader of such a reply comes through here."""
    return model.model_validate(data, extra='ignore')


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def request_id_for(workspace_id: str, event_id: str) -> str:
    """The spool id of the request one ledger record asks for: the same record always names the same request."""
    import hashlib
    return 'gl-' + hashlib.sha256(f'{workspace_id}:{event_id}'.encode('utf-8')).hexdigest()[:32]


class _Doc(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class ByokServe(_Doc):
    """An agent that runs on its owner's own provider key (Models & Providers): which provider row of the owner's vault, the wire it
    speaks and the model id its requests carry. Names only: the key never leaves the platform app. The deployer routes the agent's
    chat model through the platform's egress proxy (`byok_egress.py`) with a per-agent egress token instead of a key."""
    provider_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[a-z0-9_-]{1,64}$')]
    wire: Literal['anthropic', 'openai', 'gemini']
    model_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$')]
    window: Annotated[int, Field(strict=True, gt=0)] | None = None
    max_output: Annotated[int, Field(strict=True, gt=0)] | None = None


class ServeRequest(_Doc):
    """What a person asked for, in data only. Nothing in it names an image, a port, a volume or a command."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: _Request
    kind: Literal['serve', 'stop']
    reason: Literal['go_live', 'start', 'stop', 'restore']
    workspace_id: _Workspace
    spec_ref: SpecRef
    order: Annotated[int, Field(strict=True, ge=0)]          # the record's place in the workspace ledger (newest wins)
    audience: Literal['customer', 'internal'] | None = None   # serve only
    export_sha256: _Sha | None = None                         # serve only: the sha256 of `<request_id>.zip`
    # + 1: the platform's own origin, which the app adds for a customer agent's public chat page beside the person's websites
    allowed_origins: Annotated[tuple[str, ...], Field(max_length=MAX_ORIGINS + 1)] = ()
    # The sha256 of the agent's gateway secret (`HMAC-SHA256(AGENTOGAMI_SECRET_DEVELOPER_GATEWAY, workspace_id)`), the only form
    # of it that leaves the platform app; the deployer writes it into the agent's `app.env`. serve only; absent = no developer platform.
    gateway_sha256: _Sha | None = None
    # The chat page's starter questions (`delivery.normalize_starters`: at most four, one line each). None: the person set none
    # (the page offers its own one); () is never written. Left out of the file when None, so a deployer older than this field still reads it.
    starters: tuple[str, ...] | None = None
    # serve only: the agent runs on its owner's own key (`ByokServe`). Left out of the file when None, so the requests of agents on
    # the platform's models read as before; a deployer older than this field refuses a request with it (it never serves such an
    # agent on the platform's keys).
    byok: ByokServe | None = None
    # serve only: the managed model the export's main role was put on (the owner's Models & Providers choice, `provider:model`), a
    # record for the app's own "applies at the next Refresh" line; the export already carries it. Left out of the file when None
    # (the agent runs its built model), so those requests read exactly as before.
    main_model: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$')] | None = None
    # serve only: who may attach documents in the public chat (`WidgetConfig.uploads`). Left out of the file when None (`off`, the
    # default), so the requests of agents without files read exactly as before; a deployer older than this field refuses a request
    # with it (it never serves an agent whose owner chose files without them being handled).
    uploads: Literal['signed_in', 'anyone'] | None = None
    requested_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    @field_validator('allowed_origins', mode='before')
    @classmethod
    def _origins(cls, value: Any) -> Any:
        from agentogami.hosts.delivery import normalize_origin
        if isinstance(value, (list, tuple)):
            return tuple(dict.fromkeys(normalize_origin(item) for item in value))
        return value

    @field_validator('starters', mode='before')
    @classmethod
    def _starters(cls, value: Any) -> Any:
        from agentogami.hosts.delivery import normalize_starters
        return None if value is None else (normalize_starters(value) or None)

    def dump(self) -> dict:
        data = self.model_dump(mode='json', by_alias=True)
        if data.get('starters') is None:
            del data['starters']
        if data.get('byok') is None:
            del data['byok']
        if data.get('main_model') is None:
            del data['main_model']
        if data.get('uploads') is None:
            del data['uploads']
        return data


class Knowledge(_Doc):
    indexes: Annotated[int, Field(ge=0)]
    chunks: Annotated[int, Field(ge=0)]


class FirstChat(_Doc):
    """What the first chat's check kept of the run that failed: its id, the error's class name and 's reason code
    (`provider_auth`: the provider refused the agent's account or key). Names and codes only, never a provider's words or a value."""
    run_id: Annotated[str, StringConstraints(strict=True, pattern=r'^run_[0-9a-f]{8,64}$')]
    error: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')] | None = None
    reason: ShownFailureReason | None = None


class ServeState(_Doc):
    """What the deployer did for a workspace's newest request, and what it read back."""
    schema_version: Literal[1] = Field(1, alias='schema')
    workspace_id: _Workspace
    request_id: _Request
    kind: Literal['serve', 'stop']
    status: Literal['starting', 'live', 'failed', 'stopped']
    step: _Line | None = None
    reason: _Line | None = None
    spec_ref: SpecRef                                  # the version this request is about
    serving: SpecRef | None = None                     # the version that is serving now (after a failure, the previous)
    serving_request_id: _Request | None = None
    export_sha256: _Sha | None = None
    audience: Literal['customer', 'internal'] | None = None
    chat_url: _Line | None = None
    api_url: _Line | None = None
    public_key: Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_-]{16,64}$')] | None = None
    allowed_origins: tuple[_Line, ...] = ()
    signed_identity: bool = False
    identity_secret_file: _Line | None = None          # a path on the server, never a value
    staff_token_file: _Line | None = None
    knowledge: Knowledge | None = None
    receipt: dict | None = None                        # a 05.52 receipt, only with status live
    # Where the platform's gateway reaches this agent's chat-page container (`http://<project>-<id>-ui:8080`, a name on the
    # ingress network). Absent when the agent was served without the gateway (before or on a server with no ingress network):
    # such an agent needs a Stop and a Start (the Connect panel's `restart_needed`).
    upstream: Annotated[str, StringConstraints(pattern=UPSTREAM.pattern)] | None = None
    # The sha256 of the gateway secret this agent was started with (`ServeRequest.gateway_sha256` of the version now serving).
    # The platform compares it with the digest of its CURRENT secret: after a rotation they differ and the agent is `restart_needed`.
    gateway_sha256: _Sha | None = None
    # phase 2: whether the version now serving answers MCP (`POST /mcp`; its delivery file says `mcp: true`). An agent served by an
    # earlier deployer has no `mcp`, so it is `False` and the Connect panel shows no MCP address until a Stop and a Start.
    mcp: bool = False
    # The starter questions the chat page of the version now serving offers, as the deployer wrote them into its delivery file.
    # Empty: the page offers its own one. Left out of the file when empty, so an app older than this field still reads the state.
    starters: tuple[_Line, ...] = ()
    # Who may attach documents in the version now serving, as the deployer wrote it into its delivery file. `off`: no files (or a
    # deployer older than the field). Left out of the file when `off`, so an app older than this field still reads the state.
    uploads: Literal['off', 'signed_in', 'anyone'] = 'off'
    # Issue #80 review: what the deployer did about a failed `serve`, so no one has to guess it from `serving`. `untouched`: it failed
    # before the running version was changed; `restored`: the previous version's containers are back and its knowledge was reloaded (or
    # the new version never started loading); `mixed`: the previous version is back but its knowledge could not be reloaded after the
    # failed load had begun, so its index may hold some refreshed and some earlier documents; `down`: the previous version could not be
    # brought back and nothing serves. None: not reported (a state written by an earlier deployer, or a failure nothing handled).
    revert: Literal['untouched', 'restored', 'mixed', 'down'] | None = None
    # A failed first chat's run, kept with the attempt (written only by a failed serve whose check read its run)
    first_chat: FirstChat | None = None
    # A neutral code for a failure the client is told about in its own words (Studio words it by code): `capacity`, the server has no
    # room for another live agent right now (its operator reads the reason in the deployer's log). None for every other failure.
    reason_code: Literal['capacity'] | None = None
    # The `provider` of the receipt of the version now serving, kept in the agent's record: a state about a newer version carries no
    # receipt of the one that answers. None: a state of an earlier deployer that this one has not named yet (`_name_providers`).
    serving_provider: Annotated[str, StringConstraints(max_length=200)] | None = None
    # While a newer version starts: it takes the place of the one in `serving`, which does not answer meanwhile (the server has no room
    # for two, or two cannot run together). False: the version in `serving` goes on answering.
    replacing: bool = False
    updated_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    @property
    def answers(self) -> bool:
        """Whether an agent answers now. `status` is about the newest request: while a newer version starts, and after it failed, the
        version in `serving` goes on answering."""
        return self.kind == 'serve' and (self.status == 'live' or (self.serving is not None and not self.replacing))

    def dump(self) -> dict:
        found = self.model_dump(mode='json', by_alias=True)
        if found.get('serving_provider') is None:
            found.pop('serving_provider', None)     # The rule of `revert` below
        if not found.get('replacing'):
            found.pop('replacing', None)            # The same rule
        if found.get('revert') is None:
            # an app older than `revert` forbids unknown fields and would read no state at all (every agent refused during a deploy): the key
            # is written only when the deployer has something to say, which only a failed serve does
            found.pop('revert', None)
        if found.get('first_chat') is None:
            found.pop('first_chat', None)    # The same rule, so an app older than the field still reads the state
        if not found.get('starters'):
            found.pop('starters', None)      # The same rule for `starters`: written only when a person set some
        if found.get('uploads') == 'off':
            found.pop('uploads', None)       # The same rule: written only when the person turned files on
        if found.get('reason_code') is None:
            found.pop('reason_code', None)   # The same rule, so an app older than the field still reads the state
        return found


def read_request_id() -> str:
    """A fresh id for one conversation read (the app's)."""
    return 'cv-' + secrets.token_hex(16)


def build_request_id(workspace_id: str, spec_hash: str) -> str:
    """The id of the download build of one version: the same version always asks for the same build, so a second click
    while it runs finds the build that is already running instead of starting another."""
    digest = hashlib.sha256(f'{workspace_id}:{spec_hash}'.encode('utf-8')).hexdigest()
    return 'dl-' + digest[:32]


def erase_request_id(workspace_id: str) -> str:
    """The one erase request of a workspace (a workspace id is never reused, so a retry names the same request)."""
    return 'er-' + hashlib.sha256(f'{workspace_id}:erase'.encode('utf-8')).hexdigest()[:32]


def erase_answer_name(request_id: str, by: str) -> str:
    """The file in `state/` where `by` (the deployer or the download builder) answers one erase request."""
    if not ERASE.fullmatch(request_id) or by not in ERASERS:
        raise ValueError('not an erase request or not an eraser')
    return f'{request_id}.{by}.json'


def failure_name(request_id: str) -> str:
    """The file in `requests/done/` that keeps why one request did not go through. The state is about the newest request only, so an
    earlier failure would otherwise be forgotten with the next click."""
    return f'{request_id}.failed'


def files_of(folder: Path, prefix: str, workspace_id: str) -> list[Path]:
    """The `<prefix>*.json` files in `folder` whose JSON names `workspace_id` (read with `read_json`: no link followed)."""
    folder = Path(folder)
    if not folder.is_dir() or folder.is_symlink():
        return []
    return [path for path in sorted(folder.glob(f'{prefix}*.json'))
            if (read_json(path) or {}).get('workspace_id') == workspace_id]


class EraseRequest(_Doc):
    """Erase everything this server holds of one workspace. Ids only."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=ERASE.pattern)]
    workspace_id: _Workspace
    requested_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class EraseAnswer(_Doc):
    """What one eraser removed for one erase request: ids and counts, never a name or a value."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=ERASE.pattern)]
    workspace_id: _Workspace
    by: Literal['deployer', 'builder']
    removed: dict[Annotated[str, StringConstraints(pattern=r'^[a-z_]{1,40}$')], Annotated[int, Field(ge=0)]]
    erased_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class BuildRequest(_Doc):
    """One download build: ids and the version, never a secret. The export of that exact build rides beside it as
    `requests/<request_id>.zip`, as a serve request's does."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=BUILD.pattern)]
    client_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    workspace_id: _Workspace
    spec_ref: SpecRef
    audience: Literal['customer', 'internal']
    export_sha256: _Sha
    requested_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class Archive(_Doc):
    """The file the client gets, as the builder read it back after writing it."""
    name: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.tar\.gz$')]
    bytes: Annotated[int, Field(strict=True, ge=1)]
    sha256: _Sha


class BuildState(_Doc):
    """How one download build went. `archive` and `image` are written only from what the builder read back."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=BUILD.pattern)]
    workspace_id: _Workspace
    client_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    status: Literal['building', 'ready', 'failed']
    step: _Line | None = None
    reason: _Line | None = None
    spec_ref: SpecRef
    archive: Archive | None = None
    image: _Line | None = None
    folder: _Line | None = None            # a path on the server, never a value: where the archive and its files are
    receipt: dict | None = None
    built_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    updated_at: Annotated[str, StringConstraints(max_length=64)]

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class ReadQuery(_Doc):
    """The filters of `GET /api/conversations`, exactly as the served route takes them (hosts/conversations.py), and nothing
    else: the deployer builds the URL from these fields, so a request cannot reach another route or add a parameter."""
    feedback: Literal['any', 'up', 'down', 'flag', 'none'] | None = None
    from_: Annotated[str, StringConstraints(pattern=r'^\d{4}-\d{2}-\d{2}$')] | None = Field(None, alias='from')
    to: Annotated[str, StringConstraints(pattern=r'^\d{4}-\d{2}-\d{2}$')] | None = None
    language: Literal['fa', 'en', 'other'] | None = None
    channel: Literal['widget', 'api', 'schedule', 'webhook'] | None = None
    visitor: Literal['signed', 'not_signed'] | None = None
    q: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] | None = None
    cursor: Annotated[str, StringConstraints(max_length=400, pattern=r'^[A-Za-z0-9_-]+$')] | None = None
    run: Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_-]{1,128}$')] | None = None   # One root run's conversation
    signal: Literal['unsure'] | None = None   # Only conversations with an answer the agent itself was unsure about
    # A visitor's conversation by its outcome (hosts/conversations.py:Outcome)
    outcome: Literal['all', 'answered', 'resolved', 'said_no', 'unconfirmed', 'handed_off', 'not_picked_up', 'failed',
                     'unfinished', 'solved', 'unhappy'] | None = None   # The inbox's solved and unhappy lists
    tag: Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9_]{0,31}$')] | None = None   # One conversation tag's id

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    @field_validator('q')
    @classmethod
    def _plain(cls, value: str | None) -> str | None:
        if value is not None and '\x00' in value:
            raise ValueError('a search text holds no NUL')
        return value

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True, exclude_none=True)


HOOK_TRIGGER = re.compile(r'^wh_[0-9a-f]{32}$')
HOOK_DELIVERY = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')
# PROPOSED (docs/REFERENCE-PARAMETERS.md, "Webhooks in"): the largest raw body a webhook takes; it reaches the model whole (or the
# fields chosen), so it is far below Hermes's 1 MiB (gateway/platforms/webhook.py `max_body_bytes`)
HOOK_BODY_BYTES = 64 * 1024
HOOK_INSTRUCTION_CHARS = 2000    # PROPOSED: the instruction the staff write for the agent, a short paragraph
HOOK_NAME_CHARS = 60             # PROPOSED: a trigger's name, one line in the Studio and the run's input
MAX_HOOK_REQUEST_BYTES = 2 * HOOK_BODY_BYTES + 16 * 1024   # the data re-serialised (escapes can grow it) plus the instruction


class HookStart(_Doc):
    """One accepted webhook delivery, as the platform hands it to the served agent (`POST /api/hook-starts`, through the
    deployer's staff token). The name and the instruction are what the client's staff wrote in the Studio; `data` is the body
    the outside system sent (or its chosen top-level fields): data, never instructions (`hosts/hook_starts.py` frames it)."""
    trigger_id: Annotated[str, StringConstraints(strict=True, pattern=HOOK_TRIGGER.pattern)]
    delivery_id: Annotated[str, StringConstraints(strict=True, pattern=HOOK_DELIVERY.pattern)]
    name: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=HOOK_NAME_CHARS)]
    instruction: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=HOOK_INSTRUCTION_CHARS)]
    data: Any = None

    model_config = ConfigDict(extra='forbid', frozen=True)


TOKEN_SEALED_CHARS = 16384   # NET-NEW: a sealed access token (mcp_oauth.MAX_TOKEN_CHARS, 8 KiB) in base64 with its envelope


class TokenDone(_Doc):
    """The platform's answer to one live agent's ask for the access token of a sign-in (`hosts/mcp_token_platform.py`). The token
    is in the spool only sealed to the deployer (`golive_seal`, bound to this read's request id, the workspace and the ask), so the
    spool still holds no secret in clear; `expires_in` is how long the agent may use it. A refusal carries the platform's own one
    line, never a server's words."""
    outcome: Literal['token', 'refused']
    sealed: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=TOKEN_SEALED_CHARS)] | None = Field(
        None, repr=False)
    expires_in: Annotated[int, Field(strict=True, ge=1)] | None = None
    message: Annotated[str, StringConstraints(max_length=400, pattern=r'^[^\x00-\x1f\x7f]*$')] | None = None

    @model_validator(mode='after')
    def _shape(self) -> 'TokenDone':
        if (self.outcome == 'token') != (self.sealed is not None and self.expires_in is not None):
            raise ValueError('a token answer carries the sealed token and its life, and only it does')
        if self.outcome == 'refused' and (self.sealed is not None or self.expires_in is not None):
            raise ValueError('a refusal carries no token')
        return self


class ReadRequest(_Doc):
    """One read of a live agent's conversations (the module docstring), or (RF-53) of its staff desk (`desk`), or one
    staff decision on a card of that desk (`decide`). Ids, filters and a decision only; never a secret.
    `client_id` is the platform client of the workspace's owner: the deployer serves the read only for a workspace whose
    live state was written for that same client. A `decide` is written only by the Studio's route handling the signed-in
    staff member's own request (`hosts/live_inbox.py`); it names the card's `revision` and the `digest` of the action shown,
    and the served route checks both again (another digest, a stale revision, a decided or expired card: 409). A `hook`
    is one webhook delivery the platform accepted (`hosts/webhooks.py`), handed to the served agent's `POST /api/hook-starts`."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=READ.pattern)]
    client_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    workspace_id: _Workspace
    op: Literal['list', 'detail', 'desk', 'decide', 'rules', 'rule_add', 'rule_change', 'hook', 'outbox', 'outbox_done', 'calls',
                'numbers', 'token_asks', 'token_done', 'resolve']
    session_id: Annotated[str, StringConstraints(strict=True, pattern=r'^cv_[0-9a-f]{32}$')] | None = None   # a handle (hosts/conversations.py:HANDLE)
    # `calls` reads the tool calls of one turn (`run_id`, a root run of the conversation `session_id`; hosts/turn_calls.py)
    run_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9_-]{1,128}$')] | None = None
    query: ReadQuery = ReadQuery()
    requested_at: Annotated[str, StringConstraints(max_length=64)]
    approval_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9_-]{1,128}$')] | None = None
    decision: Literal['approve', 'deny'] | None = None
    revision: Annotated[int, Field(ge=0, strict=True)] | None = None
    digest: Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{64}$')] | None = None
    # `resolve` says what became of one write nobody could confirm (`op_id`), bound to the `digest` shown. Written only by the
    # Studio's route handling the signed-in owner's own request (`hosts/live_inbox.py`), as a `decide` is.
    op_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9_-]{1,128}$')] | None = None
    resolution: Literal['applied', 'not_applied'] | None = None
    note: Annotated[str, StringConstraints(max_length=500, pattern=r'^[^\x00-\x1f\x7f]*$')] | None = None
    # Approval rules. `rules` reads them; `rule_add` makes one from a card (`rule.from_approval`) for the Studio member
    # `rule.set_by`; `rule_change` switches one on or off or deletes it at the `revision` shown.
    rule: RuleAdd | None = None
    rule_id: Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{32}$')] | None = None
    rule_state: Literal['on', 'off', 'deleted'] | None = None
    hook: HookStart | None = None
    # The platform sends a Go live agent's email. `outbox` reads the sends it waits on; `outbox_done` gives the
    # platform's answer for one send (`relay_key`). Written only by the platform's relay (hosts/email_platform.py).
    relay_key: Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{32}$')] | None = None
    relay: RelayAnswer | None = None
    # A live agent's sign-in to an MCP server: `token_asks` reads the asks it waits on; `token_done` gives the platform's answer
    # for one ask (`token_key`). Written only by the platform's token relay (hosts/mcp_token_platform.py).
    token_key: Annotated[str, StringConstraints(strict=True, pattern=r'^[0-9a-f]{32}$')] | None = None
    token: TokenDone | None = None

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    @model_validator(mode='after')
    def _shape(self) -> 'ReadRequest':
        if (self.op == 'token_done') != (self.token_key is not None and self.token is not None):
            raise ValueError('only an answer for one ask names the ask and the answer, and it names both')
        if self.op != 'token_done' and (self.token_key is not None or self.token is not None):
            raise ValueError('only an answer for one ask names an ask')
        if (self.op in ('detail', 'calls')) != (self.session_id is not None):
            raise ValueError('a detail read names its session and a list read names none')
        if (self.op == 'calls') != (self.run_id is not None):
            raise ValueError('a read of the calls names its turn, and only it does')
        if self.op == 'numbers':
            # The numbers of a period name its first and last day, and nothing else
            if set(self.query.dump()) != {'from', 'to'}:
                raise ValueError('a numbers read names its first and last day only')
        elif self.op != 'list' and self.query.dump():
            raise ValueError('only a list read has filters')
        deciding, resolving = (self.approval_id, self.decision), (self.op_id, self.resolution)
        if self.op == 'decide' and (None in deciding or self.digest is None or self.revision is None):
            raise ValueError('a decision names its card, the decision, the revision and the digest shown')
        if self.op != 'decide' and any(item is not None for item in deciding):
            raise ValueError('only a decision names a card')
        if self.op == 'resolve' and (None in resolving or self.digest is None):
            raise ValueError('a resolution names its write, what happened and the digest shown')
        if self.op != 'resolve' and any(item is not None for item in resolving):
            raise ValueError('only a resolution names a write')
        if self.op not in ('decide', 'resolve') and (self.digest is not None or self.note is not None):
            raise ValueError('only a decision or a resolution carries a digest or a note')
        if (self.op == 'rule_add') != (self.rule is not None):
            raise ValueError('only a new rule carries a rule')
        changing = (self.rule_id, self.rule_state)
        if self.op == 'rule_change' and (None in changing or self.revision is None):
            raise ValueError('a rule change names the rule, its new state and the revision shown')
        if self.op != 'rule_change' and any(item is not None for item in changing):
            raise ValueError('only a rule change names a rule')
        if self.op not in ('decide', 'rule_change') and self.revision is not None:
            raise ValueError('only a decision or a rule change names a revision')
        if (self.op == 'hook') != (self.hook is not None):
            raise ValueError('a webhook start carries its delivery, and only it does')
        if (self.op == 'outbox_done') != (self.relay_key is not None and self.relay is not None):
            raise ValueError('only an answer for one send names the send and the answer, and it names both')
        if self.op != 'outbox_done' and (self.relay_key is not None or self.relay is not None):
            raise ValueError('only an answer for one send names a send')
        return self

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True, exclude_none=True)


class ReadResult(_Doc):
    """The deployer's answer to one read: the served route's JSON (`ok`), or a named refusal. A refusal carries a reason code
    and no text of any conversation."""
    schema_version: Literal[1] = Field(1, alias='schema')
    request_id: Annotated[str, StringConstraints(strict=True, pattern=READ.pattern)]
    outcome: Literal['ok', 'refused']
    http_status: int | None = None                  # ok: 200, or 404 (the served agent has no such conversation)
    reason: Literal['not_live', 'bad_request', 'other_client', 'too_large', 'unavailable', 'not_supported'] | None = None
    body: dict | None = None

    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True)

    def dump(self) -> dict:
        return self.model_dump(mode='json', by_alias=True)


class GroupNotHeld(PermissionError):
    """`atomic_write` could not give the file to `group`: this process is not a member of it (a PermissionError from the temp file or the
    replace is the folder's, not this)."""


def atomic_write(path: Path, data: bytes | str, *, mode: int = 0o644, group: int | None = None) -> None:
    """Temp file beside `path` (0600 from creation), fchmod to `mode`, `group` (a gid the process belongs to) when given, write,
    fsync, replace, fsync the folder. Copied from hermes-agent@0a374d16 utils.py:_atomic_write (L289), without its
    owner/symlink handling; the group is 05.58's (a result file the app's container reads through its `group_add`)."""
    path = Path(path)
    raw = data.encode('utf-8') if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.stem}_', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            os.fchmod(handle.fileno(), mode)
            if group is not None:
                try:
                    os.fchown(handle.fileno(), -1, group)
                except PermissionError as refused:
                    raise GroupNotHeld(*refused.args) from None
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        folder = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, *, limit: int = MAX_STATE_BYTES) -> dict | None:
    """The JSON object at `path`, or None when it is missing, too large, unreadable, not an object or not a regular file.
    The spool is written by two parties, one of which (the app's container) is not trusted with the deployer's reads: the
    file is opened without following a link and without blocking (a FIFO opens at once and is refused by `fstat`, a directory
    likewise), and read to at most `limit` bytes, so nothing left in the folder can stall or crash a reader."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    if size > limit:
        return None
    try:
        value = json.loads(b"".join(chunks).decode("utf-8"))
    except ValueError:      # not UTF-8, not JSON
        return None
    return value if isinstance(value, dict) else None


def deployer_alive(state_dir: Path, *, now: datetime | None = None) -> bool:
    """Whether the deployer's heartbeat is newer than `DEPLOYER_STALE_S` (Hermes's `runtime_status_is_stale`)."""
    return alive(state_dir, DEPLOYER_FILE, now=now)


def alive(state_dir: Path, beat_file: str, *, now: datetime | None = None) -> bool:
    """Whether that heartbeat is newer than `DEPLOYER_STALE_S`: the deployer's, or the download builder's."""
    beat = read_json(Path(state_dir) / beat_file)
    try:
        stamp = datetime.fromisoformat(str((beat or {})['updated_at']))
    except (KeyError, TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        return False
    return ((now or datetime.now(timezone.utc)) - stamp).total_seconds() <= DEPLOYER_STALE_S
