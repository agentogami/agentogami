"""/ Issue #134 (docs/refactor/specs/model-route.md §1, §3, §5; phase 1): the operator's model-route policy for the Go live deployer.

Where a live agent's model calls go is the operator's choice, per deployment: by default on the server's own managed model services,
or, opt-in, only on a direct route in a named region for customer agents. It lives in a SIBLING file at a fixed path, `golive.routes.yaml`, beside the file given as `--config`:

    policy: client                  # managed | client | test   (no file reads as `managed`; an unusable file reads as `client`)
    exceptions:                     # customer agents allowed on the gateway, each bound to its workspace AND its client
      ws_0123456789ab: {client_id: acme, label: agent-aqt4aa, reason: "live client agent until its switch card",
                        card: model-gateway-route, since: 2026-11-19}

The policy decides what a customer agent with no direct route (below) gets:

- `managed`, the default when there is no routes file: it goes live on the server's own managed model services, the same gateway route
  internal agents use, with no named region; the route record, Studio and the export say exactly that. A person who built an agent can
  take it live with no operator step. A direct route assigned to a workspace still wins, and a deployments file that is there but
  unusable, or an assignment whose route is refused, still refuses the serve: it never falls back to the managed route.
- `client`, the named-region rule, opt-in: it is refused unless an exception names its workspace and client. For a server whose
  customer agents must each run in a named region (a contract client's deployment). A routes file that is there but unusable, or one
  that names no policy, reads as `client` (the operator meant something, so it fails closed).
- `test`: everything serves on the gateway (a test server). Not allowed with `env: prod`.

Neither `DeployerConfig` nor `ServeState` changes (both are `extra='forbid'`), so the previous image ignores the file and a rollback
keeps working (spec I1); an older image reads `policy: managed` as an unknown word, so after a rollback it refuses customer serves
(fail closed), and it reads no file as `client`. Nothing in a spool request can add an exception or change the policy: `ServeRequest`
carries no such field, and the app's side of the spool is no operator.

This module holds only data and pure functions: the file's model, its bounded read, the one sentence a refusal says, Studio's early
check from the deployer's heartbeat, and the route record the deployer publishes for what is serving. The deployer
(`golive_deployer.py`) holds the lock under which every change is logged once. An unknown key makes the file unusable, which refuses
customer serves (fail closed).

Phase 2 (spec §2, §3 item 4): the direct routes and the workspaces assigned to them are a SECOND sibling file,
`golive.deployments.yaml`, so `golive.routes.yaml` stays exactly phase 1's and a phase-1 image after a rollback still reads it (its
exceptions keep the live agents serving; the phase-1 image ignores the new file):

    routes:
      eu-acme:
        kind: bedrock                 # bedrock (Mantle) | azure_foundry
        region: eu-central-1          # Bedrock: in the endpoint's hostname; Foundry: as stated by the operator
        client_id: acme               # the client whose account this is: only its workspaces may be assigned to it
        account: acme-aws-eu          # the contract's label, never a secret
        api_key_file: /srv/agentogami/golive/routes/eu-acme.key     # a regular file, no link, 0600
        # resource: acme-eu ; hosted: azure                         # azure_foundry only
        # geo_card: <card>            # allows an `eu.`-style profile (scope geo); `global.` never
        models:                       # every model an export names, by the spec's own provider:model
          "anthropic:claude-sonnet-4-6": {model_id: anthropic.claude-sonnet-4-6, window: 200000, max_output: 8192,
                                                prices: {...}, price_source: ..., price_date: 2026-11-20}
    deployments:
      ws_0123456789ab: eu-acme

Each route is checked when the file is read (`check_route`): one that fails is refused by name with one fixed phrase in the log (no
value of the file), and its workspaces are refused at serve; the others still serve. A file that is there but unusable refuses every
customer serve on a `client` or `managed` server, an exception included (spec section 1's rule; internal agents and `test` servers
keep phase 1);
an absent file is no route. An assignment wins over an exception for the same
workspace (the exception is logged unused) and serves on a `test` server too: it is the operator's explicit word for that workspace.

No reference has a per-deployment residency policy (spec §11, "Benchmark: refusal and exceptions → none"); the bounded, no-follow file
read is `golive_spool.read_json`'s rule.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from agentogami.hosts.golive_spool import WORKSPACE
from agentogami.kernel.compose.deploy import PricesSpec
from agentogami.kernel.gateway import provider_routes

__all__ = ['DEPLOYMENTS_FILE', 'EARLY_READ_BYTES', 'FORBIDDEN', 'GATEWAY_PROVIDER', 'MANAGED_PROVIDER', 'MAX_ASSIGNMENTS', 'MAX_EXCEPTIONS',
           'MAX_ROUTES', 'MAX_ROUTES_BYTES', 'REFUSAL', 'ROUTE_KEY_SECRET', 'ROUTES_FILE', 'DeploymentsFile', 'Deployments', 'DirectRouteSpec',
           'Policy', 'Route', 'RouteException', 'RouteModel', 'RouteRecord', 'RoutesFile', 'Reading', 'check_route', 'early_managed',
           'early_refusal', 'gateway_record', 'read_deployments', 'read_routes', 'routed']

ROUTES_FILE = 'golive.routes.yaml'
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): the same bound as `reach` (golive_deployer.py DeployerConfig.reach).
MAX_EXCEPTIONS = 32
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): 32 exceptions of a few hundred bytes each; bounds the read of an operator file.
MAX_ROUTES_BYTES = 64 * 1024
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): the export's agent.yaml is a few KiB; the cap bounds a read before unpacking.
EARLY_READ_BYTES = 1 << 20
GATEWAY_PROVIDER = 'agentogami test service'     # spec §1 contract line: "agentogami test service, no region" (no customer sees the real service)
# What a gateway route record names under `policy: managed`: the server's own model services, no region (no service name either).
MANAGED_PROVIDER = "this server's managed model services"

Policy = Literal['client', 'managed', 'test']

FORBIDDEN = 'policy: test is not allowed with env: prod'     # NET-NEW start guard (REFERENCE-PARAMETERS "Model routes")

# The one sentence a refused customer serve reads, in Studio's early check and in the deployer's refusal file (spec §3 item 1).
REFUSAL = ('This agent serves customers, so it needs a model route in a named region, and none is set for it on this server. '
           'Ask the operator.')

_Name = Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')]
# The same rule as `SpecRef.client_id` (contracts.py `_Name`: at least one non-space character), so any client id a production workspace
# has can be written as an exception, with a length bound (NET-NEW, REFERENCE-PARAMETERS "Model routes": the bound `ReadRequest.client_id`
# already has). The log shows it escaped (`Reading.line`), so no character in it can split a log line.
_Client = Annotated[str, StringConstraints(strict=True, pattern=r'\S', min_length=1, max_length=128)]
_Reason = Annotated[str, StringConstraints(strict=True, pattern=r'^[^\x00-\x1f\x7f]{1,200}$')]


class _Doc(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class RouteException(_Doc):
    """One customer agent that may stay on the gateway, bound to its workspace (the key it is filed under) and its client. The label,
    reason and card are the operator's own words: the log shows the label and card, never the reason, and a client sees none of them."""
    client_id: _Client
    label: _Name
    reason: _Reason
    card: _Name
    since: date | None = None


