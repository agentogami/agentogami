"""scripts/select_pr_tests.py: what the fast pull-request checks run and when. Offline; real git in a temp repo."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("select_pr_tests", ROOT / "scripts" / "select_pr_tests.py")
sel = importlib.util.module_from_spec(_spec)
sys.modules["select_pr_tests"] = sel
_spec.loader.exec_module(sel)

SMOKE = list(sel.SMOKE)
TEST_BODY = "def test_it():\n    pass\n"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True)
    return done.stdout


class Repo:
    """A throwaway repository: write files, commit them on `main`, then change things on `feature` and select."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.durations: dict[str, float] = {}
        _git(path, "init", "-q", "-b", "main")

    def write(self, name: str, text: str = "") -> None:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def estimate(self, **seconds: float) -> None:
        """Estimated seconds by test file (`tests/test_a.py` is passed as test_a=...)."""
        for stem, value in seconds.items():
            self.durations[f"tests/{stem}.py"] = value
        self.write("scripts/test_durations.json", json.dumps(self.durations))

    def commit(self, message: str = "c") -> None:
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "-m", message)

    def feature(self) -> None:
        _git(self.path, "checkout", "-q", "-b", "feature")

    def land(self) -> None:
        """Move what is on `feature` into `main` and start `feature` again from there."""
        _git(self.path, "checkout", "-q", "main")
        _git(self.path, "merge", "-q", "--ff-only", "feature")
        _git(self.path, "checkout", "-q", "-B", "feature")

    def plan(self, **kw):
        return sel.plan_for(self.path, "main", "feature", **kw)

    def areas(self) -> dict[str, str]:
        return sel.areas(self.path, "main", "feature")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    r = Repo(tmp_path)
    for name in SMOKE:
        if name.endswith(".py"):
            r.write(name, TEST_BODY)
        else:
            r.write(f"{name}/test_a.py", TEST_BODY)
    r.write("agentogami/__init__.py")
    r.write("agentogami/x/__init__.py")
    r.write("agentogami/x/y.py", "VALUE = 1\n")
    r.write("agentogami/x/z.py", "VALUE = 2\n")
    r.write("clients/brain/src/brain/__init__.py")
    r.write("clients/brain/src/brain/guards.py", "VALUE = 3\n")
    r.write("tests/test_plain_import.py", "import agentogami.x.y\n\n" + TEST_BODY)
    r.write("tests/test_from_import.py", "from agentogami.x.y import VALUE\n\n" + TEST_BODY)
    r.write("tests/test_from_package.py", "from agentogami.x import y\n\n" + TEST_BODY)
    r.write("tests/test_lazy_import.py", "def test_it():\n    from agentogami.x import y\n")
    r.write("tests/test_patched.py", 'def test_it(monkeypatch):\n    monkeypatch.setattr("agentogami.x.y.VALUE", 2)\n')
    r.write("tests/test_other_module.py", "from agentogami.x.z import VALUE\n\n" + TEST_BODY)
    r.write("tests/test_unrelated.py", TEST_BODY)
    r.write("tests/test_y_named_after_it.py", TEST_BODY)
    r.write("tests/test_brain_user.py", "from brain.guards import VALUE\n\n" + TEST_BODY)
    r.write("scripts/tool.py", "X = 1\n")
    r.write("tests/test_tool_named.py", TEST_BODY)
    r.write("tests/test_runs_tool.py", 'import subprocess\nTOOL = "scripts/tool.py"\n\n' + TEST_BODY)
    r.write("tests/test_reads_workflow.py", "P = '.github/workflows/ci.yml'\n\n" + TEST_BODY)
    r.write(".github/workflows/ci.yml", "name: CI\n")
    r.write("CHANGELOG.md", "x\n")
    r.write("docs/guide.md", "x\n")
    r.write("notes/loose.md", "x\n")
    r.commit("base")
    r.feature()
    return r


def chosen(plan) -> list[str]:
    return plan.main


# --- selection ----------------------------------------------------------------------------------------------------------


def test_nothing_changed_runs_the_smoke_set_only(repo):
    repo.write("docs/note.md", "x")
    repo.commit()
    plan = repo.plan()
    assert plan.smoke == SMOKE and plan.main == [] and plan.collect == [] and plan.notice is None


def test_a_changed_test_file_is_selected_and_an_untouched_one_is_not(repo):
    repo.write("tests/test_unrelated.py", "def test_it():\n    assert True\n")
    repo.commit()
    plan = repo.plan()
    assert plan.main == ["tests/test_unrelated.py"] and plan.notice is None


def test_a_new_test_file_in_a_new_folder_is_selected(repo):
    repo.write("tests/newarea/test_new.py", TEST_BODY)
    repo.commit()
    assert repo.plan().main == ["tests/newarea/test_new.py"]


