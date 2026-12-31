"""W7a: a connector recipe, the brain's draft of a client's web API made into read tools of the HTTP kit (finding B1-02;
(1), (2); work items 04.09, 05.38 and 05.44; (2); design section 8.3 and section 12.7). The declaration's
grammar and its inert tools are `agentogami/connector_recipes.py` (compose reads them; it may import no adapter); this
module drafts a declaration, decodes it into the kit's own types, and makes a call or the key's test.

`declaration_of` turns an inert draft of `spec_import` (OpenAPI 3 or one curl command) into a closed JSON declaration:
the API's base URL, its one auth slot (a header or query key, Basic's two values, or OAuth2 client credentials), the
selected read operations as tools, the one GET that tests the key (`probe`), and the person whose stored credentials it
uses (`owner`, filled by the host from the authenticated run, never by the model). Each secret is a credential ref
named `<connector>_<slot>`; no value is ever part of a declaration.

The declaration lives in a generated client module, `src/agentogami_conn_<sha256>/__init__.py`, as a kept SQL query does
(`adapters/sql/kept.py`): one JSON literal (data only), its name the hash of the canonical JSON, so the module is read
inertly (`read_source`) and a changed byte refuses. Export, Go live and the appliance carry it as a file of the project,
and its refs as references.

`http_recipe` builds the tools with an inert body; the
host binds the real one (`hosts/http_recipes.py`), which resolves the owner's credentials host-side at each call and
sends one request through `HttpConnector` (`call`). A tool's arguments are the operation's parameters only: no URL,
header, credential or host is an argument.

WR1: an operation that changes data (POST, PUT, PATCH, DELETE) becomes a write tool when the brain
names it in `operations` (the default stays every read). Its JSON body is the draft's template; a form body or a key in the
body is refused in plain words. A write sends once: a 2xx is a success, a documented client error
(`WRITE_REFUSALS`) proves nothing was applied, and anything else (a 5xx, a redirect, a timeout, a dropped connection) is
`uncertain`, which dispatch records as `unknown` and never sends again (I7). `fake_transport` is the fake of the client's
API a self-test sends writes to, built from the same declaration.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import httpx
from pydantic import BaseModel

from agentogami import __version__
from agentogami.adapters.http.connector import (BasicAuth, DeclaredResponse, DestinationContract, HeaderAuth, HttpConnector,
                                              OAuth2ClientCredentials, QueryAuth, TokenCache)
from agentogami.adapters.http.sanitize import REDACTED
from agentogami.adapters.http.web import literal_not_public
from agentogami.connector_recipes import (MAX_TOOLS, PARAM_TYPES as _PARAM_TYPES, PREFIX, REQUEST_TIMEOUT_S, TOOL_TIMEOUT_S,
                                        TEMPLATE as _TEMPLATE, HEADER as _HEADER, WRITE_METHODS, canonical as _canonical,
                                        MAX_KEEP_FIELDS, MAX_SAID_CHARS, check, destinations_of, field_path, fill_path, hosts_of, http_recipe, is_read,
                                        method_override, module_name, origin_of,
                                        read_declaration, read_source, refs_of, source_of, tools_of, version, visitor_reads, runs_answer)
from agentogami.contracts import OutcomeKind, SecretRef, ToolOutcome

__all__ = ["PREFIX", "Recipe", "RecipeRefused", "TOOL_TIMEOUT_S", "WRITE_REFUSALS", "call", "declaration_of", "decode",
           "destinations_of", "fake_transport", "hosts_of", "http_recipe", "is_read", "kept", "method_override", "module_name", "origin_of", "probe",
           "read_declaration", "read_source", "refs_of", "source_of", "tools_of", "version", "visitor_reads"]

_NAME = re.compile(r'[a-z][a-z0-9_]{0,63}')
# NET-NEW: the one name every connector recipe request carries. The kit adds no default headers, so a request had no
# User-Agent at all, and shop firewalls block a request with none or with an HTTP library's. The package version and the
# public site are the product's own (agentogami._version, the site's address); only a header the recipe itself declares
# replaces it (`_request`).
USER_AGENT = f'Agentogami/{__version__} (+https://agentogami.com)'
# NET-NEW (WR1): the client errors that prove a write was not applied, so the model may correct its arguments and call
# again: RFC 9110 section 15.5 (a 4xx is the client's error; the request is refused, not processed) and RFC 6585 for 429.
# Every other answer of a write (a 5xx, a 3xx, an undeclared 4xx such as 408) stays `uncertain`: nothing is
# inferred from a status family beyond these documented meanings. Reads are unaffected (a read's failure is plain).
WRITE_REFUSALS = tuple(DeclaredResponse(name=name, status=status) for name, status in (
    ('bad_request', 400), ('unauthorized', 401), ('forbidden', 403), ('not_found', 404), ('method_not_allowed', 405),
    ('conflict', 409), ('unsupported_media_type', 415), ('unprocessable', 422), ('too_many_requests', 429)))


class RecipeRefused(ValueError):
    """Why a draft cannot become a connector, in plain words for the brain. Never quotes a value of the draft."""


# --- from a draft to a declaration ------------------------------------------------------------------------------------

def _secret(value: Any) -> str | None:
    return value['secret'] if isinstance(value, dict) and set(value) == {'secret'} else None


def _ref(name: str, slot: str) -> str:
    return (name + '_' + slot)[:128]


def _auth_of(spec: dict, tools: list[dict], name: str, chosen: dict | None) -> dict | None:
    """The one auth slot, as refs named for this connector, or RecipeRefused."""
    if chosen is not None:
        kind = chosen.get('kind')
        if kind == 'none':
            return None
        if kind == 'bearer':
            return {'kind': 'header', 'header': 'Authorization', 'scheme': 'Bearer', 'ref': _ref(name, 'token')}
        if kind == 'header' and isinstance(chosen.get('header'), str) and _HEADER.fullmatch(chosen['header']):
            return {'kind': 'header', 'header': chosen['header'], 'scheme': '', 'ref': _ref(name, 'key')}
        if kind == 'query' and isinstance(chosen.get('parameter'), str) and re.fullmatch(r'[A-Za-z0-9_.~-]{1,64}',
                                                                                          chosen['parameter']):
            return {'kind': 'query', 'parameter': chosen['parameter'], 'ref': _ref(name, 'key')}
        if kind == 'basic':
            return {'kind': 'basic', 'username': _ref(name, 'username'), 'password': _ref(name, 'password')}
        if kind == 'oauth2_client_credentials' and isinstance(chosen.get('token_url'), str):
            return {'kind': 'oauth2_client_credentials', 'token_url': chosen['token_url'],
                    'client_id': _ref(name, 'client_id'), 'client_secret': _ref(name, 'client_secret'),
                    'scope': chosen.get('scope') or None,
                    # only when the API reads the token from a header of its own, so every other declaration keeps its hash
                    **({'header': chosen['header']} if chosen.get('header') else {})}
        raise RecipeRefused('auth must be one of: none, bearer, header (with its header name), query (with its '
                            'parameter name), basic, oauth2_client_credentials (with its token_url)')
    drafted = spec.get('auth')
    slots = set()
    for where, mapping in [('header', spec.get('headers') or {})] + [
            (place, tool.get(key) or {}) for tool in tools for place, key in (('query', 'query'), ('header', 'headers'))]:
        for wire, value in mapping.items():
            slot = _secret(value)
            if slot is not None:
                slots.add((where, wire.casefold() if where == 'header' else wire, wire, slot))
    if isinstance(drafted, dict):
        if slots:
            raise RecipeRefused('this API needs more than one key; a connector sends one key, a Basic pair or OAuth2 '
                                'client credentials, so choose the one it uses with auth')
        kind = drafted.get('kind')
        if kind == 'basic':
            return {'kind': 'basic', 'username': _ref(name, _secret(drafted['username'])),
                    'password': _ref(name, _secret(drafted['password']))}
        if kind == 'header':
            return {'kind': 'header', 'header': drafted['header'], 'scheme': drafted.get('scheme', ''),
                    'ref': _ref(name, _secret(drafted['ref']))}
        if kind == 'oauth2_client_credentials':
            return {'kind': kind, 'token_url': drafted['token_url'], 'client_id': _ref(name, _secret(drafted['client_id'])),
                    'client_secret': _ref(name, _secret(drafted['client_secret'])), 'scope': drafted.get('scope')}
        raise RecipeRefused('the drafted authentication is not supported')
    if len({(where, folded) for where, folded, _, _ in slots}) > 1:
        raise RecipeRefused('this API needs more than one key; a connector sends one key, a Basic pair or OAuth2 '
                            'client credentials, so choose the one it uses with auth')
    if not slots:
        return None
    where, _, wire, slot = sorted(slots)[0]
    if where == 'header':
        return {'kind': 'header', 'header': wire, 'scheme': '', 'ref': _ref(name, slot)}
    return {'kind': 'query', 'parameter': wire, 'ref': _ref(name, slot)}


def _param_name(name: str, taken: set[str]) -> str:
    """A parameter name pydantic can hold: not one of BaseModel's own attributes (`json`, `schema`, ...)."""
    if not hasattr(BaseModel, name) and not name.startswith('model_'):
        return name
    candidate, number = name + '_value', 2
    while candidate in taken or hasattr(BaseModel, candidate):
        candidate, number = f'{name}_value_{number}', number + 1
    return candidate


