#!/usr/bin/env bash
# The agent appliance's image check: measurements and fault cases against real processes. Offline: smoke mode's
# stand-in model answers, so no provider is called and nothing is paid. The unit tests of the same rules are
# tests/hosts/test_appliance.py.
#
#   npm --prefix ui ci && npm --prefix ui run build      # once: the UI files the image serves (UI_DIST, default ui/dist)
#   sg docker -c 'bash deploy/appliance/check.sh <agent project dir> <evidence dir> [case ...]'
#
# The `download` case runs the product's own `agentogami appliance build`, so it needs an interpreter that imports this
# tree: AGENTOGAMI_PYTHON, the worktree's .venv/bin/python by default. The `upgrade` case reads one container at a time
# with `upgrade_step.py`, beside this script.
#
# Cases (default: all, in this order):
#   build       build the runtime and agent images from a copy of the agent folder with a planted .env, .git and key:
#               none of them may reach the image; size, layers, packages
#   measure     cold start on a read-only root file system, memory, a smoke chat, listening ports, volume size
#   oneport     the headers on the one port equal the Compose package's nginx; pages, the widget script, the API's 404
#   browser     the chat page in a headless browser through the one port: a question, the stand-in's answer, screenshots
#   console-browser  the owner console in a headless browser on a fresh container of its own: the first run with the
#               setup code from the log, a chat on the chat page that the console then shows with its steps, a failed key
#               test, the system screen, every screen dark at 1440 px and light at 390 px, sign out and in
#   xff         a spoofed X-Forwarded-For does not get a client past the per-address session limit
#   download    `agentogami appliance build` writes the client's folder (archive, sums, compose, runbook, receipt), then
#               the image is removed and loaded back from that archive alone, with the loaded image's digest checked
#               against the receipt, and run with the runbook's own flags (in smoke mode, so the stand-in model
#               answers): it becomes healthy, answers a chat and serves the console's first page. The daemon keeps the
#               layers it built, so this is a reload here, not a first load on another machine
#   models      the model screen: a key sealed, the three-step check against the stand-in, a role moved, the host
#               restarted by the supervisor on it, a chat after; the key in no log and not in the store in the clear
#   console     the console's reads (step 5) after a chat: every screen answers the owner, the overview counts the run,
#               the knowledge is there, the event stream opens; an owner API key gets 404
#   owner       owner access: the setup code from the log works once, a cross-site setup is refused, an API key
#               works on /v1/ and fails at once when revoked, the record is 0600 with no passphrase in it
#   https       the client's compose.yaml with its optional Caddy on, through Caddy's own certificate for
#               localhost: health, the chat page, the owner's setup and its Secure cookie, the console's event stream, a
#               spoofed X-Forwarded-For still limited, plain HTTP redirected; and Compose's own reading of the file with
#               and without the .env (one service and no proxy trust, or the proxy, the https address and the trust)
#   keyless     the first real start (no smoke mode) with none of the agent's own provider keys: the console opens
#               instead of safe mode, the closed providers are named, and a chat on them is never sent (every model
#               attempt settles as never connected, read from the agent's own records); with a proxy setting,
#               as Docker adds one from a client's own config, the stand-in proxy in the container is never reached;
#               then the owner's own journey, on a stand-in model in the container: a key of their own, the main role and
#               the knowledge search moved to it (the same embedding model), the knowledge loaded at that restart, and a
#               chat answered
#   backup      the owner's own backup and restore, on a container of its own: a chat, a backup, the file taken away,
#               a second chat, then the restore — after which the second chat is gone, the first is there and the agent
#               answers again; a name with a path in it and a backup that is not there are refused
#   upgrade     an upgrade and a rollback on one volume, with a second image that differs by one real contract
#               migration: the newer image backs the database up before it changes it and keeps the conversations, the
#               older image refuses the volume it does not know (503), and the pre-upgrade backup, put back by the
#               older image's own `restore` command, lets it serve that volume again with the data it had
#   second      a second container on the same volume is refused (exit 2)
#   restart     the host is killed inside the container; the supervisor restarts it
#   stop        docker stop with the drain; the stop order in the log
#   warm        a warm start skips the migrations
#   other       a volume recorded for another agent is refused (exit 2) and left unchanged
#   postgres    PostgreSQL is killed under the serving agent: the container exits 1; the next start recovers
#   safe        no day budget in prod: safe mode answers 503 on the port, and stops quickly
#   kill        a SIGKILL of the whole container at each start step; the next start recovers on the same volume
#
# Everything it starts is its own (names start with akcheck-) and is removed at the end, except the images.
set -euo pipefail
AGENT_DIR=$(realpath "${1:?agent project dir}")
OUT=$(realpath -m "${2:?evidence dir}")
shift 2
CASES=${*:-build measure oneport browser console-browser xff download https keyless owner models console backup upgrade second restart stop warm other postgres safe kill}
mkdir -p "$OUT"
cd "$(git rev-parse --show-toplevel)"
CHECK_DIR=$(dirname "$(realpath "$0")")
UI_DIST=$(realpath "${UI_DIST:-ui/dist}")
# The venv's own interpreter, not what it is a link to: a resolved link leaves the venv and loses its packages.
AGENTOGAMI_PYTHON=${AGENTOGAMI_PYTHON:-$([ -x .venv/bin/python ] && echo "$(pwd)/.venv/bin/python" || command -v python3)}
[ -f "$UI_DIST/chat.html" ] || { echo "no built UI at $UI_DIST: run npm --prefix ui ci && npm --prefix ui run build" >&2; exit 2; }
SHA=$(git rev-parse --short HEAD)
DIRTY=$(git status --porcelain -- agentogami deploy/appliance pyproject.toml | wc -l)
TAG=akappliance:${SHA}
RUNTIME=akappliance:${SHA}-runtime
NAME=akcheck-${SHA}-$$
VOL=${NAME}-data
RESULTS=$OUT/results.jsonl
free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
PORT=$(free_port)
TOKEN=$(python3 -c 'import secrets; print("smoke-" + secrets.token_hex(24))')
now() { date +%s.%N; }
elapsed() { python3 -c "print(f'{$2 - $1:.2f}')"; }
record() { python3 -c 'import json, sys; print(json.dumps(dict(zip(sys.argv[1::2], sys.argv[2::2]))))' "$@" | tee -a "$RESULTS"; }
health() { curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/api/healthz" 2>/dev/null || true; }
wait_status() {  # port, wanted HTTP status, timeout s: seconds until /api/healthz answers it
  local start; start=$(now)
  for _ in $(seq 1 $(( $3 * 4 ))); do
    [ "$(health "$1")" = "$2" ] && { elapsed "$start" "$(now)"; return 0; }
    sleep 0.25
  done
  echo "timeout"; return 1
}
# The run command of deploy/appliance/Dockerfile: read-only root, the socket folder and /tmp in memory.
run_args() {  # container name, volume, port, extra args...
  local name=$1 vol=$2 port=$3; shift 3
  echo --name "$name" -p "127.0.0.1:${port}:8080" -v "$vol:/data" --read-only \
    --tmpfs /run/agentogami:uid=10001,gid=10001,mode=0700 --tmpfs /tmp --stop-timeout 70 \
    -e APPLIANCE_SMOKE=1 -e AGENTOGAMI_SECRET_SMOKE_TOKEN="$TOKEN" -e APPLIANCE_PUBLIC_URL="http://127.0.0.1:${port}" "$@"
}
start_new() {  # name, volume, port, extra args...: a new container in the background
  # shellcheck disable=SC2046
  docker run -d $(run_args "$@") "$TAG" >/dev/null
}
in_container() { docker exec "$NAME" python -c "$@"; }
KILL_BY_ARGS='
import os, signal, sys
want = [a.encode() for a in sys.argv[1:]]
assert want, "name the process to kill"
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        args = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    if args[1:1 + len(want)] == want or (want == [b"postmaster"] and args[0].split(b"/")[-1] == b"postgres" and b"-D" in args):
        os.kill(int(pid), signal.SIGKILL); print("killed", pid, b" ".join(args).decode()[:80])
'
FAILED=""
CLEAN=()
HTTPS_DIR=""; HTTPS_PROJECT=""
cleanup() {
  if [ -n "$HTTPS_PROJECT" ]; then
    ( cd "$HTTPS_DIR" && docker compose -p "$HTTPS_PROJECT" -f compose.yaml -f override.yaml down -v ) >/dev/null 2>&1 || true
  fi
  for name in "${CLEAN[@]}"; do docker rm -f "$name" >/dev/null 2>&1 || true; done
  for name in "${CLEAN[@]}"; do docker volume rm "${name}-data" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT
CLEAN+=("$NAME" "${NAME}-second" "${NAME}-console")

echo "commit $SHA, files changed but not committed: $DIRTY, cases: $CASES" | tee "$OUT/summary.txt"
for CASE in $CASES; do
  case $CASE in
  build)
    t0=$(now)
    context=$(mktemp -d "$OUT/agent-context-XXXXXX")
    cp -a "$AGENT_DIR/." "$context/"
    canary="canary-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
    mkdir -p "$context/.git" "$context/secrets"
    echo "AGENTOGAMI_SECRET_MAIN_KEY=$canary" >"$context/.env"
    echo "[core] $canary" >"$context/.git/config"
    echo "$canary" >"$context/secrets/key.txt"
    echo "$canary" >"$context/deploy/owner.pem"
    docker build -f deploy/appliance/Dockerfile --build-context ui="$UI_DIST" --target runtime -t "$RUNTIME" . \
      >"$OUT/build-runtime.log" 2>&1
    docker build -f deploy/appliance/Dockerfile --build-context ui="$UI_DIST" --build-context agent="$context" -t "$TAG" . \
      >"$OUT/build.log" 2>&1
    rm -rf "$context"
    leaked=$(docker run --rm --entrypoint sh "$TAG" -c "find /app/agent \( -name '.env*' -o -name .git -o -name secrets -o -name '*.pem' \) -print; grep -rl $canary /app/agent || true" | tr '\n' ' ')
    docker history --format '{{.Size}}\t{{.CreatedBy}}' "$TAG" >"$OUT/layers.txt"
    docker run --rm --entrypoint cat "$TAG" /etc/appliance-packages.txt >"$OUT/packages.txt"
    docker run --rm --entrypoint cat "$TAG" /etc/appliance-python.txt >"$OUT/python-packages.txt"
    docker save "$TAG" | gzip -6 >"$OUT/image.tar.gz"
    record case build seconds "$(elapsed "$t0" "$(now)")" image "$TAG" image_mb "$(( $(docker image inspect -f '{{.Size}}' "$TAG") / 1000000 ))" \
      runtime_mb "$(( $(docker image inspect -f '{{.Size}}' "$RUNTIME") / 1000000 ))" \
      agent_layer "$(head -1 "$OUT/layers.txt" | cut -f1)" download_mb "$(( $(stat -c %s "$OUT/image.tar.gz") / 1000000 ))" \
      planted_secrets_in_image "${leaked:-none}" staged "$(grep -o 'left out: [^"]*' "$OUT/build.log" | head -1)"
    rm -f "$OUT/image.tar.gz"
    ;;
  measure)
    t1=$(now)
    start_new "$NAME" "$VOL" "$PORT" -e APPLIANCE_DAY_BUDGET=20.00
    cold=$(wait_status "$PORT" 200 180)
    sleep 5
    mem_idle=$(docker stats --no-stream --format '{{.MemUsage}}' "$NAME")
    chat=$(python3 - "$PORT" "$TOKEN" <<'PY'
import json, sys, time, urllib.error, urllib.request
port, token = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
def call(method, path, body=None, auth=True):
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if auth else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None
status, _ = call("GET", "/api/runs/none", auth=False)
started = time.monotonic()
code, run = call("POST", "/api/sessions/check-1/runs", {"input": "What time do you open on Friday?", "request_key": "check-1"})
result = {"unauthorized_status": status, "start_status": code}
if code == 202:
    for _ in range(240):
        code, got = call("GET", f"/api/runs/{run['run_id']}")
        if isinstance(got, dict) and got.get("status") in ("completed", "failed", "cancelled", "limit_reached"):
            result.update(status=got.get("status"), seconds=round(time.monotonic() - started, 2))
            break
        time.sleep(0.5)
print(json.dumps(result))
PY
)
    mem_chat=$(docker stats --no-stream --format '{{.MemUsage}}' "$NAME")
    listening=$(in_container '
ports = set()
for f in ("/proc/net/tcp", "/proc/net/tcp6"):
    for line in open(f).read().splitlines()[1:]:
        p = line.split()
        if p[3] == "0A":
            addr, port = p[1].rsplit(":", 1); ports.add((addr, int(port, 16)))
print(sorted(ports))')
    jit=$(docker exec "$NAME" psql -h /run/agentogami -d agentogami -tAc 'SHOW jit')
    data_du=$(docker exec "$NAME" du -sh /data /data/pg | tr '\n' ' ')
    record case measure cold_start_s "$cold" memory_idle "$mem_idle" memory_after_chat "$mem_chat" smoke_chat "$chat" \
      listening "$listening" jit "$jit" data_volume "$data_du" read_only_root "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$NAME")"
    ;;
  oneport)
    docker run --rm --entrypoint python "$TAG" -c 'from agentogami.hosts import package; print(package._nginx())' >"$OUT/nginx.conf"
    python3 - "$PORT" "$OUT/nginx.conf" "$OUT/oneport.json" <<'PY'