def test_a_changed_module_selects_every_test_that_imports_it_and_the_ones_named_after_it(repo):
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    plan = repo.plan()
    assert plan.notice is None
    assert plan.main == [
        "tests/test_from_import.py",  # from agentogami.x.y import VALUE
        "tests/test_from_package.py",  # from agentogami.x import y
        "tests/test_lazy_import.py",  # the same, inside a function
        "tests/test_patched.py",  # the dotted path in a string
        "tests/test_plain_import.py",  # import agentogami.x.y
        "tests/test_y_named_after_it.py",  # tests/**/test_<module>*.py
    ]


def test_a_package_init_selects_what_imports_the_package_or_anything_in_it(repo):
    repo.write("agentogami/x/__init__.py", "# changed\n")
    repo.commit()
    got = set(repo.plan().main)
    assert {"tests/test_from_package.py", "tests/test_other_module.py", "tests/test_plain_import.py"} <= got
    assert "tests/test_unrelated.py" not in got and "tests/test_brain_user.py" not in got


def test_a_changed_client_module_maps_from_its_src_folder(repo):
    repo.write("clients/brain/src/brain/guards.py", "VALUE = 4\n")
    repo.commit()
    assert repo.plan().main == ["tests/test_brain_user.py"]


def test_a_single_part_module_name_registers(repo):
    # `agentogami/__init__.py` is the module `agentogami`; every test that imports anything from it depends on it
    repo.write("agentogami/__init__.py", "# changed\n")
    repo.commit()
    plan = repo.plan()
    assert {"tests/test_plain_import.py", "tests/test_other_module.py"} <= set(plan.collect)
    repo.estimate(**{p.removeprefix("tests/").removesuffix(".py"): 200 for p in plan.collect})
    plan = repo.plan()
    assert plan.omitted and plan.notice and "not run here" in plan.notice


def test_a_script_is_found_by_its_quoted_path_and_by_the_tests_named_after_it(repo):
    repo.write("scripts/tool.py", "X = 2\n")
    repo.commit()
    plan = repo.plan()
    # test_runs_tool.py spells "scripts/tool.py"; test_tool_named.py is named after the script (test_<stem>*.py)
    assert plan.main == ["tests/test_runs_tool.py", "tests/test_tool_named.py"]


def test_a_workflow_is_found_by_the_tests_that_spell_its_path_in_quotes(repo):
    repo.write(".github/workflows/ci.yml", "name: CI 2\n")
    repo.commit()
    assert repo.plan().main == ["tests/test_reads_workflow.py"]


