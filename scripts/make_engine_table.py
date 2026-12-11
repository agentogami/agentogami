"""Make clients/brain/src/brain/data/engine-table.json — the engine table (our design, NET-NEW).

Next round item b (the owner's decisions on 0d6a53d, item 4): one row per recommendation of
the active research pack, seeded from the G3 conformance review
(docs/reviews/2026-10-04-research-conformance-pass2.md), which ties each must rule to the
code. A recommendation is linked to a must rule when a claim it cites is used by that rule
in the same topic (the pack's ``used_by``), and the link is kept only when the rule's name in
the pack equals the G3 row's title. A recommendation with no kept link gets no row: it is
background only. Each rule keeps G3's verdict; when the review ledger (docs/reviews/README.md)
marks the rule's gap FIXED, the rule says so beside the verdict. A dated recheck
(docs/reviews/2026-10-06-engine-table-recheck.md, HE final-review prompt D2) is read with the
same parser and laid over G3's rows: a verdict it changed, or a rule G3 did not assess, comes from
it and is marked ``rechecked``. The script reads the pack, the review, the recheck and the ledger
and writes the table; it changes nothing else and calls nothing on the network.

The review, the recheck and the ledger are the maintainers' working documents and are not in this
repository, so the script runs only in a tree that has them. The table it wrote is committed, and its
``doc``, ``ledger`` and ``rechecked`` fields name those documents as the record of where a verdict came from.

    python scripts/make_engine_table.py --platform <workspaces/.platform> [--out PATH]
"""

from __future__ import annotations

import sys as _sys0549  # 05.49: the brain package is a separate distribution; from a checkout, find its src/
from pathlib import Path as _Path0549
_sys0549.path.insert(0, str(next(p for p in _Path0549(__file__).resolve().parents if (p / "clients" / "brain" / "src" / "brain").is_dir()) / "clients" / "brain" / "src"))
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brain.ext.research import ResearchStore  # noqa: E402

G3_DOC = "docs/reviews/2026-10-04-research-conformance-pass2.md"
RECHECK_DOC = "docs/reviews/2026-10-06-engine-table-recheck.md"
LEDGER = "docs/reviews/README.md"
OUT = ROOT / "agentogami" / "data" / "engine-table.json"
LABEL = ("our design (NET-NEW, next round item b): what this build implements for each "
         "research recommendation, as the G3 review assessed it and the 2026-10-06 recheck "
         "updated it — not research")
_VERDICT = re.compile(r"^\*\*(meets|partial|missing)(?: \(([^)]*)\))?\*\*")
_GAP = re.compile(r"\bgap (G\d-[a-z]+-C\d+)")


def parse_g3(text: str) -> dict[str, dict[str, dict]]:
    """topic → rule id → {title, code, qualifier, owning, gap}, from the review's tables."""
    rows: dict[str, dict[str, dict]] = {}
    topic = None
    for line in text.splitlines():
        head = re.match(r"^## (\w+)", line)
        if head:
            topic = head.group(1)
            continue
        if line.startswith("# "):          # the appendix and the counts end a topic
            topic = None
            continue
        cell = re.match(r"^\| ([CS]\d+) ([^|]+?) \| ([^|]*)\| ([^|]*)\| ([^|]*)\| ([^|]*)\| "
                        r"([^|]*)\|", line)
        if not (cell and topic):
            continue
        code = cell.group(5).strip()
        verdict = _VERDICT.match(code)
        rows.setdefault(topic, {})[cell.group(1)] = {
            "title": cell.group(2).strip(),
            "code": verdict.group(1) if verdict else (
                "does not apply" if code == "—" else code),
            "qualifier": verdict.group(2) if verdict else None,
            "owning": cell.group(4).strip(),
            "gap": (_GAP.search(cell.group(7)) or [None, None])[1],
        }
    return rows


