#!/usr/bin/env python3
"""Choose what a pull request's fast checks run (CI fast pull-request checks).

Usage:
  python scripts/select_pr_tests.py <base> <head> [--budget S] [--root DIR] [--outdir DIR] [--durations FILE]
                                    [--release]                                         print the pytest selection
  python scripts/select_pr_tests.py --areas <base> <head> [--root DIR]                   print `python=true|false` lines

Standard library only. `<base>` and `<head>` are refs or SHAs; the diff is `git diff base...head`. Run it from a checkout
of `head` (CI checks out the pull request's merge commit): the files read for imports are the ones on disk.

SELECTION. Stdout lists, one path per line, the SMOKE set, then every test file the change added or modified, then the
files that depend on the change while they fit a time BUDGET of estimated test seconds that the changed ones count towards
(scripts/test_durations.json: the home server's last full run, seconds per file). Files are taken in this order, the
cheapest first inside each tier, so the same change always gives the same selection:
  1. every test file the change added or modified (still existing), whatever the budget;
  2. `tests/**/test_<leaf>*.py` for every changed module (`agentogami/x/y.py` -> `test_y*`, `scripts/z.py` -> `test_z*`), and
     the test folder that WALKED names for a changed file (the ready connections, whose tests walk the folder);
  3. the test files that read a changed module by its path (`"agentogami/x/y.py"`, the same path in quoted parts joined
     with `/`, or a folder of it and then the rest: `HOSTS = ROOT / "agentogami/hosts"` and `HOSTS / "y.py"`): they check
     the module's text and mostly import nothing from it, and they go before the importers, which often fill the budget;
  4. the test files that import a changed module (`import x.y`, `from x.y import z`, `from x import y`, read from each
     test's syntax tree, plus any test that spells the dotted path, e.g. in `monkeypatch.setattr("x.y.f", ...)`); for a
     changed test helper (`tests/**/x.py`, imported as `tests.**.x`) its importers; for a changed `conftest.py` every test
     beside or below it; for any other changed file under agentogami/, clients/, scripts/, tests/ or .github/, the tests
     that name its path (scripts and workflows: its file name).
A dependent file that does not fit is OMITTED: it is named in summary.md, which the workflow puts on the run's page, and
counted on stderr. Files that need what a hosted runner lacks are never listed (EXCLUDED); a changed one
is named in the summary.

THE CAP. The changed tests run up to CHANGED_CAP_S estimated seconds together, so the job ends before its timeout. Over the
cap the script fails, and the check with it, and says to split the pull request: a green check means the changed tests ran,
but for what the summary names (EXCLUDED files, and tests marked `docker`).
With `--release` (the workflow passes it for a pull request from `dev` into `main`) the ones over the cap are named instead:
a release cannot be split, and each of those tests ran in the pull request that brought it.

WIDE. When more than RELEASE_FILES test files are touched, the changed tests run and no dependents: the budget would cover
too few of them to mean anything.

The script exits 1 when a SMOKE path is missing or the selection is empty.

This is a fast tripwire, not the gate: the full suite, the browser journeys and Docker Compose run on the home server
before a `dev` -> `main` pull request (CLAUDE.md, "Release flow").

THE GATE ITSELF. The workflow runs the pull request's own copy of this script, so a pull request that edits it changes its
own check: say so in its description. A smoke path the pull request deletes or renames is dropped with a warning (the
renamed test is a changed test and runs anyway).

Benchmark: CI aggregator and base-ref gate script <- deepagents@4394bcd .github/workflows/ci.yml:ci_success (L681-840).
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Bump when the command line or the outputs change: a workflow that runs the base ref's copy can check this exact line.
PROTOCOL = 4

# Always run. Each needs nothing but the checkout and git history (no Docker, no image, no network) and is fast; about
# 3 minutes together on the home server (full-run seconds: import contracts 0.9, red board 0.5, docs links 0.4, API surface
# 6.2, contract semver 9.8, tests/contracts 34.8): the layer rules, the red board's manifest, every doc link (a changed
# *.md can only break this and the tests that name it), the public API surface and the frozen contract surface, goldens and
# semver. The tests that read the whole source tree (which module may import the product layer, which module may write which
# table: client boundary 73.4, the writer scans together 38.1) are here because no changed file leads the selection to them.
SMOKE = (
    "tests/test_import_contracts.py",
    "tests/test_red_board.py",
    "tests/retirement/test_docs_links.py",
    "tests/test_api_surface.py",
    "tests/test_contract_semver.py",
    "tests/contracts",
    # they read the whole source tree, so a change anywhere can break them and no import names them
    "tests/test_client_boundary.py",
    "tests/kernel/state/test_state_single_writer.py",
    "tests/kernel/state/test_credential_writer.py",
    "tests/kernel/state/test_task_starter_writer.py",
    "tests/kernel/state/test_trigger_writer.py",
    "tests/kernel/state/test_namespace_writer_scan.py",
    "tests/kernel/state/test_pr_phase_writer.py",
    "tests/kernel/state/test_scratch_knowledge_writer_scan.py",
    "tests/kernel/state/test_erasure_scan_exemption.py",
    # about 9 s; it guards an approval rule (a copy's click decides no card) by reading the source of whoever reaches that code
    "tests/hosts/test_agent_copy_scan.py",
    # 0.1 s; it walks the workflow folder, so a new workflow file breaks it and no path names it
    "tests/test_workflow_contexts.py",
)

# NET-NEW (docs/REFERENCE-PARAMETERS.md has no CI parameters). Estimated seconds of test time for the selection (smoke
# excluded): changed tests first, then dependents while they fit. Measured basis: 40 random files outside the heaviest 65 take
# 322 s at the median and 448 s at the 95th percentile of the full run (5000 draws).
BUDGET_S = 420
# NET-NEW. The most estimated time the changed tests may take together. The largest of the last 45 pull requests changed 1246 s
# of tests. A slow hosted runner took 1.4 times the estimate, so smoke (about 190) and this take at most 35 of the job's 45 minutes.
CHANGED_CAP_S = 1300
# NET-NEW. Estimate for a test file the table does not know (a new file): the full run's mean per file.
UNKNOWN_S = 19.0

# NET-NEW. A pull request that touches more test files than this runs its changed tests and no dependents. Measured on 40
# first-parent merges of main (changed + dependent test files per merge): median 190, p75 about 310, p90 about 610; at 600 the
# time budget covers under a third of the touched tests, so the check does not pretend to cover them.
RELEASE_FILES = 600

DURATIONS_FILE = "scripts/test_durations.json"

# Files that cannot pass on a plain hosted runner: they need a local Docker image, a locally built renderer/egress
# image, a pre-fetched wheel, or paths under ~/agentogami-temp, or they import a helper that does. They read
# AGENTOGAMI_REQUIRE_DOCKER, AGENTOGAMI_0457_*, AGENTOGAMI_TEST_EGRESS_IMAGE, AGENTOGAMI_TEST_RENDERER_* or the temp tree, and
# skip or fail without them. The home server's full suite runs them. tests/test_select_pr_tests.py keeps this list
# complete (it flags a new test that reads them, or imports a helper that does). Found with:
#   grep -rl "AGENTOGAMI_TEST_[A-Z_]*IMAGE\|AGENTOGAMI_0457\|AGENTOGAMI_REQUIRE_DOCKER\|agentogami-temp" tests
EXCLUDED = frozenset(
    {
        "tests/adapters/sandbox_image_acceptance.py",
        "tests/adapters/test_code_sandbox_docker.py",  # builds FROM the local runtime image, by digest (deploy/code-sandbox/Dockerfile)
        "tests/adapters/test_egress_docker.py",  # AGENTOGAMI_TEST_EGRESS_IMAGE
        "tests/adapters/test_renderer_browser.py",  # AGENTOGAMI_TEST_RENDERER_IMAGE
        "tests/adapters/test_renderer_docker.py",  # AGENTOGAMI_TEST_RENDERER_IMAGE / _BROKER_IMAGE / _NSS_DEB
        "tests/capabilities/test_knowledge_column_filter.py",  # renderer image
        "tests/capabilities/test_knowledge_source_lifecycle.py",  # renderer image
        "tests/capabilities/test_quality_own_cases_gate.py",  # local temp paths
        "tests/capabilities/test_task_workspace_literal_guard.py",  # local temp paths
        "tests/hosts/test_build_card_review.py",  # local temp paths
        "tests/hosts/test_code_sandbox_doors_docker.py",  # builds FROM the local runtime image, by digest
        "tests/hosts/test_knowledge_internal_columns_scope.py",  # renderer image
        "tests/hosts/test_knowledge_ocr_docker.py",  # AGENTOGAMI_REQUIRE_DOCKER: builds and runs the OCR image
        "tests/hosts/test_knowledge_replace_remove_scope.py",  # renderer image
        "tests/hosts/test_p97a_read_first.py",  # local temp paths
        "tests/hosts/test_self_test_estimate.py",  # local temp paths
        "tests/kernel/gateway/test_knowledge_internal_columns.py",  # renderer image
        "tests/kernel/gateway/test_knowledge_renderer_native.py",  # renderer image
        "tests/kernel/gateway/test_knowledge_source_replace_remove.py",  # renderer image
        "tests/kernel/runtime/test_long_conversation.py",  # local temp paths
        "tests/kernel/runtime/test_package_installation_reuse.py",  # installer_rig from test_package_installer: AGENTOGAMI_0457_IMAGE / _SIX_WHEEL
        "tests/kernel/runtime/test_package_installer.py",  # AGENTOGAMI_0457_IMAGE / _SIX_WHEEL
        "tests/kernel/runtime/test_task_scope_native.py",  # launcher from test_egress_docker: AGENTOGAMI_TEST_EGRESS_IMAGE
        "tests/hosts/test_home_run_limits.py",  # local temp paths
        "tests/test_trusted_sql_release_checks.py",  # local temp paths
    }
)

# A changed file that is not an importable module is looked up by name in the tests (a golden, a schema, a template, a
# script run by path, a workflow another test reads) when it lives under one of these.
NAMED_ROOTS = ("agentogami/", "clients/", "scripts/", "tests/", ".github/")

TEST_FILE = re.compile(r"test_[^/]*\.py$")

# --- areas (the `changes` job) ------------------------------------------------------------------------------------------

# Python runs UNLESS every changed file is skippable. A file is skippable only if it matches one of these AND no test
# names it AND it is not a listed exception. A false "run" costs minutes; a false "skip" lets breakage through.
PYTHON_ALWAYS = frozenset({"ui/src/api/generated.ts", "docs/refactor/progress.md"})
# Only these ui files can be skipped: styles, images, fonts, docs, and anything under node_modules or dist. Every other ui
# file (code, json, html, config, lockfiles, e2e specs) can be read by a Python test or changes what is built, so Python runs.
UI_SKIP = re.compile(r"^ui/(.*/)?(node_modules|dist)/|\.(css|scss|svg|png|jpg|jpeg|gif|webp|avif|ico|woff|woff2|ttf|otf|md)$")
# Link-checked by tests/retirement/test_docs_links.py (SCOPE there): a changed .md in these breaks that test.
MD_SCOPE = re.compile(r"^(README\.md|docs/.*|clients/.*)$")


# Python-owned trees: a stray .md there is data for a test or the package, never skippable.
PYTHON_TREES = ("agentogami/", "tests/", "scripts/", "sdk/", "deploy/", "examples/", "tools/", ".github/", "packages/")


def python_candidate(path: str) -> bool:
    """Could this changed file be skippable at all (before asking whether a test names it)?"""
    if path in PYTHON_ALWAYS:
        return False
    if path.startswith("site/"):
        return True
    if path.startswith("ui/"):
        return bool(UI_SKIP.search(path))
    if path.endswith(".md"):
        return not MD_SCOPE.match(path) and not path.startswith(PYTHON_TREES)
    return False


def area_flags(changed: list[str], names_a_test) -> dict[str, bool]:
    """`names_a_test(path)` -> whether some test spells the path (or, for a doc, its file name). Python runs unless EVERY
    changed file is a skippable candidate that no test names."""
    return {
        "python": any(not (python_candidate(p) and not names_a_test(p)) for p in changed),
        "ui": any(re.match(r"^(ui|packages/brand)/", p) for p in changed),
        "site": any(re.match(r"^(site|packages/brand|ui/public)/", p) for p in changed),
        "workflows": any(p.startswith(".github/") for p in changed),
    }


# --- git ----------------------------------------------------------------------------------------------------------------


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotePath=false", *args], capture_output=True, text=True, encoding="utf-8"
    )
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def changed_files(root: Path, base: str, head: str) -> tuple[list[str], set[str]]:
    """Paths changed on `head` since it left `base` (`git diff base...head`), and the ones among them it deleted. A rename
    counts as a delete of the old path and an add of the new one (`--no-renames`), NUL-separated so no name is mangled."""
    out = git(root, "diff", "--name-status", "--no-renames", "-z", f"{base}...{head}").split("\0")
    changed, deleted = [], set()
    for status, name in zip(out[0::2], out[1::2]):
        changed.append(name)
        if status.startswith("D"):
            deleted.add(name)
    return changed, deleted


def module_of(path: str) -> str | None:
    """The dotted module a changed source file defines: agentogami/x/y.py -> agentogami.x.y; x/__init__.py -> agentogami.x;
    clients/brain/src/brain/z.py -> brain.z. None for a file that is no importable module."""
    parts = path.split("/")
    if not path.endswith(".py"):
        return None
    if parts[0] == "agentogami":
        pass
    elif parts[0] == "clients" and len(parts) > 4 and parts[2] == "src":
        parts = parts[3:]
    else:
        return None
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if parts else None


def all_test_files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix() for p in (root / "tests").rglob("test_*.py") if "__pycache__" not in p.parts
    )


# `"agentogami" / "x"` in a test is the path `"agentogami/x"`.
JOINED = re.compile(r"""['"]\s*/\s*['"]""")
DOTTED = re.compile(r"(?<![\w.])(?:agentogami|brain|tests)(?:\.\w+)*")


