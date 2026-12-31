"""Packaging invariants: what the built wheel ships (spec 00 §4 "Dependencies", work item 00.4,
T00.6; design §13.1).

``[tool.setuptools] packages`` is a static list, and a static list drifts whenever a package
is added: ``agentogami.ext.brain`` was missing from it, so an installed wheel raised
``ModuleNotFoundError`` on the first brain import, and ``py.typed`` was declared as package
data but the file did not exist. Since 05.49 the brain is a separate package (clients/brain). These tests build the wheel and compare it with the source
tree, so the next new package (``agentogami.kernel``, ``agentogami.testing``) cannot be forgotten
silently. The wheel is built from a copy of the tree: building in place leaves ``build/`` and
``*.egg-info`` behind, and a stale ``build/lib`` can leak files into a later wheel. The build
is offline (``--no-build-isolation --no-index``): tests make no network call (CLAUDE.md rule 5),
and a subprocess is outside the conftest network guard, so the flags are what keep it so. It
builds with the setuptools of the dev group (``pip install -e . --group dev``).
"""

from __future__ import annotations

import importlib.util
from email.parser import Parser
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from packaging.requirements import Requirement

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: pytest itself depends on tomli there
    import tomli as tomllib  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "agentogami"


DEV_GROUP_HINT = "install the dev group: pip install -e . --group dev"
# 00.9: building the wheel took 10.1 s in the full run's --durations (threshold 3 s), so every test
# that takes `wheel` is marked slow: whichever of them runs first pays for the build.


