"""04.53 / brain-growth4.2,4.8; D088,D089,L10: supervised Docker collection.

Uses 04.50's launch/teardown and 04.51's journal unchanged. Trusted host callbacks
promote output through workspace authority and offer scratch as scoped blobs.
"""
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time

from agentogami.contracts import ExecFile
from .execution import DockerExecutionBackend, _execution_result, _manifest_path

# OBSERVED Hermes tools/code_execution_tool.py:MAX_SPILLED_STDOUT_BYTES. A runaway
# print loop cannot consume unbounded memory or disk. Shared across both streams.
SPILL_BYTES = 5_000_000


def _masked_outputs(mask, out, err):
    """(stdout, stderr, cut) as they are stored: masked, and together at most SPILL_BYTES. Masking can grow a stream (a
    replacement character is three bytes) and promotion refuses more than the ceiling, which would end the run unknown
    after launch; so the excess is cut, on a character boundary, and `cut` says so."""
    out, err = mask(out), mask(err)
    if len(out) + len(err) <= SPILL_BYTES:
        return out, err, False
    out = out[:SPILL_BYTES].decode('utf-8', errors='ignore').encode('utf-8')
    err = err[:SPILL_BYTES - len(out)].decode('utf-8', errors='ignore').encode('utf-8')
    return out, err, True


class DockerSandboxRunner(DockerExecutionBackend):
    """Opt-in Python-image supervisor, with no fallback or alternate executor.

    `promote(principal, request, outputs, scratch)` must recheck current task and
    artifact authority, save the fixed output paths to the workspace, and return
    ExecFiles for those and offered scratch. It must never auto-apply scratch.
    The approved pinned image must contain the operator-selected Python binary.
    """
    def __init__(self, *, promote, sandbox_python, _rpc=None, mask_output=None, collect_scratch=True, **options):
        super().__init__(**options)
        if not callable(promote) or not isinstance(sandbox_python, str) or not sandbox_python.strip():
            raise ValueError('sandbox runner requires scoped promotion and a Python binary')
        if mask_output is not None and not callable(mask_output):
            raise ValueError('sandbox output mask must be callable')
        self._promote, self._python = promote, sandbox_python
        self._rpc = _rpc
        # P1-02: bytes -> bytes, applied to stdout and stderr before they are promoted, so that output the code
        # already produced can be stored (with credential-looking lines withheld) instead of refused.
        self._mask = mask_output or (lambda data: data)
        # RF-19 review round 2, R3: False for a run that keeps no scratch offers (the designer's workbench): its changed files
        # are dropped after the quota check, so no offer blob is stored (offers live for good outside any folder cap).
        self._collect_scratch = collect_scratch is not False

    def _capture(self, req, limits, principal, journal_ref, deadline):
        if req.scratch_quota_bytes == 0:
            raise ValueError('sandbox runner requires bounded disposable scratch')
        return _Capture(self, req, limits, principal, journal_ref, asyncio.get_running_loop(), deadline)

    def _recovery_capture(self, observed):
        deadline = time.monotonic() + max(0,
            (observed.deadline - datetime.now(timezone.utc)).total_seconds())
        return self._capture(observed.request, observed.limits, self._journal.principal,
            observed.journal_ref, deadline)