def _body_of(name: str, value: Any, renamed) -> Any:
    """A write's drafted JSON body as its declared template; RecipeRefused for a key inside it."""
    if _secret(value) is not None:
        raise RecipeRefused(f'{name} sends a key in its body; a connector sends its one key through auth only')
    if isinstance(value, dict):
        return {key: _body_of(name, item, renamed) for key, item in value.items()}
    if isinstance(value, list):
        return [_body_of(name, item, renamed) for item in value]
    return renamed(value)


def _tool_of(tool: dict, auth_wires: set[tuple[str, str]]) -> dict:
    """A drafted operation as a declared tool; its secret slots are dropped (the auth slot carries the key)."""
    override = method_override(tool)
    if override is not None:
        raise RecipeRefused(f'{tool["name"]} is a read but sends {override}, which can make a server change data: leave it out')
    if not is_read(tool) and tool['method'] not in WRITE_METHODS:
        raise RecipeRefused(f'{tool["name"]} uses {tool["method"]}, which a connector does not send')
    if 'body' in tool and is_read(tool):
        raise RecipeRefused(f'{tool["name"]} sends a body, which a read connector tool does not')
    if 'body' in tool and (tool.get('body_format') != 'json' or not isinstance(tool['body'], dict)):
        raise RecipeRefused(f'{tool["name"]} sends a form or non-object body; a connector write sends a JSON object')
    renames, taken = {}, set()
    params = []
    for param in tool.get('params') or []:
        if param.get('type') not in _PARAM_TYPES:
            raise RecipeRefused(f'{tool["name"]} has a parameter of an unsupported type')
        new = _param_name(param['name'], taken)
        renames[param['name']] = new
        taken.add(new)
        params.append({'name': new, 'type': param['type'], 'required': bool(param.get('required'))})

    def renamed(value):
        if isinstance(value, str):
            return _TEMPLATE.sub(lambda match: '{' + renames.get(match.group(1), match.group(1)) + '}', value)
        return value

    fields = {}
    for key in ('query', 'headers'):
        kept = {}
        for wire, value in (tool.get(key) or {}).items():
            if _secret(value) is not None:
                where = 'query' if key == 'query' else 'header'
                if (where, wire.casefold() if where == 'header' else wire) not in auth_wires:
                    raise RecipeRefused(f'{tool["name"]} needs a second key; a connector sends one')
                continue
            if not isinstance(value, (str, int, float, bool)):
                raise RecipeRefused(f'{tool["name"]} has a {key[:-1] if key == "headers" else key} value of an '
                                    'unsupported shape')
            kept[wire] = renamed(value) if isinstance(value, str) else value
        fields[key] = kept
    declared = {'name': tool['name'], 'method': tool['method'], 'path': renamed(tool['path']), 'query': fields['query'],
                'headers': fields['headers'], 'params': params}
    if 'body' in tool:
        declared['body'] = _body_of(tool['name'], tool['body'], renamed)
    if 'graphql' in tool:   # the text as it is: no `{name}` in it is ever an argument
        declared['graphql'] = tool['graphql']
        if tool.get('variables'):
            declared['variables'] = _body_of(tool['name'], tool['variables'], renamed)
    if tool.get('description'):
        declared['description'] = tool['description']
    # RF-27 / the document's marks (connector_recipes' grammar checks them when the declaration is decoded)
    if isinstance(tool.get('visitor'), str):
        declared['visitor'] = renames.get(tool['visitor'], tool['visitor'])
    lookup = tool.get('lookup')
    if isinstance(lookup, dict) and isinstance(lookup.get('param'), str):
        declared['lookup'] = {'param': renames.get(lookup['param'], lookup['param']), 'field': lookup.get('field'),
                              **({'single': True} if lookup.get('single') is True else {})}
        _always_given(declared)
    return declared


