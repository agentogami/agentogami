"""No source file cites a documentation folder that is not in this repository.

A comment such as "see docs/<folder>/<file>" is only useful when the reader can open it. This test
walks the source folders and fails on a citation of `docs/<folder>/...` whose folder does not exist
under `docs/`. The reason belongs in the comment itself, in one sentence.

A file may be listed in `ALLOWED` with its reason: the citation there is data, not a pointer for the
reader.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("agentogami", "clients", "ui/src", "tests", "scripts", "examples", "docs")
SUFFIXES = frozenset({
    ".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".md", ".yaml", ".yml", ".toml", ".txt", ".sh", ".css",
    ".html", ".tmpl", ".sql",
})
SKIPPED_DIRS = frozenset({".venv", "node_modules", "__pycache__", "dist", ".git"})
# `docs/<folder>/`, not part of a longer path or a URL (`site/docs/x/`, `https://host/docs/x/`).
CITED = re.compile(r"(?<![A-Za-z0-9_./-])docs/([A-Za-z0-9_-]+)/")

# path (relative to the repository) -> why its citations stay
ALLOWED: dict[str, str] = {
    "tests/test_doc_folder_citations.py": "this test's own examples",
    "clients/brain/src/brain/data/engine-table.json":
        "generated data: each verdict names the maintainers' review document it came from, as its record of origin",
    "scripts/make_engine_table.py": "the generator of that table: its inputs are the same review documents, read only where they exist",
    "clients/brain/src/brain/ext/research.py":
        "text the tool returns names the review ledger by its path; changing it changes the tool's output",
    "clients/brain/src/brain/designer_ops.py":
        "a docstring that is the tool's schema description at one rollback prompt version; changing it changes that compiled agent",
    "scripts/select_pr_tests.py":
        "a path of the maintainers' assembled tree that selects the whole Python suite when it changes; it never matches here",
    "tests/test_select_pr_tests.py": "the test of that selection rule",
}


def missing_folder_citations(root: Path, allowed: dict[str, str] | None = None) -> list[tuple[str, int, str]]:
    """Every `(file, line number, folder)` where a scanned file cites `docs/<folder>/` and `docs/<folder>` is no folder."""
    allowed = ALLOWED if allowed is None else allowed
    present = {p.name for p in (root / "docs").iterdir() if p.is_dir()} if (root / "docs").is_dir() else set()
    found: list[tuple[str, int, str]] = []
    for top in SCANNED:
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.suffix not in SUFFIXES or not path.is_file() or SKIPPED_DIRS & set(path.relative_to(root).parts):
                continue
            name = path.relative_to(root).as_posix()
            if name in allowed:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
                for folder in CITED.findall(line):
                    if folder not in present:
                        found.append((name, number, folder))
    return found


def test_no_file_cites_a_documentation_folder_that_is_not_here() -> None:
    found = missing_folder_citations(ROOT)
    shown = "\n".join(f"  {name}:{number} cites docs/{folder}/" for name, number, folder in found[:40])
    assert not found, (
        f"{len(found)} citation(s) of a documentation folder that is not in this repository. "
        f"Put the reason in the comment itself, in one sentence:\n{shown}"
    )


def test_every_allowed_file_exists_and_still_cites_a_missing_folder() -> None:
    for name, reason in ALLOWED.items():
        assert reason.strip(), name
        assert (ROOT / name).is_file(), f"{name} is listed in ALLOWED but is not a file"
        others = {k: v for k, v in ALLOWED.items() if k != name}
        assert any(found == name for found, _, _ in missing_folder_citations(ROOT, allowed=others)), (
            f"{name} no longer cites a missing folder: remove it from ALLOWED"
        )


def test_the_check_finds_a_citation_and_accepts_a_folder_that_exists(tmp_path: Path) -> None:
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "agentogami").mkdir()
    (tmp_path / "agentogami" / "a.py").write_text(
        "# see docs/guides/start.md\n"            # the folder exists
        "# see docs/notes/2020-plan.md\n"         # it does not
        "URL = 'https://example.test/docs/notes/x'\n"   # a URL, not a path in this repository
        "# docs/QUICKSTART.md is a file, not a folder\n",
        encoding="utf-8",
    )
    assert missing_folder_citations(tmp_path, allowed={}) == [("agentogami/a.py", 2, "notes")]
    assert missing_folder_citations(tmp_path, allowed={"agentogami/a.py": "data"}) == []