class RoutesFile(_Doc):
    # DECISION-NEEDED (phase 2): `extra='forbid'` makes a phase-2 file (`routes`, `deployments`) unusable on a phase-1 image after a rollback,
    # which refuses every customer serve there (fail closed). Decide whether a rollback image should instead read an unknown key as a
    # refusal of that deployment only — see docs/refactor/specs/model-route.md§1 (I1) and §4
    policy: Policy = 'client'        # a file that is there but names no policy is the strict rule; no file at all is `managed`
    exceptions: Annotated[dict[Annotated[str, StringConstraints(strict=True, pattern=WORKSPACE.pattern)], RouteException],
                          Field(max_length=MAX_EXCEPTIONS)] = {}

    @field_validator('exceptions', mode='before')
    @classmethod
    def _empty(cls, value: Any) -> Any:
        return {} if value is None else value      # `exceptions:` with nothing under it


@dataclass(frozen=True)
class Reading:
    """What the file said at one read. No file reads as `managed` (`fingerprint` `missing`); an unusable file reads as `client` with no
    exceptions and `problem` set (a fixed phrase, never a value); `forbidden` is a `policy: test` on a `prod` deployment, read the same
    way. The field defaults are the fail-closed reading."""
    policy: Policy = 'client'
    exceptions: Mapping[str, RouteException] = field(default_factory=dict)
    fingerprint: str = 'missing'       # the file's sha256, or `missing` / `unreadable`: what the log line is kept once per
    problem: str | None = None
    forbidden: bool = False

    @property
    def usable(self) -> bool:
        return self.problem is None

    def covers(self, workspace_id: str, client_id: str) -> RouteException | None:
        """The exception for this workspace AND this client, else None (an exception for another workspace, or the same one filed under
        another client, covers nothing)."""
        found = self.exceptions.get(workspace_id)
        return found if found is not None and found.client_id == client_id else None

    def line(self) -> str:
        """The one log line of this reading: the policy, then the workspace, client, label and card of each exception. No reasons."""
        if not self.usable:
            return f'golive: routes file is not usable ({self.problem}); customer serves are refused'
        if self.fingerprint == 'missing':
            return 'golive: routes: no routes file, policy managed, no exceptions'
        found = '; '.join(f'{wid} client={json.dumps(item.client_id)} label={item.label} card={item.card}'
                          for wid, item in sorted(self.exceptions.items())) or 'none'
        return f'golive: routes policy {self.policy}; exceptions: {found}'