def test_a_changed_data_file_selects_the_tests_that_name_its_path(repo):
    repo.write("agentogami/data/card-graph.json", "{}")
    repo.write("tests/test_reads_data.py", 'P = "agentogami/data/card-graph.json"\n\n' + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("agentogami/data/card-graph.json", '{"a": 1}')
    repo.commit()
    assert repo.plan().main == ["tests/test_reads_data.py"]


@pytest.mark.parametrize("reads", [
    'SOURCE = ROOT / "agentogami/x/y.py"',  # the whole path
    "SOURCE = ROOT / 'agentogami' / 'x' / 'y.py'",  # the path in parts
    "SOURCE = (ROOT /\n          'agentogami' / 'x' / 'y.py')",  # the same over two lines
    "FOLDER = ROOT / 'agentogami/x'\nSOURCE = FOLDER / 'y.py'",  # a folder, then the file name in it
    "PACKAGE = ROOT / 'agentogami'\nSOURCES = ['x/y.py']",  # a folder, then the rest of the path
])
def test_a_changed_module_selects_a_test_that_reads_its_file_by_path(repo, reads):
    repo.write("tests/test_reads_source.py", reads + "\n\n" + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    assert "tests/test_reads_source.py" in repo.plan().main
    repo.land()
    repo.write("agentogami/x/z.py", "VALUE = 99\n")
    repo.commit()
    assert "tests/test_reads_source.py" not in repo.plan().collect


def test_a_file_name_without_its_folder_is_no_path(repo):
    """Many tests write a `y.py` of their own: the name alone says nothing about agentogami/x/y.py."""
    repo.write("tests/test_writes_its_own.py", "NAMES = ['y.py', 'other/x/y.py']\n\n" + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    assert "tests/test_writes_its_own.py" not in repo.plan().collect


def test_a_test_that_reads_the_file_goes_before_the_ones_that_only_import_it(repo):
    """The importers of a central module fill the budget, so a test that reads the module's text must not queue behind them."""
    repo.write("tests/test_reads_source.py", "SOURCE = 'agentogami/x/y.py'\n\n" + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    repo.estimate(test_reads_source=50, test_plain_import=40, test_from_import=40, test_from_package=40,
                  test_lazy_import=40, test_patched=40, test_y_named_after_it=10)
    plan = repo.plan(budget=100)
    assert {"tests/test_reads_source.py", "tests/test_y_named_after_it.py"} <= set(plan.main)
    assert "tests/test_plain_import.py" in plan.omitted


def test_a_file_a_lock_records_selects_the_test_that_checks_the_lock(repo):
    """THIRD_PARTY_NOTICES.md changed and the renderer lock that records its hash went stale on dev: a root file is looked up by no
    test, and the lock's test reads the lock, not the file. Each file a lock records now selects that lock's test."""
    lock, check = next(iter(sel.LOCKS.items()))
    repo.write(lock, json.dumps({"sources": {"THIRD_PARTY_NOTICES.md": "0" * 64, "agentogami/x/z.py": "1" * 64}}))
    repo.write(check, TEST_BODY)
    repo.write("THIRD_PARTY_NOTICES.md", "notices\n")
    repo.commit("base2")
    repo.land()
    repo.write("THIRD_PARTY_NOTICES.md", "notices and one more\n")
    repo.commit()
    assert repo.plan().main == [check]
    repo.write("agentogami/x/z.py", "VALUE = 3\n")
    repo.commit()
    assert check in repo.plan().main


@pytest.mark.parametrize("name", [
    "agentogami/data/connections/new_system.yaml", "agentogami/schemas/connection-entry.schema.json",
    "scripts/check_connection_entry.py"])
def test_a_ready_connection_selects_the_tests_that_read_its_whole_folder(repo, name):
    """A pull request that only added a connection entry was green although the entry was incomplete: the entry's tests walk the
    folder, so no test names the new file."""
    repo.write("tests/connections/test_every_entry.py", TEST_BODY)
    repo.write("tests/connections/test_the_check.py", TEST_BODY)
    repo.write("tests/hosts/test_other.py", TEST_BODY)
    repo.commit()
    repo.land()
    repo.write(name, "slug: new_system\n")
    repo.commit()
    assert chosen(repo.plan()) == ["tests/connections/test_every_entry.py", "tests/connections/test_the_check.py"]


def test_a_data_file_beside_the_ready_connections_does_not_select_their_tests(repo):
    repo.write("tests/connections/test_every_entry.py", TEST_BODY)
    repo.commit()
    repo.land()
    repo.write("agentogami/data/connections_old/x.yaml", "a: 1\n")
    repo.commit()
    assert chosen(repo.plan()) == []


def test_every_path_and_folder_the_whole_folder_rule_names_exists():
    for source, folder in sel.WALKED.items():
        assert (ROOT / source).exists(), source
        assert list((ROOT / folder).glob("test_*.py")), folder


def test_a_changed_conftest_selects_the_tests_beside_and_below_it(repo):
    repo.write("tests/area/conftest.py", "# changed\n")
    repo.write("tests/area/test_a.py", TEST_BODY)
    repo.write("tests/area/deeper/test_b.py", TEST_BODY)
    repo.commit()
    assert repo.plan().main == ["tests/area/deeper/test_b.py", "tests/area/test_a.py"]


def test_a_changed_test_helper_selects_the_tests_that_import_it(repo):
    repo.write("tests/kernel_builds.py", "VALUE = 1\n")
    repo.write("tests/test_uses_helper.py", "from tests.kernel_builds import VALUE\n\n" + TEST_BODY)
    repo.write("tests/area/helper.py", "VALUE = 1\n")
    repo.write("tests/area/test_relative.py", "from .helper import VALUE\n\n" + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("tests/kernel_builds.py", "VALUE = 2\n")
    repo.write("tests/area/helper.py", "VALUE = 2\n")
    repo.commit()
    assert repo.plan().main == ["tests/area/test_relative.py", "tests/test_uses_helper.py"]


# --- the time budget ----------------------------------------------------------------------------------------------------


def test_the_budget_fills_changed_tests_first_then_named_after_then_importers_cheapest_first(repo):
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.write("tests/test_changed.py", TEST_BODY)
    repo.commit()
    repo.estimate(test_changed=100, test_y_named_after_it=100, test_plain_import=50, test_from_import=40,
                  test_from_package=30, test_lazy_import=20, test_patched=10)
    plan = repo.plan(budget=300)
    # changed (100) + named after (100) = 200; then importers cheapest first: 10, 20, 30 = 60 -> 260; 40 would make 300 fits too
    assert plan.main == ["tests/test_changed.py", "tests/test_from_import.py", "tests/test_from_package.py",
                         "tests/test_lazy_import.py", "tests/test_patched.py", "tests/test_y_named_after_it.py"]
    assert plan.omitted == ["tests/test_plain_import.py"] and plan.main_s == 300
    assert "1 are not run here" in plan.notice and "full suite" in plan.notice
    # deterministic: the same change gives the same plan
    again = repo.plan(budget=300)
    assert (again.main, again.omitted) == (plan.main, plan.omitted)


def test_a_dependent_that_does_not_fit_is_omitted_but_still_collected(repo):
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    repo.estimate(test_plain_import=500)
    plan = repo.plan(budget=100)
    assert "tests/test_plain_import.py" in plan.omitted and "tests/test_plain_import.py" in plan.collect
    assert "tests/test_plain_import.py" not in plan.main


def test_a_changed_test_bigger_than_the_remaining_budget_still_runs(repo, tmp_path, capsys):
    """The change's own tests are the ones that must run: they were left to a job the workflow does not have, so none ran them."""
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.write("tests/test_slow_one.py", TEST_BODY)
    repo.write("tests/test_small.py", TEST_BODY)
    repo.commit()
    repo.estimate(test_slow_one=800, test_small=5)
    out = tmp_path / "out"
    assert sel.main(["main", "feature", "--root", str(repo.path), "--outdir", str(out)]) == 0
    stdout, stderr = capsys.readouterr()
    assert stdout.split() == [*SMOKE, "tests/test_slow_one.py", "tests/test_small.py"]
    plan = repo.plan()
    assert "tests/test_plain_import.py" in plan.omitted  # the changed ones took the budget: nothing is added beside them
    for text in (stderr, (out / "summary.md").read_text()):
        assert "2 of them are tests this pull request changes, and all of those run" in text and "not run here" in text


def test_changed_tests_over_the_cap_fail_the_check_and_say_what_to_do(repo, capsys):
    for name in ("a", "b", "c"):
        repo.write(f"tests/test_big_{name}.py", TEST_BODY)
    repo.commit()
    repo.estimate(test_big_a=sel.CHANGED_CAP_S - 100, test_big_b=100)
    _git(repo.path, "rm", "-q", "tests/test_big_c.py")
    repo.commit()
    assert repo.plan().main == ["tests/test_big_a.py", "tests/test_big_b.py"], "exactly at the cap still runs"
    repo.estimate(test_big_b=101)
    with pytest.raises(SystemExit) as failed:
        sel.main(["main", "feature", "--root", str(repo.path)])
    text = str(failed.value)
    assert text.startswith("::error::") and "1 of them would not run" in text and f"{sel.CHANGED_CAP_S} s" in text and "Split" in text
    assert capsys.readouterr().out == "", "no selection that leaves changed tests out"


def test_a_new_test_file_without_an_estimate_costs_the_mean(repo):
    repo.write("tests/test_brand_new.py", TEST_BODY)
    repo.commit()
    plan = repo.plan()
    assert plan.main_s == sel.UNKNOWN_S


def test_a_syntax_error_in_any_changed_test_fails_however_many_there_are(repo, tmp_path):
    """41 changed test files, more than the budget, one with a syntax error: it is in the run list, and running that list fails."""
    for i in range(40):
        repo.write(f"tests/test_many_{i:02d}.py", TEST_BODY)
    repo.write("tests/test_zz_broken.py", "def test_it(:\n    pass\n")
    repo.commit()
    repo.estimate(**{f"test_many_{i:02d}": 10 for i in range(40)}, test_zz_broken=99)
    plan = sel.plan_for(repo.path, "main", "feature", budget=150)
    assert len(plan.collect) == 41 and "tests/test_zz_broken.py" in plan.main
    out = tmp_path / "out"
    assert sel.main(["main", "feature", "--budget", "150", "--root", str(repo.path), "--outdir", str(out)]) == 0
    collect = [n for n in (out / "selection.txt").read_text().split() if n not in SMOKE]
    assert len(collect) == 41 and "tests/test_zz_broken.py" in collect
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *collect],
                          cwd=repo.path, capture_output=True, text=True)
    assert done.returncode != 0 and "test_zz_broken" in done.stdout + done.stderr
    healthy = [name for name in collect if name != "tests/test_zz_broken.py"]
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *healthy],
                          cwd=repo.path, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_outputs_and_the_summary_name_what_was_left_out(repo, tmp_path, capsys):
    repo.write("agentogami/x/y.py", "VALUE = 99\n")
    repo.commit()
    repo.estimate(test_plain_import=500)
    out = tmp_path / "out"
    assert sel.main(["main", "feature", "--budget", "100", "--root", str(repo.path), "--outdir", str(out)]) == 0
    stdout, stderr = capsys.readouterr()
    assert "full suite" in stderr
    assert stdout.split() == (out / "selection.txt").read_text().split()
    assert stdout.split()[: len(SMOKE)] == SMOKE
    summary = (out / "summary.md").read_text()
    assert "tests/test_plain_import.py" in summary and "Not run here" in summary


# --- deleted files, exclusions, smoke -----------------------------------------------------------------------------------


def test_a_deleted_test_file_is_not_selected_and_a_deleted_module_selects_its_importers(repo):
    _git(repo.path, "rm", "-q", "tests/test_unrelated.py", "agentogami/x/y.py")
    repo.commit()
    plan = repo.plan()
    assert "tests/test_unrelated.py" not in plan.main + plan.collect
    # they would fail to import now: the selection must surface that
    assert {"tests/test_plain_import.py", "tests/test_from_import.py"} <= set(plan.main)


def test_test_files_that_need_a_local_docker_image_or_temp_tree_are_never_selected(repo):
    excluded = "tests/adapters/test_renderer_docker.py"
    assert excluded in sel.EXCLUDED
    repo.write(excluded, TEST_BODY)
    repo.write("tests/test_unrelated.py", "def test_it():\n    assert True\n")
    repo.commit()
    plan = repo.plan()
    assert plan.main == ["tests/test_unrelated.py"] and excluded not in plan.collect
    assert f"a hosted runner cannot run them (EXCLUDED in scripts/select_pr_tests.py):\n- `{excluded}`" in sel.summary_markdown(plan)
    # also when it is a dependent, not a changed file
    repo.write(excluded, "from agentogami.x.y import VALUE\n")
    repo.commit()
    repo.land()
    repo.write("agentogami/x/y.py", "VALUE = 5\n")
    repo.commit()
    assert excluded not in repo.plan().collect


def test_a_smoke_directory_is_listed_once_not_per_file(repo):
    repo.write("tests/contracts/test_a.py", "def test_a():\n    assert True\n")
    repo.commit()
    plan = repo.plan()
    assert plan.main == [] and plan.collect == []


def test_an_unknown_ref_fails_loudly(repo):
    with pytest.raises(SystemExit, match="git diff"):
        sel.plan_for(repo.path, "no-such-ref", "feature")


# --- fail closed --------------------------------------------------------------------------------------------------------


def test_a_smoke_path_missing_for_any_other_reason_fails_the_selection(repo, monkeypatch):
    monkeypatch.setattr(sel, "SMOKE", (*SMOKE, "tests/never_existed.py"))
    repo.write("tests/test_unrelated.py", "def test_it():\n    assert True\n")
    repo.commit()
    with pytest.raises(SystemExit, match="smoke path"):
        sel.main(["main", "feature", "--root", str(repo.path)])


def test_a_smoke_path_the_pull_request_deletes_or_renames_is_dropped_with_a_warning(repo, capsys, tmp_path):
    _git(repo.path, "rm", "-q", "-r", "tests/contracts")
    _git(repo.path, "mv", "tests/test_api_surface.py", "tests/test_api_surface_v2.py")
    repo.commit()
    plan = repo.plan()
    assert plan.smoke == [s for s in SMOKE if s not in ("tests/contracts", "tests/test_api_surface.py")]
    assert len(plan.warnings) == 2 and all("Smoke path" in w for w in plan.warnings)
    assert plan.main == ["tests/test_api_surface_v2.py"]  # the renamed test is a changed test and runs anyway
    out = tmp_path / "out"
    assert sel.main(["main", "feature", "--root", str(repo.path), "--outdir", str(out)]) == 0
    _, err = capsys.readouterr()
    assert "gate change" in err and "tests/contracts" in err
    assert "**Gate change:**" in (out / "summary.md").read_text()


def test_an_empty_selection_fails_instead_of_falling_back_to_testpaths(repo):
    with pytest.raises(SystemExit, match="empty"):
        sel.check_closed(repo.path, sel.Plan([]))


# --- release-sized pull requests, exclusions and durations from the head ----------------------------------------------------


def test_a_release_pull_request_is_not_stopped_by_the_cap_and_names_what_it_leaves_out(repo, tmp_path, capsys):
    """It cannot be split, and each of its changed tests ran in the pull request that brought it."""
    repo.write("tests/test_big.py", TEST_BODY)
    repo.write("tests/test_small.py", TEST_BODY)
    repo.commit()
    repo.estimate(test_big=sel.CHANGED_CAP_S, test_small=5)
    with pytest.raises(SystemExit):
        sel.main(["main", "feature", "--root", str(repo.path)])
    out = tmp_path / "out"
    assert sel.main(["main", "feature", "--root", str(repo.path), "--outdir", str(out), "--release"]) == 0
    stdout, stderr = capsys.readouterr()
    assert stdout.split() == [*SMOKE, "tests/test_small.py"]
    assert "::warning::" in stderr and "tests/test_big.py" in (out / "summary.md").read_text()
    assert "all of those run" not in stderr


def test_a_pull_request_touching_more_than_the_threshold_runs_its_changed_tests_and_no_dependents(repo, monkeypatch):
    for i in range(5):
        repo.write(f"tests/test_wide_{i}.py", TEST_BODY)
    repo.write("scripts/tool.py", "X = 2\n")  # two tests depend on it
    repo.commit()
    assert repo.plan().mode == "normal" and len(repo.plan().main) == 7
    monkeypatch.setattr(sel, "RELEASE_FILES", 6)
    plan = repo.plan()
    assert plan.mode == "wide" and plan.main == [f"tests/test_wide_{i}.py" for i in range(5)] and len(plan.collect) == 7
    assert "7 test files, more than 6" in plan.notice and "all of those run" in plan.notice
    monkeypatch.setattr(sel, "RELEASE_FILES", 7)
    assert repo.plan().mode == "normal", "exactly at the threshold is still a normal pull request"


def test_the_threshold_comes_with_its_measurement():
    text = (ROOT / "scripts" / "select_pr_tests.py").read_text(encoding="utf-8")
    assert sel.RELEASE_FILES == 600 and "NET-NEW" in text[text.index("RELEASE_FILES = 600") - 600: text.index("RELEASE_FILES = 600")]


def test_nothing_the_selector_writes_promises_a_step_the_workflow_does_not_run():
    text = (ROOT / "scripts" / "select_pr_tests.py").read_text(encoding="utf-8")
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "heavy" not in text.lower() and "still collected" not in text and "are collected" not in text
    # what it does promise: the summary is shown, a release is told apart, and the job outlasts the cap on a slow runner
    assert 'cat /tmp/sel/summary.md >> "$GITHUB_STEP_SUMMARY"' in workflow
    assert "github.base_ref == 'main' && github.head_ref == 'dev' && '--release'" in workflow
    # the merge commit's first parent, the dev it was merged into: the event's base sha can be older, and then every test that
    # landed on dev since counts as this pull request's own
    assert 'select_pr_tests.py "${{ github.sha }}^1" "${{ github.sha }}"' in workflow
    checks = workflow[workflow.index("  checks:"):workflow.index("  studio:")]
    minutes = int(re.search(r"timeout-minutes: (\d+)", checks).group(1))
    assert minutes * 60 > 1.4 * (200 + sel.CHANGED_CAP_S) + 120


def test_exclusions_added_by_the_head_copy_are_honoured_and_named(repo, tmp_path, capsys):
    # the pull request's own copy of the script excludes a test the base copy does not
    repo.write("scripts/select_pr_tests.py", 'EXCLUDED = frozenset({"tests/test_unrelated.py", "tests/adapters/test_egress_docker.py"})\n')
    repo.write("tests/test_unrelated.py", "def test_it():\n    assert True\n")
    repo.write("tests/test_other_new.py", TEST_BODY)
    repo.commit()
    plan = repo.plan()
    assert plan.main == ["tests/test_other_new.py"] and "tests/test_unrelated.py" not in plan.collect
    assert len(plan.warnings) == 1 and "tests/test_unrelated.py" in plan.warnings[0]
    assert "test_egress_docker" not in plan.warnings[0], "an entry the base already has is not head-only"
    assert sel.main(["main", "feature", "--root", str(repo.path), "--outdir", str(tmp_path / "o")]) == 0
    assert "Exclusions added by this pull request" in (tmp_path / "o" / "summary.md").read_text()


def test_the_real_exclusion_list_reads_back_from_the_script_text():
    assert sel.head_exclusions(ROOT) == sel.EXCLUDED
    assert sel.head_exclusions(ROOT / "docs") == frozenset()  # no script there: nothing added


def test_the_durations_table_can_come_from_another_file(repo, tmp_path, capsys):
    repo.write("tests/test_one.py", TEST_BODY)
    repo.commit()
    repo.estimate(test_one=10)  # the checkout's (head's) table, written after the commit: never read from the diff
    other = tmp_path / "base_durations.json"
    other.write_text(json.dumps({"tests/test_one.py": 900}))
    assert repo.plan().main_s == 10
    assert repo.plan(durations_file=other).main_s == 900  # the base's table says it is slow
    assert sel.main(["main", "feature", "--root", str(repo.path), "--durations", str(other), "--outdir", str(tmp_path / "o")]) == 0
    assert "estimated 900 s" in (tmp_path / "o" / "summary.md").read_text()


# --- areas (the `changes` job) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "sdk/python/client.py", "sdk/ts/README.md", "alembic.ini", "deploy/appliance/Dockerfile", "examples/demo/agent.yaml",
    "tools/check.sh", "pyproject.toml", "agentogami/x/y.py", "tests/test_unrelated.py", "scripts/tool.py", "packages/brand/tokens.css",
    "ui/src/api/generated.ts", "docs/refactor/progress.md", "docs/guide.md", "README.md", "clients/brain/README.md",
    "ui/src/screens/Home.tsx", "ui/index.html", "ui/src/i18n/messages/en.json", "ui/widget.js",
    "ui/e2e/home.spec.ts", "ui/package-lock.json", "ui/vite.config.ts", "ui/src/data/fixture.json", "ui/tsconfig.json",
])
def test_these_changes_run_the_python_job(repo, path):
    repo.write(path, "changed\n")
    repo.commit()
    assert repo.areas()["python"] == "true", path


