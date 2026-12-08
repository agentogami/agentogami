"""A credential card follows the draft.

A key card the brain opened (`record_connection_need`) for a connector it staged (`propose_connector`) is WITHDRAWN when the
draft no longer uses it: the draft's evidence records that connector's module as removed (`set_tool present: false`, the
client's or a page's words), and nothing the draft still holds can name the card's ref. The host derives this on every read
from the draft and the staged connectors, so the brain never has to close a card, a reload shows the same, and the connector
coming back into the draft makes the card count again (the same card: its key, if one was entered, resolves it only by the
same current passed test as before, shown on that card).

The rule is conservative on purpose (`AGENTS.md` invariants 1 and 2: the model never sets a gate). Only an `http` key card of a
connector this workspace staged can be withdrawn, and only while every module in the draft is a staged connector whose refs are
known here, no MCP server is in it, and the ref is named nowhere in the draft's spec. A draft with a module whose refs this host
cannot read (a custom tool, a kept query, a deployment's own module) withdraws nothing: the card stays as before, for the client
to fill in or skip. Nothing is deleted: a key the client entered stays theirs in the vault (credentials are owner-level and may
serve another workspace; only a workspace's retirement erases them, `credential_erasure.py`), and no build carries it.

`in_draft` names the pending refs a connector switched on in the draft uses: the designer can remove that connection instead, so
the Learn reason says both ways out (`brain.phases`).

(live p14, 2026-11-26: a mail card opened for a later step held back Go live of a build that did not use it): `unused` names
the cards no part of the draft uses, so they hold nothing back while the card itself stays open for the client to fill in or skip.
It is proven, never guessed: only when the reader gives the credential refs of EVERY module in the draft (`module_refs`, read from
each module's generated source, `brain_designer_facts.draft_module_refs`), no MCP server is in it, the ref is in none of those
modules and named nowhere in the draft's spec (a mail capability's account), and it is not the deployment's shop key. Anything this
host cannot read proves nothing, and the card counts as before. A module that comes to use the card makes it count again.

With no draft, no
part of a design uses any card, so every open card but the deployment's own holds nothing back, until a draft uses it.

Pure, with no import of the brain package (tests/test_client_boundary.py); the workspace files are read by the brain's host
adapter (`hosts/brain_designer_facts.needs_use`), which every reader of the cards calls.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

CONNECTOR_PREFIX = 'agentogami_conn_'   # = adapters/http/recipe.PREFIX
_REMOVED = 'removed'                   # hosts/brain_designer_ops.py: the evidence value `set_tool present: false` records


@dataclass(frozen=True)
class CardUse:
    withdrawn: frozenset[str] = frozenset()   # key cards the draft no longer uses: no gate counts them
    in_draft: frozenset[str] = frozenset()    # refs a connector switched on in the draft names
    unused: frozenset[str] = frozenset()      # Cards no part of the draft uses (open, but holding nothing back)


def card_use(draft, staged: Mapping[str, Iterable[str]], needs: Mapping[str, Mapping], *, keep: Iterable[str] = (),
             module_refs: Mapping[str, Iterable[str]] | None = None) -> CardUse:
    """Pure. `draft` is the workspace's `DraftState` (None: no draft yet); `staged` {module: refs} of this workspace's staged
    connectors; `needs` {ref: the card's need} of the cards the brain opened; `keep` refs never withdrawn (the deployment's shop);
    `module_refs` {module: refs} the reader proved from each module's own source (None: nothing is proven unused)."""
    if draft is None:
        # No draft, so no part of a design uses any card: each holds nothing back, open for the client to fill in or
        # skip, except the deployment's own (`keep`). The first draft that uses a card makes it count.
        return CardUse(unused=frozenset(ref for ref in needs if ref not in set(keep)))
    spec = draft.spec if isinstance(draft.spec, Mapping) else {}
    modules = tuple((spec.get('tools') or {}).get('modules') or ())
    refs = {module: tuple(found) for module, found in staged.items()}
    in_draft = frozenset(ref for module in modules for ref in refs.get(module, ()))
    known = all(isinstance(module, str) and module in refs for module in modules) and not spec.get('mcp')
    removed = {entry.setting.removeprefix('tools.') for entry in draft.evidence
               if entry.setting.startswith('tools.' + CONNECTOR_PREFIX) and entry.value == _REMOVED}
    gone = {ref for module in removed for ref in refs.get(module, ())}
    text = json.dumps(spec, sort_keys=True, ensure_ascii=False, default=str)
    kept = set(keep)
    withdrawn = frozenset() if not known else frozenset(
        ref for ref, need in needs.items()
        if need.get('kind') == 'http' and ref in gone and ref not in in_draft and ref not in kept
        and json.dumps(ref, ensure_ascii=False) not in text)
    readable = {module: tuple(found) for module, found in (module_refs or {}).items()} | refs
    proven = (module_refs is not None and not spec.get('mcp')
              and all(isinstance(module, str) and module in readable for module in modules))
    used = {ref for module in modules for ref in readable.get(module, ())}
    unused = frozenset() if not proven else frozenset(
        ref for ref in needs if ref not in withdrawn and ref not in used and ref not in kept
        and json.dumps(ref, ensure_ascii=False) not in text)
    return CardUse(withdrawn=withdrawn, in_draft=frozenset(ref for ref in in_draft if ref in needs), unused=unused)


__all__ = ['CardUse', 'card_use']