def _unusable(problem: str, fingerprint: str = 'unreadable', *, forbidden: bool = False) -> Reading:
    return Reading(problem=problem, fingerprint=fingerprint, forbidden=forbidden)


_FIELDS = frozenset({'policy', 'exceptions', 'client_id', 'label', 'reason', 'card', 'since'})


def _places(error: ValidationError) -> str:
    """The places in the file that are wrong, by the schema's own field names; a workspace key or any other key of the operator's is shown
    as `<workspace>` or `<key>`, never as written (it would go to the log)."""
    found = set()
    for item in error.errors():
        loc, parts = item['loc'], []
        for number, part in enumerate(loc):
            if number == 1 and loc[0] == 'exceptions':
                parts.append('<workspace>')
            else:
                parts.append(str(part) if isinstance(part, int) or part in _FIELDS else '<key>')
        found.add('.'.join(parts) or 'file')
    return ', '.join(sorted(found))[:300]


def _read_bounded(path: Path) -> tuple[Any, str] | str:
    """`(the parsed YAML, its sha256)` of the operator file at `path`, read without following a link and at most MAX_ROUTES_BYTES, or
    the fixed phrase of what is wrong with it. A missing file is `missing`. Never raises."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'it cannot be opened, or it is a link'
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return 'it is not a regular file'
        if info.st_size > MAX_ROUTES_BYTES:
            return 'it is larger than 64 KiB'
        raw = b''.join(iter(lambda: os.read(fd, 65536), b''))
    except OSError:
        return 'it cannot be read'
    finally:
        os.close(fd)
    if len(raw) > MAX_ROUTES_BYTES:
        return 'it is larger than 64 KiB'
    try:
        return yaml.safe_load(raw.decode('utf-8')), hashlib.sha256(raw).hexdigest()
    except UnicodeDecodeError:
        return 'it is not UTF-8 text'
    except yaml.YAMLError:
        return 'it is not valid YAML'
    except Exception:       # a deeply nested file is a RecursionError in the parser
        return 'it is too deeply nested to read'


def read_routes(path: Path | None, env: str | None = None) -> Reading:
    """The routes file at `path`, read without following a link and at most MAX_ROUTES_BYTES. Never raises: a missing file (or no
    path) is `managed` with no exceptions, anything else wrong with it is unusable (`client`, no exceptions, `problem` named). `env` is the deployer's:
    `policy: test` with `env: prod` is unusable, so a file edited to `test` under a running production deployer is never honoured."""
    if path is None:
        return Reading(policy='managed')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Reading(policy='managed')
    except OSError:
        return _unusable('it cannot be opened, or it is a link')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return _unusable('it is not a regular file')
        if info.st_size > MAX_ROUTES_BYTES:
            return _unusable('it is larger than 64 KiB')
        raw = b''.join(iter(lambda: os.read(fd, 65536), b''))
    except OSError:
        return _unusable('it cannot be read')
    finally:
        os.close(fd)
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) > MAX_ROUTES_BYTES:
        return _unusable('it is larger than 64 KiB', digest)
    try:
        value = yaml.safe_load(raw.decode('utf-8'))
    except UnicodeDecodeError:
        return _unusable('it is not UTF-8 text', digest)
    except yaml.YAMLError:
        return _unusable('it is not valid YAML', digest)
    except Exception:       # a deeply nested file is a RecursionError in the parser: unusable, never a crash of the deployer
        return _unusable('it is too deeply nested to read', digest)
    if not isinstance(value, dict):
        return _unusable('it is not a mapping', digest)
    try:
        parsed = RoutesFile.model_validate(value)
    except ValidationError as error:
        return _unusable(f'refused at: {_places(error)}', digest)
    except Exception:
        return _unusable('it is too deeply nested to read', digest)
    if parsed.policy == 'test' and env == 'prod':
        return _unusable(FORBIDDEN, digest, forbidden=True)
    return Reading(policy=parsed.policy, exceptions=dict(parsed.exceptions), fingerprint=digest)


def routed(request_audience: str | None, agent_audience: str | None) -> bool:
    """A serve is routed unless BOTH the request and `agent.yaml` say `internal` (spec §3 item 1, Issue #134 item 2; a disagreement, or
    a missing audience on either side, is routed: fail closed)."""
    # Decided (owner, card `al-model-route-questions`, 2026-11-19; Q1): a client's staff-only agent (internal on both sides) keeps
    # the gateway; only customer-facing agents must leave it. docs/refactor/specs/model-route.md §9 Q1.
    return not (request_audience == 'internal' and agent_audience == 'internal')


def early_refusal(beat: Mapping[str, Any] | None, workspace_id: str, audience: str | None) -> str | None:
    """Studio's early check (spec §3 item 2): the refusal sentence for an agent that is not internal when the deployer's heartbeat
    says the serve would be refused, else None. Under `client`: no usable direct route and no exception names this workspace. Under
    `client` and `managed` alike: the deployments file is there but unusable (`deployments_usable: false`), or this workspace is assigned
    to a route the checks refused (`assigned_refused`). A heartbeat without `policy` (an older deployer) or none at all means no early
    check, and one without the two deployments keys refuses no more than before: the deployer still decides. The client id is the
    deployer's to match (the heartbeat carries workspace ids only)."""
    if not isinstance(beat, Mapping) or beat.get('policy') not in ('client', 'managed') or audience == 'internal':
        return None
    deployments = beat.get('deployments')     # phase 2: a workspace assigned to a usable direct route
    if isinstance(deployments, Mapping) and workspace_id in deployments:
        return None
    if beat.get('deployments_usable') is False:
        return REFUSAL
    refused = beat.get('assigned_refused')
    if isinstance(refused, list) and workspace_id in refused:
        return REFUSAL
    if beat.get('policy') == 'managed':
        return None
    exceptions = beat.get('exceptions')
    if isinstance(exceptions, list) and workspace_id in exceptions:
        return None
    return REFUSAL


