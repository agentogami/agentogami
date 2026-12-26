"""The host's one "this agent is live" fact (05.26, 05.52, brain-first-studio §3.2).

Moved here from the blueprint's Live step (`blueprint._live_step`), so Home (`agent_home.home_agents`), the brain's
`list_my_agents` (which copies Home), the blueprint, the live view's answer on a server that does not serve agents
(`golive.GoLive.view`) and the designer's Go live phase (`brain_designer.DesignerFlow`) say the same thing.

An exact SpecRef is live when the person put it live (the Go live click, or a serving record of their own: `delivered`) AND
either a receipt that is not a local test was recorded for it (05.52), or, on a server that serves agents, the deployer's state
file says that ref is served (`GoLive.state_of`: a local file read, never a deployer round trip per agent, §3.2). A starting,
failed or stopped state for the ref is never live, except a starting or failed state of a REFRESH: the deployer's `serving` is that
same ref (a Start of the build already live), so the agent still answers and its recorded receipt decides (Issue #80 review; the public
gateway keeps forwarding while the containers restart, and a failed refresh brings the previous version back). A click alone is a request: on a server that does not serve agents nothing
will start it, and the words say so. The brain's words never make an agent live.

`earlier_live` (review F2): while the committed build is not live, an EARLIER version the person put live may still be what
the deployer serves (a newer build waits for its own Go live click). The agent is then live, with that version; the newer build's
Go live is still open. It is the case the live view answers with the served version (`GoLive.view`: target = the state's ref).
"""
from dataclasses import dataclass
from typing import Literal

from agentogami.hosts import delivery_receipt

__all__ = ['LiveFact', 'earlier_live', 'live_fact', 'serving_of', 'stop_requested', 'version_of']

LiveState = Literal['none', 'requested', 'pending', 'starting', 'failed', 'stopped', 'local', 'live']


@dataclass(frozen=True)
class LiveFact:
    """`none`: no click for this ref. `requested`: clicked on a server that does not serve agents, no receipt. `pending`: clicked
    on a server that serves agents, nothing read back yet. `starting`, `failed`, `stopped`: the deployer's state for this ref.
    `local`: only a local test proves it (a stand-in model gateway). `live`: live."""
    state: LiveState
    reason: str | None = None          # the deployer's reason, for `failed`

    @property
    def live(self) -> bool:
        return self.state == 'live'


def serving_of(golive, wid):
    """The deployer's state for `wid` where this server serves agents, else None (a local file read)."""
    if golive is None or not golive.configured:
        return None
    return golive.state_of(wid)


def live_fact(store, wid, actor, ref, *, serving=None, served_here=False) -> LiveFact:
    """The live fact of the exact SpecRef `ref` (None: no build). `serving` is `serving_of(...)`; `served_here` says this server
    serves agents. Raises what the store raises for an unreadable record; callers treat that as not live."""
    if ref is None or not delivery_receipt.delivered(store, wid, actor, ref):
        return LiveFact('none')
    if stop_requested(store, wid, actor, ref):
        # R2-3: the person's newest serving record for this version is a Stop the deployer has not processed yet
        return LiveFact('stopped')
    if served_here and not own_record(store, wid, actor, ref):
        # A version the person returned to that was live before, with no click about it since: nothing starts it by itself. An earlier
        # version that still serves is `earlier_live`'s; else the agent is stopped, and Start again starts this one.
        return LiveFact('none' if serving is not None and serving.serving is not None else 'stopped')
    if serving is not None and serving.spec_ref == ref:
        refreshing = serving.kind == 'serve' and serving.serving == ref     # the same build keeps serving while it is started again
        if serving.status == 'starting' and not refreshing:
            return LiveFact('starting')
        if serving.status == 'failed' and not refreshing:
            return LiveFact('failed', serving.reason)
        if serving.status == 'stopped':
            return LiveFact('stopped')
    found = delivery_receipt.receipt_state(store, wid, actor, ref)
    if found is None and serving is not None and serving.status == 'live' and serving.kind == 'serve' and serving.serving == ref:
        # the deployer serves this ref and read it back; its receipt is recorded by the next live read (golive._receipt)
        provider = (serving.receipt or {}).get('provider')
        found = {'local': isinstance(provider, str) and provider in delivery_receipt.LOCAL_PROVIDERS}
    if found is None:
        return LiveFact('pending' if served_here else 'requested')
    return LiveFact('local' if found.get('local', True) else 'live')


def earlier_live(store, wid, actor, ref, serving):
    """The SpecRef of an earlier version that is live while `ref` (the committed build) is not, else None.

    `serving.serving` is what the deployer serves NOW, whatever its newest request is about (golive_spool.ServeState: after a
    failure, the previous version; while a newer one starts, still the previous one), so any status of a `serve` state counts
    (review R2-2). It must be another version than `ref`, this client's, one the person put live and has not asked to stop
    (R2-3), and proven not a stand-in: its recorded receipt is not local (the state's own receipt, only present while that state
    is `live` about it, is read when none is recorded yet); no receipt is not live (R3-1). Callers ask only after `live_fact(...)` for `ref` was not live."""
    if serving is None or serving.kind != 'serve' or serving.serving is None:
        return None
    served = serving.serving
    if served == ref or served.client_id != actor.client_id:
        return None
    if not delivery_receipt.delivered(store, wid, actor, served) or stop_requested(store, wid, actor, served):
        return None
    found = delivery_receipt.receipt_state(store, wid, actor, served)
    if found is None and serving.status == 'live' and serving.spec_ref == served and serving.receipt is not None:
        try:
            found = delivery_receipt.check_receipt(serving.receipt, served)
        except ValueError:
            found = None
    # R3-1: fail closed. Without a receipt that is not a local test, nothing proves the served version is not a stand-in (a
    # starting or failed state about a newer version carries no receipt); `golive._reconcile` records the served version's
    # receipt at every live read, so a real one is known by the time a newer version starts.
    return served if found is not None and not found.get('local', True) else None


def stop_requested(store, wid, actor, ref) -> bool:
    """R2-3: the person's newest record about serving `ref` is a Stop (`GoLive.desired`, the ledger's order)."""
    from agentogami.hosts.golive import GoLive
    desired = GoLive.desired(store, wid, actor, ref)
    return desired is not None and desired[0] == 'stop'


def own_record(store, wid, actor, ref) -> bool:
    """Whether the person made any record about serving `ref` itself (`GoLive.desired`), not only about an earlier deployment of it."""
    from agentogami.hosts.golive import GoLive
    return GoLive.desired(store, wid, actor, ref) is not None


def version_of(status, ref) -> int | None:
    """The version number the workspace committed `ref` as (its build receipts, `status.build_keys`), or None when unknown."""
    from agentogami.contracts import SpecRef
    found = []
    for row in (status.get('build_keys') or {}).values():
        try:
            if SpecRef.model_validate(row.get('spec_ref')) == ref and type(row.get('version')) is int:
                found.append(row['version'])
        except (ValueError, TypeError):
            continue
    return max(found, default=None)
