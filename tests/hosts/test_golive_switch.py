"""A live agent moves to another version without a gap: the version that is live answers until the new one has passed its checks.

The deployer is driven for real; Docker, nginx and the two apps are a small model (`World`): containers by service, each app's version
read from what its Compose service mounts, and nginx answering from the file it last LOADED (so a file written without a reload changes
nothing, as in life). A visitor asks a question at every point where something could be missing: before and after each Docker command,
and in the middle of one that replaces a container."""
import hashlib
import json
import os
import re

import pytest
import yaml

from agentogami.hosts import golive_deployer
from test_code_sandbox_doors import IMAGE as SANDBOX_IMAGE, sandbox_export
from test_golive_deployer import (CONTAINER, SPEC, SPEC2, WEB_AGENT, WID, WID2, Crash, Docker, Http, compose_of, deployer_of, enqueue,
                                  export_zip, state, web_config)

APP, APP_B = 'aklive-aaaaaaaaaaaa-app', 'aklive-aaaaaaaaaaaa-app-b'
GIB = 1 << 30
def container_of(rid):
    return CONTAINER[:12] + hashlib.sha256(rid.encode()).hexdigest()[:52]


SPEC3 = SPEC.model_copy(update={'version': 'v3', 'spec_hash': '3' * 64})


class World(Docker):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.projects, self.pages, self.visits, self.sick, self.watch = {}, {}, [], set(), False
        self.crash_at = None        # (verb, n): the process dies right after the n-th command with that verb took effect
        self.seen, self.plan, self.lasting, self.coming_up = {}, None, False, set()

    # -- what runs --

    def apps(self, wid=WID):
        """{service: the version folder its container runs} of the app containers that are up."""
        return {name: self.version(service) for name, service in self.projects.get(f'aklive-{wid}', {}).items()
                if re.search(r'-app(-b)?$', name)}

    @staticmethod
    def version(service):
        return next(v for v in service['volumes'] if v.endswith(':/client:ro')).split('/project:')[0].rsplit('/', 1)[1]

    def conf(self, project):
        mount = next(v for v in self.projects[project]['ui']['volumes'] if ':/etc/nginx/conf.d' in v)
        host = mount.split(':')[0]
        return open(host if host.endswith('.conf') else host + '/default.conf', encoding='utf-8').read()

    def answer(self, path='/widget/v1/config', wid=WID):
        """(status, the version that answered, or a page's text) as nginx answers with the file it last loaded."""
        project = f'aklive-{wid}'
        conf, services = self.pages.get(project), self.projects.get(project, {})
        if conf is None or 'ui' not in services:
            return 0, None
        if path == '/.serving':
            found = re.search(r'location = /\.serving \{[^}]*return 200 "([^"]+)"', conf)
            return (200, found[1]) if found else (404, None)
        name = re.search(r'proxy_pass http://([a-z0-9-]+):8000', conf)[1]
        if path.startswith('/.next/'):
            found = re.search(r'set \$following "http://([a-z0-9-]+):8000"', conf)
            if found is None:
                return 404, None
            name = found[1]
        service = services.get(name)
        if service is None or self.version(service) in self.sick:
            return 502, None
        return 200, self.version(service)

    def visit(self):
        if self.watch:
            self.visits.append(self.answer())

    # -- the Docker commands --

    def __call__(self, args, timeout=900):
        self.visit()
        result = self.act(list(args), timeout)
        self.visit()
        return result

    def act(self, args, timeout):
        if args[:1] != ['compose']:
            if args[:3] == ['inspect', '--format', '{{.State.Health.Status}}']:
                self.calls.append(args)
                return 0, 'unhealthy' if args[3] in {container_of(rid) for rid in self.sick} | self.starting() else 'healthy'
            return super().__call__(args, timeout)
        project, rest = args[2], args[5:]
        doc = yaml.safe_load(open(args[4], encoding='utf-8'))
        running, verb = self.projects.setdefault(project, {}), rest[0]
        for service in doc['services'].values():
            for name in service.get('env_file') or ():
                if name.endswith('web.env') and not os.path.exists(name):
                    self.calls.append(args)
                    return 14, f'env file {name} not found'      # Compose reads no command at all then
        code, text = super().__call__(args, timeout)
        if code == 0 and verb == 'up':
            code = self.up(project, doc, rest[1:])
        elif code == 0 and verb == 'down':
            self.projects.pop(project)
            self.pages.pop(project, None)
        elif code == 0 and verb == 'rm':
            for name in [arg for arg in rest[1:] if not arg.startswith('-')]:
                running.pop(name, None)
        elif code == 0 and verb == 'kill' and not self.lasting:
            running.pop(rest[-1], None)
        elif verb == 'ps':
            service = running.get(rest[-1])
            text = '' if service is None else container_of(self.version(service))
        elif verb == 'exec':
            self.pages[project] = self.conf(project)
        elif verb == 'run' and '--plan' in rest:
            code, text = (2, 'unknown option') if self.plan is None else (0, json.dumps({'pending': self.plan}))
        self.seen[verb] = self.seen.get(verb, 0) + 1
        if self.crash_at == (verb, self.seen[verb]):
            raise Crash(verb)
        return code, text

    def up(self, project, doc, rest):
        running, services = self.projects[project], doc['services']
        named = [arg for arg in rest if not arg.startswith('-')]
        wanted = list(named or services)
        if '--no-deps' not in rest:
            for name in wanted:
                wanted += [need for need in services[name].get('depends_on') or {} if need not in wanted]
        if '--remove-orphans' in rest:
            for name in [name for name in running if name not in services]:
                del running[name]
                self.visit()
        shape = lambda service: {key: value for key, value in service.items() if key != 'depends_on'}   # noqa: E731
        failed = False
        for name in sorted(wanted, key=lambda name: name == 'ui'):
            if name == 'migrate':
                continue
            if name in running and '--no-recreate' in rest:
                self.coming_up.discard(name)            # `--wait`: it is healthy when this returns
            elif name not in running or '--force-recreate' in rest or shape(running[name]) != shape(services[name]):
                if running.pop(name, None) is not None:
                    self.visit()        # Compose stops the old container before it starts its replacement
                running[name] = services[name]
                self.coming_up.discard(name)
                if name == 'ui':
                    self.pages[project] = self.conf(project)
            failed = failed or (name.endswith(('-app', '-app-b')) and self.version(services[name]) in self.sick)
        return 1 if failed else 0

    def starting(self):
        return {container_of(self.version(service)) for services in self.projects.values() for name, service in services.items()
                if name in self.coming_up}

    def reboot(self):
        """Every container that was up comes back (`restart: unless-stopped`), its app not healthy yet, and nginx reads its file again."""
        for project, services in self.projects.items():
            self.coming_up |= {name for name in services if name.endswith(('-app', '-app-b'))}
            if 'ui' in services:
                self.pages[project] = self.conf(project)


