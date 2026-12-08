"""Generated governed tools: results are untrusted data."""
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