def _always_given(tool: dict) -> None:
    """A lookup by one identifier is asked by it, so its parameter is required whatever the document says."""
    if tool['lookup'].get('single'):
        tool['params'] = [{**param, 'required': True} if param['name'] == tool['lookup']['param'] else param for param in tool['params']]


def _mark(tools: list[dict], public, keep, lookup, runs) -> None:
    """The caller's `public` operations, the `lookup` of each operation it names and the fields each `keep` names, and the client's
    answer on each write (`runs`), written on the declared tools; RecipeRefused in plain words for one the declaration cannot keep. A tool named by none carries no new key, so its
    connector is unchanged."""
    by_name = {tool['name']: tool for tool in tools}
    for what, names in (('public', public), ('lookup', lookup), ('keep', keep), ('runs', runs)):
        unknown = [str(name)[:64] for name in names if name not in by_name]
        if unknown:
            raise RecipeRefused(f'{what} names {", ".join(unknown[:5])}, which is not one of this connector\'s operations: '
                                + ', '.join(by_name)[:1500])
        writes = [name for name in names if not is_read(by_name[name])]
        if what == 'runs':
            reads = [name for name in names if name not in writes]
            if reads:
                raise RecipeRefused(f'{", ".join(reads[:5])} only reads, so it runs without asking already: runs is for the operations '
                                    'that change data')
        elif writes:
            raise RecipeRefused(f'{", ".join(writes[:5])} changes data, so {what} cannot name it: only a read can be '
                                + {'public': 'public', 'lookup': 'a lookup', 'keep': 'cut to some fields'}[what])
    for name, asked in lookup.items():
        tool = by_name[name]
        if 'visitor' in tool or name in public or ('lookup' in tool and not tool['lookup'].get('single')):
            raise RecipeRefused(f'{name} is public, tied to the signed-in visitor or a lookup with a second factor already, so lookup '
                                'cannot name it too: a read is of one kind')
        known = [param['name'] for param in tool['params'] if param['type'] in ('string', 'integer')]
        if (not isinstance(asked, Mapping) or set(asked) != {'param', 'field'} or asked['param'] not in known
                or not field_path(asked['field'])):
            raise RecipeRefused(f'lookup for {name} is {{"param": the parameter the visitor gives, "field": the answer\'s own field that '
                                'must equal it, a nested one with dots}. The parameters it may name: ' + (', '.join(known)[:1000] or 'none, '
                                'because this operation has no text or whole-number parameter'))
        tool['lookup'] = {'param': asked['param'], 'field': asked['field'], 'single': True}
        _always_given(tool)
    for name in dict.fromkeys(public):
        if 'visitor' in by_name[name] or 'lookup' in by_name[name]:
            raise RecipeRefused(f'{name} reads one person\'s records (it is tied to the visitor or a lookup), so it cannot be '
                                'public too: public is for information anyone may have')
        by_name[name]['public'] = True
    for name, paths in keep.items():
        if (not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= MAX_KEEP_FIELDS or len(set(map(str, paths))) != len(paths)
                or not all(field_path(path) for path in paths)):
            raise RecipeRefused(f'keep for {name} lists 1 to {MAX_KEEP_FIELDS} different fields of the answer by their names, a '
                                'nested one with dots (price.amount); no wildcard')
        by_name[name]['keep'] = list(paths)
    for name, answer in runs.items():
        try:
            runs_answer(answer)
        except ValueError:
            raise RecipeRefused(f'runs for {name} is {{"at_once": true or false, "said": the client\'s own words, at most {MAX_SAID_CHARS} '
                                'characters}') from None
        by_name[name]['runs'] = dict(answer)