class WorldHttp(Http):
    """The served agent over the model: an app that is not reachable answers nothing. `wrong` names versions that fail their check."""

    def __init__(self, holder, world):
        super().__init__(holder)
        self.world, self.wrong = world, set()

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        port, path = re.fullmatch(r'http://127\.0\.0\.1:(\d+)(/.*)', url).groups()
        wid = next(p.parent.name for p in self.deployer[0].config.home.glob('ws_*/agent.json')
                   if json.loads(p.read_text()).get('port') == int(port))
        status, version = self.world.answer(path, wid)
        if status != 200 or path == '/.serving':
            return status, version
        if version in self.wrong and path.endswith('/api/healthz'):
            return 500, None
        return super().__call__(method, url.replace('/.next', ''), headers, body, timeout)


def deployer_in(tmp_path, world, *, memory=64 * GIB, now=None, **over):
    deployer = deployer_of(tmp_path, docker=world, **over)
    deployer.http = WorldHttp([deployer], world)
    deployer.memory_available = lambda: memory
    if now is not None:
        deployer.now = lambda: now[0]
    return deployer


def live(tmp_path, **kwargs):
    """An agent live on v1, with visitors asking from now on."""
    world = World()
    deployer = deployer_in(tmp_path, world, **kwargs)
    first = enqueue(deployer)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    world.watch = True
    return world, deployer, first