def early_managed(beat: Mapping[str, Any] | None, workspace_id: str, audience: str | None) -> bool:
    """Whether, by the deployer's heartbeat, a Go live of this customer agent would be served on the server's managed model services:
    the policy is `managed`, the serve would not be refused, and no usable direct route is assigned to the workspace."""
    if not isinstance(beat, Mapping) or beat.get('policy') != 'managed' or audience != 'customer':
        return False
    deployments = beat.get('deployments')
    if isinstance(deployments, Mapping) and workspace_id in deployments:
        return False
    return early_refusal(beat, workspace_id, audience) is None


class RouteRecord(BaseModel):
    """What one version is routed through: `versions/<rid>/route.json`, and for the version serving, `state/<workspace>.route.json`
    (spec §5). A new file, so `ServeState` and the previous app are unchanged. Phase 1 has only the gateway; the direct fields are phase
    2's and are empty here. The reader ignores keys it does not know, so a later deployer's record still reads."""
    model_config = ConfigDict(extra='ignore', frozen=True, populate_by_name=True)
    schema_version: Literal[1] = Field(1, alias='schema')
    kind: Literal['gateway', 'direct'] = 'gateway'
    provider: str | None = GATEWAY_PROVIDER
    region: str | None = None
    scope: Literal['none', 'region', 'geo', 'stated'] = 'none'
    account: str | None = None
    models: dict[str, str] = {}              # role -> the spec's model id
    exception: dict[str, str] | None = None   # label, reason, card
    policy: Policy = 'client'
    # An agent on its owner's own key: the provider rows the deployer rewrote to the egress proxy (`Deployer._byok_rows`); every
    # role whose model sits on one of them answers with the owner's model. Empty for an agent on the platform's models.
    own_key_rows: list[str] = []

    def dump(self) -> dict:
        # left out when empty: the record of an agent on the platform's models is written as before
        return self.model_dump(mode='json', by_alias=True, exclude=None if self.own_key_rows else {'own_key_rows'})