@pytest.mark.parametrize("path", [
    "site/src/pages/index.astro", "site/README.md", "ui/src/index.css", "ui/public/logo.svg",
    "ui/README.md", "notes/loose.md", "ui/src/assets/hero.png", "ui/src/fonts/mona.woff2", "ui/node_modules/x/index.js",
    "ui/dist/assets/app.js",
])
def test_these_changes_alone_do_not_run_the_python_job(repo, path):
    repo.write(path, "changed\n")
    repo.commit()
    assert repo.areas()["python"] == "false", path


def test_a_ui_or_doc_file_that_a_python_test_names_runs_the_python_job(repo):
    repo.write("tests/test_reads_ui.py", 'P = "ui/src/named.css"\nD = "CHANGELOG.md"\n\n' + TEST_BODY)
    repo.commit("base2")
    repo.land()
    repo.write("ui/src/named.css", "x")
    repo.commit()
    assert repo.areas()["python"] == "true"
    repo.land()
    repo.write("CHANGELOG.md", "changed")
    repo.commit()
    assert repo.areas()["python"] == "true"


def test_one_file_that_needs_python_among_skippable_ones_runs_it(repo):
    repo.write("site/a.astro", "x")
    repo.write("ui/src/index.css", "x")
    repo.write("ui/e2e/a.spec.ts", "x")
    repo.commit()
    assert repo.areas()["python"] == "true"