import json, re, sys, urllib.error, urllib.request
port, conf_file, out = sys.argv[1], sys.argv[2], sys.argv[3]
conf = open(conf_file).read()
pattern = re.compile(r'add_header\s+(\S+)\s+("([^"]*)"|(\S+))\s+always;')
def wanted(text):
    return {m.group(1).lower(): m.group(3) if m.group(3) is not None else m.group(4) for m in pattern.finditer(text)}
server = wanted(conf.split("location", 1)[0])
script = wanted(conf.split("location = /widget.js {", 1)[1].split("}", 1)[0])
class Keep(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
opener = urllib.request.build_opener(Keep)
def get(path):
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
            return r.status, {k.lower(): r.headers.get_all(k) for k in r.headers.keys()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): e.headers.get_all(k) for k in e.headers.keys()}, e.read()
result, ok = {}, True
for path, expect in (("/chat", 200), ("/", 302), ("/api/healthz", 200), ("/api/nothing-here", 404), ("/assets/", 404),
                     ("/.env", 404), ("/widget.js", 200), ("/widget/v1/config?public_key=x", None)):
    status, headers, body = get(path)
    want = script if path == "/widget.js" else server
    same = all(headers.get(name, [None])[-1] == value for name, value in want.items())
    if path == "/widget.js":
        same = same and "content-security-policy" not in headers
    good = same and (expect is None or status == expect)
    if path == "/api/nothing-here":
        good = good and headers.get("content-type", [""])[0].startswith("application/json")
    if path == "/":
        good = good and headers.get("location") == ["/console"]  # the owner's console; visitors use /chat
    result[path] = {"status": status, "nginx_headers": same}
    ok = ok and good
result["all_pass"] = ok
json.dump(result, open(out, "w"), indent=1)
print(json.dumps(result))
PY
    record case oneport all_pass "$(python3 -c "import json; print(json.load(open('$OUT/oneport.json'))['all_pass'])")"
    grep -q '"all_pass": true' "$OUT/oneport.json" || FAILED="$FAILED oneport"
    ;;
  browser)
    NODE_PATH="$(pwd)/ui/node_modules" node deploy/appliance/browser-check.cjs "http://127.0.0.1:${PORT}" "$OUT" \
      >"$OUT/browser.json" 2>"$OUT/browser.log" || true
    record case browser result "$(cat "$OUT/browser.json" 2>/dev/null || echo failed)"
    grep -q '"all_pass":true' "$OUT/browser.json" || FAILED="$FAILED browser"
    ;;
  console-browser)
    cport=$(free_port)
    start_new "${NAME}-console" "${NAME}-console-data" "$cport" -e APPLIANCE_DAY_BUDGET=20.00
    cstart=$(wait_status "$cport" 200 240)
    ccode=$(docker logs "${NAME}-console" 2>&1 | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4)
    [ -n "$ccode" ] || { echo "no setup code in the new container's log" >&2; docker logs "${NAME}-console" 2>&1 | tail -20 >&2; false; }
    NODE_PATH="$(pwd)/ui/node_modules" node deploy/appliance/console-check.cjs "http://127.0.0.1:${cport}" "$OUT" "$ccode" \
      >"$OUT/console-browser.json" 2>"$OUT/console-browser.log" || true
    docker rm -f "${NAME}-console" >/dev/null 2>&1 || true
    record case console-browser start_s "$cstart" result "$(cat "$OUT/console-browser.json" 2>/dev/null || echo failed)"
    grep -q '"all_pass":true' "$OUT/console-browser.json" || FAILED="$FAILED console-browser"
    ;;
  xff)
    key=$(docker exec "$NAME" cat /data/secrets/widget-public-key)
    xff=$(python3 - "$PORT" "$key" <<'PY'
import json, sys, urllib.error, urllib.request
port = sys.argv[1]
codes = []
for attempt in range(14):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/widget/v1/session", method="POST",
        data=json.dumps({"public_key": sys.argv[2]}).encode(), headers={"Content-Type": "application/json",
        "Origin": f"http://127.0.0.1:{port}", "X-Forwarded-For": f"203.0.113.{attempt + 1}"})
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            codes.append(r.status)
    except urllib.error.HTTPError as e:
        codes.append(e.code)