def _spells(text: str, needle: str) -> bool:
    return needle in text and bool(re.search(r"(?<![\w.-])" + re.escape(needle) + r"(?![\w-])", text))


class Importers:
    """Which test files import or name which module, read once from each test's source.

    A test "has" a dotted name when its syntax tree imports it (`import a.b`, `from a import b` gives `a.b`) or its text
    spells it (`"a.b.f"` in a `monkeypatch.setattr`), and then also every parent of it (`a.b.f` has `a.b` and `a`),
    because importing a module imports its packages.
    """

    def __init__(self, root: Path, tests: list[str]) -> None:
        self._texts: dict[str, str] = {}
        self._joined: dict[str, str] = {}  # the same, each path in quoted parts written as one
        self._by_module: dict[str, set[str]] = {}
        for name in tests:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
            self._texts[name] = text
            self._joined[name] = JOINED.sub("/", text)
            dotted = set(DOTTED.findall(text)) | self._imported(text, name)
            for full in dotted:
                parts = full.split(".")
                for size in range(1, len(parts) + 1):
                    self._by_module.setdefault(".".join(parts[:size]), set()).add(name)

    @staticmethod
    def _imported(text: str, path: str) -> set[str]:
        names: set[str] = set()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return names
        package = path.rsplit("/", 1)[0].split("/")  # tests/adapters/test_x.py -> tests.adapters
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # `from .helper import x` / `from . import helper`, resolved against the test's own package
                    base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                    module = ".".join([*base, *([node.module] if node.module else [])])
                elif node.module:
                    module = node.module
                else:
                    continue
                names.add(module)
                names.update(f"{module}.{alias.name}" for alias in node.names)
        return names

    def naming(self, needle: str) -> set[str]:
        """Tests whose text spells `needle` as a path or file name: `scripts/x.py`, `'.github/workflows/ci.yml'` and
        `ROOT / "x.py"` all count; `prefix_x.py` and `x.pyc` do not."""
        return {name for name, text in self._texts.items() if _spells(text, needle)}

    def reading(self, path: str) -> set[str]:
        """Tests that spell the path of a module: whole, in joined parts, or a folder of it and, as a string of its own, the
        rest. The file name alone does not count: many tests write a `tool.py` of their own."""
        parts = path.split("/")
        splits = [("/".join(parts[:i]), re.compile(f"""['"]{re.escape("/".join(parts[i:]))}['"]""")) for i in range(1, len(parts))]
        found = set()
        for name, text in self._joined.items():
            if parts[-1] not in text:
                continue
            if _spells(text, path) or any(rest.search(text) and _spells(text, folder) for folder, rest in splits):
                found.add(name)
        return found

    def importing(self, module: str) -> set[str]:
        return set(self._by_module.get(module, ()))


