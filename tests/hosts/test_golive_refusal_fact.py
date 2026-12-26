"""The Brain is told why Go live was refused, as the card beside the chat says it.

After a refusal the Brain could only say "the platform does not show why" while Go live's card showed the reason: only a refused spec
reached its facts. The fact is read from the engine's own record (the request's refusal marker or the deployer's state, as
`golive.view` reads them), never from a model, and a secret-shaped value in the recorded text never reaches the model.

Through the real kernel, the packaged brain and a census transport as the model, on pgvector Postgres. The platform's export refuses
the package here (a stand-in exporter), as a knowledge base too large to package does.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused
from agentogami.hosts.product import ProductServices
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text
from tests.hosts.test_brain_connection_services import on_the_host
from tests.hosts.test_golive import Exporter, golive_of
from tests.hosts.test_golive_deployer import SPEC
from tests.hosts.test_open_card_fact import facts_block

pytestmark = pytest.mark.postgres

KEY = 'sk-' + 'A1b2C3d4' * 4                                        # a made-up key of a provider's shape
RECORDED = (f'knowledge: the pages hold more than one package can carry; a note says {KEY} and '
            'postgresql://admin:hunter2@db.example.com/shop')
SAYS = 'their Go live card says'


class Refusing(Exporter):
    async def export(self, *args, **kwargs):
        raise ExportRefused(RECORDED, part='knowledge')


def test_the_brain_reads_the_recorded_refusal_and_its_cause_and_no_secret(brain_api_db, brain_client, tmp_path, monkeypatch):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'refused')
    who = _who(settings.client_id)
    wid = products.create(who)
    golive = golive_of(tmp_path, products, who, exporter=Refusing())
    monkeypatch.setattr('agentogami.hosts.golive.golive_for', lambda *_, **__: golive)
    model = CensusTransport('anthropic', [Text('It is not live yet.'), Text('The knowledge is too large to package.')])
    seen = []

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, products=products,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def turn(number, text):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                 json={'input': text, 'request_key': f'why-{number}'})
                        assert started.status_code == 202, started.text
                        first = len(model.requests)
                        [lease] = await kernel.runtime._claim_for_worker(f'why-{number}', 1)
                        await kernel.runtime.execute(lease)
                        seen.append(facts_block(json.loads(model.requests[first].body)))

                    await turn(0, 'Is my agent live?')
                    # the person presses Go live; the platform refuses the package and keeps why
                    record_spec_decision(products.owned(who, wid), wid, who, SPEC, decision='confirm', request_id='d1',
                                         subject=DELIVER_SUBJECT)
                    await golive.after_deliver(who, wid)
                    card = await golive.view(who, wid)
                    assert card.status == 'failed' and card.refusal_cause == 'knowledge' and KEY in card.reason, card
                    await turn(1, 'I pressed Go live. What happened?')

    on_the_host(brain_client, scenario())
    before, after = seen
    assert SAYS not in before, 'nothing was refused: no line'
    [line] = [line for line in after.splitlines() if SAYS in line]
    assert '(cause: knowledge)' in line, line
    assert 'The agent could not be packaged: knowledge: the pages hold more than one package can carry' in line, line
    assert KEY not in after and 'hunter2' not in after and '[REDACTED]' in line, line
    # the same request says when the person pressed and that the platform could not start it (tests/hosts/test_live_change_fact.py)
    assert 'Live state' not in before, 'never put live: nothing is said of it'
    [state] = [line for line in after.splitlines() if line.startswith("Live state, from the platform's records")]
    assert ' is not live. Last changes: the client pressed Go live for ' in state and '(the platform could not start it, ' in state, state
    assert 'packaged' not in state, 'the reason stands once, in the line before'
