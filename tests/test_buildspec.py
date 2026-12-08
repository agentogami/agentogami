"""BuildSpec compiler (ARCHITECTURE §4): resolve (closure, conflicts, forced
locks, group discipline) + build (lazy ext wiring, composed offline agent).
New-files-only work alongside the P2 review — touches no reviewed module.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentogami.buildspec_schema import OPTIONAL_CARDS, BuildSpecError, load_archetype, resolve


def _spec(**kw):
    base = {"v": 1, "toggles": {}, "dials": {}, "sandbox": {"tier": "none"}}
    base.update(kw)
    return base


class TestResolve:
    def test_version_gate(self) -> None:
        with pytest.raises(BuildSpecError, match="version"):
            resolve({"v": 99})

    def test_version_error_names_the_exact_key(self) -> None:
        """Live-smoke ratchet (2026-07-09): a real model, told only
        'expected 1', retried with `"version": 1` and dead-ended on the same
        refusal. The error must contain the FIX: the key is "v"."""
        for bad in ({"version": 1, "toggles": {}}, {"v": "1"}, {}):
            with pytest.raises(BuildSpecError, match=r'"v": 1'):
                resolve(bad)

    def test_unknown_top_level_key_is_refused_with_the_shape(self) -> None:
        """Owner's decision 2026-10-04 (item 4; FIRST-SLICE check 4): a key the
        engine never reads is a typo or a silently-ignored setting — refused,
        naming the key and the shape, never passed through."""
        for extra in ({"budget": {"max_cost_usd": 1}},     # a dial outside "dials"
                      {"name": "t"},                       # the old label key
                      {"system-prompt": "x"},              # a typo
                      {"toggles": {}, "Toggles": {}}):     # a case slip
            with pytest.raises(BuildSpecError) as info:
                resolve({"v": 1, "toggles": {}, **extra})
            text = str(info.value)
            assert "unknown top-level BuildSpec key" in text
            assert "toggles" in text and "dials" in text          # the shape
            for key in extra:
                if key not in ("toggles",):
                    assert repr(key) in text or key in text

    def test_every_key_the_engine_reads_is_accepted(self) -> None:
        from agentogami.buildspec_schema import _SPEC_KEYS
        spec = {"v": 1, "toggles": {}, "dials": {}, "sandbox": {"tier": "none"},
                "store_path": "", "system_prompt": "", "ask_user": False,
                "tenant": None, "skills_roots": [], "skills_self_authoring": False,
                "skills_user_root": "", "memory_path": "", "rag": None, "mcp": None,
                "subagents": [], "registered_tools": [],
                "enabled_cards": [], "auto_enabled": [],
                "research": {"snapshot_id": "0" * 16, "recommendations": []}}
        assert set(spec) == set(_SPEC_KEYS)
        r = resolve(spec)
        assert resolve(r) == r                       # idempotent on its own output

    def test_unknown_card_rejected(self) -> None:
        with pytest.raises(BuildSpecError, match="unknown card"):
            resolve(_spec(toggles={"teleportation": True}))

    def test_group12_not_toggleable(self) -> None:
        with pytest.raises(BuildSpecError, match="always on"):
            resolve(_spec(toggles={"budgets": False}))

    def test_requires_closure_is_recorded_not_silent(self) -> None:
        # Any optional card requiring another optional card must auto-enable
        # it AND surface that in auto_enabled. Derived from the graph itself.
        import json
        g = json.loads(
            (_REPO_ROOT / "agentogami" / "data" / "card-graph.json").read_text())
        pair = next(((e["from"], e["to"]) for e in g["edges"]
                     if e["type"] == "requires"
                     and e["from"] in OPTIONAL_CARDS and e["to"] in OPTIONAL_CARDS),
                    None)
        if pair is None:
            pytest.skip("no optional->optional requires edge in the graph")
        src, dep = pair
        kw = {"toggles": {src: True}}
        if src == "code_mode":
            kw["sandbox"] = {"tier": "container"}
        if src == "proactive_triggers":
            kw["store_path"] = "t.jsonl"
        r = resolve(_spec(**kw))
        assert dep in r["enabled_cards"] and dep in r["auto_enabled"]

    def test_code_mode_forces_sandbox_tier(self) -> None:
        with pytest.raises(BuildSpecError, match="sandbox"):
            resolve(_spec(toggles={"code_mode": True}))
        r = resolve(_spec(toggles={"code_mode": True},
                          sandbox={"tier": "container"}))
        assert "code_mode" in r["enabled_cards"]

    def test_triggers_force_store_path(self) -> None:
        with pytest.raises(BuildSpecError, match="store_path"):
            resolve(_spec(toggles={"proactive_triggers": True}))

    def test_all_shipped_archetypes_resolve(self) -> None:
        # Every shipped preset resolves. That each also BUILDS (the honesty guarantee: an archetype must not claim a card the engine
        # cannot wire) is tests/kernel/compose/test_buildspec_compile.py::test_every_archetype_compiles_and_validates since the
        # legacy `build()` was deleted (05.73). browser carries no toggles yet (perception_grounding scheduled), so it resolves to an
        # empty set, still valid.
        for name in ("coding", "assistant", "research", "browser"):
            r = resolve(load_archetype(name))
            if name != "browser":
                assert r["enabled_cards"], name

    def test_unknown_archetype_lists_known(self) -> None:
        with pytest.raises(BuildSpecError, match="coding"):
            load_archetype("wizard")

    def test_resolve_rederives_enabled_cards_and_ignores_forged_ones(self) -> None:
        # Post-P2 review: a caller-supplied enabled_cards must NOT be trusted — a forged one that smuggles code_mode past the sandbox
        # lock is re-resolved (and thus rejected). It was `build()`'s composition-root check; `resolve()` is that check now.
        forged = {"v": 1, "toggles": {"code_mode": True},
                  "enabled_cards": ["code_mode"], "sandbox": {"tier": "none"}}
        with pytest.raises(BuildSpecError, match="sandbox"):
            resolve(forged)
