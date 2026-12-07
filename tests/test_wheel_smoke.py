"""05.40 / T05.40: wheel smoke cannot accept checkout imports as a clean install."""

import subprocess
import sys
import runpy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_wheel_smoke_refuses_checkout_before_running_client_commands(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "wheel_smoke.py"
    assert script.is_file(), "T05.40 needs a wheel-origin smoke runner"
    # Without -I the normal test environment resolves the checkout (even if
    # installed packages exist). Refuse before creating clients or using PG.
    done = subprocess.run(
        [sys.executable, str(script), "--work-dir", str(tmp_path)],
        capture_output=True, text=True, timeout=30,
    )
    assert done.returncode != 0
    assert "requires Python isolated mode (-I)" in done.stderr
    assert list(tmp_path.iterdir()) == []


def test_wheel_smoke_refuses_a_checkout_even_in_isolated_mode(tmp_path: Path, monkeypatch) -> None:
    """An editable .pth can still point outside site-packages under -I."""
    root = Path(__file__).resolve().parents[1]
    runner = runpy.run_path(str(root / "scripts/wheel_smoke.py"))
    prefix = tmp_path / "venv"
    prefix.mkdir()
    (prefix / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
    # These are interpreter discovery inputs, not mocks of our own services.
    with monkeypatch.context() as patch:
        patch.setattr(sys, "flags", SimpleNamespace(isolated=True))
        patch.setattr(sys, "prefix", str(prefix))
        patch.setattr(runner["sysconfig"], "get_path", lambda key: str(prefix / "site-packages"))
        patch.setattr(runner["importlib"].util, "find_spec", lambda name: SimpleNamespace(origin=str(root / "agentogami/__init__.py")))
        with pytest.raises(SystemExit, match="requires agentogami from this venv's site-packages, not a checkout"):
            runner["assert_wheel_origin"]()


def test_wheel_smoke_refuses_shared_system_packages(tmp_path: Path, monkeypatch) -> None:
    runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/wheel_smoke.py"))
    (tmp_path / "pyvenv.cfg").write_text("include-system-site-packages = true\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "flags", SimpleNamespace(isolated=True))
        patch.setattr(sys, "prefix", str(tmp_path))
        with pytest.raises(SystemExit, match="refuses system site-packages"):
            runner["assert_wheel_origin"]()


def test_wheel_smoke_generated_prod_check_resolves_only_synthetic_refs(tmp_path: Path, monkeypatch) -> None:
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.check import check_client
    from agentogami.hosts.new import create_client

    runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/wheel_smoke.py"))
    client = tmp_path / "demo"
    create_client("demo", client)
    # A synthetic search_path demonstrates binding without opening a connection.
    url = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:55432/agentogami_test?options=-csearch_path%3Dpytest_wheel_synthetic"
    monkeypatch.setenv("AGENTOGAMI_SECRET_UNRELATED", "must-not-inherit")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ANTHROPIC_API_KEY", "must-not-inherit-real-provider-value")
    environ = runner["client_environment"](client, tmp_path, url)
    report = check_client(client, "prod", secrets=EnvSecretResolver(environ))
    assert report.ok, [(secret.name, secret.status) for secret in report.secrets]
    assert environ["AGENTOGAMI_SECRET_POSTGRES_DSN"] == url == environ["AGENTOGAMI_DATABASE_URL"]
    assert environ["AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"] == "wheel-smoke-inert-provider-value"
    assert "AGENTOGAMI_SECRET_UNRELATED" not in environ


def test_wheel_install_proposal_pip_parser_cannot_redirect_writes(tmp_path: Path, monkeypatch) -> None:
    # Parse options only: no pip command main/run, interpreter creation or install.
    from pip._internal import configuration
    from pip._internal.commands import create_command

    runner = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/wheel_smoke.py"))
    config = tmp_path / "synthetic-pip.ini"
    config.write_text("[install]\ntarget = config-redirect\nprefix = config-prefix\nroot = config-root\nuser = true\n", encoding="utf-8")
    inherited = {
        "PIP_TARGET": "environment-redirect", "PIP_PREFIX": "environment-prefix",
        "PIP_ROOT": "environment-root", "PIP_USER": "true", "PIP_CONFIG_FILE": str(config),
        "PIP_PYTHON": "wrong-interpreter", "PYTHONPATH": "checkout-path", "PYTHONUSERBASE": "outside-userbase",
        "_PIP_RUNNING_IN_SUBPROCESS": "1", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
    }
    environ = runner["isolated_pip_environment"](inherited)
    # Never inspect any real machine pip config; all three levels are synthetic.
    kinds = getattr(configuration, "kinds", None) or configuration.Kind  # pip 26.3 renamed it
    monkeypatch.setattr(configuration, "get_configuration_files", lambda: {
        kinds.GLOBAL: [str(config)], kinds.USER: [str(config)], kinds.SITE: [str(config)],
    })
    with monkeypatch.context() as patch:
        patch.setattr(os, "environ", environ)
        command = create_command("install", isolated=True)
        options, arguments = command.parse_args(["--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:", "--no-compile"])
    assert options.target_dir is None, "pip config redirected the isolated install"
    assert options.prefix_path is None and options.root_path is None
    assert options.use_user_site is None
    assert environ["PIP_CONFIG_FILE"] == os.devnull
    assert not any(key.startswith(("PIP_", "_PIP_", "PYTHON")) and key != "PIP_CONFIG_FILE" for key in environ)
    assert arguments == []