def served(world):
    """The versions the visitors were answered by, in order, without repeats; a refusal is its status."""
    shown = [version if status == 200 else status for status, version in world.visits]
    return [item for index, item in enumerate(shown) if index == 0 or shown[index - 1] != item]


def lines(deployer):
    said = []
    deployer.log = said.append
    return said


def test_no_question_is_refused_while_a_live_agent_moves_to_another_version(tmp_path):
    now = [1000.0]
    world, deployer, first = live(tmp_path, now=now)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert (state(deployer).status, state(deployer).serving) == ('live', SPEC2), state(deployer).reason
    assert served(world) == [first, second], 'the old version answers until the new one does'
    assert world.apps() == {APP: first, APP_B: second}, 'the old one is still finishing the answers it began'
    now[0] += golive_deployer.LINGER_S - 1
    deployer.tick()
    assert set(world.apps()) == {APP, APP_B}
    now[0] += 2
    deployer.tick(), deployer.tick()
    assert world.apps() == {APP_B: second}, 'exactly one app is left'
    # the way back uses the other name again
    enqueue(deployer, spec=SPEC, order=3, event='e3')
    deployer.tick()
    now[0] += golive_deployer.LINGER_S + 1
    deployer.tick(), deployer.tick()
    assert state(deployer).serving == SPEC and set(world.apps()) == {APP}
    assert all(status == 200 for status, _ in world.visits)


def test_an_old_app_that_keeps_answering_is_asked_to_stop_once_and_removed_when_its_time_is_over(tmp_path):
    now = [1000.0]
    world, deployer, first = live(tmp_path, now=now)
    enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    world.lasting = True          # it takes the stop signal and goes on finishing an answer
    now[0] += golive_deployer.LINGER_S + 1
    for _ in range(4):
        deployer.tick()
    kills = [call for call in world.calls if 'kill' in call]
    assert len(kills) == 1 and kills[0][-3:] == ['-s', 'SIGTERM', APP], 'told once, and the queue is not held meanwhile'
    assert set(world.apps()) == {APP, APP_B}
    now[0] += golive_deployer.STOP_GRACE_S + 1
    deployer.tick()
    assert set(world.apps()) == {APP_B}


def test_a_new_version_that_never_comes_up_leaves_the_old_one_untouched_and_says_why(tmp_path):
    world, deployer, first = live(tmp_path)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    world.sick.add(second)
    deployer.tick()
    failed = state(deployer)
    assert (failed.status, failed.revert, failed.serving, failed.serving_request_id) == ('failed', 'restored', SPEC, first)
    assert failed.reason == 'This version did not start.' and failed.answers
    assert served(world) == [first] and world.apps() == {APP: first}
    assert not any('knowledge' in call for call in world.calls[-6:]), 'its knowledge was never touched'


def test_a_new_version_that_fails_its_check_never_answers_a_visitor(tmp_path):
    world, deployer, first = live(tmp_path)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.http.wrong.add(second)
    deployer.tick()
    failed = state(deployer)
    assert (failed.status, failed.revert, failed.serving) == ('failed', 'restored', SPEC) and 'health check' in failed.reason
    assert served(world) == [first] and world.apps() == {APP: first}
    assert world.answer('/.next/api/healthz') == (404, None), 'the way in for the checks is closed again'


def test_a_chat_page_that_does_not_move_is_a_failed_switch_and_not_a_live_one(tmp_path, monkeypatch):
    world, deployer, first = live(tmp_path)
    monkeypatch.setattr(golive_deployer, 'MOVE_WAIT_S', 0)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.http = lambda method, url, **kw: ((200, first) if url.endswith('/.serving') else WorldHttp([deployer], world)(method, url, **kw))
    deployer.tick()
    assert (state(deployer).status, state(deployer).serving) == ('failed', SPEC) and 'did not move' in state(deployer).reason
    assert world.apps() == {APP: first} and world.answer() == (200, first)