def gateway_record(policy: str, exception: dict[str, str] | None = None) -> RouteRecord:
    """The record of a serve on the gateway route under `policy`: under `managed` it names the server's managed model services, else
    the test service. Never a region."""
    return RouteRecord(policy=policy, exception=exception, provider=MANAGED_PROVIDER if policy == 'managed' else GATEWAY_PROVIDER)


def agent_models(agent: Mapping[str, Any]) -> dict[str, str]:
    """`{role: model id}` of an exported `agent.yaml`'s `models` (the main model of each role); anything not shaped like that is left out."""
    found = agent.get('models')
    if not isinstance(found, dict):
        return {}
    named = {}
    for role, item in found.items():
        model = item.get('model') if isinstance(item, dict) else None
        if isinstance(role, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', role) and isinstance(model, str) and len(model) <= 200:
            named[role] = model
    return named


# ---- phase 2: direct routes and the workspaces assigned to them (`golive.deployments.yaml`) --------------------------

DEPLOYMENTS_FILE = 'golive.deployments.yaml'
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): the same bound as the exceptions (spec §8: "at most 32 exceptions and 32 routes").
MAX_ROUTES = 32
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): an assignment is one short line; the 64 KiB read bound holds about this many.
MAX_ASSIGNMENTS = 1024
# NET-NEW (REFERENCE-PARAMETERS "Model routes"): an export names a few models (main, its fallbacks, embedding, summarizer, judge).
MAX_ROUTE_MODELS = 32
ROUTE_KEY_SECRET = 'model_route_key'      # the SecretRef a routed agent's provider rows name; its value is in that agent's `route.env` only