def declaration_of(draft: dict, *, name: str, owner: dict, probe: str | None = None,
                   operations: tuple[str, ...] | list[str] | None = None, auth: dict | None = None,
                   public: tuple[str, ...] | list[str] = (), keep: dict[str, list[str]] | None = None,
                   lookup: dict[str, dict] | None = None, runs: dict[str, dict] | None = None) -> dict:
    """The connector declaration of `draft` (a `spec_import` result), or RecipeRefused naming what to change.

    `operations` selects the drafted tools by name, a write only when named (none: every read the draft holds); `probe`
    names the selected read
    that tests the key (it takes no required argument); `auth` replaces the drafted authentication (the brain's choice
    when the document says nothing, or OAuth2 client credentials); `owner` is the host's, from the authenticated run. `public`
    names the reads anyone may call, `keep` the fields of a read's answer its tool returns ({operation: [dotted paths]}), `lookup`
    the reads that show one record by the identifier its owner has ({operation: {'param', 'field'}}), `runs` the client's
    answer on whether an operation that changes data goes through at once or asks him on each call ({operation: {'at_once', 'said'}})."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise RecipeRefused('the connector name is lowercase letters, digits and underscores')
    if not isinstance(owner, dict) or set(owner) != {'client_id', 'tenant_id', 'subject_id'}:
        raise RecipeRefused('the connector has no owner')
    spec = draft.get('spec') if isinstance(draft, dict) else None
    if not isinstance(spec, dict) or not spec.get('base_url'):
        raise RecipeRefused('the draft has no base URL (the address of the API); give the OpenAPI document its '
                            'servers entry or a curl line with a full https URL')
    drafted = [tool for tool in spec.get('tools') or [] if isinstance(tool, dict)]
    by_name = {tool['name']: tool for tool in drafted}
    if operations is None:
        chosen = [tool for tool in drafted if is_read(tool)]
    else:
        missing = [item for item in operations if item not in by_name]
        if missing:
            raise RecipeRefused('the draft has no operation ' + ', '.join(repr(item[:64]) for item in missing[:5])
                                + '; its operations are: ' + ', '.join(sorted(by_name))[:1500])
        chosen = [by_name[item] for item in dict.fromkeys(operations)]
    if not chosen:
        raise RecipeRefused('the draft has no read operation (GET) to make a tool of; name the operations to make tools of')
    if len(chosen) > MAX_TOOLS:
        raise RecipeRefused(f'a connector has at most {MAX_TOOLS} tools; choose them with operations')
    declared_auth = _auth_of(spec, chosen, name, auth)
    auth_wires = set()
    if declared_auth is not None and declared_auth['kind'] in ('header', 'query'):
        wire = declared_auth.get('header') or declared_auth.get('parameter')
        auth_wires.add(('header', wire.casefold()) if declared_auth['kind'] == 'header' else ('query', wire))
    if auth is None and declared_auth is not None and declared_auth['kind'] in ('header', 'query'):
        pass   # the drafted slot is the auth: its occurrences in tools are dropped below
    elif auth is not None:
        auth_wires = {(where, wire) for tool in chosen for key, where in (('query', 'query'), ('headers', 'header'))
                      for wire in ((w.casefold() if where == 'header' else w)
                                   for w, value in (tool.get(key) or {}).items() if _secret(value) is not None)}
    tools = [_tool_of(tool, auth_wires) for tool in chosen]
    _mark(tools, public, keep or {}, lookup or {}, runs or {})
    headers = {}
    for wire, value in (spec.get('headers') or {}).items():
        if _secret(value) is not None:
            continue
        if isinstance(value, str) and wire.lower() not in ('authorization', 'cookie'):
            headers[wire] = value
    if probe is not None and probe not in {tool['name'] for tool in tools if is_read(tool)}:
        raise RecipeRefused(f'the probe {probe[:64]!r} is not one of the connector\'s reads: '
                            + ', '.join(tool['name'] for tool in tools if is_read(tool))[:1500])
    declaration = {'v': 1, 'name': name, 'title': str(draft.get('name') or name)[:80],
                   'owner': {key: str(owner[key]) for key in ('client_id', 'tenant_id', 'subject_id')},
                   'base_url': spec['base_url'], 'auth': declared_auth, 'headers': headers, 'tools': tools,
                   'probe': probe}
    decode(declaration)   # every rule of the grammar and of the kit, here too: a draft that passes is a module that loads
    for url in filter(None, (declaration['base_url'], (declared_auth or {}).get('token_url'))):
        host = httpx.URL(url).host
        if literal_not_public(host):   # a name is judged when it is dialled (web.create_web_client), on every call
            raise RecipeRefused(f'{host} is an address on a private or local network, which the platform cannot reach; give the '
                                'public internet address of the API')
    return json.loads(_canonical(declaration))


# --- decoded into the kit's own types ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Recipe:
    name: str
    title: str
    owner: tuple[str, str, str]
    contract: DestinationContract
    base_path: str
    headers: dict
    tools: tuple[dict, ...]
    probe: str | None
    version: str
    declaration: dict

    def tool(self, name: str) -> dict:
        return next(tool for tool in self.tools if tool['name'] == name)


def _auth(raw: dict | None):
    if raw is None:
        return None
    kind = raw['kind']
    if kind == 'header':
        return HeaderAuth(ref=SecretRef(secret=raw['ref']), header=raw['header'], scheme=raw['scheme'])
    if kind == 'query':
        return QueryAuth(ref=SecretRef(secret=raw['ref']), parameter=raw['parameter'])
    if kind == 'basic':
        return BasicAuth(username=SecretRef(secret=raw['username']), password=SecretRef(secret=raw['password']))
    return OAuth2ClientCredentials(token_url=raw['token_url'], client_id=SecretRef(secret=raw['client_id']),
                                   client_secret=SecretRef(secret=raw['client_secret']), scope=raw['scope'],
                                   header=raw.get('header', 'Authorization'))


def decode(declaration: dict) -> Recipe:
    """The declaration (agentogami/connector_recipes.check) in the kit's own types, whose constructors check the
    destination and the auth again; RecipeRefused when either refuses."""
    try:
        check(declaration)
        url = httpx.URL(declaration['base_url'])
        host = url.host + (f':{url.port}' if url.port else '')
        contract = DestinationContract(scheme=url.scheme, host=host, idempotency_header=None,
                                       auth=_auth(declaration['auth']), refusals=WRITE_REFUSALS)
        owner = declaration['owner']
        return Recipe(declaration['name'], declaration['title'],
                      (owner['client_id'], owner['tenant_id'], owner['subject_id']), contract, url.path.rstrip('/'),
                      dict(declaration['headers']), tuple(declaration['tools']), declaration['probe'],
                      version(declaration), declaration)
    except (KeyError, TypeError, ValueError, AttributeError, httpx.InvalidURL) as error:
        reason = str(error) if 'probe' in str(error) or 'the path of' in str(error) else 'the connector declaration is not valid'
        raise RecipeRefused(reason) from error


# --- a call ---------------------------------------------------------------------------------------------------------

def _request(recipe: Recipe, tool: dict, args: dict) -> tuple[str, dict, dict]:
    def value(name):
        found = args.get(name)
        return None if found is None else str(found).lower() if isinstance(found, bool) else str(found)

    path = recipe.base_path + fill_path(tool, args)
    fields = []
    for mapping in (tool['query'], tool['headers']):
        out, is_header = {}, mapping is tool['headers']
        for wire, template in mapping.items():
            match = _TEMPLATE.fullmatch(template) if isinstance(template, str) else None
            if match is None:
                out[wire] = str(template).lower() if isinstance(template, bool) else str(template)
            elif value(match.group(1)) is not None and not (is_header and wire.lower() == 'user-agent'):
                out[wire] = value(match.group(1))   # an argument never names the caller: only the recipe does
        fields.append(out)
    sent = {**recipe.headers, **fields[1]}
    if not any(name.lower() == 'user-agent' for name in sent):
        sent['User-Agent'] = USER_AGENT
    return path, fields[0], sent


def _body(template: Any, args: dict) -> Any:
    """A write's JSON body: the template with each `{param}` replaced by its argument (an absent one is left out)."""
    if isinstance(template, dict):
        filled = {key: _body(item, args) for key, item in template.items()}
        return {key: item for key, item in filled.items() if item is not _ABSENT}
    if isinstance(template, list):
        return [item for item in (_body(entry, args) for entry in template) if item is not _ABSENT]
    match = _TEMPLATE.fullmatch(template) if isinstance(template, str) else None
    if match is None:
        return template
    return args[match.group(1)] if args.get(match.group(1)) is not None else _ABSENT