@pytest.mark.parametrize('crash_at', [('up', 1), ('exec', 1), ('run', 1), ('exec', 2)])
def test_a_deployer_that_dies_in_the_middle_of_a_switch_finishes_it_and_one_app_is_left(tmp_path, crash_at):
    """A crash or a server restart at each step: both containers come back, and the record says which one serves."""
    now = [1000.0]
    world, deployer, first = live(tmp_path, now=now)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    world.seen, world.crash_at = {}, crash_at
    with pytest.raises(Crash):
        deployer.tick()
    assert set(world.apps()) == {APP, APP_B}
    world.crash_at = None
    world.reboot()
    again = deployer_in(tmp_path, world, now=now)
    again.tick()
    assert (state(again).status, state(again).serving_request_id) == ('live', second), state(again).reason
    assert not any('--remove-orphans' in call for call in world.calls if 'up' in call and str(deployer.config.home) in call[4]
                   and call[4].split('/')[-2] == second), 'the old version was waited for, not replaced'
    now[0] += golive_deployer.LINGER_S + 1
    again.tick(), again.tick()
    assert world.apps() == {APP_B: second} and all(status == 200 for status, _ in world.visits)


def test_after_a_restart_the_old_app_is_retired_and_never_the_one_that_serves(tmp_path):
    now = [1000.0]
    world, deployer, first = live(tmp_path, now=now)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    world.reboot()                # both came back
    again = deployer_in(tmp_path, world, now=now)
    now[0] += golive_deployer.LINGER_S + 1
    again.tick(), again.tick()
    assert world.apps() == {APP_B: second} and world.answer() == (200, second)


def test_a_switch_that_was_given_up_after_a_restart_leaves_only_the_version_that_serves(tmp_path):
    """The request that began the switch is gone (the person withdrew it): the second app is still not left running."""
    world, deployer, first = live(tmp_path)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    world.seen, world.crash_at = {}, ('run', 1)
    with pytest.raises(Crash):
        deployer.tick()
    world.crash_at = None
    for suffix in ('.json', '.zip'):
        (deployer.requests / f'{second}{suffix}').unlink()
    again = deployer_in(tmp_path, world)
    again.tick()
    assert world.apps() == {APP: first} and world.answer() == (200, first)
    assert 'switch' not in again._agent(WID)


def test_a_stop_during_or_after_a_switch_takes_both_apps_down_at_once(tmp_path):
    world, deployer, first = live(tmp_path)
    enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert len(world.apps()) == 2
    world.watch = False
    enqueue(deployer, kind='stop', spec=SPEC2, order=3, event='s1')
    deployer.tick()
    assert state(deployer).status == 'stopped' and world.projects.get(f'aklive-{WID}', {}) == {}
    assert not {'switch', 'retiring'} & set(deployer._agent(WID))
    enqueue(deployer, spec=SPEC2, order=4, event='e4')
    deployer.tick()
    assert state(deployer).status == 'live' and len(world.apps()) == 1


# -- when two versions may not run side by side: the way it was, with its gap, and one app at the end --


def assert_replaced(world, deployer, first, second):
    assert state(deployer).status == 'live' and state(deployer).serving_request_id == second, state(deployer).reason
    assert set(world.apps().values()) == {second} and len(world.apps()) == 1
    assert 502 in served(world), 'the old one was stopped before the new one answered'


LIMITS = {'app': {'memory': '256m'}, 'db': {'memory': '256m'}, 'ui': {'memory': '64m'}}
MIB = 1 << 20


@pytest.mark.parametrize('free, beside', [
    (None, False),                      # it cannot be read
    ((256 + 256 + 300) * MIB - 1, False),   # the app, its knowledge load, and the spare
    ((256 + 256 + 300) * MIB, True)])
def test_two_versions_run_side_by_side_only_where_the_server_has_the_memory(tmp_path, free, beside):
    world, deployer, first = live(tmp_path, memory=free, limits=LIMITS)
    said = lines(deployer)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    if beside:
        assert served(world) == [first, second]
    else:
        assert_replaced(world, deployer, first, second)
        assert any('memory' in line and 'does not answer while' in line for line in said), said


