"""T02.47, `agentogami new <client> [--dir PATH]` and the client template v1 (work item 02.47; runtime-hosts.md
section 2 row 02.47 and section 6 T02.45-T02.48; design section 4.5 L353, section 12.1 L1150-1164, section 12.2
L1166-1225, the CLI table L1264).

`new` copies the template packaged in `agentogami/templates/client/` into a new folder, with the client's name,
its package name and the running release filled in. Nothing is downloaded. These tests run `main(argv)` in-process
(the console script is not installed in the venv), in a temporary folder:

- the generated project passes `agentogami check` in `dev` and `prod`, and no secret value is printed;
- a target that exists and is not empty is refused and left as it was;
- no placeholder token is left, and the pin names the running release;
- the generated code imports only `agentogami.api` (design section 4.5 L353);
- the template's files cannot be mistaken for the repository's own code or config, and ship in the package;
- the deploy files name only anthropic and its one key variable; the pin, Dependabot and the pin-bump
  workflow hold .
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

import agentogami
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.check import check_client
from agentogami.hosts.cli import main
from agentogami.kernel.compose import load_deploy, scan_client

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: pytest itself depends on tomli there
    import tomli as tomllib  # type: ignore[no-redef]

TEMPLATE = Path(agentogami.__file__).resolve().parent / "templates" / "client"

# The variables of the two references in the template's deploy files, written out by hand (the env adapter's
# rule: `AGENTOGAMI_SECRET_` and the name upper-cased), so the test does not compute them the way the code does.
# The key's is 's one variable.
KEY_VARIABLE = "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"
DSN_VARIABLE = "AGENTOGAMI_SECRET_POSTGRES_DSN"
PLANTED_KEY = "sk-planted-Hq7w3n-new-key-5e0a92"
PLANTED_DSN = "postgresql://planted-user:Zk9fQ2-new-dsn-81c4d7@db.invalid/planted"
PLANTED = (PLANTED_KEY, PLANTED_DSN)
TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")  # a placeholder of the template, such as __PACKAGE__
PIN_REPO = "agentogami/agentogami"


def _generate(folder: Path, name: str = "acme-agent") -> Path:
    assert main(["new", name, "--dir", str(folder)]) == 0
    return folder


def _files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*") if path.is_file())


def _everything(*captured: str) -> str:
    return "\n".join(captured)


# --------------------------------------------------------------------------------------------
# The four named tests.
# --------------------------------------------------------------------------------------------


def test_new_project_passes_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "acme-agent"

    code = main(["new", "acme-agent", "--dir", str(target)])

    created = capsys.readouterr()
    assert code == 0, created.err
    assert created.err == ""
    # The next steps name what to set, never a value.
    assert KEY_VARIABLE in created.out and DSN_VARIABLE in created.out and "agentogami check" in created.out

    monkeypatch.chdir(target)
    monkeypatch.setenv(KEY_VARIABLE, PLANTED_KEY)
    monkeypatch.setenv(DSN_VARIABLE, PLANTED_DSN)
    seen = [created.out, created.err]
    for env in ("dev", "prod"):
        code = main(["check", "--env", env])
        text = capsys.readouterr()
        assert (env, code, text.err) == (env, 0, ""), text.out
        assert text.out.splitlines()[-1].startswith(f"check ok ({env})"), text.out
        code = main(["check", "--env", env, "--json"])
        as_json = capsys.readouterr()
        assert (env, code, as_json.err) == (env, 0, "")
        report = json.loads(as_json.out)
        assert report["ok"] is True
        assert report["validation"]["environment"] == env
        assert report["validation"]["refusals"] == [] and report["client"]["problems"] == []
        assert {secret["name"]: secret["status"] for secret in report["secrets"]} == {
            "postgres_dsn": "resolved",
            "anthropic_api_key": "resolved",
        }
        seen += [text.out, as_json.out]
    # Neither planted value is anywhere in what the commands printed.
    for planted in PLANTED:
        assert planted not in _everything(*seen)
    for fragment in ("Zk9fQ2", "planted-user", "planted-dsn", "Hq7w3n"):
        assert fragment not in _everything(*seen)


def test_new_refuses_a_non_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "acme-agent"
    target.mkdir()
    mine = target / "notes.txt"
    mine.write_text("my notes, not the template's\n", encoding="utf-8")

    code = main(["new", "acme-agent", "--dir", str(target)])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1 and "not empty" in lines[0] and "Traceback" not in captured.err
    # The file is as it was, nothing else is in the folder, and nothing was made beside it.
    assert mine.read_text(encoding="utf-8") == "my notes, not the template's\n"
    assert [path.name for path in target.iterdir()] == ["notes.txt"]
    assert [path.name for path in tmp_path.iterdir()] == ["acme-agent"]

    # The default target, `./<client>`, is refused the same way.
    monkeypatch.chdir(tmp_path)
    assert main(["new", "acme-agent"]) == 2
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert [path.name for path in target.iterdir()] == ["notes.txt"]


def test_new_renders_every_placeholder(tmp_path: Path) -> None:
    target = _generate(tmp_path / "acme-agent")

    files = _files(target)
    assert files, "the template produced no file"
    leftovers = []
    for path in files:
        relative = path.relative_to(target)
        leftovers += [f"{relative} (name): {token}" for token in TOKEN.findall(relative.as_posix())]
        leftovers += [f"{relative}: {token}" for token in TOKEN.findall(path.read_text(encoding="utf-8"))]
        assert path.suffix != ".tmpl" and not any(part.startswith("dot_") for part in relative.parts), relative
    assert leftovers == []

    # The pin is one requirement: this release's tag, on the extra the client needs to run.
    project = tomllib.loads((target / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "acme-agent"
    pins = [Requirement(line) for line in project["dependencies"]]
    assert [pin.name for pin in pins] == ["agentogami"]
    assert pins[0].extras == {"kernel", "service"}
    assert pins[0].url == f"git+https://github.com/{PIN_REPO}@v{agentogami.__version__}"
    # The name, the package and the dotted module path are filled in where the layout needs them.
    spec = yaml.safe_load((target / "agent.yaml").read_text(encoding="utf-8"))
    assert spec["name"] == "acme-agent" and spec["tools"]["modules"] == ["acme_agent.tools"]
    assert (target / "src" / "acme_agent" / "tools" / "__init__.py").is_file()
    assert (target / ".github" / "workflows" / "ci.yml").is_file() and (target / ".gitignore").is_file()


def test_new_project_imports_only_agentogami_api(tmp_path: Path) -> None:
    target = _generate(tmp_path / "acme-agent")

    report = scan_client(target)

    assert report.problems == ()
    assert report.ok
    # The scan reads the generated code: a foreign import in the tool is found at once.
    tool = target / "src" / "acme_agent" / "tools" / "words.py"
    tool.write_text(
        tool.read_text(encoding="utf-8") + "\nfrom agentogami.kernel.dispatch import tool as kernel_tool\n",
        encoding="utf-8",
    )
    planted = scan_client(target)
    assert [(problem.module, problem.why.split(":")[0]) for problem in planted.problems] == [
        ("src.acme_agent.tools.words", "imports agentogami.kernel.dispatch")
    ]


# --------------------------------------------------------------------------------------------
# What `new` takes, where it writes, and what it leaves behind.
# --------------------------------------------------------------------------------------------


def test_new_writes_to_a_folder_named_for_the_client_or_fills_an_empty_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    assert main(["new", "acme-agent"]) == 0

    out = capsys.readouterr().out
    assert (tmp_path / "acme-agent" / "agent.yaml").is_file()
    assert "cd acme-agent" in out
    # An empty folder that exists is filled (LangGraph's rule refuses only a non-empty one), and `--dir` names
    # the project folder itself, below a parent that may not exist yet.
    empty = tmp_path / "work" / "empty"
    empty.mkdir(parents=True)
    assert main(["new", "other-agent", "--dir", str(empty)]) == 0
    assert (empty / "src" / "other_agent" / "tools" / "words.py").is_file()
    deep = tmp_path / "a" / "b" / "c"
    assert main(["new", "deep-agent", "--dir", str(deep)]) == 0
    assert (deep / "pyproject.toml").is_file()
    assert capsys.readouterr().err == ""


def test_new_refuses_a_target_that_is_a_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "acme-agent"
    target.write_text("a file\n", encoding="utf-8")

    assert main(["new", "acme-agent", "--dir", str(target)]) == 2

    captured = capsys.readouterr()
    assert captured.out == "" and len(captured.err.splitlines()) == 1 and "Traceback" not in captured.err
    assert target.read_text(encoding="utf-8") == "a file\n"


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Acme",
        "acme_agent",
        "acme agent",
        "-acme",
        "acme-",
        "acme--agent",
        "1acme",
        "acme.agent",
        "acme/agent",
        "../evil",
        "a" * 51,
        "agentogami",  # the package would shadow the library
        "json",  # ... or a module of the standard library
        "class",  # ... or be a keyword
        "test",  # `agentogami check` reads a folder of this name as test code, where agentogami.testing may be imported
        "tests",
    ],
)
def test_new_refuses_an_invalid_project_name(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    # `--` so that a name that starts with `-` reaches `new` and not argparse's own usage error.
    assert main(["new", "--", name]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1 and "Traceback" not in captured.err
    assert list(tmp_path.iterdir()) == [], "a refused name wrote something"


@pytest.mark.parametrize("existed", [False, True])
def test_new_leaves_nothing_behind_when_a_write_fails(
    existed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "acme-agent"
    if existed:
        target.mkdir()
    real_write = Path.write_text
    writes: list[Path] = []

    def disk_full(self: Path, *args: object, **kwargs: object) -> int:
        writes.append(self)
        if len(writes) == 6:
            raise OSError(28, "No space left on device")
        return real_write(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", disk_full)

    code = main(["new", "acme-agent", "--dir", str(target)])

    captured = capsys.readouterr()
    assert len(writes) == 6, "the failure was never reached"
    assert code == 2 and captured.out == ""
    assert len(captured.err.splitlines()) == 1 and "Traceback" not in captured.err
    if existed:
        assert target.is_dir() and list(target.iterdir()) == []  # the folder the caller made stays, empty
    else:
        assert not target.exists()
    assert [path.name for path in tmp_path.iterdir()] == (["acme-agent"] if existed else [])


# --------------------------------------------------------------------------------------------
# `check` finds the client package under src/.
# --------------------------------------------------------------------------------------------


def test_check_finds_the_package_under_src_and_leaves_sys_path_as_it_found_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _generate(tmp_path / "acme-agent")
    monkeypatch.setenv(KEY_VARIABLE, PLANTED_KEY)
    monkeypatch.setenv(DSN_VARIABLE, PLANTED_DSN)
    path_before = list(sys.path)

    report = check_client(target, "dev")

    assert report.ok
    assert sys.path == path_before
    assert not [name for name in sys.modules if name.split(".")[0] == "acme_agent"]


# --------------------------------------------------------------------------------------------
# The template itself.
# --------------------------------------------------------------------------------------------


def test_template_files_are_inert_to_the_repositorys_own_tools() -> None:
    """Every template file ends `.tmpl`, so pytest, import-linter, the packaging test, Dependabot and GitHub do not
    take it for the repository's own code or config, and no path part starts with a dot (setuptools' package-data
    globs skip hidden names): a leading dot is written `dot_` and `new` turns it back."""
    files = _files(TEMPLATE)
    assert files, f"no template under {TEMPLATE}"
    relative = [path.relative_to(TEMPLATE) for path in files]
    assert [str(path) for path in relative if path.suffix != ".tmpl"] == []
    assert [str(path) for path in relative if any(part.startswith(".") for part in path.parts)] == []
    assert {"agent.yaml.tmpl", "pyproject.toml.tmpl", "README.md.tmpl"} <= {path.as_posix() for path in relative}
    assert Path("dot_github/workflows/ci.yml.tmpl") in relative


def test_template_deploy_files_name_only_anthropic_and_its_key_variable(tmp_path: Path) -> None:
    """The shipped deploy files' providers are the allowlist, and the template's name anthropic only, with
    the one key variable. (`tests/kernel/gateway/test_provider_config.py` also reads them, for its host and
    forbidden-name checks.)"""
    target = _generate(tmp_path / "acme-agent")

    for env in ("dev", "prod"):
        deploy = load_deploy(target / "deploy" / f"{env}.yaml")
        assert deploy.environment == env
        assert sorted(deploy.providers) == ["anthropic"]
        key = deploy.providers["anthropic"].api_key
        assert key == SecretRef(secret="anthropic_api_key")
        assert variable_for(key) == KEY_VARIABLE
        assert variable_for(deploy.state.postgres_dsn) == DSN_VARIABLE
    spec = yaml.safe_load((target / "agent.yaml").read_text(encoding="utf-8"))
    assert spec["profile"] == "assist"
    assert spec["models"]["main"]["model"].startswith("anthropic:")


def test_new_project_ci_runs_check_and_test_on_a_postgres_service(tmp_path: Path) -> None:
    target = _generate(tmp_path / "acme-agent")
    ci = yaml.safe_load((target / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))

    (job,) = ci["jobs"].values()
    commands = [step["run"] for step in job["steps"] if "run" in step]
    assert any(line.strip() == "agentogami check --env prod" for command in commands for line in command.splitlines())
    assert any(line.strip() == "agentogami test" for command in commands for line in command.splitlines())
    assert job["services"]["postgres"]["image"].startswith("postgres:")
    # The database is a throwaway whose name ends `_test` (00.7), and CI holds no real provider key.
    assert job["env"]["AGENTOGAMI_TEST_DATABASE_URL"].endswith("_test")
    assert job["env"]["AGENTOGAMI_REQUIRE_POSTGRES"] == "1"
    assert "secrets." not in str(job["env"].get(KEY_VARIABLE, ""))


def test_new_project_pin_bump_matches_its_pin_and_never_automerges(tmp_path: Path) -> None:
    """Dependabot updates the other dependencies and skips `agentogami`; the pin moves by one PR the
    pin-bump workflow opens or updates (adapted from Deep Agents to a git tag), and nothing merges it."""
    target = _generate(tmp_path / "acme-agent")
    workflows = target / ".github" / "workflows"
    bump_text = (workflows / "bump_agentogami_pin.yml").read_text(encoding="utf-8")
    bump = yaml.safe_load(bump_text)

    # The workflow finds the pin with its own pattern: it matches the generated pyproject exactly once.
    pattern = bump["env"]["PIN_PATTERN"]
    pyproject = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert re.findall(pattern, pyproject) == [f"{PIN_REPO}@v{agentogami.__version__}"]
    # Started by hand or by the core's release (05.45), never on a schedule or a push; the PR is never merged.
    assert list(bump[True]) == ["workflow_dispatch"]  # PyYAML reads the key `on` as True
    assert not re.search(r"gh pr merge|--auto\b|automerge|auto-merge", bump_text, re.IGNORECASE)

    dependabot = yaml.safe_load((target / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    updates = {update["package-ecosystem"]: update for update in dependabot["updates"]}
    assert sorted(updates) == ["github-actions", "pip"]
    assert {update["schedule"]["interval"] for update in updates.values()} == {"monthly"}
    assert {"dependency-name": "agentogami"} in updates["pip"]["ignore"]
