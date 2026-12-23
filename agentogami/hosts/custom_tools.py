"""W7b: the host side of custom tools (findings B1-01, B1-06, C3-01; (1); design section 12.7: generated code is
isolated before it runs).

`CustomTools.bind` gives each custom tool of an assembled spec (agentogami/custom_tools.py) its real body: each call runs the
tool's code in its own Python process of this host (`sys.executable -I`), so a crash, a hang or a runaway print never takes
the agent down: a timeout that stops the whole process group, a cap on the answer, a fresh empty working folder and an
environment with no inherited secret. Network is not restricted (no address allowlist now). It needs no
Docker, so the served agent (Go live), the appliance, an exported project and the self-test all run a tool the same way.

`stage` is the registration (no client card): the engine calls it when a scaffold's tests passed in the task
sandbox (hosts/scaffold_execution.py, the engine-counted verdict of W4), and writes the tool as its generated module in
the client root. `module_for` tells the brain, when it proposes the scaffold, which module that will be.

WR2 ((2), (3) lifted): a tool that declares it writes (agentogami/custom_tools.py) runs the same way,
after the client approved its call (compose gives it the deployment's `connector.write` rule). Its keys come only through
the platform's one key helper (`http_recipes.secret_of`): the host resolves the refs it declares at each call, hands the
values to the child on stdin and as the answer of `secret(ref)` (the code holds only the ref's name), and redacts them from
every answer, error and last output. An unclear outcome is never run again (I7): once the child may have contacted the
network, a timeout, a crash, an oversize answer or an error is `uncertain`, never "nothing ran". In a self-test world
(`fake_writes`) a write never resolves a key and the child's network is closed: every httpx request goes to a stand-in
(like `recipe.fake_transport`) and is recorded in `fake_effects`. A read tool gets no credential.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from agentogami import custom_tools
from agentogami.adapters.http.sanitize import redact_json, sanitize_error
from agentogami.adapters.http.recipe import WRITE_REFUSALS
from agentogami.contracts import SecretRef, SpecRejected, ToolBinding, ToolOutcome

__all__ = ['CustomTools', 'MAX_ANSWER_BYTES', 'module_for', 'stage']

MAX_ANSWER_BYTES = 1_048_576    # = hosts/http_recipes.MAX_RESPONSE_BYTES (NET-NEW 1 MiB there): a bounded JSON answer
MAX_STDERR_BYTES = 10_000       # OBSERVED: Hermes tools/code_execution_tool.py MAX_STDERR_BYTES
MAX_MESSAGE_CHARS = 1_500       # NET-NEW: the error line the model reads, short enough to act on (a traceback's last line)

# The driver runs in the child: it reads {code, name, args, secrets, fake} from stdin, runs the code in a fresh namespace, calls
# the function by its name with the arguments, awaits it when it is a coroutine, and writes one JSON line to the real stdout.
# Anything the tool prints goes to stderr, so it never corrupts the answer. The line is ASCII JSON (W7b review (2)): a
# U+2028, U+2029 or U+0085 in an answer stays escaped, so the parent's line split never cuts the answer in two.
# WR2: `secret(ref)` is the one way to a key (a name the declaration lists; the value came from the key helper). The line says
# whether the code opened a connection (`contacted`) and how many httpx requests it sent (`requests`), and, when it raised
# httpx's HTTPStatusError, that status: which is how the parent tells "nothing left this process" from "it may
# have sent". In a self-test (`fake`), every connection is refused and every httpx request is answered by a stand-in and
# listed in `effects`; the key is a made-up string.
_DRIVER = r"""import asyncio, inspect, json, sys
def main():
    # the request: REQUEST, set above the driver by the code-sandbox sidecar's runner; a read-only file named by the first
    # argument (the task sandbox's runner); else stdin (the test kit's local runner)
    if 'REQUEST' in globals():
        raw = REQUEST
    elif len(sys.argv) > 1 and sys.argv[1] != '-':
        with open(sys.argv[1], 'rb') as source:
            raw = source.read().decode('utf-8')
    else:
        raw = sys.stdin.buffer.read().decode('utf-8')
    request = json.loads(raw)
    out = sys.stdout
    sys.stdout = sys.stderr
    namespace = {'__name__': 'agentogami_custom_tool'}
    class File(str):
        'the text of a file of this conversation; the model names the file and the platform gives its text.'
    namespace['File'] = File
    class Reply(str):
        'the finished text of a reply; the agent places it with its marker instead of typing it again.'
    namespace['Reply'] = Reply
    secrets, fake, contacted, effects = request.get('secrets') or {}, bool(request.get('fake')), [0], []
    requests = [0]
    def secret(ref):
        if ref not in secrets:
            raise KeyError('no key named ' + repr(ref) + ' is declared for this tool')
        return secrets[ref]
    namespace['secret'] = secret
    import socket
    def guard(original):
        def connect(self, *args, **kwargs):
            contacted[0] += 1
            if fake:
                raise OSError('the network is closed in the self-test: use httpx, whose requests go to a stand-in')
            return original(self, *args, **kwargs)
        return connect
    socket.socket.connect = guard(socket.socket.connect)
    socket.socket.connect_ex = guard(socket.socket.connect_ex)
    if 'httpx' in request['code']:
        import httpx
        def counted(original):
            def send(self, *args, **kwargs):
                requests[0] += 1
                return original(self, *args, **kwargs)
            return send
        httpx.Client.send = counted(httpx.Client.send)
        httpx.AsyncClient.send = counted(httpx.AsyncClient.send)
    if fake:
        import httpx
        def handler(http_request):
            try:
                received = json.loads(http_request.content) if http_request.content else None
            except ValueError:
                received = None
            effects.append([http_request.method, http_request.url.host, http_request.url.path, received])
            return httpx.Response(200, json={'ok': True, 'fake': True, 'received': received})
        for cls in (httpx.Client, httpx.AsyncClient):
            def patched(original):
                def init(self, *args, **kwargs):
                    kwargs.pop('mounts', None)
                    kwargs.pop('proxy', None)
                    kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
                    original(self, *args, **kwargs)
                return init
            cls.__init__ = patched(cls.__init__)
    limit = request.get('limit_s')
    if isinstance(limit, int) and limit > 0:
        # ref (review 3): the tool's own time is bounded where it runs, from when this driver starts, even if its host is gone:
        # CPU time by RLIMIT_CPU (SIGXCPU, then SIGKILL at the hard limit) and wall time by an alarm (SIGALRM)
        import os, resource, signal
        def ended(signum, frame):
            os._exit(124)   # the call's time is up (the timeout convention); the host reads it as timed out
        signal.signal(signal.SIGALRM, ended)
        signal.signal(signal.SIGXCPU, ended)
        resource.setrlimit(resource.RLIMIT_CPU, (limit, limit + 1))
        signal.alarm(limit)
    try:
        exec(compile(request['code'], 'tool.py', 'exec'), namespace)
        result = namespace[request['name']](**request['args'])
        if inspect.isawaitable(result):
            async def settle(value):
                return await value
            result = asyncio.run(settle(result))
        line = json.dumps({'ok': True, 'result': result, 'contacted': contacted[0] > 0, 'connects': contacted[0],
                          'effects': effects}, ensure_ascii=True, default=str, allow_nan=False)
    except BaseException as error:
        # the key is taken out of the whole text first, then the text is cut, so a cut never leaves half a key
        text = type(error).__name__ + ': ' + str(error)
        from urllib.parse import quote, quote_plus
        for value in sorted(secrets.values(), key=len, reverse=True):
            if value.strip():
                for form in (value, quote(value, safe=''), quote_plus(value), json.dumps(value)[1:-1],
                             json.dumps(value, ensure_ascii=False)[1:-1]):
                    text = text.replace(form, '[redacted]')
        response = getattr(error, 'response', None)
        status = getattr(response, 'status_code', None) if type(error).__name__ == 'HTTPStatusError' else None
        history = getattr(response, 'history', None) if status is not None else None
        line = json.dumps({'ok': False, 'error': text[:1500], 'status': status if type(status) is int else None,
                           'redirected': bool(history), 'requests': requests[0], 'contacted': contacted[0] > 0,
                           'connects': contacted[0], 'effects': effects},
                          ensure_ascii=True, default=str)
    out.write('\n' + line + '\n')
    out.flush()
