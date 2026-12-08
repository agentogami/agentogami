"""05.20 / product-ux4: trusted scaffold snapshots and backend evidence.

The existing task authority and isolated backend own execution. This adapter
only binds WorkspaceStore source bytes and consumes its finished journal.
"""
import asyncio
import hashlib
import json
import re
from dataclasses import dataclass

from agentogami.contracts import GuardViolation, RunFence
from brain.ext.scaffold import (ScaffoldError, ScaffoldManifest, _check_resolved, _current_version,
    _paths_refusal, check_test_composition, static_check)
from agentogami.hosts.product import principal_binding
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.hosts.sandbox_outputs import SandboxOutputs


def _hash(data):
    return hashlib.sha256(data).hexdigest()


class ScaffoldVersionRefused(GuardViolation):
    """A test of a tool version that is not the newest staged one, said with its
    reason (dispatch shows `model_reason`, kernel/dispatch/capability.py:_named_reason) in place of "This call could not be
    authorized.". Host words only: the tool's name and version numbers."""

    def __init__(self, message, model_reason):
        super().__init__(message)
        self.model_reason = model_reason


def _version_refusal(name, version, current):
    staged = ('A tool is staged from its file when the design that holds it is loaded, and that reply names the exact '
              'test_scaffold call (name and version). Nothing was run.')
    if current is None:
        return ScaffoldVersionRefused('scaffold not staged', f'test_scaffold: there is no staged tool {name} to test yet. '
                                      + staged)
    return ScaffoldVersionRefused('scaffold version changed; prepare the current version',
        f'test_scaffold: {name} has no staged version {version} to test; its newest staged version is {current}. A changed file '
        'becomes a new version when it is loaded again. ' + staged)