class _Capture:
    def __init__(self, runner, req, limits, principal, journal_ref, loop, deadline):
        self.runner, self.req, self.limits = runner, req, limits
        self.principal, self.journal_ref, self.loop = principal, journal_ref, loop
        self.ready = threading.Event()
        # NET-NEW framing ceiling: base64 + JSON escaping and bounded path index.
        self.byte_limit = 4 * (req.scratch_quota_bytes + SPILL_BYTES + runner._manifest_limit)
        self.result = None
        self.deadline = deadline
        self.packet = loop.create_future()
        self.release = threading.Event()

    def command(self, argv):
        source = Path(__file__).with_name('sandbox_process.py').read_text(encoding='utf-8')
        options = dict(argv=list(self.req.argv), scratch_bytes=self.req.scratch_quota_bytes,
            spill_bytes=SPILL_BYTES, manifest_bytes=self.runner._manifest_limit,
            deadline=time.time() + max(0, self.deadline - time.monotonic()),
            files={file.path: file.ref.sha256 for file in self.req.files})
        if self.runner._rpc is not None:
            from .code_rpc import STUB
            options['rpc_source'] = STUB
        index = argv.index('--entrypoint')
        prefix = [f'max-size={self.byte_limit}' if arg.startswith('max-size=') else arg for arg in argv[:index]]
        return prefix + ['--entrypoint', self.runner._python, argv[index + 2],
            '-I', '-u', '-c', source, json.dumps(options, separators=(',', ':'))]

    def observe(self, buffer):
        if len(buffer) >= 8:
            length = int.from_bytes(buffer[:8], 'big')
            if length < 1 or length + 8 > self.byte_limit:
                raise ValueError('sandbox result framing refused')
            if len(buffer) >= length + 8:
                self.ready.set()

    def handoff(self, data):
        if not self.ready.is_set() or len(data) != 8 + int.from_bytes(data[:8], 'big'):
            raise RuntimeError('sandbox result incomplete; keep journal unresolved')
        self.loop.call_soon_threadsafe(self.packet.set_result, data)
        self.release.wait()  # original async caller owns promotion and release.

    async def collect(self, worker, stop):
        rpc = None
        try:
            if self.runner._rpc is not None:
                from .code_rpc import poll
                rpc = asyncio.create_task(poll(self, stop))
                self.runner._rpc.bind_poll(rpc)
            await asyncio.wait((self.packet, worker) if rpc is None else (self.packet, worker, rpc),
                return_when=asyncio.FIRST_COMPLETED)
            if rpc is not None and rpc.done():
                rpc.result()
                await asyncio.wait((self.packet, worker), return_when=asyncio.FIRST_COMPLETED)
            if self.packet.done():
                if rpc is not None:
                    rpc.cancel()
                    try:
                        await rpc
                    except asyncio.CancelledError:
                        pass
                    await self.runner._rpc.quiesce()
                await self.promote(self.packet.result())
        except asyncio.CancelledError:
            stop.set()  # signal before waiting for the retained process worker.
            raise
        finally:
            if rpc is not None:
                rpc.cancel()
                while not rpc.done():
                    try:
                        await asyncio.shield(rpc)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not rpc.cancelled():
                    rpc.exception()
            if not self.packet.done():
                stop.set()
            self.release.set()
            # Do not release call ownership while the process/reader worker runs.
            await asyncio.shield(worker)
        return worker.result()

    async def promote(self, data):
        packet = json.loads(data[8:])
        out, err = (base64.b64decode(packet[key], validate=True) for key in ('stdout', 'stderr'))
        if len(out) + len(err) > SPILL_BYTES:
            raise ValueError('sandbox output collection ceiling')
        scratch = {_manifest_path(path): base64.b64decode(value, validate=True)
            for path, value in packet['files'].items()}
        if sum(map(len, scratch.values())) > self.req.scratch_quota_bytes:
            raise ValueError('sandbox scratch collection ceiling')
        if not self.runner._collect_scratch:
            scratch = {}
        if type(packet['exit_code']) is not int or type(packet['timed_out']) is not bool or type(packet['truncated']) is not bool:
            raise ValueError('sandbox result metadata refused')
        stored_out, stored_err, cut = _masked_outputs(self.runner._mask, out, err)
        result = _execution_result(self.req.op_id, self.journal_ref, packet['exit_code'],
            out, err, self.limits, packet['truncated'] or cut, packet['timed_out'])
        if self.runner._rpc is not None:
            from .code_rpc import stream_excerpt
            stdout = stream_excerpt(out, min(50_000, self.limits.output_bytes))
            stderr = stream_excerpt(err, min(10_000, self.limits.output_bytes-len(stdout.encode('utf-8'))))
            result = result.model_copy(update={'stdout_excerpt': stdout, 'stderr_excerpt': stderr,
                'truncated': result.truncated or len(out)>50_000 or len(err)>10_000})
        prefix = '.execution/' + hashlib.sha256(self.req.op_id.encode()).hexdigest()
        outputs = {prefix + '/stdout.txt': stored_out, prefix + '/stderr.txt': stored_err}

        refs = await self.runner._promote(self.principal, self.req, outputs, scratch)
        refs = tuple(ExecFile.model_validate(ref.model_dump()) for ref in refs)
        expected = {**scratch, **outputs}
        if {ref.path for ref in refs} != set(expected) or len(refs) != len(expected):
            raise ValueError('sandbox promotion omitted or duplicated files')
        for ref in refs:
            data = expected[ref.path]
            if ref.ref.sha256 != hashlib.sha256(data).hexdigest() or ref.ref.size != len(data):
                raise ValueError('sandbox promotion bytes differ from receipt')
        self.result = result.model_copy(update={'scratch_files': refs})
