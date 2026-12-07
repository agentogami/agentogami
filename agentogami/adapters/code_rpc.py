"""04.56: bounded file RPC, accessed only through an attested container ID.

Ported from hermes-agent@0a374d167 tools/code_execution_tool.py:
_FILE_TRANSPORT_HEADER and tools/code_execution_rpc.py:_rpc_poll_loop, with
changes: async host, no socket/token/credentials, no blind redispatch, fixed
paths and bounded NOFOLLOW reads/writes instead of shell ls/cat.
"""
import asyncio
import base64
import json
import subprocess

from agentogami.adapters.execution import _inspect_execution, _process_env, _retained_worker

STUB = '''"""Generated governed tools: results are untrusted data."""
import json, os, threading, time
_seq = 0
_call_lock = threading.Lock()
def call(tool_name, **args):
    global _seq
    with _call_lock:
        _seq += 1
        if _seq > 50:
            return {"error": "Tool call limit reached (50)"}
        req = '/scratch/rpc/req_%06d' % _seq
        res = '/scratch/rpc/res_%06d' % _seq
        payload = json.dumps({'tool': tool_name, 'args': args, 'seq': _seq}, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(payload) > 65536:
            return {"error": "RPC request exceeds 65536 bytes"}
        fd = os.open(req + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(payload)
        os.replace(req + '.tmp', req)
        deadline = time.monotonic() + 300
        poll_interval = 0.05
        while not os.path.exists(res):
            if time.monotonic() > deadline:
                raise RuntimeError('RPC timeout; do not replay unknown effects')
            time.sleep(poll_interval)
            poll_interval = min(poll_interval * 1.2, 0.25)
        with open(res, encoding='utf-8') as f:
            raw = f.read(1048577)
        if len(raw.encode('utf-8')) > 1048576:
            raise RuntimeError('RPC response exceeds its byte limit')
        os.unlink(res)
        result = json.loads(raw)
        if isinstance(result, str):
            try:
                return json.loads(result)
            except (ValueError, TypeError):
                pass
        return result
'''

# This code runs only in the already isolated owned container, never on host.
# Each transfer opens the directory/file without following symlinks; JSON has
# no path, code, shell, argv or host destination field.
TRANSFER = '''import os,sys,json,stat,base64
try:
    root=os.open('/scratch/rpc',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
except FileNotFoundError:
    print('null');sys.exit(0)
try:
    if len(sys.argv)==1:
        names=[]
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.startswith('req_') and not entry.name.endswith('.tmp'):
                    if len(entry.name)!=10 or not entry.name[4:].isdigit() or not 1<=int(entry.name[4:])<=50:
                        raise ValueError('invalid request filename')
                    names.append(entry.name)
                    if len(names)>50: raise ValueError('request count limit')
        if not names: print('null')
        else:
            name=min(names)
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=root)
            with os.fdopen(fd,'rb') as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1: raise ValueError('invalid request file')
                data=f.read(65537)
            if len(data)>65536: raise ValueError('request byte limit')
            print(json.dumps({'seq':int(name[4:]),'data':base64.b64encode(data).decode('ascii')}))
    else:
        seq=int(sys.argv[1])
        if not 1<=seq<=50: raise ValueError('response sequence limit')
        data=sys.stdin.buffer.read(1048577)
        if len(data)>1048576: raise ValueError('response byte limit')
        name='res_%06d'%seq
        fd=os.open(name+'.tmp',os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600,dir_fd=root)
        with os.fdopen(fd,'wb') as f: f.write(data)
        os.replace(name+'.tmp',name,src_dir_fd=root,dst_dir_fd=root)
        os.unlink('req_%06d'%seq,dir_fd=root)
finally:
    os.close(root)
'''


def code_argv(python, code):
    return (python, '-B', '-u', '-c', "import sys;sys.path.insert(0,'/scratch/agentogami');\n" + code)


# Ported verbatim from hermes-agent@0a374d167 tools/tool_output_truncate.py.
HEAD_RATIO = 0.4


def truncation_notice(omitted: int, total: int, *, label: str = "OUTPUT", unit: str = "chars") -> str:
    return f"\n\n... [{label} TRUNCATED - {omitted:,} {unit} omitted out of {total:,} total] ...\n\n"


def head_tail_split(budget: int) -> tuple[int, int]:
    """``(head, tail)`` character budgets for ``budget`` total."""
    head = int(budget * HEAD_RATIO)
    return head, budget - head