def test_area_flags_ui_site_workflows(repo):
    repo.write("site/a.astro", "x")
    repo.commit()
    assert repo.areas() == {"python": "false", "ui": "false", "site": "true", "workflows": "false"}
    repo.land()
    repo.write("ui/src/index.css", "x")
    repo.write(".github/workflows/pr-checks.yml", "x")
    repo.commit()
    flags = repo.areas()
    assert (flags["ui"], flags["site"], flags["workflows"], flags["python"]) == ("true", "false", "true", "true")  # a workflow change also runs python
    repo.land()
    repo.write("packages/brand/tokens.css", "x")
    repo.write("ui/public/logo.svg", "x")
    repo.commit()
    flags = repo.areas()
    assert (flags["ui"], flags["site"]) == ("true", "true")


def test_a_rename_out_of_agentogami_into_docs_runs_the_python_job(repo):
    _git(repo.path, "mv", "agentogami/x/z.py", "docs/z.md")  # git sees one rename; the old path is a deletion of python
    repo.commit()
    assert repo.areas()["python"] == "true"
    # the diff reads both sides of the rename
    changed, deleted = sel.changed_files(repo.path, "main", "feature")
    assert "agentogami/x/z.py" in deleted and "docs/z.md" in changed


def test_a_rename_out_of_a_skippable_area_into_a_skippable_one_does_not(repo):
    repo.write("ui/src/old.css", "x")
    repo.write("site/keep.txt", "x")
    repo.commit("base2")
    repo.land()
    _git(repo.path, "mv", "ui/src/old.css", "site/old.css")
    repo.commit()
    assert repo.areas()["python"] == "false"


