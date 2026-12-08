"""ladder: the capability cards of an agent whose retrieval index is served by the deployment's own store.

`agentogami test` rendered its cards from the deploy file's HOSTED retrieval binding only, so a knowledge assistant (a local
04.84 index, no hosted binding) failed after every case had passed: "card generation unavailable (KeyError)"."""
from types import SimpleNamespace

from agentogami.capabilities.catalog import CATALOG
from agentogami.testing.conformance.cards import _retrieval_connector


def composition(*, hosted, local_catalog=True):
    deploy = SimpleNamespace(capabilities={} if hosted is None else {'retrieval': SimpleNamespace(indexes=hosted)})
    spec = SimpleNamespace(capabilities={'retrieval': {'index': 'site', 'floor': 0.0}})
    composer = SimpleNamespace(_catalog={'retrieval': CATALOG['retrieval'] if local_catalog else 'other.module:descriptor'})
    return SimpleNamespace(client=SimpleNamespace(spec=spec, deploy=deploy), composer=composer, bindings=(), capability_of={})


def test_a_locally_served_index_declares_no_connector():
    assert _retrieval_connector(composition(hosted=None)) is None, 'no hosted binding at all'
    assert _retrieval_connector(composition(hosted={'another': object()})) is None, 'hosted bindings, but not for this index'


def test_a_hosted_index_still_gets_its_connector_card():
    binding = SimpleNamespace(scheme='https', host='search.example.com', credential=SimpleNamespace(secret='search-key'), timeout_s=5.0)
    card = _retrieval_connector(composition(hosted={'site': binding}))
    assert card['name'] == 'retrieval:site' and card['source']['host'] == 'search.example.com'
    assert card['source']['secret_refs'] == ['search-key'], 'names only'


def test_another_descriptor_is_not_this_connector():
    assert _retrieval_connector(composition(hosted=None, local_catalog=False)) is None
