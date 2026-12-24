"""RF-18 review finding 2: once a run has read the client's data, the same run sends nothing outward without a card.

The brain's dry runs (hosts/brain_trials) may show it real rows of the client's database and a connector's API answer, with no
card (owner decision 2026-11-14). That text can carry an instruction someone outside wrote (a customer's order note), and the
brain has cardless tools that reach the outside: `web_fetch`, `web_search` and `try_connector_read`. So the host records, per
root run, that client data was read and from which connector; from then on in that run the web tools refuse, and
`try_connector_read` refuses every connector but the ones already read. A connector the brain revised in the same run is another
module; it is read too when its base address (`connector_recipes.base_address`: the origin and the path prefix) is one that
already answered in this run, because that is the same party (`receiver_read`). Another path prefix on the same origin is another
receiver, since many parties can share one origin. The remaining limit: when a base address is only an origin, a revised connector
can reach any other path on that origin, also one that belongs to someone else. The record is a fact the host sets after a
successful read, never model text, and it only refuses.

Like the web search cap (adapter.WebBackend._searches), it lives in this process, keyed by the root run, newest kept: a
process restart starts a run's record again. The rule is per run (one turn of the brain); the next turn starts open.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Set

# The runs remembered, newest last: the web search cap's bound (adapter._RUNS_KEPT, 1,024), reused.
RUNS_KEPT = 1024
_READ: OrderedDict[str, frozenset[str]] = OrderedDict()   # root run id -> the connector modules read ("" for database rows)
_RECEIVERS: OrderedDict[str, frozenset[str]] = OrderedDict()   # root run id -> the addresses those connectors' requests went to

CLIENT_DATA_READ = ("I read your data in this step, so I do not open web pages or search the web in the same step. Ask me "
                    "again in your next message if a page is needed.")
OTHER_CONNECTOR = ("I read your data in this step, so I send no request to another connector in the same step. Ask me again "
                   "in your next message.")


def mark_client_data_read(run: str | None, source: str = "", *, receivers: Set[str] = frozenset()) -> None:
    """Record that `run` (a root run id) read client data, from the connector module `source` ("" for database rows), whose requests
    went to `receivers` (its base address, and its token address when that is not inside it)."""
    if not isinstance(run, str) or not run:
        return
    for kept, found in ((_READ, {source}), (_RECEIVERS, receivers)):
        kept[run] = kept.get(run, frozenset()) | found
        kept.move_to_end(run)
        while len(kept) > RUNS_KEPT:
            kept.popitem(last=False)


def client_data_read(run: str | None) -> bool:
    return isinstance(run, str) and run in _READ


def connectors_read(run: str | None) -> frozenset[str]:
    return _READ.get(run, frozenset()) if isinstance(run, str) else frozenset()


def receiver_read(run: str | None, module: str, receivers: Set[str]) -> bool:
    """Whether `run` already read the connector `module`, or every one of `receivers`, the addresses this version of it sends to, already
    answered in it (none given: they are not known, so only the very module counts)."""
    return module in connectors_read(run) or (bool(receivers) and isinstance(run, str) and receivers <= _RECEIVERS.get(run, frozenset()))