def test_a_non_ascii_ui_path_is_seen_as_ui(repo):
    repo.write("ui/src/screens/Überblick-π.css", "x")
    repo.write('ui/src/screens/quo"te.css', "x")
    repo.commit()
    flags = repo.areas()
    assert flags["ui"] == "true" and flags["python"] == "false"
    changed, _ = sel.changed_files(repo.path, "main", "feature")
    assert "ui/src/screens/Überblick-π.css" in changed and 'ui/src/screens/quo"te.css' in changed


def test_main_prints_the_areas(repo, capsys):
    repo.write("sdk/client.py", "x")
    repo.commit()
    assert sel.main(["--areas", "main", "feature", "--root", str(repo.path)]) == 0
    assert "python=true" in capsys.readouterr().out.split()


# --- the script is its own base-ref contract ----------------------------------------------------------------------------


def test_the_explicit_python_exceptions_are_listed():
    # generated.ts and progress.md would run python by the general rules today; the explicit list keeps them python if a
    # rule is narrowed later (test_red_board reads progress.md; the wire checks read generated.ts)
    assert {"ui/src/api/generated.ts", "docs/refactor/progress.md"} <= sel.PYTHON_ALWAYS
    assert not sel.python_candidate("ui/src/api/generated.ts") and not sel.python_candidate("docs/refactor/progress.md")