@pytest.mark.slow
def test_release_wheel_preserves_core_version_from_single_source(wheel: zipfile.ZipFile) -> None:
    """05.41: dynamic metadata must preserve the existing distributable identity."""
    (metadata_name,) = (name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
    metadata = Parser().parsestr(wheel.read(metadata_name).decode("utf-8"))
    assert metadata["Name"] == "agentogami"
    assert metadata["Version"] == "0.2.0"
    assert "agentogami/_version.py" in wheel.namelist()


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Iterator[zipfile.ZipFile]:
    """Build the wheel once for this module, from a copy of the tree, and open it."""
    if importlib.util.find_spec("setuptools") is None:
        pytest.fail(f"setuptools is not importable, so the wheel cannot be built offline: {DEV_GROUP_HINT}")
    work = tmp_path_factory.mktemp("wheel-build")
    shutil.copy(REPO_ROOT / "pyproject.toml", work / "pyproject.toml")
    shutil.copy(REPO_ROOT / "README.md", work / "README.md")
    shutil.copy(REPO_ROOT / "LICENSE", work / "LICENSE")
    shutil.copy(REPO_ROOT / "NOTICE", work / "NOTICE")
    shutil.copy(REPO_ROOT / "THIRD_PARTY_NOTICES.md", work / "THIRD_PARTY_NOTICES.md")
    shutil.copytree(PACKAGE_DIR, work / "agentogami", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    out = work / "dist"
    done = subprocess.run(
        [
            sys.executable, "-m", "pip", "wheel", ".", "--no-deps",
            "--no-build-isolation", "--no-index", "--quiet", "-w", str(out),
        ],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1"},
    )
    assert done.returncode == 0, f"pip wheel failed ({DEV_GROUP_HINT}):\n{done.stdout}\n{done.stderr}"
    (built,) = out.glob("agentogami-*.whl")
    with zipfile.ZipFile(built) as archive:
        yield archive


@pytest.mark.slow
def test_package_includes_py_typed_and_no_product(wheel: zipfile.ZipFile) -> None:
    """05.49: the brain is its own package (clients/brain): the core wheel ships `py.typed` and none of the product.
    The brain's own wheel is built and checked in tests/clients/brain/test_package_0549.py."""
    shipped = set(wheel.namelist())
    assert "agentogami/py.typed" in shipped
    product = sorted(n for n in shipped if n.startswith(("agentogami/ext/", "brain/", "clients/")) or n == "agentogami/buildspec.py"
                     or n == "agentogami/data/engine-table.json")
    assert not product, f"the core wheel ships product files: {product}"


# Ported from hermes-agent@0a374d167 tests/test_packaging_py_modules.py:
# test_every_root_module_imported_by_packaged_code_is_shipped, with changes: Hermes derives
# the set of modules that packaged code imports (root modules); agentogami's packages list is
# static, so we compare the whole source tree with the wheel. That is stricter: a module that
# nothing imports yet (agentogami.testing, for a client's CI) must ship too, and data files and
# py.typed are included.
@pytest.mark.slow
def test_every_file_of_the_package_source_is_shipped(wheel: zipfile.ZipFile) -> None:
    source = {
        p.relative_to(REPO_ROOT).as_posix()
        for p in PACKAGE_DIR.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    assert "agentogami/__init__.py" in source and "agentogami/data/card-graph.json" in source
    missing = sorted(source - set(wheel.namelist()))
    assert not missing, f"the wheel would not ship: {missing}"


# 02.47: `agentogami new` renders the client template from package data, so an installed agentogami must carry
# it whole. The test above compares every file; this one names the paths a package-data glob would drop first
# (a name with a leading dot, a folder named `__PACKAGE__`) and holds that the template ships only as `.tmpl`.
@pytest.mark.slow
def test_client_template_ships_in_the_wheel(wheel: zipfile.ZipFile) -> None:
    shipped = {n for n in wheel.namelist() if n.startswith("agentogami/templates/client/")}
    for needed in (
        "agent.yaml.tmpl",
        "deploy/prod.yaml.tmpl",
        "dot_github/workflows/ci.yml.tmpl",
        "dot_github/workflows/bump_agentogami_pin.yml.tmpl",
        "dot_github/dependabot.yml.tmpl",
        "dot_gitignore.tmpl",
        "src/__PACKAGE__/tools/words.py.tmpl",
    ):
        assert f"agentogami/templates/client/{needed}" in shipped, f"the wheel does not ship the template file {needed}"
    assert [n for n in shipped if not n.endswith(".tmpl")] == []


# Ported from hermes-agent@0a374d167 tests/test_packaging_metadata.py:
# test_test_dependencies_are_group_only_in_manifest_and_lock, with changes: a PEP 735
# [dependency-groups] table with exact pins (design §13.1), and the check is made on the wheel's
# METADATA too. We have no lock file (uv.lock is ignored: pip + .venv is this project's tool).
@pytest.mark.slow
def test_test_dependencies_are_group_only_in_manifest_and_wheel(wheel: zipfile.ZipFile) -> None:
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "dev" in manifest["dependency-groups"]
    assert "dev" not in manifest["project"].get("optional-dependencies", {})
    group = {req.name: req for req in map(Requirement, manifest["dependency-groups"]["dev"])}
    assert {"pytest", "import-linter"} <= set(group)
    for name, req in group.items():
        specs = list(req.specifier)
        assert len(specs) == 1 and specs[0].operator == "==" and "*" not in specs[0].version, (
            f"{name} must be pinned to one exact version, got {req}"
        )
    (metadata_name,) = (n for n in wheel.namelist() if n.endswith(".dist-info/METADATA"))
    metadata = wheel.read(metadata_name).decode("utf-8")
    assert "Provides-Extra: dev" not in metadata
    assert not any(line.startswith("Requires-Dist: pytest") for line in metadata.splitlines())


@pytest.mark.slow
def test_stage_two_kernel_pins_are_required_in_manifest_and_offline_wheel(wheel: zipfile.ZipFile) -> None:
    """A plain install receives exactly the approved kernel dependencies."""
    approved = {
        "pydantic-ai-slim==1.107.7", "pydantic-graph==1.107.7", "pydantic==2.14.2",
        "genai-prices==0.0.71", "anthropic==0.117.0", "openai==2.45.0",
        "google-genai==2.33.0", "fastmcp==3.4.10", "mcp==1.30.0",
        "sqlalchemy[asyncio]==2.0.55", "alembic==1.20.1", "psycopg[binary]==3.3.7",
        "pyyaml==6.0.3", "pypdf==7.2.0", "pathspec==1.1.1", "h11==0.16.0",
        "sqlglot==27.29.0",  # Pinned permissive SQL AST parser for the isolated test-world
        "graphql-core==3.3.3",  # Reads a GraphQL request's fixed text to prove that it only reads (MIT)
        "jsonschema==4.26.0",  # A typed answer's schema check (MIT)
    }
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert set(manifest["dependencies"]) == approved
    assert manifest["optional-dependencies"]["kernel"] == [], "keep existing client [kernel] installs compatible"
    (metadata_name,) = (n for n in wheel.namelist() if n.endswith(".dist-info/METADATA"))
    metadata = Parser().parsestr(wheel.read(metadata_name).decode("utf-8"))
    required = [Requirement(value) for value in metadata.get_all("Requires-Dist", [])]
    assert {str(req) for req in required if req.marker is None} == approved
    assert "kernel" in metadata.get_all("Provides-Extra", [])
    versions = {Requirement(value).name: next(iter(Requirement(value).specifier)).version for value in approved}
    for values in manifest["optional-dependencies"].values():
        for value in values:
            extra = Requirement(value)
            if extra.name in versions:
                assert extra.specifier.contains(versions[extra.name]), f"extra conflicts with required pin: {extra}"


# Ported from hermes-agent@0a374d167 pyproject.toml L548 and L563 (a precaution, not code): its
# [build-system] requires pins the same setuptools as its dev group. Every build outside this
# file uses build isolation and so the [build-system] pin; this file builds with the dev group's.
# The two must be one version, or the tested builder is not the shipping one.
def test_build_backend_pin_equals_the_dev_group_pin() -> None:
    manifest = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    backend = {req.name: req for req in map(Requirement, manifest["build-system"]["requires"])}
    group = {req.name: req for req in map(Requirement, manifest["dependency-groups"]["dev"])}
    assert str(backend["setuptools"].specifier) == str(group["setuptools"].specifier), (
        f"[build-system] requires {backend['setuptools']}, the dev group {group['setuptools']}"
    )
    assert str(group["setuptools"].specifier).startswith("==")


# "THIRD_PARTY_NOTICES.md ships in the wheel and the image" (AGENTS.md, benchmark step 8).
# Hermes lists its LICENSE in `license-files` (`hermes-agent@0a374d167 pyproject.toml` L17-18);
# with a table licence, agentogami gets the same result under [tool.setuptools].
@pytest.mark.slow
def test_third_party_notices_ship_in_the_wheel(wheel: zipfile.ZipFile) -> None:
    names = wheel.namelist()
    (metadata_name,) = (n for n in names if n.endswith(".dist-info/METADATA"))
    dist_info = metadata_name.rsplit("/", 1)[0]
    assert f"{dist_info}/licenses/THIRD_PARTY_NOTICES.md" in names, (
        "the wheel does not ship THIRD_PARTY_NOTICES.md: set license-files under [tool.setuptools]"
    )
    metadata = wheel.read(metadata_name).decode("utf-8")
    assert "License-File: THIRD_PARTY_NOTICES.md" in metadata.splitlines()


def test_notices_name_the_lgpl_sandbox_components_with_their_source_arrangement() -> None:
    """carry: the shipped notices name libquadmath and autocommand, their licences, where the
    full texts sit in the image, and that matching source for shipped binaries is still open."""
    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    section = notices.split("## Sandbox image: LGPL components (libquadmath, autocommand)\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    for needle in ("libquadmath", "LGPL-2.1-or-later", "autocommand 2.2.2", "LGPL-3.0",
                   "Replacement and relinking", "Matching source", "distribution_ready"):
        assert needle in section, needle
    for relative in ("deploy/sandbox/native-inputs/licenses/wheels/numpy/numpy-2.2.6.dist-info/LICENSE.txt",
                     "deploy/sandbox/native-inputs/licenses/base-extra/usr/local/lib/python3.11/site-packages/"
                     "setuptools/_vendor/autocommand-2.2.2.dist-info/LICENSE"):
        assert (REPO_ROOT / relative).is_file(), relative


@pytest.mark.slow
def test_release_postgres_extra_uses_the_existing_core_pins(wheel: zipfile.ZipFile) -> None:
    """05.40: selecting postgres cannot introduce a second database substrate."""
    (metadata_name,) = (n for n in wheel.namelist() if n.endswith(".dist-info/METADATA"))
    metadata = Parser().parsestr(wheel.read(metadata_name).decode("utf-8"))
    assert "postgres" in metadata.get_all("Provides-Extra", [])
    postgres = {
        str(Requirement(value)).split(";", 1)[0].strip()
        for value in metadata.get_all("Requires-Dist", [])
        if Requirement(value).marker is not None
        and Requirement(value).marker.evaluate({"extra": "postgres"})
    }
    assert postgres == {
        "sqlalchemy[asyncio]==2.0.55", "alembic==1.20.1", "psycopg[binary]==3.3.7",
    }