_ABSENT = object()


def _sent_body(tool: dict, args: dict) -> dict | None:
    """The JSON body of one call. A GraphQL text goes out as the file has it, with the arguments beside it and never in it."""
    if 'graphql' in tool:
        return {'query': tool['graphql'], 'variables': _body(tool.get('variables', {}), args)}
    return _body(tool['body'], args) if 'body' in tool else None


def _answered(tool: dict, result):
    """The kit's result of a GraphQL request, which an API answers with a 200 also when it could not do it: a failure when `errors` came
    with nothing in `data`. Without `data` nothing ran (GraphQL specification, section 7.1); a change that began and gave
    nothing is `uncertain`, as any lost answer. An answer with some data stays a success: its `errors` stand beside it."""
    body = result.body
    if 'graphql' not in tool or result.kind is not OutcomeKind.SUCCESS or not isinstance(body, dict) or not body.get('errors'):
        return result
    data = body.get('data')
    if any(value is not None for value in data.values()) if isinstance(data, dict) else data is not None:
        return result
    first = body['errors'][0] if isinstance(body['errors'], list) else None
    said = str(first.get('message') or '')[:500] if isinstance(first, dict) else ''
    return replace(result, body=None, error=f'The API answered with an error: {said or "it did not say which"}',
                   kind=OutcomeKind.UNCERTAIN if 'data' in body and not is_read(tool) else OutcomeKind.NO_EFFECT_FAILURE)


