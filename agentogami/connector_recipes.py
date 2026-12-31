"""W7a: the grammar of a connector recipe's generated module, and its inert tools (finding B1-02; (1), (2); work
items 04.09 and 05.44; design section 8.3 and section 12.7).

A connector recipe is a closed JSON declaration (adapters/http/recipe.declaration_of makes it from a draft): the API's
base URL, its one auth slot (a header or query key, Basic's two values, or OAuth2 client credentials) as credential REF
NAMES, the operations that are its tools (reads, and the writes the brain named, WR1), the read that tests the key
(`probe`) and the person whose stored credentials it uses (`owner`). It lives in a generated client module,
`src/agentogami_conn_<sha256>/__init__.py`, exactly as a kept SQL query does (adapters/sql/kept.py): one JSON literal, its name the hash of the canonical JSON, so it is read
without running it and a changed byte refuses. It is data only: it imports nothing of agentogami.

This module is the part compose needs: the grammar and the inert tools (ToolSpecs whose body answers that nothing was
sent). It imports no adapter (the module review's F5: compose reads it, the HTTP adapter builds on it) and of the kernel
only the data-only fixture declaration base (kernel/dispatch/fixtures.py). The host binds each tool's real body
(hosts/http_recipes.py); the HTTP kit's own constructors check the destination and the auth again when a call is made
(adapters/http/recipe.decode).

`is_read` decides what only reads: a GET, or a POST whose fixed GraphQL text proves it. WR1: every other operation is a WRITE tool. The API's
honouring of a key is unknown, so it is `WRITE_UNSAFE`: one send per call, and a lost answer becomes `unknown`, never
sent again (I7; design section 8.3). Its resource key is the API's host and the filled path (design section 8.3,
`system:kind:id`). Every call asks the client in plain words (`describe`): the tool's own rule is
`ApprovalWhen(every_call)`, and its reviewer is the deployment policy's one rule `connector.write` (CONNECTOR_WRITE_RULE),
which compose hands to the trusted host-default port (04.41) for this agent's connector writes only, with `not_requester`
forced for a customer-facing agent. A designed spec carries its deployment's policy unchanged, so a write
tool whose name is known only at design time gets its rule without a contract change; no rule, no write (fail closed;
`write-without-reviewer` says so at design time). Each write declares its lost-response fixture (`act`'s
write-fixtures). `runs` is the client's answer to "at once, or do you confirm each call?" with his exact words: an action he lets
through needs no card per call (kernel/policy/by_word.py); one without the key asks, as before. A self-test sends writes only to a fake of the client's API built from this declaration
(adapters/http/recipe.fake_transport), never the live system; reads keep (1).
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any
from urllib.parse import quote, unquote

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, create_model

from agentogami.contracts import ApprovalNever, ApprovalWhen, EffectClass, ToolBinding, ToolOutcome, ToolSpec
from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration

__all__ = ["is_read", "PREFIX", "MAX_TOOLS", "TOOL_TIMEOUT_S", "CONNECTOR_WRITE_RULE", "CONNECTOR_WRITE_SCOPE", "EMAIL_TOOL", "WRITE_METHODS", "ConnectorWriteFixture",
           "check", "connector_writes", "every_call", "hosts_of", "http_recipe", "module_name", "read_declaration",
           "refs_of", "source_of", "MAX_ASKED_CHARS", "MAX_SAID_CHARS", "STILL_ASKS", "call_card", "humanised", "runs_answer", "tools_of", "version", "visitor_reads", "SIGN_IN_NEEDED_MESSAGE",
           "LOOKUP_LIMITED_MESSAGE", "IDENTIFIERS_LIMITED_MESSAGE", "NOT_FOUND_SINGLE_MESSAGE", "same_value"]

PREFIX = 'agentogami_conn_'
MAX_TOOLS = 40                  # = adapters/http/spec_import.DEFAULT_MAX_TOOLS: a draft holds at most 40 tools
REQUEST_TIMEOUT_S = 30.0        # OBSERVED: Hermes ConnectorClient._request's default timeout (adapters/http/connector.py notes it)
TOKEN_TIMEOUT_S = 20.0          # OBSERVED: Hermes MicrosoftGraphTokenProvider(timeout=20.0) (= adapters/http/connector.TOKEN_TIMEOUT_S)
# NET-NEW: a call may fetch an OAuth2 token first and then send the request; 5 s more for the dispatch around them, the
# kept query's own margin (adapters/sql/tools.py:named_read, `timeout_ms / 1000 + 5.0`).
TOOL_TIMEOUT_S = REQUEST_TIMEOUT_S + TOKEN_TIMEOUT_S + 5.0
PARAM_TYPES = {'string': str, 'integer': int, 'number': float, 'boolean': bool}
# WR1: the deployment policy's one approval rule for every connector write tool. A dotted name, which a connector tool's
# name (`_NAME`: lowercase letters, digits and underscores) can never be, so no tool's own rule is ever taken for it.
CONNECTOR_WRITE_RULE = 'connector.write'
# The scope a connector write needs (WR1 review 1): staff hold it, and so may a customer agent's widget visitor, whose call
# then waits for client staff on its card. Writes are not tied to the visitor's own records: the card is the guard.
CONNECTOR_WRITE_SCOPE = 'connectors.write'
# The email capability's one write (agentogami/capabilities/email) takes the same rule, scope and per-call card. Its name
# lives here because compose (which never imports a capability) must know it to hand it the rule.
EMAIL_TOOL = 'send_email'
WRITE_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})   # = adapters/http/connector._METHODS without GET
MAX_KEEP_FIELDS = 40            # NET-NEW: the fields one read's `keep` names; = MAX_TOOLS, more than a record a visitor is shown holds
MAX_SAID_CHARS = 1_000          # NET-NEW: the client's words kept with his answer, a whole sentence of his
MAX_ASKED_CHARS = 1_000         # NET-NEW: the Brain's question a short answer replied to (brain/client_words.py question_in)
BODY_DEPTH = 12                 # = adapters/http/spec_import._REF_DEPTH: the draft's body is never deeper
_NAME = re.compile(r'[a-z][a-z0-9_]{0,63}')
_REF = re.compile(r'[a-z][a-z0-9_]{0,127}')
TEMPLATE = re.compile(r'\{([a-z][a-z0-9_]{0,63})\}')
HEADER = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,63}')
_QUERY_NAME = re.compile(r'[A-Za-z0-9_.~-]{1,64}')
_FIELDS = frozenset({'v', 'name', 'title', 'owner', 'base_url', 'auth', 'headers', 'tools', 'probe'})
_AUTH = {'header': {'kind', 'header', 'scheme', 'ref'}, 'query': {'kind', 'parameter', 'ref'},
         'basic': {'kind', 'username', 'password'},
         'oauth2_client_credentials': {'kind', 'token_url', 'client_id', 'client_secret', 'scope'}}
_AUTH_OPTIONAL = {'oauth2_client_credentials': {'header'}}   # the header an API reads its token from, when it is not Authorization


def canonical(declaration: dict) -> str:
    return json.dumps(declaration, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def version(declaration: dict) -> str:
    return hashlib.sha256(canonical(declaration).encode('utf-8')).hexdigest()


def module_name(declaration: dict) -> str:
    return PREFIX + version(declaration)


def source_of(declaration: dict) -> str:
    """The generated module: data only (it imports nothing of agentogami, so the client project's own import rule holds),
    read by compose through `read_declaration`, never imported to run."""
    return _SOURCE_PREFIX + repr(canonical(declaration)) + _SOURCE_SUFFIX


_SOURCE_PREFIX = ('# A connector recipe generated by agentogami (W7a): data only, read by the platform and never run.\n'
                  '# Its name is the sha256 of this declaration, so any change to it is refused.\n'
                  'import json\n\n'
                  'DECLARATION = json.loads(')
_SOURCE_SUFFIX = ')\n'


def _url(text: Any) -> httpx.URL:
    url = httpx.URL(text) if isinstance(text, str) else None
    if url is None or url.scheme not in ('https', 'http') or not url.host or url.query or url.fragment or url.userinfo:
        raise ValueError('url')
    return url


def _leaves(path: str) -> bool:
    """Whether a declared path can be read as an address outside the base address it is added to: a dot segment or a leading `//`, as it
    stands or once a server or a proxy decodes it (however often), or two dots an argument beside them completes to a segment
    (`path_segment` judges the arguments). An encoded slash that does neither (`/projects/shop%2Fsite`) stays inside."""
    plain, coded = path, ''
    while plain != coded:
        plain, coded = unquote(plain), plain

    def parts(filled):
        return [part.strip() for part in re.split(r'[/\\]', TEMPLATE.sub(filled, plain))]
    return plain.startswith('//') or not {'.', '..'}.isdisjoint(parts('x')) or '..' in parts('')


def tool_params(raw: list) -> tuple[dict, ...]:
    """A recipe's or custom tool's parameter list, checked (name, type and required, no duplicates); ValueError otherwise."""
    params = []
    for param in raw:
        if (not isinstance(param, dict) or set(param) != {'name', 'type', 'required'} or not isinstance(param['name'], str)
                or not _NAME.fullmatch(param['name']) or param['type'] not in PARAM_TYPES
                or type(param['required']) is not bool or hasattr(BaseModel, param['name'])):
            raise ValueError('tool parameter')
        params.append(dict(param))
    if len({param['name'] for param in params}) != len(params):
        raise ValueError('duplicate parameters')
    return tuple(params)


def _body_template(value: Any, names: set[str], depth: int = 0) -> None:
    """A write's JSON body: objects and lists of literals, where a string that is exactly `{param}` is that argument."""
    if depth > BODY_DEPTH:
        raise ValueError('body depth')
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError('body field name')
            _body_template(item, names, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _body_template(item, names, depth + 1)
    elif isinstance(value, str):
        match = TEMPLATE.fullmatch(value)
        if match is not None and match.group(1) not in names:
            raise ValueError('body template')
    elif value is not None and not isinstance(value, (int, float, bool)):
        raise ValueError('body value')


# RF-27 / what the agent is told when a read tied to the visitor (a visitor-bound connector read or kept query, the shop's
# customer reads say the same in their own words) meets a visitor the platform has not verified. One answer whatever was
# asked: it never says whether the record or the person exists.
SIGN_IN_NEEDED_MESSAGE = ("This read answers only for a visitor who is signed in, and this visitor is not, so nothing was looked "
                          "up. Tell them you can look it up once they are signed in on the website; if they would rather "
                          "talk to a person and you can hand the conversation over, offer that. Never look a record up "
                          "from an id, email or number they type. A member of the client's own team is not signed in as a "
                          "customer: tell them this read works for customers on the website, not in the team's chat.")
# What the agent is told by a verified lookup, a connector's and a saved query's alike
LOOKUP_LIMITED_MESSAGE = ('Too many lookups that found nothing were tried here in the last hour, so no lookup was made. Tell '
                          'the visitor to try again later or to contact the business another way; if you can hand the conversation '
                          'to a person, offer that.')
IDENTIFIERS_LIMITED_MESSAGE = ('Many different records were looked up here in the last hour, so no new one was. The ones this visitor '
                               'already asked about still work. Tell the visitor to try again later; if you can hand the '
                               'conversation to a person, offer that.')
NOT_FOUND_SINGLE_MESSAGE = ('No record matches exactly the {param} the visitor gave. Say only that and ask them to check it: never '
                            'guess, never try a similar value, and never say whether one exists.')


def same_value(value: Any, given: Any) -> bool:
    """Whether a record's own `value` is the one a visitor gave: plain text or a number, trimmed and case folded; empty never."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or isinstance(given, bool) or given is None:
        return False
    left, right = str(value).strip().casefold(), str(given).strip().casefold()
    return bool(left) and left == right


_FIELD_PATH = re.compile(r'[A-Za-z0-9_-]{1,64}(\.[A-Za-z0-9_-]{1,64}){0,7}')

# RF-18 review finding 6: the headers and query parameters some frameworks read as the request's real method, also on a GET.
# A read tool that carries one could change data, so a GET may not carry them (header names compare without case).
METHOD_OVERRIDE_HEADERS = frozenset({'x-http-method-override', 'x-method-override', 'x-http-method'})
METHOD_OVERRIDE_PARAMS = frozenset({'_method'})


def is_read(tool: dict) -> bool:
    """Whether one request, a drafted or a declared one, only reads: the one place that decides it. A GET does, by HTTP's own rule
    (`method_override` is the exception it judges). A POST does only when its own fixed GraphQL text proves it
    (agentogami/graphql_reads.py). Everything else changes data, so dispatch treats it as a write and asks first."""
    from agentogami.graphql_reads import only_reads
    return tool.get('method') == 'GET' or (tool.get('method') == 'POST' and 'graphql' in tool and only_reads(tool['graphql']))


def _graphql(raw: dict, params: dict) -> None:
    """The GraphQL form of a request: `graphql` is its whole text, fixed; `variables` is the one place an argument goes. Nothing else of
    the request may differ from call to call or say which operation runs, so what the parser read is what the API runs."""
    from agentogami.graphql_reads import operation
    if 'graphql' not in raw:
        if 'variables' in raw:
            raise ValueError('variables belong to a GraphQL text')
        return
    found = operation(raw['graphql'])
    if raw['method'] != 'POST' or 'body' in raw:
        raise ValueError('a GraphQL text is sent by POST and is the body itself')
    if raw['query'] or TEMPLATE.search(raw['path']):
        raise ValueError('a GraphQL request has one fixed address: its inputs go in variables')
    for wire, value in raw['headers'].items():
        if wire.casefold() in METHOD_OVERRIDE_HEADERS | {'content-type'} or (isinstance(value, str) and TEMPLATE.search(value)):
            raise ValueError('a GraphQL request has fixed headers, and none that says how to read it')
    variables = raw.get('variables', {})
    if not isinstance(variables, dict) or not set(variables) <= found.variables:
        raise ValueError('variables names only what the GraphQL text declares')
    _body_template(variables, set(params))
    optional = {'{' + param['name'] + '}' for param in raw['params'] if not param['required']}
    if any(name not in variables or (isinstance(variables[name], str) and variables[name] in optional) for name in found.required):
        raise ValueError('a variable the GraphQL text requires is always given')


def method_override(tool: dict) -> str | None:
    """The method-override header or query parameter a read carries, or None."""
    if not is_read(tool):
        return None
    for wire in tool.get('headers') or {}:
        if wire.casefold() in METHOD_OVERRIDE_HEADERS:
            return wire
    for wire in tool.get('query') or {}:
        if wire.casefold() in METHOD_OVERRIDE_PARAMS:
            return wire
    return None


def field_path(value: Any) -> bool:
    """Whether `value` is the dotted path of one field of an answer (`price.amount`): no wildcard, no empty or dot part."""
    return isinstance(value, str) and _FIELD_PATH.fullmatch(value) is not None


def _texts(value: Any) -> list[str]:
    """Every text in a body template, at any depth."""
    if isinstance(value, (dict, list)):
        return [text for item in (value.values() if isinstance(value, dict) else value) for text in _texts(item)]
    return [value] if isinstance(value, str) else []


def _marks(raw: dict, params: dict) -> None:
    """RF-27 / a read's tie to the visitor. `visitor` names the argument the host fills with the run's signed visitor
    id (a string or integer parameter; the model never gives it). `lookup` is a verified lookup: `param` is a string factor
    the visitor gives, which is never sent to the API, and `field` the dotted path of the answer's own field it must match.
    With `single` the lookup has one factor, the identifier its owner has (an order number): `param` is what the API is asked
    by, and only the one record whose own `field` is exactly that value is shown. `public` is information anyone may have.
    Reads only, and one of the three at most."""
    if type(raw.get('public', False)) is not bool:
        raise ValueError('public is true or false')
    marks = ('visitor' in raw) + ('lookup' in raw) + raw.get('public', False)
    if not marks:
        return
    if not is_read(raw) or marks > 1:
        raise ValueError('only a read is public or tied to the visitor, in one way')
    if raw.get('public'):
        if method_override(raw) is not None:
            raise ValueError('a public read changes nothing')
        return
    if 'visitor' in raw:
        if not isinstance(raw['visitor'], str) or params.get(raw['visitor']) not in ('string', 'integer'):
            raise ValueError('the visitor binding names a string or integer parameter')
        return
    lookup = raw['lookup']
    single = isinstance(lookup, dict) and lookup.get('single') is True
    if (not isinstance(lookup, dict) or set(lookup) != {'param', 'field'} | ({'single'} if single else set())
            or not isinstance(lookup['param'], str) or not field_path(lookup['field'])
            or params.get(lookup['param']) not in (('string', 'integer') if single else ('string',))):
        raise ValueError('a lookup names a string parameter and a field of the answer')
    sent = any(isinstance(value, str) and lookup['param'] in TEMPLATE.findall(value)
               for value in [raw['path'], *raw['query'].values(), *raw['headers'].values(), *_texts(raw.get('variables'))])
    if not single:
        if sent:
            raise ValueError('a lookup factor is checked, never sent')
        return
    if not sent or not any(param['name'] == lookup['param'] and param['required'] for param in raw['params']):
        raise ValueError('a lookup by one identifier asks the API by it, and the visitor always gives it')
    if method_override(raw) is not None:
        raise ValueError('a lookup changes nothing')


def _keep(raw: dict) -> None:
    """`keep`: the fields of the answer the tool returns, as dotted paths; the platform drops everything else before anything
    records or reads it (adapters/http/recipe.kept). Reads only: what a write answered is the proof of what it changed."""
    if 'keep' not in raw:
        return
    keep = raw['keep']
    if (not is_read(raw) or not isinstance(keep, list) or not 1 <= len(keep) <= MAX_KEEP_FIELDS
            or not all(field_path(path) for path in keep) or len(set(keep)) != len(keep)):
        raise ValueError('keep lists fields of a read\'s answer')


def runs_answer(value: Any) -> None:
    """`runs`: the client's answer on one action, `at_once` (true: it goes through; false: he confirms each call), `said`, his exact
    words, and with a short reply `asked`, the Brain's question it answered. ValueError for anything else; that they are his words is
    checked where the connection is staged and again before the build card (brain/client_words.py)."""
    if (not isinstance(value, dict) or set(value) - {'asked'} != {'at_once', 'said'} or type(value['at_once']) is not bool
            or any(not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > most
                   for key, most in (('said', MAX_SAID_CHARS), ('asked', MAX_ASKED_CHARS)) if key in value)):
        raise ValueError('runs is the answer of the client with his words')


def _runs(raw: dict) -> None:
    if 'runs' not in raw:
        return
    if is_read(raw):
        raise ValueError('a read runs without asking already')
    runs_answer(raw['runs'])


def _tool(raw: dict) -> None:
    if (not isinstance(raw, dict) or set(raw) - {'name', 'method', 'path', 'query', 'headers', 'params', 'description',
                                                  'body', 'graphql', 'variables', 'visitor', 'lookup', 'public', 'keep', 'runs'}
            or not {'name', 'method', 'path', 'query', 'headers', 'params'} <= set(raw)):
        raise ValueError('tool fields')
    if (not isinstance(raw['name'], str) or not _NAME.fullmatch(raw['name'])
            or raw['method'] not in WRITE_METHODS | {'GET'}):
        raise ValueError('a tool is a named read or write')
    if 'body' in raw and is_read(raw):
        raise ValueError('a read sends no body')
    names = {param['name'] for param in tool_params(raw['params'])}
    if 'body' in raw:
        if not isinstance(raw['body'], dict):
            raise ValueError('a body is a JSON object')
        _body_template(raw['body'], names)
    path = raw['path']
    if not isinstance(path, str) or not path.startswith('/') or path.startswith('//') or '?' in path or '#' in path:
        raise ValueError('tool path')
    if any(name not in names for name in TEMPLATE.findall(path)) or '{' in TEMPLATE.sub('', path):
        raise ValueError('path template')
    if _leaves(path):
        raise ValueError(f'the path of {raw["name"]} leaves the base address')
    for key in ('query', 'headers'):
        if not isinstance(raw[key], dict):
            raise ValueError('fields')
        for wire, value in raw[key].items():
            if (not isinstance(wire, str) or not wire or (key == 'headers' and not HEADER.fullmatch(wire))
                    or (key == 'query' and not _QUERY_NAME.fullmatch(wire))):
                raise ValueError('field name')
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError('field value')
            match = TEMPLATE.fullmatch(value) if isinstance(value, str) else None
            if match is not None and match.group(1) not in names:
                raise ValueError('template')
    description = raw.get('description', '')
    if not isinstance(description, str) or len(description) > 300:
        raise ValueError('description')
    _graphql(raw, {param['name']: param['type'] for param in raw['params']})
    _marks(raw, {param['name']: param['type'] for param in raw['params']})
    _keep(raw)
    _runs(raw)


def check(declaration: dict) -> None:
    """The closed grammar of a declaration; ValueError naming the part that breaks it (never a value)."""
    if not isinstance(declaration, dict) or set(declaration) != _FIELDS:
        raise ValueError('fields')
    if declaration['v'] != 1 or not isinstance(declaration['name'], str) or not _NAME.fullmatch(declaration['name']):
        raise ValueError('identity')
    if not isinstance(declaration['title'], str) or len(declaration['title']) > 80:
        raise ValueError('title')
    owner = declaration['owner']
    if (not isinstance(owner, dict) or set(owner) != {'client_id', 'tenant_id', 'subject_id'}
            or not all(isinstance(value, str) and value for value in owner.values())):
        raise ValueError('owner')
    _url(declaration['base_url'])
    auth = declaration['auth']
    if auth is not None:
        if (not isinstance(auth, dict) or set(auth) - _AUTH_OPTIONAL.get(auth.get('kind'), set()) != _AUTH.get(auth.get('kind'), ())):
            raise ValueError('auth')
        if not all(isinstance(auth[key], str) and _REF.fullmatch(auth[key])
                   for key in ('ref', 'username', 'password', 'client_id', 'client_secret') if key in auth):
            raise ValueError('auth refs are credential names')
        if auth['kind'] == 'header' and (not isinstance(auth['header'], str) or not HEADER.fullmatch(auth['header'])
                                         or not isinstance(auth['scheme'], str)):
            raise ValueError('auth header')
        if auth['kind'] == 'query' and (not isinstance(auth['parameter'], str) or not _QUERY_NAME.fullmatch(auth['parameter'])):
            raise ValueError('auth parameter')
        if auth['kind'] == 'oauth2_client_credentials':
            _url(auth['token_url'])
            if auth['scope'] is not None and not isinstance(auth['scope'], str):
                raise ValueError('auth scope')
            if 'header' in auth and (not isinstance(auth['header'], str) or not HEADER.fullmatch(auth['header'])):
                raise ValueError('auth header')
    headers = declaration['headers']
    if not isinstance(headers, dict) or not all(isinstance(key, str) and HEADER.fullmatch(key) and isinstance(value, str)
                                                for key, value in headers.items()):
        raise ValueError('headers')
    tools = declaration['tools']
    if not isinstance(tools, list) or not tools or len(tools) > MAX_TOOLS:
        raise ValueError('tools')
    for tool in tools:
        _tool(tool)
    if len({tool['name'] for tool in tools}) != len(tools):
        raise ValueError('tools')
    if any('graphql' in tool for tool in tools) and (
            (auth or {}).get('kind') == 'query' or {wire.casefold() for wire in headers} & (METHOD_OVERRIDE_HEADERS | {'content-type'})):
        raise ValueError('a GraphQL request has nothing in its address, and no header that says how to read it')
    probe = declaration['probe']
    if probe is not None and not any(tool['name'] == probe and is_read(tool)
                                     and not any(p['required'] for p in tool['params']) for tool in tools):
        raise ValueError('the probe must be one of the reads that takes no required argument')


def read_declaration(module: str, source: str) -> dict:
    """The declaration of a generated module, parsed without running it; ValueError unless the module is exactly the
    canonical source of that declaration under its own name."""
    if not isinstance(source, str) or not source.startswith(_SOURCE_PREFIX) or not source.endswith(_SOURCE_SUFFIX):
        raise ValueError('connector source changed')
    try:
        declaration = json.loads(ast.literal_eval(source[len(_SOURCE_PREFIX):-len(_SOURCE_SUFFIX)]))
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
        raise ValueError('connector source changed') from None
    check(declaration)
    if module != module_name(declaration) or source != source_of(declaration):
        raise ValueError('connector source changed')
    return declaration


def refs_of(declaration: dict) -> tuple[str, ...]:
    auth = declaration.get('auth') or {}
    return tuple(auth[key] for key in ('ref', 'username', 'password', 'client_id', 'client_secret') if key in auth)


def hosts_of(declaration: dict) -> dict[str, str]:
    """{ref: the host its value is sent to}: the API's host, or the token URL's for OAuth2 client credentials."""
    auth = declaration.get('auth') or {}
    url = httpx.URL(auth['token_url'] if auth.get('kind') == 'oauth2_client_credentials' else declaration['base_url'])
    return {ref: url.host for ref in refs_of(declaration)}


_ASCII_HOST = re.compile(r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$')
_DEFAULT_PORTS = {'https': 443, 'http': 80}


def origin_of(url: Any) -> str:
    """The destination a stored key is bound to, `scheme://host:port`, normalised so two spellings of one destination
    compare equal and look-alikes do not: the scheme lower case; the host as its IDNA (punycode) ASCII form, lower case, without a
    trailing dot; the port always written (443 for https, 80 for http). The path is not part of it: a key goes to an origin, and
    any path of that origin is the same party's server. Raises ValueError for anything it cannot normalise (another scheme,
    userinfo, a host that is neither plain DNS labels nor an IPv4 literal), so such a destination is never matched."""
    try:
        parsed = httpx.URL(url) if isinstance(url, str) else None
        host = parsed.raw_host.decode('ascii').lower().removesuffix('.') if parsed is not None else ''
    except (httpx.InvalidURL, UnicodeError, ValueError):
        raise ValueError('destination') from None
    if parsed.scheme not in _DEFAULT_PORTS or parsed.userinfo or not _ASCII_HOST.fullmatch(host) or len(host) > 253:
        raise ValueError('destination')
    return f'{parsed.scheme}://{host}:{parsed.port or _DEFAULT_PORTS[parsed.scheme]}'


def base_address(url: Any) -> str:
    """Who answers at a connector's `base_url`: its origin (`origin_of`) and its path prefix, without a trailing slash. Many parties can
    share one origin, each under its own path, so the origin alone does not name the receiver. ValueError for a prefix with a dot
    segment that is left after parsing, as for an origin that cannot be normalised."""
    origin, prefix = origin_of(url), httpx.URL(url).path.rstrip('/')
    if _leaves(prefix):
        raise ValueError('base address')
    return origin + prefix


def destinations_of(declaration: dict) -> dict[str, str]:
    """{ref: the origin its value is sent to} (`origin_of`): the API's base URL, or the token URL for OAuth2 client
    credentials, as `hosts_of` names the host."""
    auth = declaration.get('auth') or {}
    url = auth['token_url'] if auth.get('kind') == 'oauth2_client_credentials' else declaration['base_url']
    return {ref: origin_of(url) for ref in refs_of(declaration)}


def _input_model(declaration: dict, tool: dict) -> type[BaseModel]:
    fields = {}
    in_path = set(TEMPLATE.findall(tool['path']))
    for param in tool['params']:
        if param['name'] == tool.get('visitor'):
            continue   # RF-27 / the host fills it from the signed visitor; the model has no such argument
        kind = PARAM_TYPES[param['type']]
        if kind is str and param['name'] in in_path:   # refused with the arguments, before a card or a request
            kind = _path_string(param['name'])
        fields[param['name']] = (kind, ...) if param['required'] else (kind | None, Field(default=None))
    return create_model('Http_' + declaration['name'] + '_' + tool['name'],
                        __config__=ConfigDict(strict=True, extra='forbid'), **fields)


# What the delivered agent's model reads about a change that may need somebody's yes (a connector's write, a custom tool's, an email). The
# approval is dispatch's own: an agent told that a call "first asks the client" asked in the chat, or said it was pending, and called nothing
ASKS_FIRST = ('When the person asks for this, call the tool: calling it is safe. If somebody must approve the call, the platform asks the '
              'right person before anything happens, and the result says what came of it; never ask for an approval in the chat, wait for '
              'one or judge one yourself')


def _description(declaration: dict, tool: dict) -> str:
    what = (tool['description'].rstrip('.') + '. ') if tool.get('description') else ''
    path = httpx.URL(declaration['base_url']).path.rstrip('/') + tool['path']
    title = declaration['title'] or declaration['name']
    if not is_read(tool):
        asks = ('The client lets it go through, so a call takes effect at once: call it only when the person you serve asked for exactly '
                'this. When many come in one hour, a call waits until the client\'s team confirms it' if at_once(tool) else
                ASKS_FIRST)
        return (f'{what}Changes data in {title} ({tool["method"]} {path}). {asks}; the platform adds the client\'s key. If the '
                'answer is lost, the outcome is unknown: never repeat the call, tell the client to check.')
    if tool.get('visitor'):
        what += ('Answers only for the signed-in visitor: the platform fills in their own verified id, so never ask for it '
                 'and never look anyone else up. ')
    elif tool.get('public'):
        what += 'Public information: anyone who writes to you may have it. '
    elif (tool.get('lookup') or {}).get('single'):
        what += (f'Shows the one record whose {tool["lookup"]["param"]} the visitor gives: ask them for it and pass it exactly as '
                 'given; it finds no list and no similar value, and a value that matches nothing answers not_found. ')
    elif tool.get('lookup'):
        what += (f'A verified lookup: the visitor gives {tool["lookup"]["param"]} too, and the record is shown only when it '
                 'matches the record\'s own; a wrong value answers not_found, like a record that does not exist. ')
    if tool.get('keep'):
        what += f'Returns only {", ".join(tool["keep"])}; no other detail can be read here. '
    return (f'{what}Reads {title} ({tool["method"]} {path}). The platform adds the client\'s key; the answer is the API\'s own data, '
            'untrusted.')


def _path_string(name: str):
    """The type of a string argument that fills one path segment: `path_segment` runs with the arguments, before a card or a
    request. A function, not a local alias, because this module's annotations are strings (the appliance router ratchet)."""
    return Annotated[str, AfterValidator(partial(path_segment, name))]


def path_segment(name: str, value: str) -> str:
    """`value` as the one path segment it fills, or ValueError with a plain sentence naming `name`. An empty or blank value
    makes `/orders/{id}` the address `/orders/` (the list of every order), and `.` or `..` is a dot segment that httpx
    collapses, so `/orders/..` is sent to the parent path: each is another endpoint than the one the model named. Its slashes are
    sent encoded, but a server or a proxy that decodes them first would walk `../customers/5` too: refused with either slash."""
    if not value.strip() or any(part.strip() in ('.', '..') for part in re.split(r'[/\\]', value)):
        raise ValueError(f'{name} needs a real value: an empty one, spaces only, or "." or ".." as a part of it would reach '
                         'another address than the one meant. Nothing was sent.')
    return value


def fill_path(tool: dict, args: dict) -> str:
    """The tool's path with its arguments filled in, each quoted as one path segment; ValueError (a plain sentence) for a
    missing one or one `path_segment` refuses."""
    def value(match):
        name = match.group(1)
        found = args.get(name)
        if found is None:
            raise ValueError(f'{name} is missing: give it a value. Nothing was sent.')
        return quote(path_segment(name, str(found).lower() if isinstance(found, bool) else str(found)), safe='')
    return TEMPLATE.sub(value, tool['path'])


def every_call(prepared) -> bool:
    """A connector write's own approval rule: every call is asked (design section 12.2 `approval=ALWAYS`), as an
    `ApprovalWhen` so the reviewer can be the deployment's `connector.write` rule through the host-default port (04.41);
    the same form as test_scaffold's (capabilities/exec/scaffold.py)."""
    return True


def at_once(tool: dict) -> bool:
    """Whether the client let this action go through."""
    return (tool.get('runs') or {}).get('at_once') is True


# what the card of an action the client lets through adds. The card is written before admission says why this call asks
# (kernel/policy/by_word.py), so the sentence names every usual case and claims none of them
STILL_ASKS = (' This action normally goes through at once. It waits for a person when the agent is being tried out, when a schedule or a '
              'webhook started the run, or when a limit for one hour is reached.')


def humanised(name: str) -> str:
    """An identifier as words: `get_task_project` is "get task project", `userId` "user id", `order.deliveryDate` "order delivery date".
    A word in capitals (`SKU`) stays as it is."""
    words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', re.sub(r'[._\s-]+', ' ', name)).split()
    return ' '.join(word if len(word) > 1 and word.isupper() else word.lower() for word in words) or name


def _plain(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= 200 else text[:199] + '…'


CARD_CHARS = 2000   # what an operation's description may hold; the values are cut first, never the warning or the request
REQUEST_MARK = ' Request: '   # Studio folds what follows it at the END of a card into the details (ui approvalPresentation.ts)


def call_card(action: str, args: BaseModel, request: str, *, warning: str = 'This changes data in your system.',
              why: str = '') -> str:
    """The card of one call that changes something, for a business owner: the action with its connection in words, the values under their
    field names in words, what it does and `why` it waits; then the request itself (method and path, or the tool's own name) for who wants it. Display only:
    the approval binds the arguments and the resource, never this text. Two fields whose words are the same keep their own names."""
    values = {key: item for key, item in args.model_dump(mode='json').items() if item is not None}
    words = [humanised(key) for key in values]
    sent = '; '.join(f'{key if words.count(humanised(key)) > 1 else humanised(key)} = {_plain(item)}' for key, item in sorted(values.items()))
    said, end = f'{action}, with {sent or "no values"}', f'. {warning}{why}{REQUEST_MARK}{request[:300]}.'
    return (said if len(said) + len(end) <= CARD_CHARS else said[:CARD_CHARS - len(end) - 1] + '…') + end


def _describe(declaration: dict, tool: dict):
    """The client's card for one call, in plain words: what it changes, where, and with which values."""
    title = declaration['title'] or declaration['name']
    base = httpx.URL(declaration['base_url']).path.rstrip('/')
    what = tool['description'].rstrip('.') if tool.get('description') else humanised(tool['name'])

    def describe(args: BaseModel) -> str:
        try:
            where = base + fill_path(tool, args.model_dump(mode='json'))
        except ValueError:
            where = base + tool['path']
        return call_card(f'{what} in {title}', args, f'{tool["method"]} {where}', why=STILL_ASKS if at_once(tool) else '')
    return describe


def _resource(declaration: dict, tool: dict):
    """design section 8.3: a write's resource key, `http:<host>:<path>` with its arguments filled in (the coarse
    connector's host when a path argument is missing, which validation of the arguments refuses first anyway)."""
    url = httpx.URL(declaration['base_url'])
    base = url.path.rstrip('/')

    def resolve(args: BaseModel, context) -> str:
        values = {key: item for key, item in args.model_dump(mode='json').items() if item is not None}
        try:
            return f'http:{url.host}:{base}{fill_path(tool, values)}'
        except ValueError:
            return f'http:{url.host}'
    return resolve


@dataclass(frozen=True)
class ConnectorWriteFixture(LostResponseDeclaration):
    """A connector write's lost-response fixture declaration (`act`'s write-fixtures; design section 10.3): its exact
    declaration and callback, and the connector version and tool it sends. `WRITE_UNSAFE`: a lost answer is `unknown`
    and never sent again (I7); tests/hosts/test_http_recipe_writes.py proves it through dispatch."""
    spec: ToolSpec
    callback: Any
    version: str
    tool: str


def _spec(declaration: dict, tool: dict, tool_version: str) -> ToolSpec:
    if is_read(tool):
        return ToolSpec(name=tool['name'], version=tool_version, input_model=_input_model(declaration, tool),
                        effect=EffectClass.READ, approval=ApprovalNever(), untrusted=True,
                        # RF-27 / a public read or one tied to the visitor takes `visitor.read`, the one read scope a
                        # public visitor holds ('s); every other read needs `tools.read`, which no visitor holds
                        scopes=('visitor.read',) if any(tool.get(mark) for mark in ('visitor', 'lookup', 'public'))
                        else ('tools.read',),
                        timeout_s=TOOL_TIMEOUT_S)
    # WR1 review 1 (the shop pattern, update_order_status and `woocommerce.write`): CONNECTOR_WRITE_SCOPE, which client
    # staff hold (golive_deployer.STAFF_SCOPES) and a customer agent's widget visitor may hold (delivery.WIDGET_SCOPES,
    # client_export.visitor_scopes): the visitor asks, client staff approve each call on its plain-words card
    return ToolSpec(name=tool['name'], version=tool_version, input_model=_input_model(declaration, tool),
                    effect=EffectClass.WRITE_UNSAFE, scopes=(CONNECTOR_WRITE_SCOPE,), approval=ApprovalWhen(predicate=every_call),
                    resolve_resource=_resource(declaration, tool), describe=_describe(declaration, tool),
                    untrusted=True, timeout_s=TOOL_TIMEOUT_S)


def tools_of(declaration: dict, body) -> tuple[ToolBinding, ...]:
    """One tool per operation (a READ, or a WR1 write with its fixture); `body(action, context, tool_name)` is what each
    call runs. Each tool's body carries `_agentogami_http_recipe = (declaration, tool name)` for the host that binds it."""
    check(declaration)
    tool_version = version(declaration)
    bindings = []
    for tool in declaration['tools']:
        spec = _spec(declaration, tool, tool_version)

        async def call(action, context, _name=tool['name']):
            return await body(action, context, _name)
        call.__doc__ = _description(declaration, tool)
        call._agentogami_http_recipe = (declaration, tool['name'])
        fixtures = () if spec.effect is EffectClass.READ else (
            ConnectorWriteFixture(spec, call, tool_version, tool['name']),)
        bindings.append(ToolBinding(spec=spec, fn=call, fixtures=fixtures))
    return tuple(bindings)


def visitor_reads(declaration: dict) -> dict[str, list[str]]:
    """RF-27 / the connector's reads by who on a public door may call them: `bound` (filled with the signed visitor's
    id), `lookup` (a verified lookup, by one identifier or two factors), `public` (information anyone may have) and `staff_only`
    (every other read: a public visitor never holds `tools.read`, so on a customer agent it serves staff and the API door only)."""
    reads = [tool for tool in declaration['tools'] if is_read(tool)]
    return {'bound': [tool['name'] for tool in reads if tool.get('visitor')],
            'lookup': [tool['name'] for tool in reads if tool.get('lookup')],
            'public': [tool['name'] for tool in reads if tool.get('public')],
            'staff_only': [tool['name'] for tool in reads
                           if not (tool.get('visitor') or tool.get('lookup') or tool.get('public'))]}


def connector_writes(bindings) -> frozenset[str]:
    """The names of the connector write tools among `bindings` (WR1): a recipe's tool that is not a read. WR2 ((3)
    lifted): a custom tool that declares it writes (agentogami/custom_tools.py) takes the same rule, scope and card."""
    names = set()
    for binding in bindings:
        fn = getattr(binding, 'fn', None)
        custom = getattr(fn, '_agentogami_custom_tool', None)
        if custom is not None:
            if custom.get('effect') == 'write':
                names.add(binding.spec.name)
        elif getattr(fn, '_agentogami_email', None) is True and binding.spec.name == EMAIL_TOOL:
            names.add(binding.spec.name)   # The email capability's send
        elif getattr(fn, '_agentogami_http_recipe', None) is not None and binding.spec.effect is not EffectClass.READ:
            names.add(binding.spec.name)
    return frozenset(names)


def http_recipe(declaration: dict) -> tuple[ToolBinding, ...]:
    """The inert tools of a declaration: until a host binds them, a call reaches nothing."""
    async def inert(action, context, name):
        return ToolOutcome.no_effect_failure(model_result={'error': 'connector_not_bound',
            'message': 'This connector is not connected on this host, so nothing was sent.'})
    return tools_of(declaration, inert)


def read_source(module: str, source: str) -> tuple[ToolBinding, ...]:
    """The inert tools of a generated module (compose reads it through this, never by importing it)."""
    return http_recipe(read_declaration(module, source))
