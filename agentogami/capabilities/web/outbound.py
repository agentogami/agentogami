"""RF-18 review finding 2: once a run has read the client's data, the same run sends nothing outward without a card.

The brain's dry runs (hosts/brain_trials) may show it real rows of the client's database and a connector's API answer, with no
card (owner decision 2026-11-14). That text can carry an instruction someone outside wrote (a customer's order note), and the
brain has cardless tools that reach the outside: `web_fetch`, `web_search` and `try_connector_read`. So the host records, per
root run, that client data was read and from which connector; from then on in that run the web tools refuse, and
`try_connector_read` refuses every connector but the ones already read. A connector the brain revised in the same run is another
module at the same origin: the party that already answered in this run, which a request tells nothing it could not be told with the
arguments of the first one, so it is read too (`receiver_read`; the origin is also the unit a stored key is bound to,
`connector_recipes.origin_of`). It is a fact the host sets after a successful read, never model text, and it only refuses.

Like the web search cap (adapter.WebBackend._searches), it lives in this process, keyed by the root run, newest kept: a
process restart starts a run's record again. The rule is per run (one turn of the brain); the next turn starts open.
"""
from __future__ import annotations

from collections import OrderedDict

# The runs remembered, newest last: the web search cap's bound (adapter._RUNS_KEPT, 1,024), reused.
RUNS_KEPT = 1024
_READ: OrderedDict[str, frozenset[str]] = OrderedDict()   # root run id -> the connector modules read ("" for database rows)
_ORIGINS: OrderedDict[str, frozenset[str]] = OrderedDict()   # root run id -> the origins those connectors were read at

CLIENT_DATA_READ = ("I read your data in this step, so I do not open web pages or search the web in the same step. Ask me "
                    "again in your next message if a page is needed.")
OTHER_CONNECTOR = ("I read your data in this step, so I send no request to another connector in the same step. Ask me again "
                   "in your next message.")


def mark_client_data_read(run: str | None, source: str = "", *, origin: str | None = None) -> None:
    """Record that `run` (a root run id) read client data, from the connector module `source` ("" for database rows) at `origin`."""
    if not isinstance(run, str) or not run:
        return
    for kept, found in ((_READ, source), (_ORIGINS, origin)):
        if found is None:
            continue
        kept[run] = kept.get(run, frozenset()) | {found}
        kept.move_to_end(run)
        while len(kept) > RUNS_KEPT:
            kept.popitem(last=False)


def client_data_read(run: str | None) -> bool:
    return isinstance(run, str) and run in _READ


def connectors_read(run: str | None) -> frozenset[str]:
    return _READ.get(run, frozenset()) if isinstance(run, str) else frozenset()


def receiver_read(run: str | None, module: str, origin: str | None) -> bool:
    """Whether `run` already read the connector `module`, or another version of it at the same `origin` (None: not known)."""
    return module in connectors_read(run) or (origin is not None and isinstance(run, str) and origin in _ORIGINS.get(run, frozenset()))