# --- the plan -----------------------------------------------------------------------------------------------------------


def load_durations(root: Path, path: Path | None = None) -> dict[str, float]:
    path = path or root / DURATIONS_FILE
    if not path.is_file():
        return {}
    return {k: float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k.startswith("tests/")}


def head_exclusions(root: Path) -> frozenset[str]:
    """The EXCLUDED set of the checkout's own copy of this script (the pull request's), read without importing it. When the
    base copy runs, the head's entries are honoured too: a pull request that adds a test needing a local image can say so."""
    path = root / "scripts" / "select_pr_tests.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(x, ast.Name) and x.id == "EXCLUDED" for x in node.targets):
                call = node.value  # frozenset({...})
                return frozenset(str(v) for v in ast.literal_eval(call.args[0]))
    except (OSError, SyntaxError, ValueError, AttributeError, IndexError):
        pass
    return frozenset()


class Plan:
    """What the change selects. `main` runs (every changed test, then the dependents that fit the budget), `omitted` does not,
    `over_cap` is the changed ones among those, `collect` is every changed test and dependent."""

    def __init__(self, smoke: list[str]) -> None:
        self.smoke = smoke
        self.main: list[str] = []
        self.omitted: list[str] = []
        self.over_cap: list[str] = []
        self.cannot_run: list[str] = []  # changed tests on the exclusion list
        self.changed_s = 0.0  # the changed tests' estimate, whether they fit the cap or not
        self.collect: list[str] = []
        self.warnings: list[str] = []  # visible changes to the gate itself (smoke dropped, head-only exclusions)
        self.mode = "normal"  # or "wide" (more than RELEASE_FILES touched): the changed tests and no dependents
        self.main_s = 0.0
        self.wanted = 0  # how many files the change touches, before the budget
        self.notice: str | None = None


