"""Steps 2 to 7 of a rung (05.39): check, test, export, package, boot with Compose, one smoke chat through the API.

Everything runs on the EXPORTED project (05.44), as an operator would: the project is configured the way a delivery needs
(a principal budget and the delivery file, nothing else), `agentogami check --json` and `agentogami test` run in it, it is
packaged (05.52) and booted by `agentogami package --up`'s own code under this run's own Compose project name, on
127.0.0.1 ports only, and one chat goes through the OpenAI-compatible API (05.53).

What the ladder substitutes, and nothing else: the stand-in model gateway of `agentogami package --up` answers from the
rung's rules (`ladder_gateway`) instead of with its one fixed sentence, and the smoke question is the rung's. The
substitution is a module attribute and a Compose override file; no product file is edited.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

import ladder_gateway
from rungs import Rung

REPO = Path(__file__).resolve().parents[2]
SECRET_VALUES = {'AGENTOGAMI_SECRET_POSTGRES_DSN': 'postgresql+psycopg://ladder:ladder@127.0.0.1:5432/ladder_unused',
                 'AGENTOGAMI_SECRET_ANTHROPIC_API_KEY': 'sk-ladder-not-a-key'}


def cli(project: Path, *args: str, env: dict | None = None, timeout: float = 900) -> subprocess.CompletedProcess:
    """`agentogami <args>` as a subprocess in the project's own folder (the CLI reads the working directory)."""
    code = 'import sys; from agentogami.hosts.cli import main; sys.exit(main(sys.argv[1:]))'
    merged = {**os.environ, **SECRET_VALUES, **(env or {})}
    return subprocess.run([sys.executable, '-c', code, *args], cwd=project, env=merged, capture_output=True, text=True,
                          timeout=timeout, check=False)


# ---- the operator's part: what a delivery needs that a design cannot know ----------------------------------------------


def configure_like_an_operator(project: Path) -> None:
    """A principal budget in each deploy file (check warns without it, 05.33) and the delivery file that switches the
    OpenAI-compatible API on (05.53). Values only the operator owns; nothing about the agent changes."""
    for env in ('dev', 'prod'):
        path = project / 'deploy' / f'{env}.yaml'
        deploy = yaml.safe_load(path.read_text(encoding='utf-8'))
        deploy['budget'] = {'principal_day': {'amount': 5_000_000, 'currency': 'USD'}}
        path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
        (project / 'deploy' / f'{env}.delivery.yaml').write_text('docs: true\nopenai: true\n', encoding='utf-8')
        shop = project / 'deploy' / f'{env}.woocommerce.yaml'
        if shop.is_file():
            # D5/D7: the export carries the shop's address and its two credential names; the account and user that own the
            # credentials are the delivered deployment's own identity: the stack's smoke identity (package._smoke_files).
            record = yaml.safe_load(shop.read_text(encoding='utf-8'))
            name = yaml.safe_load((project / 'agent.yaml').read_text(encoding='utf-8'))['name']
            shop.write_text(yaml.safe_dump({**record, 'account': name, 'user': 'smoke'}, sort_keys=False), encoding='utf-8')


# ---- 2. check --json, 3. agentogami test ---------------------------------------------------------------------------------


def check_json(project: Path, env: str = 'dev') -> tuple[bool, str]:
    """`agentogami check --json` must exit 0, report ok, and carry no refusal, problem, warning or unresolved secret."""
    done = cli(project, 'check', '--json', '--env', env, timeout=300)
    try:
        report = json.loads(done.stdout)
    except ValueError:
        return False, f'check printed no JSON (exit {done.returncode}): {(done.stderr or done.stdout)[-300:]}'
    problems = [*report['validation'].get('refusals', []), *report['client']['problems'], *report['file_refusals'],
                *report['validation'].get('warnings', []), *[s for s in report['secrets'] if s['status'] != 'resolved']]
    if done.returncode != 0 or report['ok'] is not True or problems:
        return False, f'check exit {done.returncode}, ok={report["ok"]}: {json.dumps(problems)[:600]}'
    return True, f'check clean: profile {report["validation"]["profile"]}, {len(report["secrets"])} secret reference(s) resolve'


def agentogami_test(project: Path, env: str = 'dev') -> tuple[bool, str, tuple[str, ...]]:
    """`agentogami test` on the project's own composition, on the test database (AGENTOGAMI_TEST_DATABASE_URL).

    Returns `(ok, detail, causes)`: on a failure the causes are the distinct one-line reasons pytest printed,
    each prefixed by the test it came from (pytest's short summary, which COLUMNS keeps from truncating)."""
    done = cli(project, 'test', '--env', env, timeout=1500, env={'COLUMNS': '500'})
    ok, detail, causes = read_test_output(done.returncode, done.stdout + done.stderr)
    return ok, detail, causes


