"""T05.76: the docs are coherent, so every relative link in the docs and the README resolves
(migration-retirement.md 05.76, section 6 T05.76).

05.76 moved the product docs to `clients/brain/docs/` and the legacy-core docs to
`docs/archive/legacy/`. A link left pointing at the old place, for example `ENGINE-LAWS.md`, fails here.

Scope: `README.md`, `docs/**`, `clients/**`. Links inside fenced code blocks and inline code are examples, not links.

# Ported from hermes-agent@0a374d167 tests/skills/test_skill_docs_contract.py:test_catalog_links_resolve
# (adapt: Hermes checks the relative `.md` links of its two skill catalogs; here every relative link, to any file or
# folder, in the README and in all the docs.)
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
SCOPE = (
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    "AGENTS.md",
    "CLAUDE.md",
    "docs",
    "clients",
    "examples",
)

# [text](target) or [text](<target> "title"); images (`![`) are checked too, so the lookbehind is not used.
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
_FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
_SPAN_RE = re.compile(r"`[^`\n]*`")
_EXTERNAL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|#|//)", re.I)

# The merged design links to files of the design workspace that are not in this repo (the frozen opus/astra drafts, the
# scope note and the benchmark reports). The design is the owner's document and is not edited here.
EXTERNAL_TO_REPO: set[tuple[str, str]] = set()


def doc_files(root: Path = ROOT) -> list[Path]:
    out: list[Path] = []
    for name in SCOPE:
        p = root / name
        out += [p] if p.is_file() else sorted(p.rglob("*.md")) if p.is_dir() else []
    return [f for f in out if not {"node_modules", ".venv", "__pycache__"} & set(f.parts)]


def links(path: Path) -> list[str]:
    """Relative link targets of a markdown file (no scheme, no pure anchor), code removed."""
    text = _SPAN_RE.sub("", _FENCE_RE.sub("", path.read_text(encoding="utf-8")))
    return [t for t in _MD_LINK_RE.findall(text) if not _EXTERNAL_RE.match(t) and t.split("#")[0]]


def dangling(root: Path = ROOT, allow=frozenset()) -> list[tuple[str, str]]:
    broken = []
    for f in doc_files(root):
        rel = f.relative_to(root).as_posix()
        for target in sorted(set(links(f))):
            path = unquote(target.split("#")[0].split("?")[0])
            if not (f.parent / path).resolve().exists() and (rel, target) not in allow:
                broken.append((rel, target))
    return broken


def test_docs_links_resolve() -> None:
    found = doc_files()
    assert len(found) >= 10 and sum(len(links(f)) for f in found) >= 20, "the scan reads the wrong tree"
    assert dangling(allow=EXTERNAL_TO_REPO) == []


def test_the_public_docs_are_in_scope() -> None:
    found = {p.relative_to(ROOT).as_posix() for p in doc_files()}
    assert {
        "README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
        "AGENTS.md",
        "CLAUDE.md",
        "docs/ARCHITECTURE.md",
        "docs/QUICKSTART.md",
        "docs/PROVIDERS.md",
        "docs/MCP-AND-TOOLS.md",
        "docs/SELF-HOSTING.md",
        "docs/REFERENCE-PARAMETERS.md",
        "docs/i18n/README.zh-CN.md",
    } <= found


def test_a_link_to_a_moved_doc_is_caught(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "REFERENCE-PARAMETERS.md").write_text("# parameters\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "[ok](docs/REFERENCE-PARAMETERS.md#top) [laws](docs/ENGINE-LAWS.md) [web](https://x.test/a.md) "
        "[here](#top) `[code](docs/GONE.md)`\n```\n[fenced](docs/GONE.md)\n```\n", encoding="utf-8")
    assert dangling(tmp_path) == [("README.md", "docs/ENGINE-LAWS.md")]


def test_a_folder_link_and_a_dangling_anchor_target_are_handled(tmp_path: Path) -> None:
    (tmp_path / "docs" / "reviews").mkdir(parents=True)
    (tmp_path / "docs" / "a.md").write_text("[d](reviews/) [e](reviews/missing/) [f](b.md#x)\n", encoding="utf-8")
    assert dangling(tmp_path) == [("docs/a.md", "b.md#x"), ("docs/a.md", "reviews/missing/")]


def test_every_allowed_external_link_is_still_in_the_design() -> None:
    present = {(f.relative_to(ROOT).as_posix(), t) for f in doc_files() for t in links(f)}
    assert EXTERNAL_TO_REPO <= present, "drop an allowlist row once its link is gone or fixed"
