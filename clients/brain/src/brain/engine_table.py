"""The engine table — what this build implements for each research recommendation.

Next round item b (the owner's decisions on 0d6a53d, item 4: "the engine table, labelled our
design"). NET-NEW and our design, never research: ``clients/brain/src/brain/data/engine-table.json`` has one
row per recommendation of the pack it was linked from, made by
``scripts/make_engine_table.py`` from the G3 conformance review
(``docs/reviews/2026-10-04-research-conformance-pass2.md``), which ties each must rule to the
code. Each row cites its G3 rows (rule, title, verdict, owning modules, gap id) and, where the
review ledger has marked a gap FIXED since, says so. A rule re-read on pack b16
(``docs/reviews/2026-10-06-engine-table-recheck.md``, HE final-review prompt D2) whose verdict
changed, or that G3 did not assess, cites that recheck instead (``rechecked``). A recommendation with no row is background
only: never the reason a capability is on.

The brain's ``propose_spec`` (prompt p8) uses it: a cited id whose row belongs to an optional
card the design leaves off, or whose rules this build does not implement at all, is refused —
rejection reasons belong in the ADR, not the spec — and the reply says what this build does
for each id cited. A row applies to a cited id only when the recommendation's name, as
``research_read`` showed it, equals the row's: another snapshot that kept the recommendation
keeps its row, and a changed one falls back to background only.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

TABLE_PATH = Path(__file__).resolve().parent / "data" / "engine-table.json"


@lru_cache(maxsize=1)
def load() -> dict:
    return json.loads(TABLE_PATH.read_text(encoding="utf-8"))


def row(rec_id: str, name: str | None) -> dict | None:
    """The row for a cited recommendation, or None (background only)."""
    found = load()["rows"].get(rec_id)
    if found is None or name is None or found["name"] != name:
        return None
    return found


def state(found: dict) -> str:
    """implemented (a rule G3 found met, or fixed since) | partial | none."""
    codes = {r["code"] for r in found["rules"]}
    if "meets" in codes:
        return "implemented"
    if "partial" in codes or any("since" in r for r in found["rules"]):
        return "partial"
    return "none"


def rules_text(found: dict) -> str:
    """The G3 rows in plain words: "C1 <title>: meets; C4 <title>: partial, fixed since"."""
    return "; ".join(
        f"{r['rule']} {r['title']}: {r['code']}"
        + (f" ({r['qualifier']})" if r.get("qualifier") else "")
        + (" at the review, fixed since" if "since" in r else "")
        for r in found["rules"])
