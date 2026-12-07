"""W7b: the grammar of a custom tool's generated module, and its inert tool (findings B1-01, B1-06, C3-01; (1);
design section 12.7: generated code "is reviewed or isolated before it runs": here it is tested by the engine and runs
isolated in its own process).

A custom tool is code the brain wrote (`propose_domain_tool`) and the engine tested in the task sandbox (`test_scaffold`,
whose verdict the engine counts, W4). When its tests pass, the engine writes it as a generated client module,
`src/agentogami_tool_<sha256>/__init__.py`, exactly as a connector recipe (agentogami/connector_recipes.py) or a kept query
(adapters/sql/kept.py) is written: one JSON literal, its name the hash of the canonical JSON, so it is read without running
it and a changed byte refuses. The declaration holds the tool's name, its scaffold version, its purpose, its arguments
(read from the function's signature), the code of `tool.py` and the hash of the exact files the engine tested
(`source_hash`). There is no client card and no code review by the client.

This module is the part compose needs: the grammar and the inert tool (a ToolSpec whose body answers that nothing ran). It
imports no adapter, host or kernel module. The host binds the tool's real body (hosts/custom_tools.py), which runs the code
in its own Python process with a timeout, an output cap and no inherited secrets, so a crash or a hang never takes the
agent down.

Reads by default ((2) for connectors applies equally): a scaffold whose manifest says `side_effects: false` is a READ
tool, and its code that calls an HTTP write (post, put, patch, delete, a request of another method than GET), a mail or FTP
upload or a urllib call that sends data is refused in plain words; the brain's own flag is not trusted for that direction
(W7b review (1); a light check, not a proof). WR2 ((2), (3) lifted): a scaffold that DECLARES it
changes things (`side_effects: true`, with the hosts it reaches in `egress`) is a WRITE tool: the same mechanism as a
connector write (agentogami/connector_recipes.py). Its tool is `WRITE_UNSAFE` with the one deployment rule `connector.write`
(every call asks the client in plain words, `not_requester` for a customer-facing agent), a resource key, and a
lost-response fixture; an unclear outcome is never run again (I7). It may name credential refs (`secret_refs`, the names a
client enters on credential cards) and call `secret(ref)` for the value; the host resolves it through the platform's one key
helper (hosts/http_recipes.secret_of) at each call, never in the code, and redacts it from every answer. A delivered agent has
no workspace, so a tool that reads or writes workspace files cannot run there. A read tool gets no credential.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re

from pydantic import BaseModel, ConfigDict, Field, create_model

from agentogami.connector_recipes import (CONNECTOR_WRITE_SCOPE, PARAM_TYPES, ConnectorWriteFixture, every_call,
                                        tool_params)
from agentogami.contracts import ApprovalNever, ApprovalWhen, EffectClass, ToolBinding, ToolOutcome, ToolSpec

__all__ = ["FILE", "PREFIX", "REPLY", "MAX_REFS", "RUN_TIMEOUT_S", "TOOL_TIMEOUT_S", "check", "custom_tool", "declaration_of",
           "files_of", "is_write", "module_name", "read_declaration", "read_source", "refs_of", "replies", "source_of", "tools_of",
           "version"]

PREFIX = 'agentogami_tool_'
# OBSERVED: the upper end of the code-mode run bound's observed range (REFERENCE-PARAMETERS section 10: 10-30 s, A-04b
# section 15), which is also one HTTP request's timeout in the kit (connector_recipes.REQUEST_TIMEOUT_S, Hermes).
RUN_TIMEOUT_S = 30.0
# NET-NEW: the kept query's own 5 s margin for the dispatch around the run (adapters/sql/tools.py:named_read).
TOOL_TIMEOUT_S = RUN_TIMEOUT_S + 5.0
MAX_CODE_CHARS = 65536          # = the scaffold's own limit on tool.py (brain domain_tool_destination.DomainToolArgs)
_NAME = re.compile(r'[a-z][a-z0-9_]{0,63}')
_HASH = re.compile(r'sha256:[0-9a-f]{64}')
_HOST = re.compile(r'[A-Za-z0-9.-]{1,253}')
_FIELDS = frozenset({'v', 'name', 'version', 'purpose', 'effect', 'params', 'code', 'egress', 'source_hash'})
# WR2: a write declaration also names the credential refs its code asks `secret(ref)` for, and the person whose stored
# credentials they are (a connector recipe's `owner`; None while it names no ref).
_WRITE_FIELDS = _FIELDS | {'secret_refs', 'owner'}
_REF = re.compile(r'[a-z][a-z0-9_]{0,127}')      # = connector_recipes._REF and a SecretRef's name
_OWNER = ('client_id', 'tenant_id', 'subject_id')
# NET-NEW: a tool names a few APIs' keys (a connector's auth slot holds at most two refs, OAuth2's id and secret); the cap
# keeps the export report and the card short.
MAX_REFS = 8
_ANNOTATIONS = {'str': 'string', 'int': 'integer', 'float': 'number', 'bool': 'boolean'}
# The annotation that says an argument is a file of the conversation. The model gives the file's name; the host puts the
# file's text into the call (hosts/custom_tools.py, through dispatch's kernel/dispatch/conversation_files.py), so the model never
# retypes it. The code receives a str; the runners and the test driver define `File` (a str) as they define `secret`. A
# declaration that has file inputs lists them in `files`; one that has none has no such field, so every earlier declaration,
# and its module name, is unchanged.
FILE = 'File'
_FILE_KIND = 'file'
# Or `message`, the person's own message (kernel/dispatch/conversation_files.py), for data pasted as plain text; 
# the table in it when it holds one among other words; with several, each by its name or position; and message
# gives them all, each under its heading, without the words
FILE_WORDS = ("The name of a file of this conversation, exactly as it is shown (an attachment's name or its artifact reference, "
              "or the name in a pasted [File: name] block), or message for data pasted in the person's latest message (message-1 "
              "the one before), never its text: the platform gives the tool the text. When the message holds a table among "
              "other words, the tool gets the table; when it holds several, message gives every table under its heading, and each is "
              "named by the file name or heading above it, or message#1, message#2.")
# The return annotation that says the tool's result is finished text for the person (`def weekly_report(...) -> Reply`).
# Its declaration says `reply: true` (absent otherwise, so every earlier declaration and its module name is unchanged); its
# ToolSpec has `reply`, and its description tells the model to write the marker where the text belongs, which the run's end
# replaces with the text (kernel/events/result_insert.py). The runners and the test driver define `Reply` (a str), as `File`.
REPLY = 'Reply'
# W7b review (1): the brain's own side_effects flag is not trusted. A call (or a reference, so an alias is caught too) of an
# HTTP write method or of a mail or FTP upload is a change in the client's system; so is a request, stream or Request whose
# method is not a literal GET or HEAD, and a urllib call that sends data. A light quality check ('s rule), not a proof.
_WRITE_NAMES = frozenset({'post', 'put', 'patch', 'delete', 'sendmail', 'send_message', 'storbinary', 'storlines'})
_READ_METHODS = frozenset({'GET', 'HEAD'})
CHANGES_THINGS = ("this tool changes things in the client's system but its manifest says side_effects is false; declare it: "
                  "side_effects true, with the hosts it reaches in egress")
# What the manifest's `reads` and `writes` say is not checked (a description there is harmless); code that opens a file
# while they declare anything is refused with these words
OPENS_A_FILE = ('it opens a file (open), and a delivered agent has no workspace files: pass what it needs as arguments (an '
                'argument annotated File gets the text of a file of the conversation)')


def canonical(declaration: dict) -> str:
    return json.dumps(declaration, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def version(declaration: dict) -> str:
    return hashlib.sha256(canonical(declaration).encode('utf-8')).hexdigest()


def module_name(declaration: dict) -> str:
    return PREFIX + version(declaration)


_SOURCE_PREFIX = ('# A custom tool generated by agentogami (W7b): data only, read by the platform, which runs the code in its\n'
                  '# own process. Its name is the sha256 of this declaration, so any change to it is refused.\n'
                  'import json\n\n'
                  'DECLARATION = json.loads(')
_SOURCE_SUFFIX = ')\n'


def source_of(declaration: dict) -> str:
    """The generated module: data only (it imports nothing of agentogami, so the client project's own import rule holds),
    read by compose through `read_declaration`, never imported to run."""
    return _SOURCE_PREFIX + repr(canonical(declaration)) + _SOURCE_SUFFIX


def _annotation(node) -> str | None:
    if isinstance(node, ast.Name) and node.id in _ANNOTATIONS:
        return _ANNOTATIONS[node.id]
    if isinstance(node, ast.Name) and node.id == FILE:
        return _FILE_KIND
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and isinstance(node.right, ast.Constant)
            and node.right.value is None):
        return _annotation(node.left)     # `str | None`
    return None


def _read_method(node) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.upper() in _READ_METHODS


def _write_call(tree) -> str | None:
    """The first call in `tree` that changes things in the client's system, as the brain reads it; None when it reads."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _WRITE_NAMES:
            return node.attr + '()'
        if isinstance(node, ast.ImportFrom) and any(alias.name in _WRITE_NAMES for alias in node.names):
            return next(alias.name for alias in node.names if alias.name in _WRITE_NAMES) + '()'
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        if name in _WRITE_NAMES:
            return name + '()'
        if name in ('request', 'stream'):
            # httpx and http.client: request(method, url)
            method = keywords.get('method', node.args[0] if node.args else None)
            if not _read_method(method):
                return name + '() with a method other than GET'
        elif name == 'Request':
            if 'data' in keywords or ('method' in keywords and not _read_method(keywords['method'])):
                return 'Request() that sends data or a method other than GET'      # urllib.request.Request
            first = node.args[0] if node.args else None
            httpx_style = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == 'httpx'
            if (len(node.args) > 1 and not httpx_style) or (httpx_style and not _read_method(first)) or (
                    isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.isalpha()
                    and not _read_method(first)):
                return 'Request() with a method other than GET'                      # httpx.Request(method, url)
        elif name == 'urlopen' and ('data' in keywords or len(node.args) > 1):
            return 'urlopen() that sends data'
    return None


def _opens_a_file(tree) -> bool:
    """Whether the code names the builtin `open`, called or held (`reader = open`). That is the one way to a file the
    scaffold's static check lets through, and only for a literal path under a folder the manifest's `reads`/`writes` declares;
    the file modules (`io` beyond StringIO and BytesIO, `pathlib`, `codecs`, ...) and `os.open` it refuses outright."""
    return any(isinstance(node, ast.Name) and node.id == 'open' for node in ast.walk(tree))


def _signature(code: str, name: str) -> tuple[list[dict], list[str]]:
    """(the arguments of the top-level function `name`, as the connector grammar's params, a file input typed `string`; the
    names of its file inputs); ValueError in plain words."""
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        raise ValueError(f'its code does not parse (line {error.lineno})') from None
    found = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if not found:
        raise ValueError(f'its code has no top-level function named {name}, the tool\'s name; the agent calls that '
                         'function with its arguments')
    arguments = found[-1].args
    typed = ('annotate each argument of ' + name + ' with str, int, float or bool (or File, for a file of the '
             'conversation), with a default when it is optional; no *args, **kwargs or positional-only arguments')
    if arguments.posonlyargs or arguments.vararg or arguments.kwarg:
        raise ValueError(typed)
    defaults = [None] * (len(arguments.args) - len(arguments.defaults)) + list(arguments.defaults)
    params, files = [], []
    for argument, default in [*zip(arguments.args, defaults), *zip(arguments.kwonlyargs, arguments.kw_defaults)]:
        kind = _annotation(argument.annotation)
        if kind is None:
            raise ValueError(typed)
        if kind == _FILE_KIND:
            files.append(argument.arg)
            kind = 'string'
        params.append({'name': argument.arg, 'type': kind, 'required': default is None})
    try:
        tool_params(params)
    except ValueError:
        raise ValueError('its arguments must be distinct lower-case names (letters, digits, _)') from None
    return params, files


def _replies(code: str, name: str) -> bool:
    """Whether the top-level function `name` is annotated `-> Reply` (its code parses: `_signature` ran first)."""
    found = [node for node in ast.parse(code).body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    returns = found[-1].returns if found else None
    return isinstance(returns, ast.Name) and returns.id == REPLY


def _owner(owner) -> dict | None:
    """The person a write's keys belong to, as the declaration holds it; ValueError in plain words."""
    if owner is None:
        return None
    if (not isinstance(owner, dict) or set(owner) != set(_OWNER)
            or not all(isinstance(owner[key], str) and owner[key] for key in _OWNER)):
        raise ValueError('the person whose keys it uses is not readable')
    return {key: owner[key] for key in _OWNER}


def declaration_of(manifest: dict, code: str, source_hash: str, owner: dict | None = None) -> dict:
    """The declaration of a scaffold (its manifest, the text of tool.py and the hash of the exact files the engine
    tested) as a tool of a delivered agent; ValueError naming, in plain words, why it cannot be one. `owner` is the person
    whose stored keys a write's `secret_refs` mean (the designer's authenticated person)."""
    if not isinstance(manifest, dict) or not isinstance(code, str) or not isinstance(source_hash, str):
        raise ValueError('the scaffold is not readable')
    name = manifest.get('name')
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError('its name is not a tool name')
    writes = manifest.get('side_effects')
    if writes is not True and writes is not False:
        raise ValueError('its manifest must say side_effects true or false')
    refs = manifest.get('secret_refs') or []
    if refs and not writes:
        raise ValueError('it names a credential (secret_refs), and a tool that only reads gets no credential: a keyed web '
                         'API is a connector (propose_connector), or declare the tool changes things (side_effects true)')
    code = code.replace('\r\n', '\n').replace('\r', '\n')
    params, files = _signature(code, name)
    if (manifest.get('reads') or manifest.get('writes')) and _opens_a_file(ast.parse(code)):
        # What `reads`/`writes` hold is not judged (the designer fills them with descriptions as often as with folders);
        # their one effect is that the scaffold's static check lets open() through for a literal path under them, so with
        # either declared, code that opens a file is what is refused. With neither, that static check refuses open() itself
        # (and the confinement tests build such code here on purpose, to show the runners hold without it).
        raise ValueError(OPENS_A_FILE)
    declaration = {'v': 1, 'name': name, 'version': manifest.get('version'), 'purpose': str(manifest.get('purpose', ''))[:300],
                   'effect': 'write' if writes else 'read', 'params': params, 'code': code,
                   'egress': list(manifest.get('egress') or []), 'source_hash': source_hash}
    if files:
        if writes:
            # An approval binds the exact arguments (invariant 3); a file by reference would need its text's digest
            # inside that binding, which no write path carries yet
            raise ValueError('a file of the conversation (File) is an input of a tool that only reads; a tool that changes '
                             'things takes its values as ordinary arguments')
        declaration['files'] = files
    if _replies(code, name):
        if writes:
            raise ValueError('-> Reply marks a tool that only reads and returns the finished text of a reply; a tool that '
                             'changes things returns its outcome as data')
        declaration['reply'] = True
    if writes:
        if not declaration['egress']:
            raise ValueError('it says it changes things but names no host it reaches: list the hosts in egress, so the '
                             "client's card can say where it writes")
        if not isinstance(refs, list) or not all(isinstance(ref, str) and _REF.fullmatch(ref) for ref in refs):
            raise ValueError('secret_refs must be credential names: lower-case letters, digits and _, starting with a letter')
        owner = _owner(owner)
        if refs and owner is None:
            raise ValueError('the platform could not tell which person\'s keys it uses, so it cannot be registered here')
        declaration.update(secret_refs=sorted(set(refs)), owner=owner if refs else None)
    else:
        write = _write_call(ast.parse(code))
        if write is not None:
            raise ValueError(f'{CHANGES_THINGS} (it calls {write})')
    check(declaration)
    return declaration


def is_write(declaration: dict) -> bool:
    return isinstance(declaration, dict) and declaration.get('effect') == 'write'


def files_of(declaration: dict) -> tuple[str, ...]:
    """The arguments of a tool that name a file of the conversation (the host gives the tool its text)."""
    return tuple(declaration.get('files') or ()) if isinstance(declaration, dict) else ()


def replies(declaration: dict) -> bool:
    """The tool's result is finished text the model may place in its reply (`-> Reply`)."""
    return isinstance(declaration, dict) and declaration.get('reply') is True


def refs_of(declaration: dict) -> tuple[str, ...]:
    """The credential refs a write tool's code may ask for (none for a read)."""
    return tuple(declaration.get('secret_refs') or ()) if is_write(declaration) else ()


def check(declaration: dict) -> None:
    """The closed grammar of a declaration; ValueError naming the part that breaks it (never a value)."""
    if not isinstance(declaration, dict):
        raise ValueError('fields')
    effect = declaration.get('effect')
    if effect not in ('read', 'write'):
        raise ValueError('a custom tool reads or writes')
    if set(declaration) - {'files', 'reply'} != (_WRITE_FIELDS if effect == 'write' else _FIELDS):
        raise ValueError('fields')
    if 'files' in declaration and (effect != 'read' or not isinstance(declaration['files'], list) or not declaration['files']):
        raise ValueError('files')
    if 'reply' in declaration and (effect != 'read' or declaration['reply'] is not True):
        raise ValueError('reply')
    if declaration['v'] != 1 or not isinstance(declaration['name'], str) or not _NAME.fullmatch(declaration['name']):
        raise ValueError('identity')
    if type(declaration['version']) is not int or declaration['version'] < 1:
        raise ValueError('version')
    if not isinstance(declaration['purpose'], str) or len(declaration['purpose']) > 300:
        raise ValueError('purpose')
    if not isinstance(declaration['params'], list):
        raise ValueError('params')
    tool_params(declaration['params'])
    code = declaration['code']
    if not isinstance(code, str) or not code or len(code) > MAX_CODE_CHARS or '\r' in code:
        raise ValueError('code')
    if _signature(code, declaration['name']) != (declaration['params'], list(declaration.get('files') or [])):
        raise ValueError('params differ from the code')
    if _replies(code, declaration['name']) != ('reply' in declaration):
        raise ValueError('reply differs from the code')
    egress = declaration['egress']
    if not isinstance(egress, list) or not all(isinstance(host, str) and _HOST.fullmatch(host) for host in egress):
        raise ValueError('egress')
    if effect == 'read':
        if _write_call(ast.parse(code)) is not None:
            raise ValueError('a custom tool reads')
    else:
        refs = declaration['secret_refs']
        if (not egress or not isinstance(refs, list) or len(refs) > MAX_REFS or refs != sorted(set(refs))
                or not all(isinstance(ref, str) and _REF.fullmatch(ref) for ref in refs)):
            raise ValueError('a write names its hosts and its credential refs')
        if _owner(declaration['owner']) != declaration['owner'] or (refs and declaration['owner'] is None):
            raise ValueError('owner')
    if not isinstance(declaration['source_hash'], str) or not _HASH.fullmatch(declaration['source_hash']):
        raise ValueError('source_hash')


def read_declaration(module: str, source: str) -> dict:
    """The declaration of a generated module, parsed without running it; ValueError unless the module is exactly the
    canonical source of that declaration under its own name."""
    if not isinstance(source, str) or not source.startswith(_SOURCE_PREFIX) or not source.endswith(_SOURCE_SUFFIX):
        raise ValueError('custom tool source changed')
    try:
        declaration = json.loads(ast.literal_eval(source[len(_SOURCE_PREFIX):-len(_SOURCE_SUFFIX)]))
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
        raise ValueError('custom tool source changed') from None
    check(declaration)
    if module != module_name(declaration) or source != source_of(declaration):
        raise ValueError('custom tool source changed')
    return declaration


def _input_model(declaration: dict) -> type[BaseModel]:
    fields, files = {}, files_of(declaration)
    for param in declaration['params']:
        kind = PARAM_TYPES[param['type']]
        if param['name'] in files:
            fields[param['name']] = ((kind, Field(description=FILE_WORDS)) if param['required']
                                     else (kind | None, Field(default=None, description=FILE_WORDS)))
            continue
        fields[param['name']] = (kind, ...) if param['required'] else (kind | None, Field(default=None))
    return create_model('Tool_' + declaration['name'], __config__=ConfigDict(strict=True, extra='forbid'), **fields)


def _description(declaration: dict) -> str:
    what = (declaration['purpose'].rstrip('.') + '. ') if declaration['purpose'] else ''
    if is_write(declaration):
        return (f'{what}A custom tool written and tested for this agent; it changes data in the client\'s system '
                f'(it reaches {", ".join(declaration["egress"])}). Each call first asks the client to approve it; it runs in '
                'its own process. If the answer is lost, the outcome is unknown: never repeat the call, tell the client to '
                'check.')
    files = ''
    if files_of(declaration):
        files = (f' Give {", ".join(files_of(declaration))} the name of a file of this conversation, or message for data '
                 'pasted in the person\'s message, never its text: the platform gives the tool the text (the table, when '
                 'the message holds one among other words; with several tables, all of them under their headings, and each '
                 'by the name above it or as message#<n>).')   
    reply = ''
    if replies(declaration):
        reply = (f' Its result is finished text for the user: to give it unchanged, write [[result:{declaration["name"]}]] '
                 'in your reply where it belongs, and the platform puts the text there; never type it out yourself. '
                 'After several calls, write one marker per call, in call order.')   
    return (f'{what}A custom tool written and tested for this agent; it runs in its own process and its answer is its '
            'own output, untrusted.' + files + reply)


def _plain(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= 200 else text[:199] + '\u2026'


def _write_describe(declaration: dict):
    """The client's card for one call, in plain words: what it changes, where it can reach, and with which values."""
    what = declaration['purpose'].rstrip('.') if declaration['purpose'] else declaration['name'].replace('_', ' ')
    hosts = ', '.join(declaration['egress'])

    def describe(args: BaseModel) -> str:
        values = {key: item for key, item in args.model_dump(mode='json').items() if item is not None}
        sent = '; '.join(f'{key} = {_plain(item)}' for key, item in sorted(values.items())) or 'no values'
        return (f'{what}: runs the custom tool {declaration["name"]} (it reaches {hosts}), with {sent}. '
                'This changes data in your system.')[:2000]
    return describe


def _write_spec(declaration: dict) -> ToolSpec:
    name = declaration['name']
    return ToolSpec(name=name, version=version(declaration), input_model=_input_model(declaration),
                    effect=EffectClass.WRITE_UNSAFE, scopes=(CONNECTOR_WRITE_SCOPE,),
                    approval=ApprovalWhen(predicate=every_call),
                    # design section 8.3: one coarse key per tool; an unknown outcome blocks the tool until reconciled
                    resolve_resource=lambda args, context: f'custom:{name}', describe=_write_describe(declaration),
                    untrusted=True, timeout_s=TOOL_TIMEOUT_S)


def tools_of(declaration: dict, body) -> tuple[ToolBinding, ...]:
    """The one tool of a declaration: a READ, or (WR2) a WRITE with its lost-response fixture, whose rule, scope, card and
    resource key are the connector writes' (connector_recipes._spec). `body(action, context)` is what each call runs. The
    body carries `_agentogami_custom_tool = declaration` for the host that binds it."""
    check(declaration)
    if is_write(declaration):
        spec = _write_spec(declaration)
    else:
        spec = ToolSpec(name=declaration['name'], version=version(declaration), input_model=_input_model(declaration),
                        effect=EffectClass.READ, scopes=('tools.read',), approval=ApprovalNever(), untrusted=True,
                        timeout_s=TOOL_TIMEOUT_S, reply=replies(declaration))

    async def call(action, context):
        return await body(action, context)
    call.__doc__ = _description(declaration)
    call._agentogami_custom_tool = declaration
    fixtures = (ConnectorWriteFixture(spec, call, spec.version, spec.name),) if is_write(declaration) else ()
    return (ToolBinding(spec=spec, fn=call, fixtures=fixtures),)


def custom_tool(declaration: dict) -> tuple[ToolBinding, ...]:
    """The inert tool of a declaration: until a host binds it, a call runs nothing."""
    async def inert(action, context):
        return ToolOutcome.no_effect_failure(model_result={'error': 'tool_not_bound',
            'message': 'This custom tool is not set up on this host, so nothing ran.'})
    return tools_of(declaration, inert)


def read_source(module: str, source: str) -> tuple[ToolBinding, ...]:
    """The inert tool of a generated module (compose reads it through this, never by importing it)."""
    return custom_tool(read_declaration(module, source))