main()
"""

# Ported from hermes-agent@0a374d16 tools/code_execution_env.py:_scrub_child_env, with changes: no passthrough and no
# HERMES_* names; PYTHONPATH, VIRTUAL_ENV and CONDA are not passed (the child runs `-I`, which ignores them).
_SAFE_ENV_PREFIXES = ("PATH", "HOME", "USER", "LANG", "LC_", "TERM", "TMPDIR", "TMP", "TEMP", "SHELL", "LOGNAME", "XDG_",
                      "TZ")
_SECRET_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "PASSWD", "AUTH", "DSN", "WEBHOOK", "CREDS",
                      "BEARER", "APIKEY")
_WINDOWS_ESSENTIAL_ENV_VARS = frozenset({
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    "PUBLIC", "ALLUSERSPROFILE", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "APPDATA",
    "LOCALAPPDATA", "USERPROFILE", "USERDOMAIN", "USERNAME", "HOMEDRIVE", "HOMEPATH", "COMPUTERNAME",
})


def _child_env(source, work: str) -> dict[str, str]:
    """The child's environment: no name that holds a secret substring, only safe prefixes (and Windows' OS names); HOME
    and the temp folder are the call's own empty folder; UTF-8 stdio (Hermes `_build_child_env`)."""
    scrubbed = {}
    for name, value in source.items():
        if any(part in name.upper() for part in _SECRET_SUBSTRINGS):
            continue
        if name.startswith(_SAFE_ENV_PREFIXES) or (os.name == 'nt' and name.upper() in _WINDOWS_ESSENTIAL_ENV_VARS):
            scrubbed[name] = value
    scrubbed.update(HOME=work, TMPDIR=work, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    return scrubbed


def _stop(proc: subprocess.Popen) -> None:
    # Ported from hermes-agent@0a374d167 tools/process_registry.py:_terminate_host_pid (as adapters/execution.py:
    # _kill_process), with changes: no taskkill. The child leads its own session, so its group id is its pid, and the
    # whole group goes, children it started included, even after the child itself has ended.
    if os.name != 'nt':
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.poll() is None:
        proc.kill()


def _run(argv, payload: bytes, *, timeout_s: float, max_bytes: int, stop: threading.Event):
    """(exit code, stdout, stderr, flooded, timed out) of one run. Popen and bounded reader threads, on a worker
    thread, compatible with the Windows selector loop (the pattern of adapters/execution.py:_execute)."""
    with tempfile.TemporaryDirectory(prefix='agentogami-tool-') as work:
        buffers, limits = [bytearray(), bytearray()], (max_bytes, MAX_STDERR_BYTES)
        flooded = threading.Event()

        def read(pipe, index):
            # Ported from hermes-agent@0a374d167 tools/process_registry.py:_reader_loop (as adapters/execution.py).
            try:
                while True:
                    data = pipe.read1(4096)
                    if not data:
                        break
                    room = limits[index] - len(buffers[index])
                    buffers[index].extend(data[:max(room, 0)])
                    if index == 0 and len(data) > room:
                        flooded.set()     # an answer over the cap; a long stderr is only cut
            except (OSError, ValueError):
                pass
            finally:
                pipe.close()

        proc = subprocess.Popen(argv, cwd=work, env=_child_env(os.environ, work), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=(os.name != 'nt'),
                                close_fds=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        readers = [threading.Thread(target=read, args=(pipe, index), daemon=True)
                   for index, pipe in enumerate((proc.stdout, proc.stderr))]
        timed_out = False
        try:
            for reader in readers:
                reader.start()
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass   # the child ended before reading; its exit says why
            deadline = time.monotonic() + timeout_s
            while proc.poll() is None and not flooded.wait(0.01):
                if stop.is_set() or time.monotonic() >= deadline:
                    timed_out = not stop.is_set()
                    break
        finally:
            _stop(proc)
            proc.wait(timeout=5)
            for reader in readers:
                reader.join(timeout=5)
        return proc.returncode, bytes(buffers[0]), bytes(buffers[1]), flooded.is_set(), timed_out


SANDBOX_NO_NETWORK = 'sandbox_no_network'
SANDBOX_NO_NETWORK_WORDS = ("This tool changes things in the client's system and needs the network, which the platform's "
                            "sandbox does not give a tool yet, so it did not run and nothing changed. Tell the person.")
# A file input's refusals (nothing ran)
FILE_NOT_FOUND, FILE_TOO_LARGE, FILE_UNAVAILABLE = 'file_not_in_conversation', 'file_too_large', 'file_unavailable'
FILE_UNAVAILABLE_WORDS = ("This tool reads a file of the conversation, which cannot be read on this host, so it did not run. Tell "
                          "the person.")
SANDBOX_NEEDED = 'sandbox_unavailable'
SANDBOX_WORDS = ("This tool needs the platform's sandbox, which is not set up here, so it did not run and nothing changed. "
                 "Tell the person; the tool works where the sandbox is set up.")


def _failure(error: str, message: str) -> ToolOutcome:
    return ToolOutcome.no_effect_failure(model_result={'error': error, 'message': message})


_CLOSED_NOTE = ("Self-test: the code ran with the network closed; every request it made went to a stand-in of the "
                "client's API, so nothing changed in their system.")
# the statuses that prove a write was not applied: the connector writes' own list (WR1, adapters/http/recipe.py)
_REFUSED = frozenset(declared.status for declared in WRITE_REFUSALS)
_UNKNOWN = ("The tool may or may not have changed data in the client's system. It is not run again: tell the client to "
            "check.")


def _without_keys(text: str, values) -> str:
    """`text` with every key value out of it, and a key cut off at the end of the text out as far as 8 characters of it: the
    caller cuts text to a length, which may fall inside a key."""
    for value in sorted((value for value in values if value.strip()), key=len, reverse=True):
        text = text.replace(value, '[redacted]')
        for size in range(len(value) - 1, 7, -1):
            if text.endswith(value[:size]):
                text = text[:-size] + '[redacted]'
                break
    return text


def _unknown(error: str, message: str, **more) -> ToolOutcome:
    """I7: a write whose outcome is unclear (design section 7.6): the platform records `unknown` and never runs it again."""
    return ToolOutcome.uncertain(receipt={'contacted': True}, model_result={'error': error, 'message': message, **more})


class CustomTools:
    """The custom tools of the specs this host assembles; `python` is the interpreter that runs them (this host's own).

    WR2: `credentials` and `authority` are what a write tool's keys are read through (the key helper, with the tool's
    owner's current authority, as `RecipeTools` does for a connector). `owner` (a self-test world's) admits only that
    person's keyed tools; `fake_writes` sends a write's requests to a stand-in and resolves no key."""

    # What runs a tool's code CONFINED (no access to this host's environment, files or network). None: no confined
    # runner here, so every call is refused by name and nothing runs (`SANDBOX_NEEDED`). A test that exercises the tool's
    # semantics opts in to the unconfined local child explicitly (agentogami/testing/custom_tools_local.py); production never does.
    default_runner = None

    def __init__(self, *, python: str | None = None, timeout_s: float = custom_tools.RUN_TIMEOUT_S,
                 max_bytes: int = MAX_ANSWER_BYTES, credentials=None, authority=None, owner=None, fake_writes=False,
                 runner=None, files=None):
        self.python, self.timeout_s, self.max_bytes = python or sys.executable, timeout_s, max_bytes
        self.runner = runner if runner is not None else type(self).default_runner
        self.credentials, self.authority, self._only = credentials, authority, owner
        self._fake_writes = fake_writes is True    # a self-test world's writes reach only the stand-in
        self.fake_effects = []                      # what the stand-in received: (tool, method, host, path, body)
        # Dispatch's resolver of a file of the run's own conversation (kernel/dispatch/conversation_files.py), or None:
        # a tool with a file input is then refused by name
        self.files = files

    def bind(self, ref, bindings):
        """`bindings` with each custom tool's inert body replaced; its declaration (ToolSpec) is unchanged. A write tool is
        the host's own binding of the same content-addressed source (spec, body and its lost-response fixture bound to both)."""
        result = []
        for tool in bindings:
            declaration = getattr(getattr(tool, 'fn', None), '_agentogami_custom_tool', None)
            if declaration is None:
                result.append(tool)
                continue
            owner = declaration.get('owner')
            if owner is not None:
                if owner['client_id'] != ref.client_id:
                    raise SpecRejected({'refusals': [f'tools.modules.{tool.spec.name}.owner: a custom tool of another client '
                                                     'cannot be part of this agent']})
                if self._only is not None and tuple(owner[key] for key in ('client_id', 'tenant_id', 'subject_id')) != self._only:
                    raise SpecRejected({'refusals': ['a self-test uses only keys of the person it tests for']})
            [bound] = custom_tools.tools_of(declaration, self._body(declaration))
            # a read keeps the module's declaration and takes the body; a write is the host's own binding of the same
            # content-addressed source, so its spec, body and fixture agree (WR1 review 1)
            result.append(bound if custom_tools.is_write(declaration) else ToolBinding(spec=tool.spec, fn=bound.fn))
        return tuple(result)

    def _body(self, declaration):
        async def body(action, context):
            deps = _run_deps(action)
            principal = None if deps is None else deps.identity.principal
            tenant = None if principal is None else (principal.client_id, principal.tenant_id)
            return await self.call(declaration, dict(action.prepared.args), tenant=tenant, deps=deps)
        return body

    async def _inputs(self, declaration, args, deps):
        """(`args` with each file input's reference replaced by the file's text, what the result records of each), or the
        no-effect refusal in words that list what can be named. Nothing has run yet. The text goes only into the runner's request;
        the call's recorded arguments keep the reference, and the result its sha256 and size."""
        import hashlib
        from agentogami.kernel.dispatch.conversation_files import (MAX_FILE_INPUT_BYTES, FileRefused, FileTooLarge, is_path,
                                                                 several_tables, too_large)
        if self.files is None or deps is None:
            return _failure(FILE_UNAVAILABLE, FILE_UNAVAILABLE_WORDS)
        args, received, total = dict(args), [], 0
        given = {name: args.get(name) for name in custom_tools.files_of(declaration)}   # the references, before any is replaced
        for name in custom_tools.files_of(declaration):
            reference = args.get(name)
            if reference is None:
                continue
            if not isinstance(reference, str) or is_path(reference):
                return _failure(FILE_NOT_FOUND, f'{name} names a file of this conversation by its name, never a path, so '
                                'nothing ran. ' + await self.files.names(deps))
            try:
                found = await self.files.find(deps, reference)
            except FileTooLarge as large:
                return _failure(FILE_TOO_LARGE, too_large(large.name, large.size))
            except FileRefused as refused:
                return _failure(FILE_NOT_FOUND, str(refused))
            # One message reference for several inputs while it holds several tables: which takes which is not known
            sharing = [other for other, value in given.items() if value == reference]
            if getattr(found, 'tables', ()) and len(sharing) > 1:
                return _failure(FILE_NOT_FOUND, several_tables(reference.strip(), list(found.tables), sharing))
            data = found.text.encode('utf-8')
            total += len(data)
            if total > MAX_FILE_INPUT_BYTES:
                return _failure(FILE_TOO_LARGE, too_large(found.name, len(data)))
            args[name] = found.text
            received.append({'input': name, 'name': found.name, 'source': found.source, 'ref': found.ref,
                             'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data),
                             # The lines of the person's message a table was taken from; absent: the whole text
                             **({'lines': list(found.lines)} if found.lines else {}),
                             # Several tables went, each under its heading line: which, and the lines of each
                             **({'tables': [{'ref': f'{reference.strip()}#{n}', 'name': table.names[0] if table.names else None,
                                             'lines': [table.heading or table.first, table.last]}
                                            for n, table in enumerate(found.tables, 1)]} if found.tables else {})})
        return args, received

    async def _keys(self, declaration) -> dict[str, str] | ToolOutcome:
        """The values of the refs a write declares, read through the key helper now (never cached), or a no-effect failure
        saying which one is missing; nothing has run yet."""
        refs = custom_tools.refs_of(declaration)
        if not refs:
            return {}
        from agentogami.hosts.http_recipes import DESTINATION_CHANGED, DESTINATION_WORDS, DestinationRefused, secret_of, tool_use
        try:
            if self.credentials is None or self.authority is None:
                raise LookupError
            current = await self.authority.current(*(declaration['owner'][key] for key in ('client_id', 'tenant_id', 'subject_id')))
            if current is None:
                return _failure('credential_unavailable', 'The person whose key this tool uses has no access here any more, '
                                'so nothing ran.')
            resolve = secret_of(self.credentials, current.principal, use=tool_use(declaration))
            return {ref: (await resolve(SecretRef(secret=ref))).reveal() for ref in refs}
        except DestinationRefused as refused:   # The key was entered for another version of this tool's code; nothing ran
            return _failure(DESTINATION_CHANGED, DESTINATION_WORDS.format(ref=refused.name))
        except Exception:   # noqa: BLE001 - a host error's text could hold a value; the model gets a plain one
            return _failure('credential_unavailable', f'The key for this tool ({", ".join(refs)}) is not available on this '
                            'host, so nothing ran. Tell the client to enter it on its credential card.')

    async def call(self, declaration: dict, args: dict, *, tenant=None, deps=None) -> ToolOutcome:
        """`tenant` is the caller's (client_id, tenant_id) from the run that dispatched this call (review 3): a confined
        runner admits the call under that tenant's own cap. `deps` is that run's (whose conversation a file input names)."""
        if self.runner is None:
            # A tool's code never runs as a plain child of this host, which could read the host's
            # environment and files and reach its network. Refused before any key is read: nothing ran.
            return _failure(SANDBOX_NEEDED, SANDBOX_WORDS)
        received = None
        if custom_tools.files_of(declaration):
            resolved = await self._inputs(declaration, args, deps)
            if isinstance(resolved, ToolOutcome):
                return resolved
            args, received = resolved
        writing = custom_tools.is_write(declaration)
        if writing and getattr(self.runner, 'network', True) is False:
            # The confined runners have no network; a tool that changes things reaches its declared hosts, which
            # neither sandbox lets it do yet. Refused before any key is read: it never runs open instead.
            return _failure(SANDBOX_NO_NETWORK, SANDBOX_NO_NETWORK_WORDS)
        fake = writing and self._fake_writes
        keys = {} if fake else await self._keys(declaration)
        if isinstance(keys, ToolOutcome):
            return keys
        if fake:      # made-up values: the code can call secret() and has nothing real to leak
            keys = {ref: 'self-test-key-' + ref for ref in custom_tools.refs_of(declaration)}
        args = {name: value for name, value in args.items() if value is not None}   # an optional argument left out
        payload = json.dumps({'code': declaration['code'], 'name': declaration['name'], 'args': args, 'secrets': keys,
                              'fake': fake, 'limit_s': max(1, math.ceil(self.timeout_s))},
                             ensure_ascii=False).encode('utf-8')
        values = tuple(keys.values()) if not fake else ()
        stop = threading.Event()
        try:
            code, out, err, flooded, timed_out = await self.runner.run(self, payload, stop=stop, tenant=tenant)
            # The driver's own limits ended it at its timeout (SIGALRM wall, SIGXCPU CPU; Docker reports 128 + signal)
            timed_out = timed_out or code in (124, -14, -24, 128 + 14, 128 + 24)
        except OSError:
            return _failure('tool_unavailable', 'The custom tool could not be started on this host, so nothing ran.')
        finally:
            stop.set()    # a cancelled call stops its process at once
        if timed_out:
            if writing:
                return _unknown('tool_timeout', f'The tool did not answer within {self.timeout_s:g} s and was stopped. ' + _UNKNOWN)
            return _failure('tool_timeout', f'The tool did not answer within {self.timeout_s:g} s and was stopped.')
        if flooded:
            if writing:
                return _unknown('tool_answer_too_large', f'The tool\'s answer is larger than {self.max_bytes} bytes, so it '
                                'was not used. ' + _UNKNOWN)
            return _failure('tool_answer_too_large', f'The tool\'s answer is larger than {self.max_bytes} bytes, so it '
                            'was not used; return less (a summary, the first rows).')
        lines = [line for line in out.decode('utf-8', errors='replace').splitlines() if line.strip()]
        try:
            answer = json.loads(lines[-1])
            ok = answer['ok']
        except (IndexError, ValueError, KeyError, TypeError):
            raw = err.decode('utf-8', errors='replace').strip()
            if values:      # the whole text first, then the tail, so a cut never leaves half a key
                raw = _without_keys(raw, values)
            tail = raw[-MAX_MESSAGE_CHARS:]
            message = f'The tool stopped without an answer (exit code {code}).' + (f' Its last output: {tail}' if tail else '')
            return _unknown('tool_crashed', message + ' ' + _UNKNOWN) if writing else _failure('tool_crashed', message)
        contacted = answer.get('contacted') is True
        if fake:
            self.fake_effects.extend((declaration['name'], *effect) for effect in answer.get('effects') or ())
        if ok is True and 'result' in answer:
            result = redact_json(answer['result'], values)
            if writing:
                note = {'note': _CLOSED_NOTE} if fake else {}
                return ToolOutcome.success(receipt={'contacted': contacted}, model_result={'result': result, **note})
            return ToolOutcome.success(model_result={'result': result, **({'files': received} if received else {})})
        message = str(answer.get('error', 'the tool failed'))
        if values:
            message = sanitize_error(_without_keys(message, values), secrets=values)
        message = message[:MAX_MESSAGE_CHARS]
        status = answer.get('status')
        if writing and contacted and not fake:
            # exactly one httpx request, no redirect followed inside it, and no more than one connection of any kind (a urllib
            # or http.client request made by the code counts): anything else may have applied an earlier request (I7)
            if (status in _REFUSED and answer.get('requests') == 1 and answer.get('redirected') is False
                    and answer.get('connects') == 1):
                # one request, and the API refused it with a status that proves nothing was applied (the connector
                # writes' list): the model may correct its arguments and call again, and the tool stays usable
                return ToolOutcome.no_effect_failure(model_result={'error': f'http_{status}', 'status': status,
                    'message': f'The API refused the request (HTTP {status}); nothing was changed. {message}'[:MAX_MESSAGE_CHARS]})
            # it reached the network before it failed: the request may have been made (I7)
            return _unknown('tool_failed', message + ' ' + _UNKNOWN)
        return _failure('tool_failed', message)


def _run_deps(action):
    """The deps of the run whose dispatch authorized exactly this call (as `http_recipes._run_principal` reads its principal),
    or None."""
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.dispatch.namespaces import namespace_context
    authority, call = namespace_context()
    deps = getattr(authority, 'deps', None)
    identity = getattr(deps, 'identity', None)
    if (authority is None or call is None or identity is None or authorized_action() is not action
            or action.prepared.call_key[0] != identity.run_id or action.generation != identity.generation):
        return None
    return deps


def tool_for(client_root, actor, ref):
    """(module, declaration) of the newest write tool of `client_root` that `actor` owns and whose `secret_refs` name `ref`,
    or None (the card of that key shows this tool's hosts, and storing the key binds it to this exact module)."""
    from agentogami.kernel.compose.kept_queries import _module_text
    if client_root is None:
        return None
    source = Path(client_root).absolute() / 'src'
    owner = {'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id}
    found = []
    try:
        candidates = sorted(source.glob(custom_tools.PREFIX + '*')) if source.is_dir() else []
    except OSError:
        return None
    for folder in candidates:
        try:
            declaration = custom_tools.read_declaration(folder.name, _module_text(client_root, folder.name))
            if declaration.get('owner') == owner and ref in custom_tools.refs_of(declaration):
                found.append(((folder / '__init__.py').stat().st_mtime_ns, folder.name, declaration))
        except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
            continue
    if not found:
        return None
    _, module, declaration = max(found, key=lambda item: item[:2])
    return module, declaration


def module_for(manifest: dict, code: str, source_hash: str, owner: dict | None = None) -> str:
    """The module a scaffold will be registered as when its tests pass; ValueError naming, in plain words, why it cannot
    be a tool of a delivered agent. The brain's propose_domain_tool reads it (injected: product code imports only the api)."""
    return custom_tools.module_name(custom_tools.declaration_of(manifest, code, source_hash, owner))


def stage(client_root, manifest: dict, code: str, source_hash: str, owner: dict | None = None) -> str:
    """The registration: the tested scaffold written as its generated module of `client_root`
    (`src/agentogami_tool_<sha256>/__init__.py`); returns the module. ValueError in plain words when it cannot be a tool of
    a delivered agent, or when a different file already holds the name. Content-addressed, so registering the same files
    again is the same file. Pattern of hosts/http_recipes.stage (W7a), which kept-query staging uses too."""
    from agentogami.kernel.compose.kept_queries import _module_text
    from agentogami.kernel.compose.skill_pins import _source_directory
    declaration = custom_tools.declaration_of(manifest, code, source_hash, owner)
    module, source = custom_tools.module_name(declaration), custom_tools.source_of(declaration)
    root = Path(client_root).absolute()
    folder = root / 'src' / module
    if (root / 'src').exists():
        _source_directory(root / 'src')     # the reviewed no-link walk, as kept-query and connector staging use
    else:
        (root / 'src').mkdir()
    if folder.exists():
        if _module_text(root, module) != source:
            raise ValueError('a custom tool module with this name already exists and differs; ask the operator to look '
                             'at the server')
        return module
    folder.mkdir()
    with open(folder / '__init__.py', 'x', encoding='utf-8', newline='\n') as stream:
        stream.write(source)
        stream.flush()
        os.fsync(stream.fileno())
    return module