def test_the_protocol_line_is_the_one_the_workflow_looks_for():
    text = (ROOT / "scripts" / "select_pr_tests.py").read_text(encoding="utf-8")
    assert re.search(r"^PROTOCOL = 4$", text, re.M) and sel.PROTOCOL == 4
    pr_wf = ROOT / ".github/workflows/pr-checks.yml"
    if pr_wf.is_file():
        assert "grep -qx 'PROTOCOL = 4'" in pr_wf.read_text(encoding="utf-8")
    else:
        assert (ROOT / ".github/workflows/ci.yml").is_file()


def test_module_names():
    f = sel.module_of
    assert f("agentogami/x/y.py") == "agentogami.x.y"
    assert f("agentogami/x/__init__.py") == "agentogami.x"
    assert f("agentogami/__init__.py") == "agentogami"
    assert f("clients/brain/src/brain/__init__.py") == "brain"
    assert f("clients/brain/src/brain/z.py") == "brain.z"
    assert f("clients/brain/app.py") is None and f("scripts/a.py") is None and f("agentogami/x/data.json") is None


# --- the real repository ------------------------------------------------------------------------------------------------


def test_the_durations_table_is_small_numeric_and_names_files_that_exist():
    table = json.loads((ROOT / sel.DURATIONS_FILE).read_text(encoding="utf-8"))
    files = {k: v for k, v in table.items() if k.startswith("tests/")}
    assert len(files) > 900 and all(isinstance(v, (int, float)) and v >= 0 for v in files.values())
    assert (ROOT / sel.DURATIONS_FILE).stat().st_size < 100_000
    assert not set(files) & sel.EXCLUDED
    gone = [k for k in files if not (ROOT / k).is_file()]
    assert len(gone) < 25, f"re-measure scripts/test_durations.json: {gone[:5]}"


def test_the_scan_that_keeps_a_copy_from_deciding_a_card_is_led_to_by_the_file_it_reads_and_always_runs():
    """It guards an approval rule by reading the module's text, imports nothing from it, and once failed on dev unnoticed."""
    scan = "tests/hosts/test_agent_copy_scan.py"
    importers = sel.Importers(ROOT, sel.all_test_files(ROOT))
    assert scan in importers.reading("agentogami/hosts/quality_starter.py")
    assert scan not in importers.reading("agentogami/hosts/admin_routes.py")
    assert scan in sel.SMOKE


