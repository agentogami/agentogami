"""T05.40 / design 12.1: exercise an installed wheel, never a checkout.

Run with the clean venv's Python: ``python -I scripts/wheel_smoke.py``.
This runner never builds or installs anything. CI (or an approved offline
install) prepares the venv first. Database work reuses the shipped, isolated
test-schema fixture rather than changing a shared database or its public schema.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile


def assert_wheel_origin() -> Path:
    if not sys.flags.isolated:
        raise SystemExit("wheel-smoke requires Python isolated mode (-I)")
    prefix = Path(sys.prefix).resolve()
    config = prefix / "pyvenv.cfg"
    if sys.prefix == sys.base_prefix or not config.is_file():
        raise SystemExit("wheel-smoke requires a clean venv")
    settings = dict(
        (key.strip().lower(), value.strip().lower())
        for line in config.read_text(encoding="utf-8").splitlines()
        for key, separator, value in [line.partition("=")] if separator
    )
    if settings.get("include-system-site-packages") != "false":
        raise SystemExit("wheel-smoke refuses system site-packages")
    spec = importlib.util.find_spec("agentogami")
    origin = Path(spec.origin).resolve() if spec and spec.origin else None
    libraries = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
    if origin is None or not any(origin.is_relative_to(root) and root.is_relative_to(prefix) for root in libraries):
        raise SystemExit("wheel-smoke requires agentogami from this venv's site-packages, not a checkout")
    distribution = importlib.metadata.distribution("agentogami")
    if Path(distribution.locate_file("agentogami/__init__.py")).resolve() != origin:
        raise SystemExit("wheel-smoke package origin does not match installed wheel metadata")
    print(f"Wheel origin: {origin}", flush=True)
    return origin


def client_environment(client: Path, root: Path, database_url: str) -> dict[str, str]:
    """The generated client's child-process environment, without host settings."""
    environ = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("PYTHON", "AGENTOGAMI_"))
    }
    environ.update(
        PYTHONUTF8="1",
        AGENTOGAMI_CLIENT_ID="wheel-smoke",
        AGENTOGAMI_CLIENT_ROOT=str(client),
        AGENTOGAMI_DATABASE_URL=database_url,
        AGENTOGAMI_ARTIFACTS_DIR=str(root / "artifacts"),
        # check resolves deploy references separately from host database settings.
        # These synthetic values never authenticate or run a provider request.
        AGENTOGAMI_SECRET_POSTGRES_DSN=database_url,
        AGENTOGAMI_SECRET_ANTHROPIC_API_KEY="wheel-smoke-inert-provider-value",
    )
    return environ


def isolated_pip_environment(environ: dict[str, str]) -> dict[str, str]:
    """Environment data for the owner-reserved proposal; never runs pip."""
    clean = {
        key: value for key, value in environ.items()
        if not key.upper().startswith(("PIP_", "_PIP_", "PYTHON"))
    }
    # --isolated ignores user settings, but global/site configuration still
    # applies unless PIP_CONFIG_FILE is os.devnull. Clear --python reexec flags
    # too, so inherited pip internals cannot bypass the chosen interpreter.
    clean["PIP_CONFIG_FILE"] = os.devnull
    return clean


def smoke(work: Path) -> None:
    assert_wheel_origin()
    # Existing fixture owns suffix validation, unique search_path and cleanup.
    # Its reference precaution scopes cleanup to this schema, never other lanes.
    from agentogami.testing.db import isolated_schema, read_test_database_url

    url = read_test_database_url()
    if url is None:
        raise SystemExit("wheel-smoke requires AGENTOGAMI_TEST_DATABASE_URL")
    executable = Path(sysconfig.get_path("scripts")) / ("agentogami.exe" if os.name == "nt" else "agentogami")
    if not executable.is_file():
        raise SystemExit("wheel-smoke requires the installed agentogami console script")
    work.mkdir(parents=True, exist_ok=True)
    # Child console scripts must not inherit a checkout path or host settings.
    environ = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("PYTHON", "AGENTOGAMI_"))
    }
    environ["PYTHONUTF8"] = "1"

    def run(*args: str, cwd: Path, extra: dict[str, str] | None = None) -> None:
        print("agentogami " + " ".join(args), flush=True)
        subprocess.run([str(executable), *args], cwd=cwd, env={**environ, **(extra or {})}, check=True)

    # Never reuse a previous generated client: stale files can hide missing data.
    with tempfile.TemporaryDirectory(prefix="wheel-smoke-", dir=work) as directory:
        root = Path(directory)
        run("new", "demo", cwd=root)
        client = root / "demo"
        deploy = client / "deploy"
        # The stock template has dev/prod. Test changes only the environment name.
        test = (deploy / "dev.yaml").read_text(encoding="utf-8").replace("environment: dev", "environment: test")
        (deploy / "test.yaml").write_text(test, encoding="utf-8")
        with isolated_schema(url) as schema:
            environ = client_environment(client, root, schema.url.render_as_string(hide_password=False))
            run("migrate", "--env", "test", cwd=client)
            # A fresh database has no older release: the 0030 contract step runs at once.
            run("migrate", "--env", "test", "--contract", cwd=client)
            run("check", "--env", "prod", cwd=client)
            # 05.49: the generated client's own conformance suite on the installed wheel (design 12.3: new, check, test),
            # on the test database (its name must end in _test; the suite makes and drops its own schemas there). The
            # synthetic values never authenticate or run a provider request.
            run("test", "--env", "dev", cwd=client, extra={
                "AGENTOGAMI_TEST_DATABASE_URL": url.render_as_string(hide_password=False),
                "AGENTOGAMI_SECRET_REQUESTER": "wheel-smoke-inert-requester-value",
                "AGENTOGAMI_SECRET_REVIEWER": "wheel-smoke-inert-reviewer-value",
            })
    print("wheel-smoke passed", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    smoke(parser.parse_args().work_dir.resolve())


if __name__ == "__main__":
    main()