@pytest.mark.parametrize('beside', [True, False])
def test_the_state_says_whether_the_live_version_answers_while_a_new_one_starts(tmp_path, monkeypatch, beside):
    """Side by side the old one goes on answering; when the new one has to take its place first, nobody may be told that it does."""
    world, deployer, first = live(tmp_path, memory=(4096 if beside else 1) * MIB, limits=LIMITS)
    said, write = [], deployer._write_state
    monkeypatch.setattr(deployer, '_write_state', lambda payload: (write(payload), said.append(state(deployer))))
    enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    checking = [found for found in said if found.status == 'starting' and found.step == 'checking']
    assert checking and all((found.serving, found.replacing, found.answers) == (SPEC, not beside, beside) for found in checking)
    assert all(found.serving_provider == checking[0].serving_provider is not None for found in checking), 'the public page knows its model'
    assert state(deployer).status == 'live' and not state(deployer).replacing


def test_an_app_without_a_limit_is_counted_as_one_gib(tmp_path):
    world, deployer, first = live(tmp_path, memory=2 * GIB)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert_replaced(world, deployer, first, second)


def test_the_code_sandbox_of_the_new_version_is_its_own_and_counts(tmp_path):
    def serve(where, memory):
        where.mkdir()
        world = World()
        deployer = deployer_in(where, world, memory=memory, sandbox_image=SANDBOX_IMAGE, limits=LIMITS)
        rids = []
        for order, spec in ((1, SPEC), (2, SPEC2)):
            rids.append(enqueue(deployer, spec=spec, order=order, event=f'e{order}', audience='internal', data=sandbox_export(spec_ref=spec)))
            deployer.tick()
            assert state(deployer).status == 'live', state(deployer).reason
        return world, compose_of(deployer, rids[1])
    enough = (256 + 1024 + 300) * MIB          # this agent has no knowledge to load
    world, compose = serve(tmp_path / 'a', enough)
    app = compose['services'][APP_B]
    assert set(world.apps()) == {APP, APP_B} and {'sandbox', 'sandbox-b'} <= set(world.projects[f'aklive-{WID}'])
    assert 'sandbox-b' in app['depends_on'] and any(v.startswith('sandbox-socket-b:') for v in app['volumes'])
    world, compose = serve(tmp_path / 'b', enough - 1)
    assert len(world.apps()) == 1 and 'sandbox-b' not in compose['services']


@pytest.mark.parametrize('plan, beside', [
    (None, False),                          # the new image cannot say
    (['expand', 'contract'], False), (['expand', None], False), ('expand', False),
    ([], True), (['expand', 'expand'], True)])
def test_a_database_change_not_marked_safe_for_the_old_code_never_runs_beside_it(tmp_path, plan, beside):
    world, deployer, first = live(tmp_path)
    world.digest = world.running = 'sha256:' + 'c' * 64       # the server has a new image; the old app still runs the earlier one
    before = 'sha256:' + '9' * 64
    act = world.act
    world.act = lambda args, timeout: ((0, before) if args[:3] == ['inspect', '--format', '{{.Image}}']
                                       and args[3] == container_of(first) else act(args, timeout))
    world.plan = plan
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    migrate = compose_of(deployer, second)['services']['migrate']['command'][-1]
    if beside:
        assert state(deployer).status == 'live' and served(world) == [first, second], state(deployer).reason
        assert '--contract' not in migrate, 'the contract step locks the tables the old version is writing'
    else:
        assert_replaced(world, deployer, first, second)
        assert '--contract' in migrate


def test_a_changed_database_container_is_never_recreated_under_the_version_that_serves(tmp_path):
    world, deployer, first = live(tmp_path, limits=LIMITS)
    again = deployer_in(tmp_path, world, limits={**LIMITS, 'db': {'memory': '512m'}})
    second = enqueue(again, spec=SPEC2, order=2, event='e2')
    again.tick()
    assert_replaced(world, again, first, second)