def parse_ledger(text: str) -> dict[str, str]:
    """gap id → its FIXED status, from the ledger's rows (only FIXED ones). A row may name
    one gap under several ids (``G2-stop-C5 = G2-pers-C4``, ``G2-sbx-C4 (+ G2-obs-C5, …)``)."""
    out = {}
    for line in text.splitlines():
        row = re.match(r"^\| (G\d-[^|]*?) \|[^|]*\| \*\*(FIXED[^*]*)\*\*", line)
        if row:
            for gap in re.findall(r"\bG\d-[a-z]+-C\d+\b", row.group(1)):
                out[gap] = row.group(2).strip()
    return out


def overlay(g3: dict[str, dict[str, dict]],
            recheck: dict[str, dict[str, dict]]) -> dict[str, dict[str, dict]]:
    """G3's rows with the recheck's rows laid over them, each of those marked rechecked."""
    out = {topic: dict(rules) for topic, rules in g3.items()}
    for topic, rules in recheck.items():
        for rule, row in rules.items():
            out.setdefault(topic, {})[rule] = dict(row, rechecked=True)
    return out


def make_table(pack, snapshot_id: str, g3: dict[str, dict[str, dict]],
               fixed: dict[str, str]) -> tuple[dict, list]:
    """The table, and the links dropped because a rule's name and the G3 title differ."""
    claims = pack.data["claims"]
    rows, dropped = {}, []
    for topic_id, topic in sorted(pack.topics.items()):
        for rec in topic.get("proposals") or ():
            rid = f"{topic_id}.{rec['id']}"
            rules: dict[str, str] = {}
            for cid in rec.get("cites") or ():
                for use in (claims.get(cid) or {}).get("used_by") or ():
                    if use.get("kind") == "rule" and use.get("topic") == topic_id:
                        rules[use["id"]] = use.get("name", "")
            linked = []
            for rule, name in sorted(rules.items(), key=lambda kv: int(kv[0][1:])):
                row = g3.get(topic_id, {}).get(rule)
                if row is None:
                    continue
                if row["title"] != name:
                    dropped.append((rid, rule, name, row["title"]))
                    continue
                entry = {"rule": rule, "title": row["title"], "code": row["code"],
                         "owning": row["owning"]}
                if row["qualifier"]:
                    entry["qualifier"] = row["qualifier"]
                if row["gap"]:
                    entry["gap"] = row["gap"]
                    if row["gap"] in fixed:
                        entry["since"] = f"{fixed[row['gap']]} ({LEDGER} {row['gap']})"
                if row.get("rechecked"):
                    entry["rechecked"] = RECHECK_DOC
                linked.append(entry)
            if linked:
                rows[rid] = {"name": rec["name"], "topic": topic_id, "rules": linked}
    table = {
        "label": LABEL,
        "made_by": "scripts/make_engine_table.py",
        "g3": {"doc": G3_DOC, "assessed_pack": "r18 0bd9fa3d5fa39031",
               "assessed_engine": "bridge 3b7a4b5", "ledger": LEDGER},
        "recheck": {"doc": RECHECK_DOC, "assessed_pack": "b16 6f4f1b28a039a2b6",
                    "assessed_engine": "bridge 76428af"},
        "linked_from": {"snapshot_id": snapshot_id},
        "rows": rows,
    }
    return table, dropped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--platform", required=True, help="a workspaces/.platform folder")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args(argv)
    rs = ResearchStore(Path(args.platform))
    pack, sid = rs.reader(), rs.active_id()
    if pack is None or sid is None:
        print("no active research pack in", args.platform, file=sys.stderr)
        return 2
    g3 = overlay(parse_g3((ROOT / G3_DOC).read_text(encoding="utf-8")),
                 parse_g3((ROOT / RECHECK_DOC).read_text(encoding="utf-8")))
    fixed = parse_ledger((ROOT / LEDGER).read_text(encoding="utf-8"))
    table, dropped = make_table(pack, sid, g3, fixed)
    Path(args.out).write_text(json.dumps(table, indent=1, ensure_ascii=False) + "\n",
                              encoding="utf-8", newline="\n")
    total = sum(len(t.get("proposals") or ()) for t in pack.topics.values())
    print(f"{len(table['rows'])} rows of {total} recommendations; snapshot {sid}")
    for rid, rule, name, title in dropped:
        print(f"dropped {rid} {rule}: pack {name!r} vs G3 {title!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