def capture(products, principal, wid, name, version):
    """Retain exact bytes under the existing writer; pathname rereads grant nothing."""
    if (type(name) is not str or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', name) is None
            or type(version) is not int or version < 1):
        raise GuardViolation('scaffold identity refused')
    store = products.owned(principal, wid)
    with store.writer(wid):
        products.owned(principal, wid)
        try:
            current = _current_version(store, wid, name)
        except ScaffoldError:
            current = None
        if version != current:
            raise _version_refusal(name, version, current)
        if _paths_refusal(store, wid, name, version) is not None:
            raise GuardViolation('scaffold paths refused')
        base = f'tools/{name}/v{version}'
        files = {}
        for relative in ('manifest.json', 'tool.py', 'test_tool.py'):
            _check_resolved(store, wid, base+'/'+relative, 'tools')
            # Reuse the existing bounded, opened-file identity guard (04.24).
            raw = SkillPackageStore._skill_manifest_bytes(store._find(wid)/base/relative)
            files[relative] = {'content':raw.decode('utf-8'), 'sha256':_hash(raw), 'size':len(raw)}
        manifest = ScaffoldManifest.from_dict(json.loads(files['manifest.json']['content']))
        # WR2 ((3) lifted): a tool that declares it changes things may name credential refs; the sandbox gives its tests a
        # made-up key (`secret` below), never a stored one. A tool that only reads, or a ref that is not a credential name
        # (a vault reference), keeps the boundary.
        if (manifest.name, manifest.version) != (name, version) or (manifest.secret_refs and not (
                manifest.side_effects is True and all(
                    isinstance(ref, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,127}', ref) for ref in manifest.secret_refs))):
            raise GuardViolation('scaffold manifest identity or credential boundary refused')
        static_check(files['tool.py']['content'], manifest)
        check_test_composition(files['test_tool.py']['content'], manifest, files['tool.py']['content'])
        return {'workspace_id':wid, 'owner':principal_binding(principal), 'name':name,
            'version':version, 'files':files, 'egress_hosts':list(manifest.egress)}


# Same invocation contract as ext/scaffold.py:run_sandbox_tests. All compilation/execution below happens only inside the
# existing backend.
# B3-01: the verdict is not a line the code under test could print. The driver gets a per-operation nonce as its one
# argument and prints `SANDBOX_TESTS_OK <nonce> <count>` only after every collected test returned; `tests_passed` accepts only
# that line.
# security review 1 (finding 2): code under test walked to the driver's frame, read the nonce and printed the line. Now
# the driver never runs model code: it reads the test NAMES from test_tool.py's syntax tree and runs each test in a child
# process of its own (`_CHILD`) with no nonce and no inherited descriptor. A test counts only when its child exits 0 and its
# last line names the child's own token, which the child reads from stdin and closes before any model code runs, so code that
# ends its process early (or raises an exit) never counts as a pass. The child's output goes to the driver's stderr only, every
# line prefixed (`  | `), so stdout holds the driver's own lines alone; and the driver makes
# itself non-dumpable first (PR_SET_DUMPABLE 0), so a process of the same uid can neither read its memory nor open its
# output through /proc. A driver that cannot do that refuses (exit 3): never a pass.
# This stops a test from printing a pass it did not earn by the ordinary means, not code that runs
# anything it likes: such code (it got past the static check through `functools.singledispatch` evaluating a string annotation)
# read its child's token from a parent frame and forged the pass. So a pass is evidence that the tool behaves as its own tests
# say, never proof against a tool written to deceive; the sandbox bounds what any code reaches, and the client's approval of the
# exact code by its hash on the build card is what binds.
# Ported in idea from hermes-agent@0a374d167 agent/verification_evidence.py (a test result is evidence the host reads, not a
# claim the subject makes), with changes: here it gates, so the host counts it.
_MARKER = 'SANDBOX_TESTS_OK'
_CHILD = """import asyncio, inspect, os, runpy, sys
def main():
    # the test's own token, read before any model code runs; stdin is then closed, so the code cannot read it there
    token = sys.stdin.buffer.read(64).decode('ascii')
    sys.stdin.close()
    sys.stdin = open(os.devnull)
    name = sys.argv[1]
    sys.path.insert(0, '/workspace/.scaffold')
    def own(code):
        # a test imports the tool it tests by the tool's own name; it resolves to the module the tests run in. The static
        # check lets a test import only the tool's own functions and classes that way.
        import json, re, types
        try:
            with open('/workspace/.scaffold/manifest.json', encoding='utf-8') as manifest:
                tool = json.load(manifest).get('name')
        except (OSError, ValueError, AttributeError):
            return
        if isinstance(tool, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', tool) and tool not in sys.modules \
                and tool not in sys.stdlib_module_names:
            module = types.ModuleType(tool)
            module.__dict__.update(code)
            sys.modules[tool] = module
    def secret(ref):
        return 'sandbox-test-key'
    class File(str):
        'the text of a file of the conversation (the served agent gives it; a test passes text or input_file(name))'
    class Reply(str):
        'the finished text of a reply (the served agent places it with its marker instead of typing it again)'
    def input_file(name):
        # a test's fixture: the text of one of the client's uploads staged read-only under work/inputs/, as
        # the served agent's tool gets an upload's text (UTF-8, every line end one LF); a name, never a path
        folder = '/workspace/work/inputs'
        listed = sorted(item for item in (os.listdir(folder) if os.path.isdir(folder) else ()) if item != '_listing.txt')
        if not isinstance(name, str) or name not in listed:
            raise LookupError('input_file: no client file named ' + repr(name) + ' under work/inputs/; '
                              + ('the files there: ' + ', '.join(listed) if listed else 'the client has uploaded none'))
        with open(os.path.join(folder, name), encoding='utf-8-sig', errors='replace') as source:
            return source.read()
    try:
        code = runpy.run_path('/workspace/.scaffold/tool.py', init_globals={'secret': secret, 'File': File, 'Reply': Reply})
        own(code)
        tests = runpy.run_path('/workspace/.scaffold/test_tool.py', init_globals={**code, 'input_file': input_file})
        function = tests.get(name)
        if not callable(function):
            raise RuntimeError('the scaffold test is missing')
        if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
            raise RuntimeError('generator scaffold tests are unsupported')
        result = function()
        if inspect.isgenerator(result) or inspect.isasyncgen(result):
            raise RuntimeError('generator scaffold tests are unsupported')
        if inspect.isawaitable(result):
            async def settle(value):
                await value
            asyncio.run(settle(result))
        if getattr(getattr(inspect.unwrap(function), '__code__', None), 'co_name', None) != name:
            raise RuntimeError('the name ' + name + ' is bound to another function, so its test is not what ran')
    except BaseException as error:   # an exit, an interrupt or a failure before or inside the test is never a pass
        import traceback
        traceback.print_exception(error)
        os._exit(1)
    sys.stdout.flush()
    print('\\nTEST_RETURNED ' + token, flush=True)
main()
"""
_DRIVER = """import ast, os, subprocess, sys
CHILD = """ + repr(_CHILD) + """
def protect(nonce):
    # non-dumpable: a process of the same uid can neither read this one's memory nor open its output through /proc; and the
    # nonce is blanked in this process's own command line (/proc/<pid>/cmdline stays world-readable)
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:
        raise OSError('prctl')
    with open('/proc/self/stat', 'rb') as stat:
        fields = stat.read().rsplit(b')', 1)[1].split()
    start = int(fields[45])
    with open('/proc/self/cmdline', 'rb') as line:
        offset = line.read().index(nonce.encode('ascii'))
    ctypes.memset(start + offset, ord('0'), len(nonce))
    with open('/proc/self/cmdline', 'rb') as line:
        if nonce.encode('ascii') in line.read():
            raise OSError('the nonce is still readable')
def main(nonce):
    sys.orig_argv[:] = [argument for argument in sys.orig_argv if argument != nonce]
    try:
        protect(nonce)
    except Exception:
        print('the scaffold test driver could not protect itself, so nothing ran', file=sys.stderr)
        sys.exit(3)
    with open('/workspace/.scaffold/test_tool.py', encoding='utf-8') as source:
        tree = ast.parse(source.read())
    defined = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name.startswith('test_')]
    names = list(dict.fromkeys(defined))
    refusal = ('refus', 'reject', 'bad', 'invalid', 'error', 'denied', 'no_such', 'missing', 'unauthor', 'forbid')
    if (len(names) < 2 or len(names) != len(defined)
            or not any(word in name.lower() for name in names for word in refusal)):
        print('scaffold tests are incomplete: at least two tests with distinct names, one of them a refusal test',
              file=sys.stderr)
        sys.exit(1)
    called = 0
    for name in names:
        token = os.urandom(16).hex()
        child = subprocess.run([sys.executable, '-I', '-c', CHILD, name], input=token.encode('ascii'),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True)
        lines = child.stdout.decode('utf-8', 'replace').splitlines()
        for line in lines[-200:]:
            print('  | ' + line, file=sys.stderr)
        if child.returncode != 0 or not lines or lines[-1] != 'TEST_RETURNED ' + token:
            print('FAILED', name, file=sys.stderr)
            sys.exit(1)
        called += 1
    print('\\nSANDBOX_TESTS_OK', nonce, called)
main(sys.argv.pop(1))
"""


def _nonce(op_id):
    # NET-NEW: 32 hex characters (128 bits): too long to guess, short enough for argv. Derived from the admitted operation's id.
    return hashlib.sha256(('scaffold-tests-ok:' + op_id).encode('utf-8')).hexdigest()[:32]


def argv(python, op_id):
    return (python, '-c', _DRIVER, _nonce(op_id))


def tests_passed(result, op_id):
    """The scaffold verdict: a clean exit and the driver's closing line for THIS operation, naming at least the two
    tests a scaffold needs (SCAFFOLD-SAFETY 4.3). A bare marker, another operation's line or a guessed one is not a pass."""
    if result.exit_code != 0 or result.timed_out:
        return False
    for line in result.stdout_excerpt.splitlines():
        parts = line.split(' ')
        if (len(parts) == 3 and parts[0] == _MARKER and parts[1] == _nonce(op_id)
                and parts[2].isdigit() and int(parts[2]) >= 2):
            return True
    return False


@dataclass
class _Publication:
    seal: object
    action: object
    principal: object
    snapshot: dict
    active: bool = True


class ScaffoldExecution:
    def __init__(self, products, client_root=None):
        self.products = products
        # W7b: where a passing scaffold is registered as its tool module (hosts/custom_tools.stage); None: a
        # host that does not register custom tools
        self.client_root = client_root
        self._seal = object()

    def _register(self, snapshot):
        """W7b (B1-01): the registration of a scaffold whose tests the engine counted as passed, with no client
        card: its exact tested files as the generated module of the client root. {'module': name}, or {'not_a_tool': why}
        (in plain words) when it cannot be a tool of a delivered agent; {} on a host that does not register them."""
        if self.client_root is None:
            return {}
        from agentogami.hosts.custom_tools import stage
        from agentogami.hosts.scaffold_registration import reviewed_hash
        try:
            return {'module': stage(self.client_root, json.loads(snapshot['files']['manifest.json']['content']),
                                    snapshot['files']['tool.py']['content'], reviewed_hash(snapshot),
                                    owner=snapshot.get('owner'))}
        except ValueError as error:
            return {'not_a_tool': str(error)[:600]}
        except OSError:
            # W7b review (3): the test passed and is recorded; a file error here must not fail its completion on every
            # retry. The reason is plain words (the error's own text could name a server path).
            return {'not_a_tool': 'the platform could not save it as a tool on this server (a file error); ask the operator '
                                  'to look at the server, then run test_scaffold again'}

    async def facts(self, uow, run, args):
        from agentogami.kernel.runtime.workspace_reads import verified_workspace
        workspace = await verified_workspace(uow, run)
        if workspace is None:
            raise GuardViolation('scaffold requires persisted workspace provenance')
        return await asyncio.to_thread(capture, self.products, run.principal, workspace.workspace_id,
            args['name'], args['version'])

    def publication_snapshot(self, witness, run, args):
        """One ephemeral cross-thread writer handoff, never a caller mapping.

        The seal belongs to this composed host service and never crosses a
        capability port. The original dispatch action and writer lifetime are
        required in addition to the captured bytes.
        """
        from agentogami.kernel.dispatch.capability import authorized_action
        from agentogami.kernel.dispatch.namespaces import namespace_context
        authority, call = namespace_context()
        if (type(witness) is not _Publication or witness.seal is not self._seal or not witness.active
                or witness.action is not authorized_action() or witness.principal != run.principal
                or authority is None or call is None or not authority.active or not call.active
                or call.authority is not authority or call.task.done() or authority.cancelled()
                or authority.deps.stop.is_set() or witness.action.prepared.call_key[0] != run.run_id
                or witness.action.generation != run.generation
                or witness.action.prepared.tool != 'test_scaffold'
                or dict(witness.action.prepared.args) != args):
            raise GuardViolation('scaffold publication snapshot lacks its original live writer handoff')
        return witness.snapshot

    async def complete(self, outputs, journal, request, result):
        """Only the exact finished backend journal can produce a test report.

        Hermes BaseEnvironment's timeouts/interrupts never become success. I7
        keeps unknown execution unknown; this consumer cannot launch/retry it.
        """
        from agentogami.kernel.policy import scope_of
        active = outputs._live()
        authority, _, action = active
        identity = authority.deps.identity
        observed = await journal.observe(action.prepared.op_id)
        if (observed.state != 'finished' or observed.result != result or observed.request != request
                or result.op_id != action.prepared.op_id or result.journal_ref != observed.journal_ref):
            raise GuardViolation('scaffold report requires exact finished backend evidence')
        return await self._write(outputs,result)

    async def started(self, outputs):
        # A later unknown execution must never inherit an earlier test pass.
        return await self._write(outputs,None)

    async def _write(self, outputs, result):
        from agentogami.kernel.policy import scope_of
        active = outputs._live()
        authority, _, action = active
        identity = authority.deps.identity
        async with outputs.units(scope_of(identity.principal)) as uow:
            await outputs._proof(uow,active)
            loop = asyncio.get_running_loop()
            async def recheck(witness):
                outputs._live(expected=active,monitor=True)
                run = await outputs.fence(uow,RunFence(run_id=identity.run_id,generation=identity.generation))
                if run.principal != identity.principal or run.cancel_requested or run.status.value != 'running':
                    raise GuardViolation('scaffold publication run changed')
                await outputs.execution_scope.check(uow,run,action.prepared,
                    outputs.execution_scope.registry.resolve('test_scaffold'),_scaffold_snapshot=witness)
                outputs._live(expected=active,monitor=True)
            def check(witness):
                asyncio.run_coroutine_threadsafe(recheck(witness),loop).result()
            worker = asyncio.create_task(asyncio.to_thread(self._publish,identity.principal,action,result,check))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # D089/I9: retain ownership and SQL fences until the original
                # filesystem worker ends, as the existing sandbox supervisor.
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not worker.cancelled():
                    worker.exception()
                raise

    def _publish(self, principal, action, result, check):
        from agentogami.capabilities.tasks.adapter import plain
        expected = plain(action.prepared.preconditions['scaffold'])
        wid, name, version = expected['workspace_id'], expected['name'], expected['version']
        store = self.products.owned(principal,wid)
        with store.writer(wid):
            snapshot = capture(self.products,principal,wid,name,version)
            if snapshot != expected:
                raise GuardViolation('scaffold snapshot changed before publication')
            # The same existing writer is held across the async current
            # authority check, as SkillHost.publish/SkillPackageStore.commit.
            # The private checked snapshot avoids rereading on another worker
            # thread while this thread owns the WorkspaceStore writer.
            witness = _Publication(self._seal,action,principal,snapshot)
            try:
                check(witness)
            finally:
                witness.active = False
            # The awaited current-authority lookup cannot preserve an older
            # workspace owner. Keep this check inside the same writer lifetime.
            self.products.owned(principal,wid)
            hashes = {name:source['sha256'] for name,source in snapshot['files'].items()}
            if result is None:
                prior = next((event for event in store._events(wid) if event['type'] in {
                    'sandbox_tests_started','sandbox_tests_passed','sandbox_tests_failed'}
                    and (event.get('payload') or {}).get('op_id') == action.prepared.op_id),None)
                if prior is not None:
                    return prior['event_id']
                return store.record_event(wid,'sandbox_tests_started',{'tool':name,'version':version,
                    'op_id':action.prepared.op_id,'action_digest':action.prepared.digest,'snapshot':hashes})
            result_hash = _hash(result.model_dump_json().encode('utf-8'))
            for event in store._events(wid):
                payload = event.get('payload') or {}
                if event['type'] in {'sandbox_tests_passed','sandbox_tests_failed'} and payload.get('op_id') == result.op_id:
                    if payload.get('result_hash') != result_hash or payload.get('action_digest') != action.prepared.digest:
                        raise GuardViolation('scaffold completion receipt changed')
                    return {'ok':event['type']=='sandbox_tests_passed',**payload,'event_id':event['event_id']}
            ok = tests_passed(result, result.op_id)
            report = store.write_sandbox_report(wid,name,version,{'ok':ok,'exit_code':result.exit_code,
                'stdout':result.stdout_excerpt[:8000],'stderr':result.stderr_excerpt[:8000],
                'timed_out':result.timed_out,'truncated':result.truncated,'op_id':result.op_id,
                'journal_ref':result.journal_ref,'result_hash':result_hash,'action_digest':action.prepared.digest,
                'snapshot':{key:{'sha256':value['sha256'],'size':value['size']} for key,value in snapshot['files'].items()}})
            payload = {'tool':name,'version':version,'report':report,'op_id':result.op_id,
                'journal_ref':result.journal_ref,'result_hash':result_hash,'action_digest':action.prepared.digest,
                'snapshot':hashes}
            if ok:
                # W7b: registered before the event that names it, so a recorded pass never names a module that is absent;
                # a replay (no event yet) writes the same content-addressed file again
                payload.update(self._register(snapshot))
            event_id = store.record_event(wid,'sandbox_tests_passed' if ok else 'sandbox_tests_failed',payload)
            self._receipt(store, wid, ok, payload, hashes, action.prepared.call_key[0],
                          pure=action.prepared.preconditions.get('pure') is True)
            return {'ok':ok,**payload,'event_id':event_id}

    @staticmethod
    def _receipt(store, wid, ok, payload, hashes, run_id, *, pure=False):
        """The trial receipt of this engine-counted test run (hosts/trial_receipts, kind custom_tool), on the registered
        module's hash (`build_checks.custom_tool_hash`: the build's check reads it), else on the tested files. Written once, with
        the event a replay finds first; a receipt that cannot be written never changes the run's verdict."""
        import logging
        from agentogami.hosts.build_checks import custom_tool_hash
        from agentogami.hosts.trial_receipts import append_receipt, content_hash
        module = payload.get('module')
        try:
            append_receipt(store, wid, kind='custom_tool', run_id=run_id,
                           content_hash=custom_tool_hash(module) if ok and module else content_hash({'snapshot': hashes}),
                           outcome='passed' if ok and module else 'failed',
                           reason=None if ok and module else ('tests_failed' if not ok else 'not_a_tool' if 'not_a_tool'
                                                              in payload else 'not_registered'),
                           # `pure` says the tests ran on the workbench under its fixed scope (hosts/pure_tools.py)
                           facts={'tests': 'passed' if ok else 'failed', 'tool': payload.get('tool'), 'pure': pure})
        except Exception:   # noqa: BLE001 - the verdict is recorded by its event; only its receipt is missing
            logging.getLogger(__name__).warning('custom tool receipt not recorded', exc_info=True)


class ScaffoldOutputs(SandboxOutputs):
    """Reuse exact task/skill artifact snapshots and output promotion (04.53)."""
    def __init__(self, **options):
        super().__init__(**options)
        active = self._live()
        snapshot = active[2].prepared.preconditions['scaffold']
        for name, source in snapshot['files'].items():
            path = '.scaffold/'+name
            if path in self._skill_files:
                raise GuardViolation('scaffold inputs collide with pinned skill files')
            data = source['content'].encode('utf-8')
            if _hash(data) != source['sha256'] or len(data) != source['size']:
                raise GuardViolation('scaffold input snapshot hash changed')
            self._skill_files[path] = data