def test_a_second_agents_switch_waits_until_the_first_ones_old_app_is_gone(tmp_path):
    """Two apps of one agent at a time on the whole server, never two agents with two each."""
    world, deployer, first = live(tmp_path)
    enqueue(deployer, wid=WID2, event='f1')
    deployer.tick()
    enqueue(deployer, spec=SPEC2, order=2, event='e2')
    enqueue(deployer, wid=WID2, spec=SPEC2, order=2, event='f2')
    most, act = [], world.act

    def counting(args, timeout):
        result = act(args, timeout)
        most.append(sum(len(world.apps(wid)) == 2 for wid in (WID, WID2)))
        return result
    world.act = counting
    deployer.tick()
    assert state(deployer).serving == SPEC2 and state(deployer, WID2).serving == SPEC2
    assert max(most) == 1


def test_a_new_version_without_web_search_does_not_take_the_key_file_from_the_old_one_while_it_is_up(tmp_path):
    now = [1000.0]
    world = World()
    deployer = deployer_in(tmp_path, world, now=now, **web_config(tmp_path))
    first = enqueue(deployer, data=export_zip(capabilities=WEB_AGENT))
    deployer.tick()
    world.watch, key = True, deployer.config.home / WID / 'web.env'
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert state(deployer).status == 'live' and served(world) == [first, second], state(deployer).reason
    assert str(key) not in compose_of(deployer, second)['services'][APP_B]['env_file'] and key.exists()
    now[0] += golive_deployer.LINGER_S + 1
    deployer.tick(), deployer.tick()
    assert world.apps() == {APP_B: second} and not key.exists(), 'the key goes with the last app that had it'


# -- agents served before this deployer --


def old_layout(deployer, world, rid):
    """Turn a served version into what the earlier deployer wrote: its chat page mounts the version's own files, and its app has no word
    about other versions."""
    version = deployer.config.home / WID / 'versions' / rid
    doc = yaml.safe_load((version / 'compose.yaml').read_text())
    doc['services']['ui']['volumes'] = [f'{version}/ui:/usr/share/nginx/html:ro', f'{version}/nginx.conf:/etc/nginx/conf.d/default.conf:ro']
    doc['services'][APP]['environment'].pop('AGENTOGAMI_OTHER_VERSION_WAIT_S', None)
    (version / 'compose.yaml').write_text(yaml.safe_dump(doc, sort_keys=False))
    project = f'aklive-{WID}'
    world.projects[project] = {name: service for name, service in doc['services'].items() if name != 'migrate'}
    world.pages[project] = world.conf(project)


def test_an_agent_served_by_the_earlier_deployer_moves_with_only_its_chat_page_replaced_once(tmp_path):
    now = [1000.0]
    world, deployer, first = live(tmp_path, now=now)
    old_layout(deployer, world, first)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    assert served(world) == [first, 0, first, second], 'the chat page container is replaced once, with the old version behind it again'
    [replaced] = [call for call in world.calls if 'up' in call and call[-1] == 'ui']
    assert '--timeout=1' in replaced, 'an answer it is streaming does not hold up everyone else for Docker\'s ten seconds'
    # an app that does not know to leave other versions' questions alone is not kept beside the new one
    deployer.tick(), deployer.tick()
    assert world.apps() == {APP_B: second}
    world.visits.clear()
    enqueue(deployer, spec=SPEC3, order=3, event='e3')
    deployer.tick()
    assert all(status == 200 for status, _ in world.visits), 'the next switch has no gap at all'


def test_a_failed_first_switch_of_such_an_agent_keeps_it_serving(tmp_path):
    world, deployer, first = live(tmp_path)
    old_layout(deployer, world, first)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.http.wrong.add(second)
    deployer.tick()
    assert (state(deployer).status, state(deployer).serving) == ('failed', SPEC)
    assert world.apps() == {APP: first} and world.answer() == (200, first)
    # its own file says what runs now, so an earlier or a later deployer finds it as it is
    doc = compose_of(deployer, first)
    assert {k: v for k, v in doc['services']['ui'].items() if k != 'depends_on'} == \
        {k: v for k, v in world.projects[f'aklive-{WID}']['ui'].items() if k != 'depends_on'}
    assert list(doc['services']['ui']['depends_on']) == [APP]


