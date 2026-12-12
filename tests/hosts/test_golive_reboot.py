"""A live agent comes back by itself after the server restarts, and a stopped one does not.

Docker brings a container back when the daemon starts if its restart policy says so. A served agent's long-running services
(the app, its database, the chat page and, for an internal agent, the code sandbox sidecar) carry `unless-stopped`
(`package.py:_hardened`, `sandbox_service.py:add_sidecar`), so a reboot brings back exactly the containers that were up. The
one-shot steps (the migrate service, the knowledge load) never restart. A Stop is `compose down`, which removes the containers,
so a reboot finds nothing of a stopped agent to start: the deployer's state and Docker agree without any start-up step. Removing
any of these keys would leave a live agent down after a reboot (or bring a stopped one back), which is what these tests pin.
"""
from test_golive_deployer import Docker, compose_of, deployer_of, enqueue, state  # noqa: F401
from test_code_sandbox_doors import serve as serve_internal

APP = 'aklive-aaaaaaaaaaaa-app'


def test_a_served_agents_long_running_services_restart_with_the_server_and_its_one_shot_steps_never_do(tmp_path):
    docker = Docker()
    deployer = deployer_of(tmp_path, docker=docker)
    rid = enqueue(deployer)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    services = compose_of(deployer, rid)['services']
    assert {name: svc.get('restart') for name, svc in services.items()} == {
        APP: 'unless-stopped', 'postgres': 'unless-stopped', 'ui': 'unless-stopped', 'migrate': 'no'}
    knowledge = next(call for call in docker.calls if 'knowledge' in call)
    assert knowledge[knowledge.index('run'):][:2] == ['run', '--rm'], 'the knowledge load is a one-off container, removed after it ran'


def test_an_internal_agents_code_sandbox_sidecar_restarts_with_it(tmp_path):
    deployer, rid = serve_internal(tmp_path)
    assert state(deployer).status == 'live', state(deployer).reason
    services = compose_of(deployer, rid)['services']
    assert services['sandbox']['restart'] == services[APP]['restart'] == 'unless-stopped'
    assert services['migrate']['restart'] == 'no'


def test_a_stopped_agent_leaves_no_container_a_reboot_could_start(tmp_path):
    docker = Docker()
    deployer = deployer_of(tmp_path, docker=docker)
    first = enqueue(deployer)
    deployer.tick()
    enqueue(deployer, kind='stop', order=2, event='s1')
    deployer.tick()
    assert state(deployer).status == 'stopped'
    verbs = [call[5] for call in docker.calls if call[:1] == ['compose'] and call[call.index('-f') + 1].endswith(f'/{first}/compose.yaml')]
    assert verbs[-1] == 'down', 'a Stop removes the containers (`down`), so no restart policy can bring them back'
    assert 'stop' not in verbs and 'pause' not in verbs, 'a stopped-but-kept container is one a later edit could restart'