print(json.dumps({"codes": codes, "limited": 429 in codes, "passed_before_limit": codes.index(429) if 429 in codes else None}))
PY
)
    record case xff result "$xff"
    echo "$xff" | grep -q '"limited": true' || FAILED="$FAILED xff"
    ;;
  download)
    # Step 7: the file a client gets. The build is the product's own command, and nothing below reads the tree again:
    # the image is deleted and loaded back from the archive, then run exactly as RUNBOOK.md says (smoke mode here, so
    # the stand-in model answers and nothing is paid).
    dl=$OUT/download
    rm -rf "$dl"
    "${AGENTOGAMI_PYTHON:-python3}" -c 'import sys; from agentogami.hosts.cli import main; sys.exit(main(sys.argv[1:]))' \
      appliance build "$AGENT_DIR" --source "$(pwd)" --ui-dist "$UI_DIST" --out "$dl" >"$OUT/download.log" 2>&1 || true
    dtag=$("${AGENTOGAMI_PYTHON:-python3}" -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"]["ref"])' "$dl/receipt.json" 2>/dev/null || true)
    darchive=$(ls "$dl"/*.tar.gz 2>/dev/null | head -1)
    sums=$( cd "$dl" 2>/dev/null && sha256sum -c SHA256SUMS 2>&1 | tr -d '\n' )
    dport=$(free_port)
    dname=${NAME}-download
    CLEAN+=("$dname")
    if [ -n "$dtag" ] && [ -n "$darchive" ]; then
      docker image rm -f "$dtag" >/dev/null 2>&1 || true   # nothing of the build is left behind
      loaded=$(docker load -i "$darchive" 2>&1 | tail -1)
      # The archive must hold the image the receipt names: a load that brought something else is not this delivery.
      dreceipt=$("${AGENTOGAMI_PYTHON:-python3}" -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"]["digest"])' "$dl/receipt.json")
      dloadedid=$(docker image inspect --format '{{.Id}}' "$dtag" 2>/dev/null || echo none)
      # shellcheck disable=SC2046
      docker run -d $(run_args "$dname" "${dname}-data" "$dport" -e APPLIANCE_DAY_BUDGET=20.00) "$dtag" >/dev/null
      dstart=$(wait_status "$dport" 200 240 || true)
      dchat=$(python3 - "$dport" "$TOKEN" <<'DLPY'
import json, sys, time, urllib.error, urllib.request
port, token = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
def call(method, path, body=None, headers=None):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, None
    except OSError as e:
        return 0, type(e).__name__
auth = {"Authorization": f"Bearer {token}"}
result = {}
status, run = call("POST", "/api/sessions/dl-1/runs", {"input": "When do you open?", "request_key": "dl-1"}, auth)
result["start"] = status
state = None
for _ in range(240):
    state = (call("GET", f"/api/runs/{(run or {}).get('run_id')}", headers=auth)[1] or {}).get("status")
    if state in ("completed", "failed", "limit_reached", "cancelled"):
        break
    time.sleep(0.25)
result["chat"] = state
result["console"] = call("GET", "/console")[0]
result["chat_page"] = call("GET", "/chat")[0]
result["setup_asked"] = call("GET", "/api/owner/state")[1]
result["all_pass"] = (result["start"] == 202 and result["chat"] == "completed" and result["console"] == 200
                      and result["chat_page"] == 200 and (result["setup_asked"] or {}).get("set_up") is False)
print(json.dumps(result))
DLPY
)
      docker rm -f "$dname" >/dev/null 2>&1 || true
      docker volume rm "${dname}-data" >/dev/null 2>&1 || true
    else
      loaded="the build wrote no archive"; dchat='{"all_pass": false}'; dstart="none"
    fi
    record case download archive "$(basename "${darchive:-none}")" digest_matches "$([ "${dloadedid:-none}" = "${dreceipt:-x}" ] && echo true || echo false)" \
      archive_mb "$( [ -n "$darchive" ] && echo $(( $(stat -c %s "$darchive") / 1000000 )) || echo 0 )" \
      sums "$sums" loaded "$loaded" start_s "$dstart" result "$dchat" \
      built "$(tail -3 "$OUT/download.log" | tr '\n' ';')"
    { echo "$dchat" | grep -q '"all_pass": true' && [ "$sums" = "$(basename "${darchive:-none}"): OK" ] \
      && [ "${dloadedid:-none}" = "${dreceipt:-x}" ]; } || FAILED="$FAILED download"
    ;;
  https)
    # the client's own compose.yaml, as the build writes it for this image, with its optional Caddy turned on
    # the way the runbook says (a .env with AGENT_DOMAIN and COMPOSE_PROFILES=https). Two things differ from a real
    # server, and only in an override file of this check's own: the ports are this machine's high ones (never 80 and
    # 443 here), and the domain is `localhost`, for which Caddy issues a certificate from its own local authority
    # instead of Let's Encrypt. Everything is checked through that certificate: health, the chat page, the owner's
    # setup and its cookie, the console's event stream, a spoofed X-Forwarded-For, and the plain-HTTP redirect.
    hdir=$OUT/https
    rm -rf "$hdir"; mkdir -p "$hdir"
    hport=$(free_port); h80=$(free_port); aport=$(free_port)
    hproj=${NAME}-https
    HTTPS_DIR=$hdir; HTTPS_PROJECT=$hproj
    # The project's network gets a subnet of its own, picked from what no network here uses: on a server with many
    # projects Docker's predefined pools run out ("all predefined address pools have been fully subnetted").
    hsubnet=$(docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null \
      | python3 -c 'import ipaddress, sys
used = [ipaddress.ip_network(n) for n in sys.stdin.read().split() if "." in n]
print(next((str(c) for c in ipaddress.ip_network("10.231.0.0/16").subnets(new_prefix=24)
            if not any(c.overlaps(u) for u in used)), ""))' || true)
    hservice=$("$AGENTOGAMI_PYTHON" - "$AGENT_DIR" "$TAG" "$hdir" "$hport" "$h80" "$aport" "$TOKEN" "$hsubnet" <<'HPY'
import sys
from pathlib import Path

import yaml

from agentogami.hosts.appliance_build import _compose, read_agent

agent_dir, tag, out, hport, h80, aport, token, subnet = sys.argv[1:9]
text = _compose(tag, read_agent(Path(agent_dir)), "agentogami")
out = Path(out)
(out / "compose.yaml").write_text(text, encoding="utf-8")
service = next(name for name in yaml.safe_load(text)["services"] if name != "https")
(out / ".env").write_text("AGENT_DOMAIN=localhost\nCOMPOSE_PROFILES=https\n", encoding="utf-8")
(out / "override.yaml").write_text(f"""services:
  {service}:
    container_name: !reset null
    ports: !override
      - "127.0.0.1:{aport}:8080"
    environment:
      APPLIANCE_SMOKE: "1"
      AGENTOGAMI_SECRET_SMOKE_TOKEN: "{token}"
      APPLIANCE_PUBLIC_URL: "https://localhost:{hport}"
  https:
    ports: !override
      - "127.0.0.1:{h80}:80"
      - "127.0.0.1:{hport}:443"
""" + (f"""networks:
  default:
    ipam:
      config:
        - subnet: "{subnet}"
""" if subnet else ""), encoding="utf-8")
print(service)
HPY
)
    # What Compose itself makes of the client's file: with nothing set, one service and no proxy trust; with the .env,
    # the proxy, the https address and the trust (the interpolation the unit test can only read as text).
    hplain=$( cd "$hdir" && mv .env env.on && docker compose -f compose.yaml config --format json 2>&1 \
      | python3 -c 'import json, sys; c = json.load(sys.stdin); a = [s for n, s in c["services"].items() if n != "https"][0]["environment"]; print(json.dumps({"services": sorted(c["services"]), "url": a["APPLIANCE_PUBLIC_URL"], "trust": a.get("AGENTOGAMI_TRUST_PROXY")}))'; mv env.on .env )
    hon=$( cd "$hdir" && docker compose -f compose.yaml config --format json 2>&1 \
      | python3 -c 'import json, sys; c = json.load(sys.stdin); a = [s for n, s in c["services"].items() if n != "https"][0]["environment"]; print(json.dumps({"services": sorted(c["services"]), "url": a["APPLIANCE_PUBLIC_URL"], "trust": a.get("AGENTOGAMI_TRUST_PROXY")}))' )
    ( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml up -d ) >"$OUT/https-up.log" 2>&1 || true
    hstart=$(wait_status "$aport" 200 240 || true)
    # Caddy's own authority, so every request below verifies the certificate instead of skipping the check.
    for _ in $(seq 1 60); do
      ( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml cp \
        https:/data/caddy/pki/authorities/local/root.crt "$hdir/root.crt" ) >/dev/null 2>&1 && break
      sleep 1
    done
    chmod 0644 "$hdir/root.crt" 2>/dev/null || true   # a public certificate; the visitors below run as another user
    hlogs=$( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml logs "$hservice" 2>&1 )
    hcode=$(echo "$hlogs" | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4)
    hkey=$( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml exec -T "$hservice" cat /data/secrets/widget-public-key 2>/dev/null )
    https=$(python3 - "$hport" "$h80" "$hdir/root.crt" "$hcode" "$hkey" <<'HTPY'
import http.client, json, ssl, sys, time, urllib.error, urllib.request
port, plain_port, cafile, code, widget_key = sys.argv[1:6]
base = f"https://localhost:{port}"
result = {}
try:
    context = ssl.create_default_context(cafile=cafile)
except (OSError, ssl.SSLError) as error:
    print(json.dumps({"all_pass": False, "ca": type(error).__name__})); sys.exit(0)
def call(method, path, body=None, headers=None, timeout=30):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as answer:
            return answer.status, answer.headers, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()
    except OSError as error:
        return 0, {}, type(error).__name__.encode()
for _ in range(120):          # the certificate is issued on the first handshake; Caddy may still be starting
    if call("GET", "/api/healthz")[0] == 200:
        break
    time.sleep(0.5)
status, headers, _ = call("GET", "/api/healthz")
result["health"] = status
result["hsts"] = headers.get("Strict-Transport-Security") if headers else None
result["chat_page"] = call("GET", "/chat")[0]
# The owner's first run, through the proxy: the Origin the browser sends names the proxy's host and port, which the
# agent compares with the Host the proxy forwards; and behind TLS the session cookie is the `__Host-` Secure one.
status, headers, _ = call("POST", "/api/owner/setup", {"code": code, "passphrase": "the appliance owner pass"},
                          {"Origin": base})
result["setup"] = status
cookie = (headers.get("Set-Cookie") or "") if headers else ""
result["cookie_secure"] = cookie.startswith("__Host-") and "Secure" in cookie
session = cookie.split(";", 1)[0]
# The console's live stream, through the proxy: its first line arrives at once, so nothing buffers it.
try:
    connection = http.client.HTTPSConnection("localhost", int(port), context=context, timeout=15)
    connection.request("GET", "/api/owner/console/events", headers={"Cookie": session, "Accept": "text/event-stream"})
    stream = connection.getresponse()
    result["stream"] = stream.readline().decode().strip()
    connection.close()
except OSError as error:
    result["stream"] = type(error).__name__
# A visitor who sends their own X-Forwarded-For is still counted as the address Caddy saw: 14 sessions from "14
# addresses" are one address to the agent, which stops it at its per-address limit.
codes = []
for attempt in range(14):
    codes.append(call("POST", "/widget/v1/session", {"public_key": widget_key},
                      {"Origin": base, "X-Forwarded-For": f"203.0.113.{attempt + 1}"})[0])
result["spoofed"] = {"limited": 429 in codes, "first_429": codes.index(429) if 429 in codes else None}
# Plain HTTP on the proxy's port 80 is a redirect to https, never the agent itself.
try:
    plain = http.client.HTTPConnection("127.0.0.1", int(plain_port), timeout=10)
    plain.request("GET", "/console", headers={"Host": "localhost"})
    answer = plain.getresponse()
    result["http_redirect"] = [answer.status, answer.getheader("Location")]
except OSError as error:
    result["http_redirect"] = type(error).__name__
result["all_pass"] = (result["health"] == 200 and result["hsts"] == "max-age=31536000"
                      and result["chat_page"] == 200 and result["setup"] == 201
                      and result["cookie_secure"] and result["stream"] == ": connected"
                      and result["spoofed"]["limited"]
                      and isinstance(result["http_redirect"], list) and result["http_redirect"][0] in (301, 302, 307, 308)
                      and str(result["http_redirect"][1]).startswith("https://"))
print(json.dumps(result))
HTPY
)
    # Two visitors with addresses of their own: containers on the compose network, both alive at once so Docker cannot
    # hand the second the first one's address. Each opens ten sessions (the per-address limit) and is not stopped,
    # because Caddy forwards each one's own address; then the first one's eleventh is stopped. The forged addresses
    # above prove a visitor cannot choose its address; this proves Caddy does not make every visitor one address.
    hnet=$(docker network ls --format '{{.Name}}' | grep -m1 -x "${hproj}_default" || true)
    hvisits=""
    if [ -n "$hnet" ] && [ -s "$hdir/root.crt" ]; then
      for who in a b; do
        CLEAN+=("${hproj}-visitor-$who")
        docker run -d --rm --name "${hproj}-visitor-$who" --network "$hnet" -v "$hdir/root.crt:/ca.crt:ro" \
          --entrypoint sleep "$TAG" 300 >/dev/null || true
      done
      VISIT='
import json, socket, ssl, sys
key, origin, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
context = ssl.create_default_context(cafile="/ca.crt")
codes = []
for _ in range(count):
    body = json.dumps({"public_key": key}).encode()
    with socket.create_connection(("https", 443), timeout=15) as raw:
        with context.wrap_socket(raw, server_hostname="localhost") as tls:
            tls.sendall(b"POST /widget/v1/session HTTP/1.1\r\nHost: localhost\r\nOrigin: " + origin.encode()
                        + b"\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode()
                        + b"\r\nConnection: close\r\n\r\n" + body)
            codes.append(int(tls.recv(64).split(b" ")[1]))
print(json.dumps(codes))'
      va=$(docker exec "${hproj}-visitor-a" python -c "$VISIT" "$hkey" "https://localhost:$hport" 10 2>&1 | tail -1 || true)
      vb=$(docker exec "${hproj}-visitor-b" python -c "$VISIT" "$hkey" "https://localhost:$hport" 10 2>&1 | tail -1 || true)
      va11=$(docker exec "${hproj}-visitor-a" python -c "$VISIT" "$hkey" "https://localhost:$hport" 1 2>&1 | tail -1 || true)
      hvisits=$(python3 -c 'import json, sys; a, b, c = (json.loads(x) if x.startswith("[") else x for x in sys.argv[1:4]); print(json.dumps({"a": a, "b": b, "a_eleventh": c, "apart": isinstance(a, list) and isinstance(b, list) and 429 not in a and 429 not in b and c == [429]}))' "$va" "$vb" "$va11")
      docker rm -f "${hproj}-visitor-a" "${hproj}-visitor-b" >/dev/null 2>&1 || true
    fi
    ( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml logs https ) >"$OUT/https-caddy.log" 2>&1 || true
    ( cd "$hdir" && docker compose -p "$hproj" -f compose.yaml -f override.yaml down -v ) >/dev/null 2>&1 || true
    record case https agent_start_s "$hstart" compose_plain "$hplain" compose_with_env "$hon" code_logged "$([ -n "$hcode" ] && echo true || echo false)" result "$https" visitors "${hvisits:-none}"
    { echo "$https" | grep -q '"all_pass": true' && echo "$hvisits" | grep -q '"apart": true' \
      && echo "$hplain" | grep -q '"url": "http://127.0.0.1:8080"' && echo "$hplain" | grep -q '"trust": ""' \
      && echo "$hon" | grep -q '"url": "https://localhost"' && echo "$hon" | grep -q '"trust": "1"' \
      && echo "$hon" | grep -q '"https"'; } || FAILED="$FAILED https"
    ;;
  keyless)
    # the first real start of a client's agent, with none of its own providers' keys (no smoke mode, nothing
    # passed): it serves the console instead of going to safe mode, names the providers it closed, and a chat on them
    # stops inside the container: every attempt settles as a connection that was never made, so no byte left.
    kname=${NAME}-keyless
    kport=$(free_port)
    #  review: the embedding model is the one the project's own agent.yaml names (its index is pinned to it), not a fixed
    # name: the owner's role below must keep that model for the knowledge load at the restart to agree with it.
    kembed=$("$AGENTOGAMI_PYTHON" - "$AGENT_DIR" <<'EMBPY'
import sys, yaml
spec = yaml.safe_load(open(sys.argv[1] + "/agent.yaml")) or {}
role = ((spec.get("models") or {}).get("embedding") or {}).get("model") or "openrouter:openai/text-embedding-3-small"
print(role.split(":", 1)[1] if ":" in role else role)
EMBPY
)
    CLEAN+=("$kname")
    docker run -d --name "$kname" -p "127.0.0.1:${kport}:8080" -v "${kname}-data:/data" --read-only \
      --tmpfs /run/agentogami:uid=10001,gid=10001,mode=0700 --tmpfs /tmp --stop-timeout 70 \
      -e HTTP_PROXY=http://127.0.0.1:3128 -e HTTPS_PROXY=http://127.0.0.1:3128 \
      -e APPLIANCE_DAY_BUDGET=1.00 -e APPLIANCE_PUBLIC_URL="http://127.0.0.1:${kport}" "$TAG" >/dev/null
    # the proxy those two settings name, standing in the container itself from its first second (before the
    # migration and the knowledge load), writes down the first line of each request made to it. None may be made: not a
    # call to a closed provider (a proxy's answer would not even settle at zero), and not the image's own healthcheck.
    for _ in 1 2 3 4 5; do
      docker exec -d "$kname" python -c 'import socket
listener = socket.socket(); listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", 3128)); listener.listen(8)
while True:
    conn, _ = listener.accept()
    with conn, open("/tmp/proxy-seen", "ab") as seen:
        seen.write(conn.recv(256).split(b"\r\n")[0] + b"\n")' && break
      sleep 1
    done
    kstart=$(wait_status "$kport" 200 240 || echo "never 200 (the page says $(health "$kport"))")
    klog=$(docker logs "$kname" 2>&1 || true)
    kcode=$(echo "$klog" | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4 || true)
    kclosed=$(echo "$klog" | grep -o "the agent's provider [a-z0-9_-]* has no key on this appliance" | cut -d' ' -f4 | sort | tr '\n' ',' || true)
    keyless=$(python3 - "$kport" "$kcode" <<'KPY'
import http.cookiejar, json, sys, time, urllib.error, urllib.request
port, code = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
owner = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
plain = urllib.request.build_opener()
def call(method, path, body=None, headers=None, use=owner, timeout=60):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
    try:
        with use.open(request, timeout=timeout) as answer:
            raw = answer.read()
            return answer.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw[:200])
    except urllib.error.HTTPError as error:
        return error.code, error.read()[:300].decode("utf-8", "replace")
    except OSError as error:
        return 0, type(error).__name__
result = {"setup": call("POST", "/api/owner/setup", {"code": code, "passphrase": "the appliance owner pass"})[0]}
state = call("GET", "/api/owner/models")[1] or {}
result["keyless"] = state.get("keyless") if isinstance(state, dict) else state
key = (call("POST", "/api/owner/keys", {"name": "keyless-check"})[1] or {}).get("key", "")
begun = time.monotonic()
status, answer = call("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "When do you open?"}]},
                      {"Authorization": f"Bearer {key}"}, use=plain, timeout=180)
result["chat"] = {"status": status, "seconds": round(time.monotonic() - begun, 1),
                  "answered": status == 200 and isinstance(answer, dict) and bool(answer.get("choices"))}
print(json.dumps(result))
KPY
)
    # Straight from the agent's own records: every model attempt of that chat settled as never connected.
    ksettled=$(docker exec "$kname" psql -h /run/agentogami -d agentogami -tAc "SELECT count(*) FILTER (WHERE payload->>'settled_zero' = 'connect_failed') || '/' || count(*) FROM outbox_events WHERE type = 'attempt.settled'" 2>&1 | tail -1 || true)
    kserved=$(docker exec "$kname" sh -c "grep -h 'base_url' /run/agentogami/client/deploy/prod.yaml" 2>&1 | tr -s ' ' | tr '\n' ';' || true)
    # the owner's own key, as the live test will have it, on smoke mode's stand-in model run inside the container
    # (it answers on 127.0.0.1:9000 and embeds by hashing; it calls nothing).
    docker exec -d "$kname" python -c 'from agentogami.hosts.package import _FAKE_GATEWAY as code
exec(compile(code.replace("host=\"0.0.0.0\", port=9000", "host=\"127.0.0.1\", port=9000"), "stand-in", "exec"), {"__name__": "__main__"})' || true
    sleep 2
    kown=$(python3 - "$kport" "$kembed" <<'KOWN'
import http.cookiejar, json, sys, time, urllib.error, urllib.request
base = f"http://127.0.0.1:{sys.argv[1]}"
embedding_model = sys.argv[2]
owner = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
plain = urllib.request.build_opener()
def call(method, path, body=None, headers=None, use=owner, timeout=60):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
    try:
        with use.open(request, timeout=timeout) as answer:
            raw = answer.read()
            return answer.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw[:200])
    except urllib.error.HTTPError as error:
        return error.code, error.read()[:300].decode("utf-8", "replace")
    except OSError as error:
        return 0, type(error).__name__
def back():     # the host stops half a second after a role change and the supervisor starts it on the new settings
    time.sleep(2)
    for _ in range(240):
        status, answer = call("GET", "/api/healthz", use=plain, timeout=3)
        if status == 200 and isinstance(answer, dict) and answer.get("status") == "ok":
            return True
        time.sleep(0.25)
    return False
stand_in = "http://127.0.0.1:9000/openai"
result = {"login": call("POST", "/api/owner/login", {"passphrase": "the appliance owner pass"})[0]}
result["key_set"] = call("PUT", "/api/owner/models/keys/compatible", {"key": "sk-own-key-check-0123456789",
                                                                       "base_url": stand_in})[0]
result["main"] = call("PUT", "/api/owner/models/roles/main", {"provider": "compatible", "base_url": stand_in,
    "model": "stand-in", "window": 131072, "prices": {"input": "0.5", "output": "1.5"}})[0]
result["main_back"] = back()
status, moved = call("PUT", "/api/owner/models/roles/embedding", {"provider": "compatible", "base_url": stand_in,
                                                                  "model": embedding_model})
result["embedding"] = status if status == 202 else [status, moved]
result["embedding_back"] = back()
state = call("GET", "/api/owner/models")[1]
result["roles"] = state.get("roles") if isinstance(state, dict) else state
key = (call("POST", "/api/owner/keys", {"name": "own-key-check"})[1] or {}).get("key", "")
status, answer = call("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "When do you open?"}]},
                      {"Authorization": f"Bearer {key}"}, use=plain, timeout=180)
result["chat"] = {"status": status, "answered": status == 200 and isinstance(answer, dict) and bool(answer.get("choices"))}
print(json.dumps(result))
KOWN
)
    kchunks=$(docker exec "$kname" psql -h /run/agentogami -d agentogami -tAc "SELECT count(*) || ' ' || coalesce(min(model_id), '-') FROM cap_knowledge.chunks" 2>&1 | tail -1 || true)
    kloads=$(docker logs "$kname" 2>&1 | grep -c 'knowledge load finished' || true)
    # Listening still (127.0.0.1:3128 in LISTEN, read from /proc/net/tcp), and how many connections it was sent.
    kproxy=$(docker exec "$kname" sh -c 'grep -q "0100007F:0C38 00000000:0000 0A" /proc/net/tcp && echo listening || echo "not listening"; cat /tmp/proxy-seen 2>/dev/null | wc -l' 2>&1 | tr '\n' ' ' || true)
    kseen=$(docker exec "$kname" sh -c 'head -5 /tmp/proxy-seen 2>/dev/null' 2>&1 | tr '\n' '|' || true)
    # Docker's own view of the image's healthcheck, which runs with the same proxy settings.
    khealth=$(docker inspect --format '{{.State.Health.Status}}' "$kname" 2>&1 || true)
    docker rm -f "$kname" >/dev/null 2>&1 || true
    docker volume rm "${kname}-data" >/dev/null 2>&1 || true
    record case keyless start_s "$kstart" closed "$kclosed" result "$keyless" attempts_never_connected "$ksettled" served "$kserved" proxy "$kproxy" proxy_requests "$kseen" health "$khealth" own_key "$kown" knowledge "$kchunks" knowledge_loads "$kloads"
    kpass=$("$AGENTOGAMI_PYTHON" - "$kstart" "$kclosed" "$keyless" "$ksettled" "$kproxy" "$khealth" "$kown" "$kchunks" "$kembed" "$AGENT_DIR" <<'KPASS'
import json, sys, yaml
start, closed, result, settled, proxy, health, own, chunks, embedding_model, agent = sys.argv[1:11]
own = json.loads(own) if own.startswith("{") else {}
result = json.loads(result) if result.startswith("{") else {}
never, _, total = settled.partition("/")
# Every provider the project's own prod deploy file names with a key: none has one here (container proof 2026-11-29: the case
# pinned the October bakery's two names and failed on a current agent's `openai`)
shipped = sorted(name for name, provider in ((yaml.safe_load(open(agent + "/deploy/prod.yaml")) or {}).get("providers") or {}).items()
                 if ((provider or {}).get("api_key") or {}).get("secret"))
roles = own.get("roles") or {}
print(json.dumps({"all_pass": bool(
    start.replace(".", "", 1).isdigit()                                  # healthy, not safe mode
    and closed.rstrip(",").split(",") == shipped                         # every one of the agent's own providers
    and result.get("setup") == 201 and result.get("keyless") == shipped
    and result.get("chat", {}).get("answered") is False                   # nothing answered it
    and never.isdigit() and int(never) >= 1 and never == total            # and nothing was ever sent,
    and proxy.split() == ["listening", "0"]                              # not even to the proxy the settings name,
    and health == "healthy"                                              # and the healthcheck went straight to the host;
    and own.get("login") == 200 and own.get("key_set") == 204             # then the owner's own key:
    and own.get("main") == 202 and own.get("main_back") is True
    and own.get("embedding") == 202 and own.get("embedding_back") is True
    and roles.get("main") == "owner-compatible:stand-in"                  # the main role, every other chat role with it
    and roles.get("embedding") == "owner-compatible:" + embedding_model
    and all(model == roles["main"] for role, model in roles.items() if role != "embedding")
    and chunks.split()[1:] == [embedding_model] and chunks.split()[0] not in ("", "0")   # loaded
    and own.get("chat", {}).get("answered") is True)}))                  # and the agent answers
KPASS
)
    record case keyless_result result "$kpass"
    echo "$kpass" | grep -q '"all_pass": true' || FAILED="$FAILED keyless"
    ;;
  owner)
    code=$(docker logs "$NAME" 2>&1 | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4)
    owner=$(python3 - "$PORT" "$code" <<'PY'
import http.cookiejar, json, sys, urllib.error, urllib.request
port, code = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
def call(method, path, body=None, headers=None, use=opener):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with use.open(request, timeout=30) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw[:1] == b"{" else None
    except urllib.error.HTTPError as e:
        return e.code, None
same = {"Origin": base}
result = {"code_logged": bool(code)}
result["cross_site_setup"] = call("POST", "/api/owner/setup", {"code": code, "passphrase": "the appliance owner pass"},
                                  {"Origin": "https://evil.example"})[0]
result["setup"] = call("POST", "/api/owner/setup", {"code": code, "passphrase": "the appliance owner pass"}, same)[0]
result["setup_again"] = call("POST", "/api/owner/setup", {"code": code, "passphrase": "another owner passphrase"}, same)[0]
status, made = call("POST", "/api/owner/keys", {"name": "check"}, same)
result["key_made"] = status
plain = urllib.request.build_opener()
key = (made or {}).get("key", "")
result["models_with_key"] = call("GET", "/v1/models", headers={"Authorization": f"Bearer {key}"}, use=plain)[0]
result["revoke"] = call("DELETE", f"/api/owner/keys/{(made or {}).get('id', 'x')}", headers=same)[0]
result["models_after_revoke"] = call("GET", "/v1/models", headers={"Authorization": f"Bearer {key}"}, use=plain)[0]
result["no_session"] = call("GET", "/api/owner/keys", headers=same, use=plain)[0]
result["all_pass"] = (result["code_logged"] and result["cross_site_setup"] == 403 and result["setup"] == 201
                      and result["setup_again"] == 401 and result["key_made"] == 201 and result["models_with_key"] == 200
                      and result["revoke"] == 204 and result["models_after_revoke"] == 401 and result["no_session"] == 401)
print(json.dumps(result))
PY
)
    record case owner result "$owner"
    echo "$owner" | grep -q '"all_pass": true' || FAILED="$FAILED owner"
    record case owner_record mode "$(docker exec "$NAME" stat -c %a /data/secrets/owner-access.json)" \
      leaks "$(docker exec "$NAME" grep -c 'the appliance owner pass' /data/secrets/owner-access.json || true)"
    ;;
  models)
    models=$(python3 - "$PORT" "$TOKEN" <<'PY'
import http.cookiejar, json, sys, time, urllib.error, urllib.request
port, token = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
def call(method, path, body=None, headers=None, use=opener):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
    try:
        with use.open(request, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw[:1] == b"{" else None
    except urllib.error.HTTPError as e:  # the screen's refusals name rules and fixes, never a key
        raw = e.read()
        return e.code, json.loads(raw) if raw[:1] == b"{" else None
    except OSError:
        return 0, None
planted = "sk-planted-check-0123456789abcdef"
stand_in = "http://127.0.0.1:9000/openai"  # smoke mode's stand-in model, inside the container
result = {"login": call("POST", "/api/owner/login", {"passphrase": "the appliance owner pass"})[0]}
result["key_set"] = call("PUT", "/api/owner/models/keys/compatible", {"key": planted, "base_url": stand_in})[0]
result["key_elsewhere"] = call("POST", "/api/owner/models/test", {"provider": "compatible",
                                                                  "base_url": "http://127.0.0.1:9/openai"})[0]
status, checked = call("POST", "/api/owner/models/test", {"provider": "compatible", "base_url": stand_in,
                                                        "model": "stand-in", "live": True})
result["check"] = [f"{s['step']}:{s['outcome']}" for s in (checked or {}).get("steps", [])]
status, changed = call("PUT", "/api/owner/models/roles/main", {"provider": "compatible", "base_url": stand_in,
    "model": "stand-in", "window": 131072, "prices": {"input": "0.5", "output": "1.5"}})
result["role_change"] = status
if status != 202:
    result["role_change_refusal"] = (changed or {}).get("detail")
time.sleep(2)
back = None
for _ in range(240):
    try:
        with urllib.request.urlopen(base + "/api/healthz", timeout=3) as r:
            if json.loads(r.read()).get("status") == "ok":
                back = True
                break
    except (OSError, ValueError):
        pass
    time.sleep(0.25)
result["healthy_after_restart"] = bool(back)
status, state = call("GET", "/api/owner/models")
result["role_now"] = (state or {}).get("roles", {}).get("main")
auth = {"Authorization": f"Bearer {token}"}
status, run = call("POST", "/api/sessions/models-1/runs", {"input": "Are you there?", "request_key": "models-1"},
                   auth, use=urllib.request.build_opener())
result["chat_after"] = status
result["all_pass"] = (result["login"] == 200 and result["key_set"] == 204 and result["key_elsewhere"] == 422
                      and result["check"] == ["reach:ok", "key:ok", "live:ok"] and result["role_change"] == 202
                      and result["healthy_after_restart"] and result["role_now"] == "owner-compatible:stand-in"
                      and result["chat_after"] == 202)
print(json.dumps(result))
PY
)
    record case models result "$models"
    # appliance.py's line for a host that stopped on purpose (exit 75); step 8 reworded it, since a restore uses it too
    restarts=$(docker logs "$NAME" 2>&1 | grep -c 'host stopped on purpose; starting it again' || true)
    leaked_log=$(docker logs "$NAME" 2>&1 | grep -c 'sk-planted-check' || true)
    leaked_store=$(docker exec "$NAME" grep -c 'sk-planted-check' /data/secrets/provider-keys.json || true)
    record case models_secrets leaked_in_log "$leaked_log" leaked_in_store "$leaked_store" \
      store_mode "$(docker exec "$NAME" stat -c %a /data/secrets/provider-keys.json)" restart_logged "$restarts"
    # the role moved, the supervisor restarted the host on it, and the key is nowhere in the clear
    if ! echo "$models" | grep -q '"all_pass": true' || [ "$restarts" -lt 1 ] || [ "$leaked_log" != 0 ] \
        || [ "$leaked_store" != 0 ]; then
      FAILED="$FAILED models"
    fi
    ;;
  console)
    console=$(python3 - "$PORT" "$TOKEN" <<'PY'
import http.cookiejar, json, sys, time, urllib.error, urllib.request
port, token = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
def call(method, path, body=None, headers=None, use=opener):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
    try:
        with use.open(request, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw[:1] == b"{" else raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, None
    except OSError:
        return 0, None
plain = urllib.request.build_opener()
auth = {"Authorization": f"Bearer {token}"}
result = {"login": call("POST", "/api/owner/login", {"passphrase": "the appliance owner pass"})[0]}
status, run = call("POST", "/api/sessions/console-1/runs", {"input": "When do you open?", "request_key": "console-1"},
                   auth, use=plain)
state = None
for _ in range(240):
    state = (call("GET", f"/api/runs/{(run or {}).get('run_id')}", headers=auth, use=plain)[1] or {}).get("status")
    if state in ("completed", "failed", "limit_reached", "cancelled"):
        break
    time.sleep(0.25)
result["chat"] = state
for _ in range(60):  # the outbox relay exports about once a second: wait until the run's events are there
    shown = call("GET", "/api/owner/console/overview")[1] or {}
    if any(event.get("run_id") == (run or {}).get("run_id") for event in shown.get("recent_events") or []):
        break
    time.sleep(0.25)
screens = {}
for name in ("overview", "usage", "tools", "knowledge", "quality", "channels", "system"):
    screens[name] = call("GET", f"/api/owner/console/{name}")
result["statuses"] = {name: answer[0] for name, answer in screens.items()}
overview, knowledge, system = screens["overview"][1] or {}, screens["knowledge"][1] or {}, screens["system"][1] or {}
result["runs"] = (overview.get("runs") or {}).get("total")
result["model_calls"] = (overview.get("model_calls") or {}).get("total")
result["recent_events"] = len(overview.get("recent_events") or [])
result["indexes"] = len(knowledge.get("indexes") or [])
result["serving"] = system.get("serving")
result["database_bytes"] = (system.get("database") or {}).get("bytes")
key = (call("POST", "/api/owner/keys", {"name": "check"})[1] or {}).get("key")
result["key_reads_console"] = call("GET", "/api/owner/console/overview", headers={"Authorization": f"Bearer {key}"},
                                   use=plain)[0]
try:
    with opener.open(urllib.request.Request(base + "/api/owner/console/events"), timeout=10) as stream:
        result["stream_opens"] = stream.readline().decode().strip()
except OSError as error:
    result["stream_opens"] = type(error).__name__
result["all_pass"] = (result["login"] == 200 and result["chat"] == "completed"
                      and set(result["statuses"].values()) == {200} and (result["runs"] or 0) >= 1
                      and (result["model_calls"] or 0) >= 1 and result["recent_events"] >= 1
                      and result["indexes"] >= 1 and result["serving"] is True and (result["database_bytes"] or 0) > 0
                      and result["key_reads_console"] == 404 and result["stream_opens"] == ": connected")
print(json.dumps(result))
PY
)
    record case console result "$console"
    echo "$console" | grep -q '"all_pass": true' || FAILED="$FAILED console"
    ;;
  backup)
    # Step 8: the owner's own backup and the restore they ask for, on a container and volume of their own (a restore
    # replaces the database, so it never runs on the volume the later cases read). The journey: a chat, a backup, the
    # file taken away, a second chat, the restore — after which the second chat is gone, the first is there and the
    # agent answers again. PostgreSQL's own pg_dump and pg_restore do the work here.
    bname=${NAME}-backup
    bport=$(free_port)
    CLEAN+=("$bname")
    # shellcheck disable=SC2046
    docker run -d $(run_args "$bname" "${bname}-data" "$bport" -e APPLIANCE_DAY_BUDGET=20.00) "$TAG" >/dev/null
    bstart=$(wait_status "$bport" 200 240 || true)
    bcode=$(docker logs "$bname" 2>&1 | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4)
    [ -n "$bcode" ] || FAILED="$FAILED backup"
    backup=$(python3 - "$bport" "$bcode" "$TOKEN" <<'BKPY'
import json, sys, time, urllib.error, urllib.request
from http.cookiejar import CookieJar
port, code, token = sys.argv[1], sys.argv[2], sys.argv[3]
base = f"http://127.0.0.1:{port}"
owner = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
plain = urllib.request.build_opener()
def call(method, path, body=None, headers=None, use=owner, timeout=60):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base, **(headers or {})})
    try:
        with use.open(request, timeout=timeout) as answer:
            raw = answer.read()
            return answer.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw)
    except urllib.error.HTTPError as error:
        return error.code, None
    except OSError as error:
        return 0, type(error).__name__
def chat(number):
    status, run = call("POST", f"/api/sessions/bk-{number}/runs", {"input": "When do you open?", "request_key": f"bk-{number}"},
                       {"Authorization": f"Bearer {token}"}, use=plain)
    for _ in range(240):
        state = (call("GET", f"/api/runs/{(run or {}).get('run_id')}", headers={"Authorization": f"Bearer {token}"},
                      use=plain)[1] or {}).get("status")
        if state in ("completed", "failed", "limit_reached", "cancelled"):
            return status, state
        time.sleep(0.25)
    return status, "waiting"
def runs():
    return ((call("GET", "/api/owner/console/overview")[1] or {}).get("runs") or {}).get("total")
result = {"setup": call("POST", "/api/owner/setup", {"code": code, "passphrase": "the appliance owner pass"})[0]}
result["first_chat"] = chat(1)[1]
result["runs_before"] = runs()
status, made = call("POST", "/api/owner/console/backups", timeout=600)
result["made"] = status
name = (made or {}).get("name") or ""
result["name"] = name
result["bytes"] = (made or {}).get("bytes")
# The file itself, as the owner keeps it: a real custom-format dump of that size.
status, file = call("GET", f"/api/owner/console/backups/{name}", timeout=600)
result["file"] = status
result["file_is_a_dump"] = isinstance(file, bytes) and file[:5] == b"PGDMP" and len(file) == result["bytes"]
listed = [item for item in ((call("GET", "/api/owner/console/system")[1] or {}).get("backups") or []) if item["name"] == name]
result["listed"] = listed[0]["kind"] if listed else None
# A name with a path in it is never served, and a restore of a backup that is not here is refused.
result["path_refused"] = call("GET", "/api/owner/console/backups/..%2F..%2Fetc%2Fpasswd")[0]
result["unknown_restore"] = call("POST", "/api/owner/console/restore", {"backup": "20200101T000000Z-backup.dump"})[0]
# The state the restore must undo: one more conversation than the backup holds.
result["second_chat"] = chat(2)[1]
result["runs_after"] = runs()
result["restore_asked"] = call("POST", "/api/owner/console/restore", {"backup": name})[0]
time.sleep(2)
down = None
for _ in range(720):      # the host stops, the supervisor restores the dump, the host starts again
    code_now = call("GET", "/api/healthz", use=plain, timeout=5)[0]
    if code_now != 200:
        down = True
    if down and code_now == 200:
        break
    time.sleep(0.25)
result["went_down"] = bool(down)
result["serving_again"] = call("GET", "/api/healthz", use=plain)[0]
call("POST", "/api/owner/login", {"passphrase": "the appliance owner pass"})   # the restart ended the session
system = call("GET", "/api/owner/console/system")[1] or {}
result["last_restore"] = system.get("last_restore")
result["still_asked"] = system.get("restore_asked")
result["runs_restored"] = runs()
result["chat_after_restore"] = chat(3)[1]
result["all_pass"] = (result["setup"] == 201 and result["first_chat"] == "completed" and result["made"] == 201
                      and result["file"] == 200 and result["file_is_a_dump"] and result["listed"] == "owner"
                      and result["path_refused"] in (400, 404) and result["unknown_restore"] == 409
                      and result["second_chat"] == "completed" and result["runs_after"] == result["runs_before"] + 1
                      and result["restore_asked"] == 202 and result["went_down"] and result["serving_again"] == 200
                      and (result["last_restore"] or {}).get("ok") is True and result["still_asked"] is None
                      and result["runs_restored"] == result["runs_before"]
                      and result["chat_after_restore"] == "completed")
print(json.dumps(result))
BKPY
)
    record case backup start_s "$bstart" result "$backup" \
      log "$(docker logs "$bname" 2>&1 | grep -E 'restoring the backup|is now the agent|the restore' | tr '\n' ';')"
    echo "$backup" | grep -q '"all_pass": true' || FAILED="$FAILED backup"
    ;;
  upgrade)
    # Step 8: an upgrade and a rollback on one volume, with a second image that differs by one real contract
    # migration. What is proved: the newer image backs the database up before it changes it and keeps the agent's
    # conversations; the older image refuses a volume it does not know (safe mode, 503); the backup taken before the
    # upgrade puts the volume back where that older image can serve it again, with the data it had.
    uname=${NAME}-upgrade
    uport=$(free_port)
    CLEAN+=("$uname")
    pkg=$(docker run --rm "$TAG" python -c 'import agentogami, pathlib; print(pathlib.Path(agentogami.__file__).parent)')
    uhead=$(docker run --rm "$TAG" python -c 'from alembic.script import ScriptDirectory
from agentogami.kernel.state.migrate import alembic_config
print(ScriptDirectory.from_config(alembic_config()).get_current_head())')
    ucontext=$OUT/upgrade-image
    rm -rf "$ucontext"; mkdir -p "$ucontext"
    cat > "$ucontext/akcheck_next.py" <<PYREV
"""The image check's own next revision (deploy/appliance/check.sh, case upgrade): one table, nothing read or rewritten.

It is never part of the product: this file exists only in the second image this case builds, so the check has a real
N -> N+1 to run, back up and roll back.
"""
from alembic import op

revision = 'akcheck_next'
down_revision = '${uhead}'
branch_labels = None
depends_on = None
migration_kind = 'expand'


def upgrade():
    op.execute('CREATE TABLE akcheck_upgrade (id integer PRIMARY KEY)')
PYREV
    cat > "$ucontext/Dockerfile" <<UDOCKER
FROM $TAG
USER root
COPY akcheck_next.py ${pkg}/kernel/state/migrations/versions/akcheck_next.py
RUN chmod 0444 ${pkg}/kernel/state/migrations/versions/akcheck_next.py
USER agent
UDOCKER
    docker build -t "${TAG}-next" "$ucontext" >"$OUT/upgrade-build.log" 2>&1 \
      || { record case upgrade built false; FAILED="$FAILED upgrade"; continue; }
    unext=$(docker run --rm "${TAG}-next" python -c 'from alembic.script import ScriptDirectory
from agentogami.kernel.state.migrate import alembic_config
print(ScriptDirectory.from_config(alembic_config()).get_current_head())')

    # 1. the older image, with data of its own
    # shellcheck disable=SC2046
    docker run -d $(run_args "$uname" "${uname}-data" "$uport" -e APPLIANCE_DAY_BUDGET=20.00) "$TAG" >/dev/null
    ustart=$(wait_status "$uport" 200 240 || true)
    ucode=$(docker logs "$uname" 2>&1 | grep -o 'owner setup code: [0-9A-Z-]*' | tail -1 | cut -d' ' -f4)
    before=$(python3 "$CHECK_DIR/upgrade_step.py" "$uport" "$TOKEN" first "$ucode")
    docker stop -t 70 "$uname" >/dev/null && docker rm -f "$uname" >/dev/null

    # 2. the newer image on the same volume: a backup, the migration, the same conversations
    # shellcheck disable=SC2046
    docker run -d $(run_args "${uname}-next" "${uname}-data" "$uport" -e APPLIANCE_DAY_BUDGET=20.00) "${TAG}-next" >/dev/null
    CLEAN+=("${uname}-next")
    unextstart=$(wait_status "$uport" 200 300 || true)
    upgraded=$(python3 "$CHECK_DIR/upgrade_step.py" "$uport" "$TOKEN" upgraded "" "$unext")
    udump=$(echo "$upgraded" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("upgrade_backup") or "")')
    docker stop -t 70 "${uname}-next" >/dev/null && docker rm -f "${uname}-next" >/dev/null

    # 3. the older image on a volume a newer one has changed: safe mode, and it touches nothing
    # shellcheck disable=SC2046
    docker run -d $(run_args "${uname}-old" "${uname}-data" "$uport" -e APPLIANCE_DAY_BUDGET=20.00) "$TAG" >/dev/null
    CLEAN+=("${uname}-old")
    uoldstatus=$(wait_status "$uport" 503 180 || echo timeout)
    urefusal=$(docker logs "${uname}-old" 2>&1 | grep -o 'used by a newer version of the agent' | head -1)
    docker rm -f "${uname}-old" >/dev/null

    # 4. the rollback: the backup taken before the upgrade, put back by the older image's own command
    set +e
    # shellcheck disable=SC2046
    docker run --rm $(run_args "${uname}-restore" "${uname}-data" "$(free_port)" -e APPLIANCE_DAY_BUDGET=20.00) \
      "$TAG" python -m agentogami.hosts.appliance restore "$udump" >"$OUT/upgrade-restore.log" 2>&1
    urestore=$?
    set -e

    # 5. the older image serves the rolled-back volume, with the conversations the backup held
    # shellcheck disable=SC2046
    docker run -d $(run_args "${uname}-back" "${uname}-data" "$uport" -e APPLIANCE_DAY_BUDGET=20.00) "$TAG" >/dev/null
    CLEAN+=("${uname}-back")
    ubackstart=$(wait_status "$uport" 200 240 || true)
    rolled=$(python3 "$CHECK_DIR/upgrade_step.py" "$uport" "$TOKEN" rolled "" "$uhead")
    docker rm -f "${uname}-back" >/dev/null

    record case upgrade head "$uhead" next "$unext" start_s "$ustart" upgrade_start_s "$unextstart" \
      back_start_s "$ubackstart" old_on_new_volume "$uoldstatus" refusal "${urefusal:-none}" \
      restore_exit "$urestore" dump "${udump:-none}" before "$before" upgraded "$upgraded" rolled "$rolled" \
      restore_said "$(grep -E 'appliance restore|is now the agent' "$OUT/upgrade-restore.log" | tr '\n' ';')"
    pass=$(python3 - "$before" "$upgraded" "$rolled" "$uhead" "$unext" "$uoldstatus" "$urestore" <<'UPY'
import json, sys
before, upgraded, rolled, head, nxt, old_status, restore_exit = sys.argv[1:8]
before, upgraded, rolled = json.loads(before), json.loads(upgraded), json.loads(rolled)
print(json.dumps({"all_pass": bool(
    before.get("setup") == 201 and before.get("chat") == "completed" and before.get("revision") == head
    # the upgrade: this image's revision, the conversation the older image recorded still there (each step reads
    # the numbers before its own chat, so the newer image must find the older one's chat), and the backup it took
    and upgraded.get("revision") == nxt and upgraded.get("runs") == before.get("runs") + 1
    and upgraded.get("upgrade_backup") and upgraded.get("chat") == "completed"
    # the older image refuses a volume it does not know, and the rollback gives it one it does
    and old_status not in ("timeout", "") and restore_exit == "0"
    # the rollback: the older image's own revision again, and the conversations the backup held — which is the
    # state before the upgrade, so the conversation the newer image had is gone
    and rolled.get("revision") == head and rolled.get("runs") == upgraded.get("runs")
    and rolled.get("chat") == "completed")}))
UPY
)
    record case upgrade_result result "$pass"
    { echo "$pass" | grep -q '"all_pass": true' && [ -n "$urefusal" ]; } || FAILED="$FAILED upgrade"
    ;;
  second)
    set +e
    # shellcheck disable=SC2046
    docker run $(run_args "${NAME}-second" "$VOL" "$(free_port)") "$TAG" >"$OUT/second-container.log" 2>&1
    code=$?
    set -e
    record case second exit "$code" message "$(grep -o 'another container is using this data volume' "$OUT/second-container.log" | head -1)"
    ;;
  restart)
    in_container "$KILL_BY_ARGS" -m agentogami.hosts
    sleep 1
    back=$(wait_status "$PORT" 200 120)
    record case restart healthy_again_s "$back" log "$(docker logs "$NAME" 2>&1 | grep -E 'host exited with|restarting in' | tail -2 | tr '\n' ' ')"
    ;;
  stop)
    t2=$(now)
    docker stop "$NAME" >/dev/null
    stop_s=$(elapsed "$t2" "$(now)")
    docker logs "$NAME" >"$OUT/first-run.log" 2>&1
    record case stop seconds "$stop_s" exit "$(docker inspect -f '{{.State.ExitCode}}' "$NAME")" \
      order "$(grep -E 'stopped in|was killed' "$OUT/first-run.log" | sed 's/.*]: //' | tr '\n' ';')"
    ;;
  warm)
    t3=$(now)
    docker start "$NAME" >/dev/null
    warm=$(wait_status "$PORT" 200 180)
    record case warm warm_start_s "$warm" memory "$(docker stats --no-stream --format '{{.MemUsage}}' "$NAME")" \
      migration "$(docker logs --since "$(date -u -d "@${t3%.*}" +%FT%TZ)" "$NAME" 2>&1 | grep -E 'no migration|migrate \(' | sed 's/.*]: //' | tr '\n' ';')"
    docker stop "$NAME" >/dev/null
    ;;
  other)
    docker stop "$NAME" >/dev/null 2>&1 || true
    edit='import json, sys; p = "/data/appliance.json"; r = json.load(open(p)); r["agent"] = sys.argv[1]; open(p, "w").write(json.dumps(r, indent=2) + "\n")'
    real=$(docker run --rm -v "$VOL:/data" --entrypoint python "$TAG" -c 'import json; print(json.load(open("/data/appliance.json"))["agent"])')
    docker run --rm -v "$VOL:/data" --entrypoint python "$TAG" -c "$edit" someone-elses-agent
    before=$(docker run --rm -v "$VOL:/data" --entrypoint sha256sum "$TAG" /data/appliance.json | cut -c1-16)
    set +e
    docker start -a "$NAME" >"$OUT/other-agent.log" 2>&1
    code=$?
    set -e
    after=$(docker run --rm -v "$VOL:/data" --entrypoint sha256sum "$TAG" /data/appliance.json | cut -c1-16)
    docker run --rm -v "$VOL:/data" --entrypoint python "$TAG" -c "$edit" "$real"
    record case other exit "$code" record_unchanged "$([ "$before" = "$after" ] && echo yes || echo no)" \
      message "$(grep -o 'belongs to another agent' "$OUT/other-agent.log" | head -1)"
    ;;
  postgres)
    docker start "$NAME" >/dev/null
    wait_status "$PORT" 200 180 >/dev/null
    in_container "$KILL_BY_ARGS" postmaster
    code=$(timeout 100 docker wait "$NAME" || echo timeout)
    t4=$(now)
    docker start "$NAME" >/dev/null
    back=$(wait_status "$PORT" 200 180)
    record case postgres exit "$code" restart_healthy_s "$back" \
      log "$(docker logs "$NAME" 2>&1 | grep -E 'PostgreSQL stopped under|database system was interrupted|redo done' | head -3 | sed 's/.*]: //' | tr '\n' ';')"
    docker stop "$NAME" >/dev/null
    ;;
  safe)
    safe_name=${NAME}-safe safe_port=$(free_port)
    CLEAN+=("$safe_name")
    start_new "$safe_name" "${safe_name}-data" "$safe_port"
    t5=$(now)
    took=$(wait_status "$safe_port" 503 180)
    body=$(curl -sS "http://127.0.0.1:${safe_port}/api/healthz")
    page=$(curl -sS "http://127.0.0.1:${safe_port}/" | grep -o 'APPLIANCE_DAY_BUDGET' | head -1)
    t6=$(now)
    docker stop "$safe_name" >/dev/null
    record case safe seconds_to_safe_mode "$took" healthz "$body" page_names_the_fix "$page" stop_s "$(elapsed "$t6" "$(now)")"
    ;;
  kill)
    for step in "initdb started" "PostgreSQL is ready" "revisions started" "migrate (contract) started" \
                "knowledge load started" "host started"; do
      kill_name=${NAME}-kill-$(echo "$step" | tr -c 'a-z' '-' | cut -c1-20) kill_port=$(free_port)
      CLEAN+=("$kill_name")
      start_new "$kill_name" "${kill_name}-data" "$kill_port" -e APPLIANCE_DAY_BUDGET=20.00
      log=$OUT/kill-$(echo "$step" | tr -c 'a-z' '-' | cut -c1-20).log
      docker logs -f "$kill_name" >"$log" 2>&1 &
      follower=$!
      for _ in $(seq 1 3000); do grep -qF "$step" "$log" && break; sleep 0.02; done
      docker kill "$kill_name" >/dev/null
      kill "$follower" 2>/dev/null || true
      sleep 0.2
      before=$(docker logs "$kill_name" 2>&1 | wc -l)
      last=$(docker logs "$kill_name" 2>&1 | grep -E 'appliance \[' | tail -1 | sed 's/.*]: //')
      docker start "$kill_name" >/dev/null
      back=$(wait_status "$kill_port" 200 180 || echo timeout)
      docker logs "$kill_name" >"$log" 2>&1
      record case kill step "$step" last_line_before_kill "$last" healthy_after_s "$back" \
        recovery "$(tail -n +$((before + 1)) "$log" | grep -E 'interrupted first start|backup .* written|no migration|migrate \(contract\) finished|knowledge already|knowledge load finished|database system was interrupted' | sed 's/.*]: //' | sort -u | tr '\n' ';')"
      docker rm -f "$kill_name" >/dev/null
      docker volume rm "${kill_name}-data" >/dev/null
    done
    ;;
  *) echo "unknown case $CASE" >&2; exit 2 ;;
  esac
done
echo "results: $RESULTS"
[ -z "$FAILED" ] || { echo "failed cases:$FAILED" >&2; exit 1; }