def _kept(value: Any, paths: list[list[str]]) -> Any:
    if isinstance(value, list):
        return [_kept(item, paths) for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return None
    out = {}
    for head in dict.fromkeys(path[0] for path in paths):
        if head not in value:
            continue
        found, deeper = value[head], [path[1:] for path in paths if path[0] == head and len(path) > 1]
        plain = not any(isinstance(item, (dict, list)) for item in (found if isinstance(found, list) else [found]))
        if plain and [head] in paths:
            out[head] = found
        elif deeper and isinstance(found, (dict, list)):
            out[head] = _kept(found, deeper)
    return out


def kept(tool: dict, body: Any) -> Any:
    """`body` with only the fields `tool` keeps (`keep`), or as it is for a tool without a list. A path applies to every item of
    a list on its way. Each path ends at a plain value, or a list of them: an object is never kept whole, so a field nobody
    named cannot ride along inside one. A path that is not in the answer is absent, and a text answer is dropped whole."""
    return _kept(body, [path.split('.') for path in tool['keep']]) if tool.get('keep') else body


async def call(recipe: Recipe, tool_name: str, args: dict, *, client: httpx.AsyncClient, secret, env: str,
               tokens: TokenCache | None = None, whole: bool = False, on_result=None) -> ToolOutcome:
    """One call through the kit. A read has no effect, so any answer that is not a success is a plain failure the
    model can act on (its status and the kit's sanitized message). A write (WR1) is sent once: a success, a declared
    refusal or a refusal before sending is what it says; any other answer is `uncertain` (I7). A tool that keeps some fields
    returns only those, cut here so that nothing after this line ever holds the rest; `whole` is for the one caller that checks
    a lookup's factor on the full answer and then cuts it itself (hosts/http_recipes). `on_result` is given the kit's own result
    of the request (for `key_error`), which never becomes part of the outcome."""
    tool = recipe.tool(tool_name)
    try:
        path, params, headers = _request(recipe, tool, args)
    except ValueError as refused:   # a path value that is missing, empty or a dot segment: refused before any request
        return ToolOutcome.no_effect_failure(model_result={'error': 'arguments_refused', 'status': None,
                                                           'message': str(refused)})
    writing = not is_read(tool)
    result = await HttpConnector(client, recipe.contract, secret=secret, env=env, tokens=tokens).send(
        tool['method'], path, timeout_s=REQUEST_TIMEOUT_S, params=params or None, headers=headers or None,
        json_body=_sent_body(tool, args))
    result = _answered(tool, result)
    if on_result is not None:
        on_result(result)
    # The request as the kit sent it (no credential in it) rides beside the answer, so the client's staff can see
    # what their agent sent to their system (hosts/turn_calls.py); a refusal before the request was built has none.
    sent = {} if result.request is None else {'request': _unbound(recipe, tool, args, result.request)}
    if result.kind is OutcomeKind.SUCCESS:
        receipt = {'status': result.status} if writing else None
        partly = {} if 'graphql' not in tool or not isinstance(result.body, dict) or not result.body.get('errors') else {
            'message': 'The API left out a part of this answer, so do not take what is missing for "there is none".'}
        return ToolOutcome.success(receipt=receipt, model_result={
            'status': result.status, 'body': result.body if whole else kept(tool, result.body), **partly, **sent})
    if writing and result.kind is OutcomeKind.UNCERTAIN:
        return ToolOutcome.uncertain(receipt={'status': result.status}, model_result={
            'error': 'outcome_unknown', 'status': result.status,
            'message': 'The request may or may not have changed data in the client\'s system. It is not sent again: '
                       'tell the client to check.', **sent})
    error = ('not_sent' if not result.sent else 'no_answer' if result.status is None else
             'api_error' if 200 <= result.status < 300 else f'http_{result.status}')
    # an error the API worded may hold what `keep` leaves out, so such a read says only the status
    message = (result.error if not tool.get('keep') or result.status is None else
               f'The API answered {"with an error" if error == "api_error" else result.status}. Its own words are not shown, because this read returns only chosen fields.')
    return ToolOutcome.no_effect_failure(model_result={'error': error, 'status': result.status, 'message': message, **sent})


_BOUND = 'agentogamiboundvalue'   # a stand-in path segment `path_segment` accepts, replaced by the mask once the path is filled


def _masked(template: Any, sent: Any, bound: str) -> Any:
    """`sent`, a body as it was recorded, with the mask wherever its template says `{bound}`."""
    if template == bound:
        return REDACTED
    if isinstance(template, dict) and isinstance(sent, dict):
        return {key: _masked(template.get(key), item, bound) for key, item in sent.items()}
    if isinstance(template, list) and isinstance(sent, list) and len(template) == len(sent):
        return [_masked(part, item, bound) for part, item in zip(template, sent)]
    return REDACTED if isinstance(template, list) else sent


def _unbound(recipe: Recipe, tool: dict, args: dict, sent: dict) -> dict:
    """review 1: the request record without the value the HOST bound (RF-27: a visitor-bound read's argument, the signed
    visitor id). The model never gave it, so its result does not hand it back: the parameter is masked by its declared name,
    in the query, the path and a GraphQL request's variables, as the kit masks a query key by name. What was sent is unchanged."""
    name = tool.get('visitor')
    if not name or args.get(name) is None:
        return sent
    wires = {wire for wire, template in tool['query'].items() if template == '{' + name + '}'}
    query = [[wire, REDACTED if wire in wires else value] for wire, value in sent['query']]
    path = sent['path']
    if '{' + name + '}' in tool['path']:
        # segment by segment on the recorded path (the kit redacted it already); a segment count that differs (a value
        # that decoded into a `/`) falls back to the declared path filled with the mask
        template, recorded = (recipe.base_path + tool['path']).split('/'), path.split('/')
        path = ('/'.join(REDACTED if '{' + name + '}' in part else seen for part, seen in zip(template, recorded))
                if len(template) == len(recorded)
                else (recipe.base_path + fill_path(tool, {**args, name: _BOUND})).replace(_BOUND, REDACTED))
    body = sent.get('body')
    if 'graphql' in tool and isinstance(body, dict):
        body = {**body, 'variables': _masked(tool.get('variables', {}), body.get('variables'), '{' + name + '}')}
    return {**sent, 'query': query, 'path': path, **({} if 'body' not in sent else {'body': body})}


def fake_transport(recipe: Recipe, *, effects: list | None = None) -> httpx.MockTransport:
    """WR1: a fake of the client's API, built from the connector's own declaration (which the brain drafted from the
    client's OpenAPI document or curl line). It answers each declared write operation with a 200 and what it received,
    and anything else with a 404; it holds no data and reaches nothing. A self-test sends its writes here, never to the
    client's live system. `effects` collects what was received, for a test."""
    patterns = []
    for tool in recipe.tools:
        if is_read(tool):
            continue
        parts = [re.escape(piece) if index % 2 == 0 else '[^/]+'
                 for index, piece in enumerate(_TEMPLATE.split(recipe.base_path + tool['path']))]
        patterns.append((tool['method'], re.compile(''.join(parts)), tool.get('graphql'), tool['name']))

    def answer(request: httpx.Request) -> httpx.Response:
        try:
            received = json.loads(request.content) if request.content else None
        except ValueError:
            received = None
        asked = received.get('query') if isinstance(received, dict) else None   # GraphQL operations share one address
        found = next((name for method, pattern, text, name in patterns if request.method == method
                      and pattern.fullmatch(request.url.path) and (text is None or text == asked)), None)
        if found is None:
            return httpx.Response(404, json={'error': 'not_found', 'message': 'not an operation of this API'})
        if effects is not None:
            effects.append((found, request.method, request.url.path, received))
        return httpx.Response(200, json={'ok': True, 'fake': True, 'operation': found, 'received': received})
    return httpx.MockTransport(answer)


# A stored key nothing could try yet: every read of its connector needs a value, and no read with an example was made. Not a
# failed test: nothing was sent (hosts/credentials.py `probe`, hosts/brain_trials.py)
KEY_NOT_CHECKED = 'key_not_checked'
# The answers of a read with an example value that say "I took the key, I have nothing for this value" (unknown, gone, not valid)
_EXAMPLE_ANSWERS = frozenset({400, 404, 410, 422})


def key_error(result, *, example: bool) -> str | None:
    """What one read says about the key and the address, by the kit's result and the HTTP status alone, never the answer's words:
    None (both work), or the kind of the failure. `example`: the read was made with an example value, which the API may not
    know; a read that needs no value passes on a 2xx only."""
    if result.kind is OutcomeKind.SUCCESS or (example and result.status in _EXAMPLE_ANSWERS):
        return None
    if not result.sent:   # a key that did not resolve, an OAuth2 token the provider refused (W7a review (4)), a refused address
        return result.refusal if result.refusal in ('token_refused', 'address_not_public') else 'credential_unavailable'
    if result.status in (401, 403):
        return 'key_refused'
    return 'no_answer' if result.status is None else 'request_failed'


async def probe(recipe: Recipe, *, client: httpx.AsyncClient, secret, env: str, tokens: TokenCache | None = None) -> dict:
    """The key test: the declared probe read, which passes on any 2xx. A failure names only its kind (the deployer and
    the credential card show it), never the answer."""
    if recipe.probe is None:
        return {'ok': False, 'error': KEY_NOT_CHECKED}
    tool = recipe.tool(recipe.probe)
    path, params, headers = _request(recipe, tool, {})
    result = await HttpConnector(client, recipe.contract, secret=secret, env=env, tokens=tokens).send(
        tool['method'], path, timeout_s=REQUEST_TIMEOUT_S, params=params or None, headers=headers or None, json_body=_sent_body(tool, {}))
    error = key_error(_answered(tool, result), example=False)
    return {'ok': error is None, 'error': error}