_SpecModel = Annotated[str, StringConstraints(strict=True, max_length=200,
                                              pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._/-]*$')]
_Workspace = Annotated[str, StringConstraints(strict=True, pattern=WORKSPACE.pattern)]


class RouteModel(_Doc):
    """One model of the spec on this route: the route's own model id and its terms on this account (the deploy row's fields; the
    route's are the verified ones, so they replace what the export carried)."""
    model_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    window: Annotated[int, Field(strict=True, gt=0)]
    max_output: Annotated[int, Field(strict=True, gt=0)]
    prices: PricesSpec
    price_source: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    price_date: date

    def row(self) -> dict:
        """The deploy file's model row (`kernel/compose/deploy.py` `DeployModelSpec`), without the id."""
        return self.model_dump(mode='json', exclude={'model_id'})


class DirectRouteSpec(_Doc):
    """One direct route as the operator wrote it. `region` is optional here so that its absence is that route's own refusal, by
    name (`check_route`), not an unusable file."""
    kind: Literal['bedrock', 'azure_foundry']
    region: Annotated[str, StringConstraints(strict=True, max_length=64)] | None = None
    client_id: _Client
    account: _Name
    api_key_file: Path
    resource: Annotated[str, StringConstraints(strict=True, max_length=64)] | None = None
    hosted: Literal['azure'] | None = None
    geo_card: _Name | None = None
    models: Annotated[dict[_SpecModel, RouteModel], Field(min_length=1, max_length=MAX_ROUTE_MODELS)]


class DeploymentsFile(_Doc):
    routes: Annotated[dict[_Name, DirectRouteSpec], Field(max_length=MAX_ROUTES)] = {}
    deployments: Annotated[dict[_Workspace, _Name], Field(max_length=MAX_ASSIGNMENTS)] = {}

    @field_validator('routes', 'deployments', mode='before')
    @classmethod
    def _empty(cls, value: Any) -> Any:
        return {} if value is None else value

    @model_validator(mode='after')
    def _assigned_routes_exist(self) -> DeploymentsFile:
        if any(name not in self.routes for name in self.deployments.values()):
            raise ValueError('an assignment names a route this file does not have')
        return self


@dataclass(frozen=True)
class Route:
    """A route that passed `check_route`: its spec, the endpoint the deploy rows get, and its scope (spec §1, I5)."""
    name: str
    spec: DirectRouteSpec
    base_url: str
    scope: Literal['region', 'geo', 'stated']

    @property
    def provider(self) -> str:
        return provider_routes.provider_words(self.spec.kind)

    def record(self, policy: str) -> RouteRecord:
        return RouteRecord(kind='direct', provider=self.provider, region=self.spec.region, scope=self.scope, account=self.spec.account,
                           policy=policy)


# What each refused model id says in the log, from the refusal's structure (`RouteRefused.rule`), never its text: no value of the file.
_MODEL_RULES = {
    'not_bedrock_id': 'a model id is not a Bedrock Anthropic id (anthropic.<model>)',
    'global': 'a model id is a global profile, which names no region',
    'geo': 'a model id is a geo profile the account card has not allowed (geo_card)',
    'bedrock_id': 'a model id is a Bedrock id on a Foundry route',
}


def _key_file_problem(path: Path) -> str | None:
    """Why the route's key file cannot be used, without reading it: missing, a link, not a regular file, or readable by others."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return 'its key file is missing'
    except OSError:
        return 'its key file cannot be read'
    if stat.S_ISLNK(info.st_mode):
        return 'its key file is a link'
    if not stat.S_ISREG(info.st_mode):
        return 'its key file is not a regular file'
    if info.st_mode & 0o077:
        return 'its key file is not 0600 (others than its owner may read it)'
    return None


def check_route(name: str, spec: DirectRouteSpec) -> Route | str:
    """The usable route, or the one fixed phrase saying why it is refused (spec §3 item 4). The host and model-id rules are the
    gateway's own (`kernel/gateway/provider_routes.py`, rule 8)."""
    routes = provider_routes
    if spec.region is None:
        return 'no region'
    try:
        if spec.kind == 'bedrock':
            if spec.resource is not None or spec.hosted is not None:
                return 'a bedrock route takes no resource or hosted'
            routes.bedrock_region(spec.region)
            base_url = routes.mantle_base_url(spec.region)
        else:
            if spec.hosted != 'azure':
                return 'an azure_foundry route needs hosted: azure'
            if spec.resource is None:
                return 'an azure_foundry route needs its resource'
            routes.azure_region(spec.region)
            base_url = routes.foundry_base_url(spec.resource)
    except routes.RouteRefused as refused:
        return {'region': f'region is not a{"n Azure" if spec.kind != "bedrock" else " Bedrock"} region code',
                'resource': 'resource is not a Foundry resource name'}.get(refused.rule, 'its endpoint is refused')
    scopes = set()
    for model in spec.models.values():
        try:
            scopes.add(routes.model_scope(spec.kind, model.model_id, geo_allowed=spec.geo_card is not None))
        except routes.RouteRefused as refused:
            return _MODEL_RULES.get(refused.rule, 'a model id is not a model id')
    problem = _key_file_problem(spec.api_key_file)
    if problem is not None:
        return problem
    scope = 'stated' if spec.kind == 'azure_foundry' else 'geo' if 'geo' in scopes else 'region'
    return Route(name=name, spec=spec, base_url=base_url, scope=scope)


@dataclass(frozen=True)
class Deployments:
    """What `golive.deployments.yaml` said at one read: the usable routes, the refused ones (name -> fixed phrase) and the assignments.
    An unusable file reads as no route and no assignment, `problem` named; the deployer then refuses every customer serve on a
    `client` server (an absent file is no route, and phase 1 decides)."""
    routes: Mapping[str, Route] = field(default_factory=dict)
    refused: Mapping[str, str] = field(default_factory=dict)
    assignments: Mapping[str, str] = field(default_factory=dict)
    fingerprint: str = 'missing'
    problem: str | None = None

    @property
    def usable(self) -> bool:
        return self.problem is None

    def refused_assignments(self) -> list[str]:
        """The workspaces assigned to a route the checks refused (each is refused at serve, whatever the policy)."""
        return sorted(wid for wid, name in self.assignments.items() if name not in self.routes)

    def heartbeat(self) -> dict[str, dict[str, str | None]]:
        """Each assigned workspace whose route is usable, with the route's kind and region: no path, key, account or client."""
        return {wid: {'kind': self.routes[name].spec.kind, 'region': self.routes[name].spec.region}
                for wid, name in sorted(self.assignments.items()) if name in self.routes}

    def lines(self) -> list[str]:
        """The log lines of this reading: one summary, then one per refused route. No reasons of the operator, no paths, no keys."""
        if not self.usable:
            return [f'golive: deployments file is not usable ({self.problem}); customer serves on a client or managed server are refused']
        if self.fingerprint == 'missing':
            return ['golive: deployments: no deployments file, no direct route']
        routes = '; '.join(f'{name} ({route.spec.kind} {route.spec.region}, client={json.dumps(route.spec.client_id)}, '
                           f'account={route.spec.account})' for name, route in sorted(self.routes.items())) or 'none'
        assigned = ', '.join(f'{wid} -> {name}' for wid, name in sorted(self.assignments.items())) or 'none'
        return [f'golive: deployments: routes {routes}; assignments: {assigned}',
                *(f'golive: route {name} refused: {why}; the workspaces assigned to it are refused'
                  for name, why in sorted(self.refused.items()))]


def read_deployments(path: Path | None) -> Deployments:
    """The deployments file at `path`, with `read_routes`'s reading rules (no link, at most 64 KiB, never raises). A missing file is
    no route and no assignment; anything else wrong with it is unusable (no assignment holds, and the deployer refuses every customer
    serve on a `client` server, review of bc09e177)."""
    if path is None:
        return Deployments()
    found = _read_bounded(path)
    if found == 'missing':
        return Deployments()
    if isinstance(found, str):
        return Deployments(problem=found, fingerprint='unreadable')
    value, digest = found
    if value is None:
        value = {}
    if not isinstance(value, dict):
        return Deployments(problem='it is not a mapping', fingerprint=digest)
    try:
        parsed = DeploymentsFile.model_validate(value)
    except ValidationError as error:
        names = {'routes', 'deployments', 'kind', 'region', 'client_id', 'account', 'api_key_file', 'resource', 'hosted', 'geo_card',
                 'models', 'model_id', 'window', 'max_output', 'prices', 'price_source', 'price_date', 'currency', 'input', 'output',
                 'cache_read', 'cache_write'}
        places = sorted({'.'.join(str(part) if isinstance(part, int) or part in names else '<key>' for part in item['loc']) or 'file'
                         for item in error.errors()})
        return Deployments(problem=f'refused at: {", ".join(places)[:300]}', fingerprint=digest)
    except Exception:
        return Deployments(problem='it is too deeply nested to read', fingerprint=digest)
    usable, refused = {}, {}
    for name, spec in parsed.routes.items():
        checked = check_route(name, spec)
        if isinstance(checked, Route):
            usable[name] = checked
        else:
            refused[name] = checked
    return Deployments(routes=usable, refused=refused, assignments=dict(parsed.deployments), fingerprint=digest)
