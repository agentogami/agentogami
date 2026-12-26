"""How a live agent moves to another version without a gap: the parts of it that read and write no container.

The version that is live keeps answering while the new one starts beside it in the same Compose project, under the agent's other app
name (`SLOTS`). The new app is stored its credentials, loads its knowledge and is checked through a way in that only the deployer uses
(`/.next/` of the chat page's nginx, on the one loopback port); then nginx reads a file that names the new app and visitors are on it.
nginx finishes the answers it is streaming, and the old app stays up for a while (`LINGER_S`) to finish the questions it took, then
stops. The driver is `golive_deployer.Deployer`.

What makes that possible is that the chat page's container does not change between versions: it mounts `<agent>/front` (`conf.d/` with the
one nginx file, `pages/<version>/` with each version's own copy of the page) instead of a version's own files.

Two versions run side by side only when nothing about it is in doubt: the server has the memory, every database change that is waiting is
marked safe for the old code, and the database's own container stays as it is. Otherwise the new version replaces the old one, which
answers nothing for the time that takes.

Reference: Hermes drains before it stops (`gateway/run.py:_restart_drain_timeout`): a gateway that is going takes no new turn and finishes
the ones it has. It is one local process, so it has no second one to hand over to; that part is ours.
"""
from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from agentogami.adapters.code_sandbox.launcher import SidecarLimits

SLOTS = ('', '-b')                     # the suffix of an agent's app (and code sandbox): two names, used in turn
PAGES = '/usr/share/nginx/html'
ROOT_LINE = f'root {PAGES};'
NEXT, SERVING = '/.next', '/.serving'  # the deployer's own two addresses; the platform's gateway forwards neither
SPARE_MEMORY = 300 << 20               # NET-NEW: what stays free on the server while two versions run
UNLIMITED_APP_MEMORY = 1 << 30         # NET-NEW: what an app without a memory limit is counted as
LINGER_S = 90                          # NET-NEW: how long the old version stays up to finish the questions it took
STOP_GRACE_S = 60                      # OBSERVED: package.py's `stop_grace_period` of the app
MOVE_WAIT_S = 10.0                     # NET-NEW: nginx reads its file again well within a second
OTHER_VERSION_WAIT_S = 10              # NET-NEW: an app takes another version's question only when it has waited this long
PAGE_WORKERS = 2                       # NET-NEW: nginx's workers of one agent's chat page
# The image's own file asks for one worker per CPU of the whole server, and a reload runs the old and the new workers together: on a server
# with many CPUs that alone is more than the small memory limit of this container, and the kernel ends it in the middle of a switch.
PAGE_COMMAND = ['sh', '-c', f"sed 's/^worker_processes .*/worker_processes {PAGE_WORKERS};/' /etc/nginx/nginx.conf > /tmp/nginx.conf "
                            "&& exec nginx -c /tmp/nginx.conf -g 'daemon off;'"]
WAIT_VAR = 'AGENTOGAMI_OTHER_VERSION_WAIT_S'


def memory_available(meminfo: Path = Path('/proc/meminfo')) -> int | None:
    """The server's `MemAvailable`, in bytes; None when it cannot be read (then nothing is started beside a live version)."""
    try:
        found = re.search(r'^MemAvailable:\s+(\d+) kB$', meminfo.read_text(encoding='ascii'), re.MULTILINE)
    except (OSError, ValueError):
        return None
    return int(found[1]) << 10 if found else None


def memory_needed(app: int | None, *, knowledge: bool, sandbox: SidecarLimits | None) -> int:
    """What the new version may use beside the old one: its app, the one-off container that loads its knowledge (it has the app's
    limit), its code sandbox, and the spare."""
    one = UNLIMITED_APP_MEMORY if app is None else app
    return one * (2 if knowledge else 1) + (0 if sandbox is None else sandbox.memory_bytes) + SPARE_MEMORY


def safe_beside_old_code(plan: object) -> bool:
    """Whether every waiting database change (`agentogami migrate --plan`) is marked as one that earlier code runs on."""
    pending = plan.get('pending') if isinstance(plan, dict) else None
    return isinstance(pending, list) and all(kind == 'expand' for kind in pending)


def shape(service: object) -> object:
    """A service without its start order, which is not part of its container (Compose keeps a container when only that differs)."""
    return {key: value for key, value in service.items() if key != 'depends_on'} if isinstance(service, dict) else service


def same_database(old: dict, new: dict) -> bool:
    """Whether starting the new version leaves the database's container and the agent's own networks as they are."""
    return (old['services'].get('postgres') == new['services'].get('postgres')
            and all((old.get('networks') or {}).get(name) == (new.get('networks') or {}).get(name) for name in ('edge', 'backend')))


def front_conf(conf: str, version: str, *, following: tuple[str, str] | None = None, port: int = 8000) -> str:
    """The nginx file that serves `version`, from its own `nginx.conf`. `following`: (the version being checked, its app's name), reached
    under `/.next/`. Its name is looked up at each request, so nginx starts and serves whether or not that app is there."""
    if conf.count(ROOT_LINE) != 1 or not conf.rstrip().endswith('}'):
        raise ValueError('the chat page template changed')
    extra = f"""
    # The deployer's own: which version this file serves.
    location = {SERVING} {{
        default_type text/plain;
        return 200 "{version}";
    }}
"""
    if following is not None:
        rid, app = following
        extra += f"""
    # The deployer's way to the version it is checking. No visitor is sent here.
    location = {NEXT}/chat {{
        default_type text/html;
        alias {PAGES}/{rid}/chat.html;
    }}

    location {NEXT}/ {{
        resolver 127.0.0.11 valid=1s;
        set $following "http://{app}:{port}";
        rewrite ^/\\.next(/.*)$ $1 break;
        proxy_pass $following;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }}
"""
    return conf.replace(ROOT_LINE, f'root {PAGES}/{version};').rstrip()[:-1] + extra + '}\n'


def lay_pages(front: Path, version: Path, *, again: bool = False) -> None:
    """`front/pages/<version>`: the version's own copy of the chat page, where the chat page's container reads it."""
    target = front / 'pages' / version.name
    if target.is_dir() and not again:
        return
    for folder in (front, target.parent, front / 'conf.d'):
        folder.mkdir(exist_ok=True)
        folder.chmod(0o755)             # nginx reads it as another user; the agent's folder above it stays closed
    stage = target.with_name(target.name + '.part')
    for stale in (stage, target):
        shutil.rmtree(stale, ignore_errors=True)
    shutil.copytree(version / 'ui', stage, copy_function=os.link)      # the same files, which nothing writes again
    stage.replace(target)


def prune_pages(front: Path, keep: Callable[[str], bool]) -> None:
    pages = front / 'pages'
    for folder in pages.iterdir() if pages.is_dir() else ():
        if not keep(folder.name):
            shutil.rmtree(folder, ignore_errors=True)
