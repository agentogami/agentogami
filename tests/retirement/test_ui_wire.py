"""T05.72: the hand-written Studio wire is gone (migration-retirement.md 05.72, section 6 T05.72).

`ui/src/api/types.ts` held Studio's frozen v1 wire by hand. The host's models are generated into
`ui/src/api/generated.ts` (05.12, `scripts/gen_wire_types.py`). This test fails when the file comes back or anything
under `ui/` imports `api/types`; `tsc -b` (the build's first step) fails on the same import, and this reads the
tree, so it runs without node. The six product shapes that were still hand-written in
`ui/src/api/legacyProduct.ts` now have host models (`agentogami/hosts/product_wire.py`) and that file stays deleted.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_FROM_API_TYPES = re.compile(r"""(?:from|import)\s*\(?\s*['"][^'"]*\bapi/types['"]""")
_FROM_SIBLING_TYPES = re.compile(r"""from\s+['"]\./types['"]""")


def importers_of_types(ui: Path) -> list[str]:
    """Files under ui/ (outside node_modules and caches) that import `api/types`, or `./types` from src/api/."""
    found = []
    for path in sorted(ui.rglob("*")):
        rel = path.relative_to(ui)
        if path.suffix not in {".ts", ".tsx", ".mts", ".mjs", ".js"} or {"node_modules", ".cache", "dist"} & set(rel.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if _FROM_API_TYPES.search(text) or (rel.parent == Path("src/api") and _FROM_SIBLING_TYPES.search(text)):
            found.append(str(rel))
    return found


def test_the_hand_written_wire_is_deleted_and_nothing_imports_it() -> None:
    assert not (ROOT / "ui/src/api/types.ts").exists()
    assert importers_of_types(ROOT / "ui") == []


def test_no_hand_written_wire_residue_returns() -> None:
    assert not (ROOT / "ui/src/api/legacyProduct.ts").exists()
    assert [p for p in (ROOT / "ui/src").rglob("legacyProduct*")] == []
    mentions = [str(p.relative_to(ROOT / "ui")) for p in sorted((ROOT / "ui/src").rglob("*.ts*"))
                if p.name != "generated.ts" and "legacyProduct" in p.read_text(encoding="utf-8")]
    assert mentions == []


def test_the_product_shapes_come_from_the_generated_wire() -> None:
    generated = (ROOT / "ui/src/api/generated.ts").read_text(encoding="utf-8")
    for name in ("VaultSecret", "ConnectionVerdict", "ScaffoldedTool", "ResolvedSpec", "SpecDiff"):
        assert re.search(rf"^export type {name} = ", generated, re.MULTILINE), name
        local = [str(p.relative_to(ROOT / "ui")) for p in sorted((ROOT / "ui/src").rglob("*.ts*"))
                 if p.name != "generated.ts"
                 and re.search(rf"^\s*(?:export\s+)?(?:interface|type)\s+{name}\b", p.read_text(encoding="utf-8"), re.MULTILINE)]
        assert local == [], f"{name} is hand-written again: {local}"


def test_an_import_of_api_types_is_caught(tmp_path: Path) -> None:
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir()
    (tmp_path / "src" / "api" / "client.ts").write_text('import type { Usage } from "./types";\n')
    (tmp_path / "src" / "components" / "A.tsx").write_text('import type { VaultSecret } from "../../api/types";\n')
    (tmp_path / "src" / "components" / "B.tsx").write_text('import type { RunResult } from "../api/generated";\n')
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.ts").write_text('import "../api/types";\n')
    assert importers_of_types(tmp_path) == ["src/api/client.ts", "src/components/A.tsx"]