# A lock that records the hashes of other files, and the test that checks it is current: a change to any file it records runs
# that test (a root file such as THIRD_PARTY_NOTICES.md is looked up by no other rule, and the test reads the lock, not the file).
LOCKS = {"agentogami/adapters/renderer-assets/inputs.lock.json": "tests/test_renderer_release_inputs.py"}

# Files whose tests walk a whole folder, or read them through the module that loads them, so no test spells a new file's path:
# a change to the file, or to anything in the folder, runs every test of the test folder named beside it. Without this a pull
# request that only adds a ready connection (one data file) is green although nothing read the entry.
WALKED = {
    "agentogami/data/connections": "tests/connections",
    "agentogami/schemas/connection-entry.schema.json": "tests/connections",
    "scripts/check_connection_entry.py": "tests/connections",
}


def _dependents(root: Path, changed: list[str], deleted: set[str], tests: list[str]):
    """(tier 2 files named after a changed module, or in a folder WALKED names; tier 3 files that read one by its path; tier 4
    files that import a changed module or name another changed file)."""
    leaf_named: set[str] = set()
    by_path: set[str] = set()
    by_import: set[str] = set()
    importers: Importers | None = None
    for name in changed:
        if name.startswith("tests/") and TEST_FILE.search(name):
            continue  # tier 1
        if name.startswith("tests/") and name.endswith("/conftest.py"):
            folder = name[: -len("conftest.py")]
            by_import |= {t for t in tests if t.startswith(folder)}
            continue
        module = module_of(name)
        if module is None and name.startswith("tests/") and name.endswith(".py"):
            module = name[:-3].replace("/", ".").removesuffix(".__init__")
        if module is None and not name.startswith(NAMED_ROOTS):
            continue
        if importers is None:
            importers = Importers(root, tests)
        if module is not None:
            by_path |= importers.reading(name)
            by_import |= importers.importing(module)
            leaf = module.rsplit(".", 1)[-1]
        else:
            by_import |= importers.naming(Path(name).name if name.startswith(("scripts/", ".github/")) else name)
            leaf = Path(name).stem if name.startswith("scripts/") and name.endswith(".py") else None
        if leaf:
            leaf_named |= {t for t in tests if Path(t).name.startswith(f"test_{leaf}")}
    for source, folder in WALKED.items():
        if any(name == source or name.startswith(source + "/") for name in changed):
            leaf_named |= {t for t in tests if t.startswith(folder + "/")}
    for lock, check in LOCKS.items():
        try:
            recorded = json.loads((root / lock).read_text(encoding="utf-8"))["sources"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if check in tests and any(name in recorded for name in changed):
            by_import.add(check)
    return leaf_named, by_path, by_import


def plan_for(
    root: Path,
    base: str,
    head: str,
    budget: float = BUDGET_S,
    durations_file: Path | None = None,
) -> Plan:
    changed, deleted = changed_files(root, base, head)
    tests = all_test_files(root)
    durations = load_durations(root, durations_file)
    estimate = lambda name: durations.get(name, UNKNOWN_S)  # noqa: E731

    head_only = head_exclusions(root) - EXCLUDED
    excluded = EXCLUDED | head_only
    touched = {n for n in changed if n.startswith("tests/") and TEST_FILE.search(n) and n not in deleted}
    direct = touched - excluded
    leaf_named, by_path, by_import = _dependents(root, changed, deleted, tests)
    leaf_named = (leaf_named - excluded) - direct
    by_path = (by_path - excluded) - direct - leaf_named
    by_import = (by_import - excluded) - direct - leaf_named - by_path

    # A smoke path the pull request deletes or renames away is dropped, loudly; any other missing path stays and fails.
    smoke, warnings = [], []
    if head_only:
        warnings.append(
            "Exclusions added by this pull request's copy of scripts/select_pr_tests.py (not in the base copy): "
            + ", ".join(f"`{n}`" for n in sorted(head_only))
        )
    for s in SMOKE:
        gone = not (root / s).exists() and any(d == s or d.startswith(s + "/") for d in deleted)
        if gone:
            warnings.append(f"Smoke path `{s}` is deleted or renamed by this pull request and is dropped from the smoke set.")
        else:
            smoke.append(s)
    covered = [s for s in smoke if (root / s).is_dir()]
    in_smoke = lambda t: t in smoke or any(t.startswith(d + "/") for d in covered)  # noqa: E731

    plan = Plan(smoke)
    plan.warnings = warnings
    plan.cannot_run = sorted(touched & excluded)
    ordered: list[tuple[int, str]] = []
    seen: set[str] = set()
    for tier, files in enumerate((direct, leaf_named, by_path, by_import)):
        for name in sorted(files, key=lambda n: (estimate(n), n)):
            if name in seen or in_smoke(name):
                continue
            seen.add(name)
            ordered.append((tier, name))
    plan.wanted = len(ordered)
    if plan.wanted > RELEASE_FILES:
        plan.mode = "wide"
    changed_tests = [name for tier, name in ordered if tier == 0]
    plan.changed_s = sum(map(estimate, changed_tests))
    for tier, name in ordered:
        plan.collect.append(name)
        est = estimate(name)
        fits = plan.main_s + est <= (CHANGED_CAP_S if tier == 0 else budget)
        if fits and (tier == 0 or plan.mode == "normal"):
            plan.main.append(name)
            plan.main_s += est
        else:
            plan.omitted.append(name)
            if tier == 0:
                plan.over_cap.append(name)
    plan.main.sort()
    plan.collect.sort()
    if plan.omitted:
        ran = "all of those run" if not plan.over_cap else f"{len(plan.over_cap)} of those are over the {CHANGED_CAP_S} s cap"
        why = (
            f"The change touches {plan.wanted} test files, more than {RELEASE_FILES}, so no dependent ones are added"
            if plan.mode == "wide"
            else f"Dependent ones are added while the estimate stays within {budget:.0f} s"
        )
        plan.notice = (
            f"select_pr_tests: {plan.wanted} test files touch this change. {len(changed_tests)} of them are tests this pull "
            f"request changes, and {ran}. {why}: {len(plan.main)} run here (estimated {plan.main_s:.0f} s), "
            f"{len(plan.omitted)} are not run here. The home server's full suite runs them before the dev -> main pull request."
        )
    return plan


def summary_markdown(plan: Plan) -> str:
    lines = ["### Test selection", ""]
    lines.append(
        f"{plan.wanted} test files touch this change: {len(plan.main)} run here (estimated {plan.main_s:.0f} s), "
        f"{len(plan.omitted)} not run."
    )
    for warning in plan.warnings:
        lines += ["", f"> **Gate change:** {warning}"]
    if plan.notice:
        lines += ["", f"> {plan.notice}"]
    if plan.cannot_run:
        lines += ["", "Changed by this pull request, but a hosted runner cannot run them (EXCLUDED in scripts/select_pr_tests.py):"]
        lines += [f"- `{n}`" for n in plan.cannot_run]
    if plan.omitted:
        lines += ["", "Not run here (the home server's full suite runs them):"]
        lines += [f"- `{n}`" for n in plan.omitted[:60]]
        if len(plan.omitted) > 60:
            lines.append(f"- ... and {len(plan.omitted) - 60} more")
    lines += ["", "Run: " + ", ".join(f"`{p}`" for p in plan.smoke + plan.main)]
    return "\n".join(lines) + "\n"


def check_closed(root: Path, plan: Plan) -> None:
    """Fail closed: a missing smoke path (one the pull request did not delete or rename: plan_for dropped those, with a warning)
    or an empty selection must never fall through to pytest's `testpaths`."""
    missing = [s for s in plan.smoke if not (root / s).exists()]
    if missing:
        raise SystemExit(f"select_pr_tests: smoke path(s) missing: {', '.join(missing)}")
    if not plan.smoke + plan.main:
        raise SystemExit("select_pr_tests: the selection is empty")


def areas(root: Path, base: str, head: str) -> dict[str, str]:
    changed, deleted = changed_files(root, base, head)
    importers: list[Importers] = []

    def names_a_test(path: str) -> bool:
        if not importers:
            importers.append(Importers(root, all_test_files(root)))
        needles = {path} | ({Path(path).name} if path.endswith(".md") else set())
        return any(importers[0].naming(n) for n in needles)

    flags = area_flags(changed, names_a_test)
    return {k: str(v).lower() for k, v in flags.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--areas", action="store_true", help="print which areas changed instead of a selection")
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--budget", type=float, default=BUDGET_S, help="estimated seconds of test time for the selection")
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository (default: this checkout)")
    parser.add_argument("--outdir", type=Path, help="also write selection.txt, collect.txt and summary.md here")
    parser.add_argument("--durations", type=Path, help="the durations table to use (default: the checkout's own)")
    parser.add_argument("--release", action="store_true", help="a dev -> main release pull request: changed tests over the cap are named, not a failure")
    args = parser.parse_args(argv)
    if args.areas:
        for key, value in areas(args.root, args.base, args.head).items():
            print(f"{key}={value}")
        return 0
    plan = plan_for(args.root, args.base, args.head, args.budget, durations_file=args.durations)
    check_closed(args.root, plan)
    if plan.over_cap:
        over = (
            f"the tests this pull request changes take an estimated {plan.changed_s:.0f} s, more than the {CHANGED_CAP_S} s this "
            f"check runs. {len(plan.over_cap)} of them would not run"
        )
        if not args.release:
            raise SystemExit(
                f"::error::select_pr_tests: {over}. Split the pull request, or correct {DURATIONS_FILE} when an estimate is wrong."
            )
        print(f"::warning::select_pr_tests: {over}: {', '.join(plan.over_cap)}", file=sys.stderr)
    for warning in plan.warnings:
        print(f"select_pr_tests: gate change: {warning}", file=sys.stderr)
    if plan.notice:
        print(plan.notice, file=sys.stderr)
    selection = plan.smoke + plan.main
    if args.outdir:
        args.outdir.mkdir(parents=True, exist_ok=True)
        (args.outdir / "selection.txt").write_text("\n".join(selection) + "\n", encoding="utf-8")
        (args.outdir / "collect.txt").write_text("".join(f"{n}\n" for n in plan.collect), encoding="utf-8")
        (args.outdir / "summary.md").write_text(summary_markdown(plan), encoding="utf-8")
    print("\n".join(selection))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