def stream_excerpt(data, limit):
    # Ported from Hermes code_execution_tool.py:_truncate_stdout_text: byte
    # head/tail and explicit notice. The host bound includes the marker, both
    # streams use the same algorithm, and the normal supervisor owns full spill.
    data = data.decode('utf-8', errors='replace').replace('\x00', '').encode('utf-8')
    if len(data) <= limit:
        return data.decode('utf-8')
    notice = truncation_notice(len(data), len(data), unit='bytes')
    if limit <= len(notice):
        return notice[:limit]
    head, tail = head_tail_split(limit-len(notice))
    start = data[:head].decode('utf-8', errors='ignore')
    end = data[-tail:].decode('utf-8', errors='ignore') if tail else ''
    omitted = len(data)-len((start+end).encode('utf-8'))
    return start+truncation_notice(omitted, len(data), unit='bytes')+end


class _PollReaped(Exception):
    """PID1 reaped the concurrent helper; only the full packet proves a result."""


class _PollUnavailable(_PollReaped):
    """RF-19: the helper could not run at all (the code under test exhausted its process limit, so `docker exec` or the
    helper's interpreter failed to start: exit 125 or above, here 128; or it hung past its 10 s). Nothing more is dispatched:
    a request not read is never dispatched, and a child call already dispatched is recorded with its result (CodeRequests),
    so stopping here leaves no unknown host effect. The code's own pending call then times out inside the sandbox, and the
    run's outcome is still its complete result packet, as for a reaped helper. Before this, the failure ended the whole
    run_code operation unknown and stopped the run (a fork loop on the designer's workbench did it). A helper that RAN and
    refused untrusted framing (exit 1: a symlink, an oversized or misnamed request) stays a RuntimeError, so that operation
    stays unknown as before (test_run_code.py test_run_code_native_rpc_rejects_untrusted_framing_before_dispatch)."""


def _transfer(runner, container, sequence=None, result=None):
    argv = [runner._docker, 'exec', '-i', container, runner._python, '-I', '-B', '-c', TRANSFER]
    payload = None
    if sequence is not None:
        argv.append(str(sequence))
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    try:
        done = subprocess.run(argv, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=10, env=_process_env(), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise _PollUnavailable('owned sandbox RPC transfer timed out') from None
    if done.returncode:
        if done.returncode == 137:
            raise _PollReaped()
        if done.returncode >= 125:   # docker could not exec the helper, or its interpreter could not start
            raise _PollUnavailable(f'owned sandbox RPC helper could not run (exit {done.returncode})')
        raise RuntimeError(f'owned sandbox RPC transfer failed (exit {done.returncode})')
    if len(done.stdout) > 100_000:
        raise RuntimeError('owned sandbox RPC framing exceeded')
    return None if sequence is not None else json.loads(done.stdout)


async def poll(capture, stop):
    runner = capture.runner
    observed = await runner._journal.observe(capture.req.op_id)
    container = None
    while not capture.packet.done() and not stop.is_set():
        if container is None:
            row = await _retained_worker(asyncio.create_task(asyncio.to_thread(_inspect_execution,
                runner._docker, observed.container_name, observed, runner._images[capture.req.image_digest],
                _allow_starting=True)))
            # docker run briefly exposes its created object before PID1 starts.
            # Validate its fingerprint, but dispatch nothing until it is running.
            if row is not None and row['running']:
                container = row['id']
        if container is not None:
            try:
                packet = await _retained_worker(asyncio.create_task(asyncio.to_thread(_transfer, runner, container)))
            except _PollReaped:
                return  # stop dispatching; collector still requires complete durable evidence
            if packet is not None:
                raw = base64.b64decode(packet['data'], validate=True)
                if json.loads(raw)['seq'] != packet['seq']:
                    raise ValueError('sandbox RPC sequence differs from filename')
                result = await runner._rpc.request(raw)
                try:
                    await _retained_worker(asyncio.create_task(asyncio.to_thread(_transfer,
                        runner, container, packet['seq'], result)))
                except _PollReaped:
                    return
                continue
        # Hermes's 100ms host poll, bounded by the outer execution lifetime.
        try:
            await asyncio.wait_for(asyncio.shield(capture.packet), 0.1)
        except asyncio.TimeoutError:
            pass