def read_test_output(returncode: int, output: str) -> tuple[bool, str, tuple[str, ...]]:
    """What `agentogami test` printed, as (ok, one line, the distinct causes of a failure)."""
    tail = [line for line in output.splitlines() if re.search(r'\b(passed|failed|error)', line) and line.startswith('=')]
    summary = tail[-1].strip('= ') if tail else output[-200:]
    if returncode == 0:
        return True, f'agentogami test green: {summary}', ()
    causes = tuple(sorted({f"{m.group(1).split('[')[0]}: {m.group(2)[:200]}" for m in
                           re.finditer(r'^(?:FAILED|ERROR) (\S+) - (.+)$', output, re.M)})) or (summary,)
    return False, f'agentogami test exit {returncode}: {summary}; causes {list(causes)}', causes


# ---- the packaged stack ----------------------------------------------------------------------------------------------


def build_wheel(folder: Path) -> Path:
    """The release wheel of THIS checkout, built from a clean copy (a stale `build/` folder never leaks into it)."""
    source = folder / 'wheel-source'
    shutil.rmtree(source, ignore_errors=True)
    source.mkdir(parents=True)
    shutil.copytree(REPO / 'agentogami', source / 'agentogami', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for name in ('pyproject.toml', 'README.md', 'THIRD_PARTY_NOTICES.md'):
        shutil.copyfile(REPO / name, source / name)
    out = folder / 'wheels'
    done = subprocess.run([sys.executable, '-m', 'pip', 'wheel', '.', '--no-deps', '--no-build-isolation', '--no-index',
                           '--quiet', '--wheel-dir', str(out)], cwd=source, capture_output=True, text=True, timeout=600,
                          env={**os.environ, 'PIP_DISABLE_PIP_VERSION_CHECK': '1'})
    wheels = sorted(out.glob('agentogami-*.whl'))
    assert done.returncode == 0 and len(wheels) == 1, done.stdout + done.stderr
    return wheels[0]


def build_ui() -> Path:
    """The built chat page (`npm run build` in ui/, from the lockfile's node_modules)."""
    ui = REPO / 'ui'
    if not (ui / 'node_modules').is_dir():
        subprocess.run(['npm', 'ci'], cwd=ui, check=True, capture_output=True, timeout=900)
    done = subprocess.run(['npm', 'run', 'build'], cwd=ui, capture_output=True, text=True, timeout=900)
    assert done.returncode == 0, done.stdout[-600:] + done.stderr[-600:]
    return ui / 'dist'


def free_port() -> int:
    import socket
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Stack:
    """One rung's Compose project. `agentogami package --up` is called with this run's own project name, a free
    127.0.0.1 port and a docker wrapper that adds the ladder's override file to every `docker compose` call."""

    def __init__(self, rung: Rung, work: Path, rules: dict | None = None):
        self.rung, self.work = rung, work
        self.name = f'agentogami-ladder-r{rung.number}-{secrets.token_hex(3)}'
        self.port = free_port()
        self.calls: list[list[str]] = []
        work.mkdir(parents=True, exist_ok=True)
        self.rules_file = work / 'rules.json'
        self.rules_file.write_text(json.dumps(rules or rung.model_rules), encoding='utf-8')
        self.override = work / 'ladder.compose.yaml'
        self.override.write_text(yaml.safe_dump({'services': {'fake-gateway': {'volumes': [
            f'{self.rules_file}:/smoke/rules.json:ro']}}}), encoding='utf-8')

    def docker(self, args, *, timeout=900):
        from agentogami.hosts.package import run_docker
        args = list(args)
        if args[:1] == ['compose'] and '-f' in args:
            last = len(args) - 1 - args[::-1].index('-f')
            args[last + 2:last + 2] = ['-f', str(self.override)]
        self.calls.append(args)
        return run_docker(args, timeout=timeout)

    def leftovers(self) -> str:
        from agentogami.hosts.package import run_docker
        return run_docker(['ps', '-a', '--filter', f'label=com.docker.compose.project={self.name}', '--format', '{{.Names}}'])[1]

    def teardown(self) -> None:
        from agentogami.hosts.package import run_docker
        run_docker(['compose', '-p', self.name, 'down', '-v', '--remove-orphans'], timeout=300)


def package_and_boot(project: Path, wheel: Path, ui_dist: Path, stack: Stack, smoke, monkeypatch):
    """Step 5 (package) and step 6 (boot). Returns `(packaged, up_result)`; `up_result` is None when packaging failed.

    `smoke` is run by `up` once the stack is healthy; its verdict is the boot's last word, and the smoke step reads the
    receipt of what it saw."""
    from agentogami.hosts import package as package_module
    monkeypatch.setattr(package_module, '_FAKE_GATEWAY', Path(ladder_gateway.__file__).read_text(encoding='utf-8'))
    packaged = package_module.package(project, stack.work / 'package', wheel=wheel, ui_dist=ui_dist, env='prod')
    result = package_module.up(packaged.out, docker=stack.docker, smoke=smoke, project_name=stack.name, ui_port=stack.port)
    return packaged, result


# ---- knowledge: the operator loads what the export carried ---------------------------------------------------------------

# 05.44 exports the owner's knowledge as texts (`knowledge/<index>/chunks.jsonl`, no vector, no key) and its report says to
# re-embed them through the project's own embedding route. The product ships the command for that (`agentogami knowledge load`,
# ), the operator's one step: it runs inside the booted app container, through the deployment's own embedding provider
# (the stand-in gateway here), and stores the index with the product's KnowledgeStore.


def load_knowledge(stack: 'Stack') -> tuple[bool, str]:
    """Run the operator's `agentogami knowledge load` inside the booted app container."""
    from agentogami.hosts.package import run_docker
    code, container = run_docker(['compose', '-p', stack.name, 'ps', '-q', 'app'])
    container = container.strip()
    if code != 0 or not container:
        return False, 'the app container was not found'
    done = subprocess.run(['docker', 'exec', container, 'agentogami', 'knowledge', 'load', '--env', 'prod'],
                          capture_output=True, text=True, timeout=300)
    last = (done.stdout.strip().splitlines() or [''])[-1]
    return done.returncode == 0 and 'embedded' in last, (last or done.stderr[-300:])


# ---- 7. the smoke chat through the API (05.53) -----------------------------------------------------------------------------


def _call(url: str, token: str | None, body: dict | None = None, timeout: float = 120):
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json',
                                              **({'Authorization': f'Bearer {token}'} if token else {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            raw = reply.read()
            return reply.status, (json.loads(raw) if raw[:1] in (b'{', b'[') else raw.decode('utf-8', 'replace'))
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode('utf-8', 'replace')[:300]
    except OSError as error:
        return 0, type(error).__name__


def _complete(url: str, token: str, body: dict, timeout: float = 120):
    """POST and return (status, parsed body, response headers)."""
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return reply.status, json.loads(reply.read()), {k.lower(): v for k, v in reply.headers.items()}
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode('utf-8', 'replace')[:300], {}


def run_events(base: str, token: str, run_id: str) -> str:
    """The run's event stream (it ends with the finished run): the text of every event, for the citation check."""
    request = urllib.request.Request(f'{base}/api/runs/{run_id}/events', headers={'Authorization': f'Bearer {token}'})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return reply.read().decode('utf-8', 'replace')


def same_answer(got: str, expected: str) -> bool:
    return got.strip() == expected.strip()


def make_smoke(rung: Rung, seen: dict, before=None):
    """The smoke callable `up` runs once the stack is healthy: the chat page loads, `/v1/models` names the agent, and one
    chat through `/v1/chat/completions` answers EXACTLY the rung's expected answer. The verdict and what was seen are kept
    in `seen` for the report. A knowledge rung also needs the answer's run to carry a `citation.emitted` event. `before` is
    the operator's step that must come first (loading the knowledge)."""
    def smoke(base: str, token: str) -> tuple[bool, str]:
        try:
            return ask(base, token)
        except Exception as error:      # a reply that is not what the API promises is a failed smoke, with its reason
            return False, f'the smoke chat could not be read: {type(error).__name__}: {str(error)[:200]}'

    def ask(base: str, token: str) -> tuple[bool, str]:
        status, page = _call(base + '/', None)
        if status != 200:
            return False, f'the chat page did not load (HTTP {status})'
        status, models = _call(base + '/v1/models', token)
        if status != 200 or not models['data']:
            return False, f'/v1/models answered HTTP {status}: {models}'
        if before is not None:
            ok, detail = before()
            seen['before'] = detail
            if not ok:
                return False, f'the operator step before the smoke failed: {detail}'
        status, completion, headers = _complete(base + '/v1/chat/completions', token, {
            'model': models['data'][0]['id'], 'user': 'ladder-smoke',
            'messages': [{'role': 'user', 'content': rung.smoke_question}]})
        if status != 200:
            return False, f'/v1/chat/completions answered HTTP {status}: {completion}'
        answer = completion['choices'][0]['message']['content']
        seen.update(question=rung.smoke_question, answer=answer, expected=rung.smoke_answer, agent=models['data'][0]['id'])
        if not same_answer(answer, rung.smoke_answer):
            return False, f'the smoke chat answered {answer!r}, expected {rung.smoke_answer!r}'
        if rung.pages:
            events = run_events(base, token, headers['x-agentogami-run-id'])
            # a document that is always in the agent's prompt is an event too (`in_view`), and no proof of a search
            seen['citations'] = sum('citation.emitted' in event and '"in_view"' not in event for event in events.split('\n\n'))
            if not seen['citations']:
                return False, f'the answer {answer!r} is right but its run carries no citation.emitted event of a search'
        return True, f'smoke chat answered {answer!r} through /v1/chat/completions'
    return smoke