def test_the_smoke_set_and_the_exclusion_list_name_files_that_exist():
    for name in sel.SMOKE:
        assert (ROOT / name).exists(), name
    for name in sel.EXCLUDED:
        assert (ROOT / name).is_file(), f"{name} is on the exclusion list but is gone: remove it"


def test_a_docker_test_file_that_builds_the_code_sandbox_image_is_on_the_exclusion_list():
    # deploy/code-sandbox/Dockerfile starts FROM a runtime image that exists only on the machine that built it (a local
    # image, by digest) and is built with no network, so a `*_docker.py` file that builds it cannot pass on a plain runner:
    # every test in it errors at the image fixture. The name is built in pieces so this file is not a hit.
    dockerfile = "code-sandbox/" + "Dockerfile"
    builds = {
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "tests").rglob("test_*_docker.py")
        if dockerfile in p.read_text(encoding="utf-8", errors="replace")
    }
    assert builds, "no docker test builds the code sandbox image any more: remove this test"
    missing = sorted(builds - sel.EXCLUDED)
    assert not missing, f"add to EXCLUDED in scripts/select_pr_tests.py (they build FROM a local image): {missing}"


def test_every_test_file_that_needs_what_a_hosted_runner_lacks_is_on_the_exclusion_list():
    # The ratchet: a new test that reads a locally built image or the temp tree, or imports a helper that does, must be in
    # EXCLUDED, or the fast check selects it on a plain runner where it fails or skips. Patterns are built in pieces so this
    # file is not a hit.
    needs = re.compile("|".join(["AGENTOGAMI_TEST_[A-Z_]*" + "IMAGE", "AGENTOGAMI_" + "0457", "AGENTOGAMI_REQUIRE_" + "DOCKER", "agentogami" + "-temp"]))
    me = Path(__file__).resolve()
    flagged = {
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "tests").rglob("*.py")
        if p != me and needs.search(p.read_text(encoding="utf-8", errors="replace"))
    }
    tests = sel.all_test_files(ROOT)
    importers = sel.Importers(ROOT, tests)
    dependents = set()
    for path in flagged:
        if not re.search(r"test_[^/]*\.py$", path):  # a helper: whoever imports it needs the same
            dependents |= importers.importing(path[:-3].replace("/", "."))
            dependents |= importers.naming(path.rsplit("/", 1)[-1])
    tests_flagged = {p for p in flagged | dependents if re.search(r"test_[^/]*\.py$", p)}
    # A test that imports a helper from a test file that needs a local image or wheel, by its dotted name or, as the runtime
    # tests do on their shared path, by its bare module name (`from test_package_installer import installer_rig`), needs the
    # same; followed until nothing new is found. (A file flagged only for naming the temp tree in its docstring is not followed:
    # its helpers read nothing from there.)
    image = re.compile("|".join(["AGENTOGAMI_TEST_[A-Z_]*" + "IMAGE", "AGENTOGAMI_" + "0457", "AGENTOGAMI_REQUIRE_" + "DOCKER"]))
    needing = set()
    frontier = {p for p in tests_flagged if image.search((ROOT / p).read_text(encoding="utf-8", errors="replace"))}
    while frontier:
        needing |= frontier
        found = set()
        for path in frontier:
            found |= importers.importing(path[:-3].replace("/", ".")) | importers.importing(path.rsplit("/", 1)[-1][:-3])
        frontier = found - needing
    tests_flagged |= needing
    missing = sorted(tests_flagged - sel.EXCLUDED)
    assert not missing, f"add to EXCLUDED in scripts/select_pr_tests.py (they need a local image or the temp tree): {missing}"


def test_a_test_that_imports_a_flagged_helper_is_found_by_the_ratchet(tmp_path):
    (tmp_path / "tests" / "adapters").mkdir(parents=True)
    (tmp_path / "tests" / "adapters" / "helper.py").write_text("X = 1\n")
    (tmp_path / "tests" / "adapters" / "test_a.py").write_text("from .helper import X\n")
    (tmp_path / "tests" / "test_b.py").write_text("from tests.adapters.helper import X\n")
    (tmp_path / "tests" / "test_c.py").write_text("import tests.adapters.helper as h\n")
    (tmp_path / "tests" / "test_d.py").write_text("pass\n")
    importers = sel.Importers(tmp_path, sel.all_test_files(tmp_path))
    assert importers.importing("tests.adapters.helper") == {"tests/adapters/test_a.py", "tests/test_b.py", "tests/test_c.py"}


def test_the_smoke_set_has_no_docker_marks():
    for name in sel.SMOKE:
        target = ROOT / name
        files = [target] if target.is_file() else sorted(target.rglob("test_*.py"))
        for path in files:
            assert "mark.docker" not in path.read_text(encoding="utf-8"), f"{path} is a Docker test"
