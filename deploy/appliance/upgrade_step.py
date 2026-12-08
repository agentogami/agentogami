"""One step of the image check's `upgrade` case (`check.sh`): what a running container says about the volume it serves.

    python upgrade_step.py PORT SMOKE_TOKEN first|upgraded|rolled [SETUP_CODE] [EXPECTED_REVISION]

It signs in as the owner (the passphrase is on the volume, so every image after the first one signs in with it), reads
the database revision, the backups and the number of runs, and then has one conversation of its own. The numbers are
read *before* that conversation, so the caller can compare one image's volume with the next image's.

Offline: the container runs in smoke mode, so the stand-in model answers and nothing is paid.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

PASSPHRASE = "the appliance owner pass"


def main(argv: list[str]) -> int:
    port, token, mode = argv[0], argv[1], argv[2]
    code = argv[3] if len(argv) > 3 else ""
    base = f"http://127.0.0.1:{port}"
    owner = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    plain = urllib.request.build_opener()

    def call(method: str, path: str, body: dict | None = None, headers: dict | None = None, use=owner, timeout=60):
        request = urllib.request.Request(
            base + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
        try:
            with use.open(request, timeout=timeout) as answer:
                raw = answer.read()
                return answer.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw)
        except urllib.error.HTTPError as error:
            return error.code, None
        except OSError as error:
            return 0, type(error).__name__

    result: dict[str, object] = {}
    if mode == "first":
        result["setup"] = call("POST", "/api/owner/setup", {"code": code, "passphrase": PASSPHRASE})[0]
    else:
        result["login"] = call("POST", "/api/owner/login", {"passphrase": PASSPHRASE})[0]
    system = call("GET", "/api/owner/console/system")[1] or {}
    result["revision"] = (system.get("database") or {}).get("revision")
    result["runs"] = ((call("GET", "/api/owner/console/overview")[1] or {}).get("runs") or {}).get("total")
    upgrades = [item for item in (system.get("backups") or []) if item.get("kind") == "upgrade"]
    result["upgrade_backup"] = upgrades[0]["name"] if upgrades else None
    result["backups"] = len(system.get("backups") or [])

    auth = {"Authorization": f"Bearer {token}"}
    status, run = call("POST", f"/api/sessions/up-{mode}/runs",
                       {"input": "When do you open?", "request_key": f"up-{mode}"}, auth, use=plain)
    result["started"] = status
    state = "waiting"
    for _ in range(240):
        state = ((call("GET", f"/api/runs/{(run or {}).get('run_id')}", headers=auth, use=plain)[1] or {})
                 .get("status") or "waiting")
        if state in ("completed", "failed", "limit_reached", "cancelled"):
            break
        time.sleep(0.25)
    result["chat"] = state
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