def test_the_file_of_a_version_under_the_second_name_is_whole_so_any_deployer_can_stop_or_start_it(tmp_path):
    """The rollback case: the earlier deployer takes an agent down, or replaces it, from the serving version's file and the project alone
    (`down --remove-orphans`, `up --remove-orphans` with the first name)."""
    world, deployer, first = live(tmp_path)
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    services = compose_of(deployer, second)['services']
    assert set(services) == {APP_B, 'postgres', 'migrate', 'ui'}
    assert set(services['ui']['depends_on']) == {APP_B} and services[APP_B]['depends_on']['migrate']
    # the whole file, started on an empty server, serves by itself
    world.watch = False
    world.projects.clear(), world.pages.clear()
    path = deployer.config.home / WID / 'versions' / second / 'compose.yaml'
    assert world(['compose', '-p', f'aklive-{WID}', '-f', str(path), 'up', '-d', '--wait', '--remove-orphans'])[0] == 0
    assert world.answer() == (200, second)


def test_every_app_leaves_another_versions_questions_alone_at_first(tmp_path):
    _, deployer, first = live(tmp_path)
    environment = compose_of(deployer, first)['services'][APP]['environment']
    assert environment['AGENTOGAMI_OTHER_VERSION_WAIT_S'] == str(golive_deployer.OTHER_VERSION_WAIT_S)
    from agentogami.hosts.settings import HostSettings, SettingsError, other_version_wait_from_env
    assert other_version_wait_from_env(environment) == golive_deployer.OTHER_VERSION_WAIT_S
    assert other_version_wait_from_env({}) == 0, 'only a served agent: Studio runs many agents'
    with pytest.raises(SettingsError):    # A bad value stops the host at its start
        HostSettings.from_env({'AGENTOGAMI_CLIENT_ID': 'c', 'AGENTOGAMI_OTHER_VERSION_WAIT_S': '-1'})


def test_the_chat_pages_nginx_has_a_fixed_number_of_workers_so_a_reload_fits_its_memory(tmp_path):
    """Found with real containers: one worker per CPU, twice over during a reload, was above the container's 64 MiB, and the kernel ended it."""
    _, deployer, first = live(tmp_path, limits=LIMITS)
    command = compose_of(deployer, first)['services']['ui']['command']
    assert 'worker_processes 2;' in command[-1] and "exec nginx -c /tmp/nginx.conf -g 'daemon off;'" in command[-1]


# -- agents an earlier deployer served: it kept no provider in their record, so no state named the model of the version that answers --


def as_earlier(tmp_path, world, label='openrouter', ingress_network=None, **state_too):
    """The agent as an earlier deployer left it (no provider in its record, none in a state that is not live), and this deployer's start."""
    found = tmp_path / 'home' / WID / 'agent.json'
    found.write_text(json.dumps({key: value for key, value in json.loads(found.read_text()).items() if key != 'provider'}))
    path = tmp_path / 'spool' / 'state' / f'{WID}.json'
    raw = {key: value for key, value in json.loads(path.read_text()).items() if key != 'serving_provider'} | state_too
    path.write_text(json.dumps(raw))
    return deployer_in(tmp_path, world, provider_label=label, ingress_network=ingress_network), raw, path


@pytest.mark.parametrize('sick', [False, True])
def test_a_new_version_of_an_agent_an_earlier_deployer_served_names_the_model_that_answers(tmp_path, monkeypatch, sick):
    world, _, first = live(tmp_path, provider_label='openrouter')
    # the operator has renamed the label since: what the live version's own receipt says counts, not the label of today
    deployer, _, _ = as_earlier(tmp_path, world, label='renamed')
    said, write = [], deployer._write_state
    monkeypatch.setattr(deployer, '_write_state', lambda payload: (write(payload), said.append(state(deployer))))
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    if sick:
        world.sick.add(second)
    deployer.tick()
    assert said[-1].status == ('failed' if sick else 'live'), said[-1].reason
    waiting = [found for found in said if found.status != 'live']
    assert {found.status for found in waiting} == ({'starting', 'failed'} if sick else {'starting'})
    assert {found.serving_provider for found in waiting} == {'openrouter'}


def failed_second(tmp_path):
    world, deployer, first = live(tmp_path, provider_label='openrouter')
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    world.sick.add(second)
    deployer.tick()
    assert (state(deployer).status, state(deployer).serving) == ('failed', SPEC)
    return world


