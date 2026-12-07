"""RF-18 review finding 2: once a run has read the client's data, the same run sends nothing outward without a card.

The brain's dry runs (hosts/brain_trials) may show it real rows of the client's database and a connector's API answer, with no
card (owner decision 2026-11-14). That text can carry an instruction someone outside wrote (a customer's order note), and the
brain has cardless tools that reach the outside: `web_fetch`, `web_search` and `try_connector_read`. So the host records, per
root run, that client data was read and from which connector; from then on in that run the web tools refuse, and
`try_connector_read` refuses every connector but the ones already read. It is a fact the host sets after a successful read,
never model text, and it only refuses.

Like the web search cap (adapter.WebBackend._searches), it lives in this process, keyed by the root run, newest kept: a
process restart starts a run's record again. The rule is per run (one turn of the brain); the next turn starts open.
"""
from __future__ import annotations

from collections import OrderedDict

# The runs remembered, newest last: the web search cap's bound (adapter._RUNS_KEPT, 1,024), reused.
RUNS_KEPT = 1024
_READ: OrderedDict[str, frozenset[str]] = OrderedDict()   # root run id -> the connector modules read ("" for database rows)

CLIENT_DATA_READ = ("I read your data in this step, so I do not open web pages or search the web in the same step. Ask me "
                    "again in your next message if a page is needed.")
OTHER_CONNECTOR = ("I read your data in this step, so I send no request to another connector in the same step. Ask me again "
                   "in your next message.")


def mark_client_data_read(run: str | None, source: str = "") -> None:
    """Record that `run` (a root run id) read client data, from the connector module `source` ("" for database rows)."""
    if not isinstance(run, str) or not run:
        return
    _READ[run] = _READ.get(run, frozenset()) | {source}
    _READ.move_to_end(run)
    while len(_READ) > RUNS_KEPT:
        _READ.popitem(last=False)


def client_data_read(run: str | None) -> bool:
    return isinstance(run, str) and run in _READ


def connectors_read(run: str | None) -> frozenset[str]:
    return _READ.get(run, frozenset()) if isinstance(run, str) else frozenset()