def test_a_failed_state_of_an_earlier_deployer_names_the_model_that_answers_once_this_one_starts(tmp_path):
    deployer, raw, path = as_earlier(tmp_path, failed_second(tmp_path))
    deployer.tick()
    assert json.loads(path.read_text()) == raw | {'serving_provider': 'openrouter'}, 'nothing else changed, its time included'
    assert deployer._agent(WID)['provider'] == 'openrouter', 'the next state names it too'


@pytest.mark.parametrize('case', ['live', 'stop', 'another version', 'not a state'])
def test_the_pass_at_the_start_leaves_every_other_state_as_it_is(tmp_path, case):
    if case == 'live':
        world, *_ = live(tmp_path, provider_label='openrouter')
        deployer, raw, path = as_earlier(tmp_path, world)
    else:
        change = {'stop': {'kind': 'stop'}, 'another version': {'serving': SPEC2.model_dump(mode='json')}, 'not a state': {'status': 'odd'}}
        deployer, raw, path = as_earlier(tmp_path, failed_second(tmp_path), **change[case])
    before, said = path.read_bytes(), lines(deployer)
    deployer.tick()
    assert path.read_bytes() == before
    told = [line for line in said if 'model' in line]
    assert len(told) == (case == 'not a state') and all(WID in line for line in told), said
    deployer.tick()
    assert [line for line in said if 'model' in line] == told, 'once per start'


@pytest.mark.parametrize('damage', ['the folder is gone', 'the record cannot be read', 'the record is not an object'])
def test_the_pass_at_the_start_goes_on_past_an_agent_whose_files_are_gone(tmp_path, damage):
    deployer, raw, path = as_earlier(tmp_path, failed_second(tmp_path))
    dead = 'ws_000000000000'       # read first
    old = path.with_name(f'{dead}.json')
    old.write_text(json.dumps(raw | {'workspace_id': dead}))
    if damage != 'the folder is gone':
        (tmp_path / 'home' / dead).mkdir()
        (tmp_path / 'home' / dead / 'agent.json').write_text('{"serving": ' if damage == 'the record cannot be read' else '[]')
    before, said = old.read_bytes(), lines(deployer)
    deployer.tick()
    assert json.loads(path.read_text())['serving_provider'] == 'openrouter', 'the next agent has its turn'
    assert old.read_bytes() == before and len([line for line in said if dead in line]) == 1, said


# every key the first deployer's Go live wrote; `provider`, `uploads`, `switch` and `retiring` came later
FIRST_RECORD = {'account', 'allowed_origins', 'audience', 'gateway_sha256', 'last_order', 'last_request', 'mcp', 'port', 'public_key', 'serving',
                'serving_request_id', 'starters', 'subnet', 'team', 'upstream'}


def test_the_first_switch_of_an_agent_the_first_deployer_put_live_goes_through_and_turns_nothing_on(tmp_path, monkeypatch):
    world, _, first = live(tmp_path, provider_label='openrouter')
    deployer, _, _ = as_earlier(tmp_path, world)
    record = tmp_path / 'home' / WID / 'agent.json'
    old = {key: value for key, value in json.loads(record.read_text()).items() if key in FIRST_RECORD}
    assert set(old) == FIRST_RECORD
    record.write_text(json.dumps(old))
    said, write = [], deployer._write_state
    monkeypatch.setattr(deployer, '_write_state', lambda payload: (write(payload), said.append(state(deployer))))
    second = enqueue(deployer, spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert said[-1].status == 'live' and served(world) == [first, second], said[-1].reason
    assert {(found.serving_provider, found.uploads) for found in said} == {('openrouter', 'off')}
    after = json.loads(record.read_text())
    assert after['provider'] == 'openrouter' and after.get('uploads', 'off') == 'off'
    delivery = tmp_path / 'home' / WID / 'versions' / second / 'project' / 'deploy' / 'dev.delivery.yaml'
    assert 'uploads' not in yaml.safe_load(delivery.read_text())['widget'], 'the page takes no files'
