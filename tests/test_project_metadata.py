"""Packaging metadata in pyproject.toml: required kernel dependencies and exact pins.

Work item 00.5, spec 00 §4 ("Dependencies"): a `kernel` extra with exact pins for
pydantic-ai-slim, sqlalchemy, alembic and psycopg, required at stage 2. Design §13.1: "Pin exact
versions". CLAUDE.md rule 5: dependencies are pinned to exact versions.
"""

from collections import Counter
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: pytest itself installs tomli there
    import tomli as tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

# Spec 00 §4, "Dependencies", and spec 01 work item 01.01 (§2, Appendix A): the SDK pin set. genai-prices
# is pydantic-ai's usage extractor, pinned because 0.1.x makes every OpenAI turn report zero usage
# (00.5 review fix; tests/test_kernel_usage_extraction.py proves what the pin buys). The provider
# SDKs are the ones spec 02 enables (anthropic's anthropic and openai wires; Gemini), at reference's
# versions. tests/contracts/test_sdk_pins.py checks the installed versions against these pins.
KERNEL_PACKAGES = {
    "pydantic-ai-slim",
    "pydantic-graph",
    "pydantic",
    "genai-prices",
    "anthropic",
    "openai",
    "google-genai",
    "fastmcp",
    "mcp",
    "sqlalchemy",
    "alembic",
    "psycopg",
    "pyyaml",
}


# Ported from hermes-agent@0a374d167 tests/test_project_metadata.py:_load_optional_dependencies
def _load_project_metadata():
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with pyproject_path.open("rb") as handle:
        project = tomllib.load(handle)["project"]
    return project


# Ported from hermes-agent@0a374d167 tests/test_project_metadata.py:_exact_pins
def _exact_pins(specs):
    pins = {}
    for spec in specs:
        requirement = spec.split(";", 1)[0].strip()
        if "==" not in requirement:
            continue
        package, version = requirement.split("==", 1)
        package = package.split("[", 1)[0].lower().replace("_", "-")
        pins[package] = version
    return pins


# Ported from hermes-agent@0a374d167
# tests/test_project_metadata.py:test_extras_pin_each_package_at_one_version
# with changes: the docstring and message drop Hermes's uv.lock and lazy_deps history.
def test_extras_pin_each_package_at_one_version():
    """One package, one version, across every extra.

    Two extras pinning the same package at different versions leave the
    installed version to whichever the resolver picks, and silently drop the
    other pin.
    """
    project = _load_project_metadata()
    optional_dependencies = {"required": project["dependencies"], **project["optional-dependencies"]}

    pins: dict[str, dict[str, set[str]]] = {}
    for extra, specs in optional_dependencies.items():
        for package, version in _exact_pins(specs).items():
            pins.setdefault(package, {}).setdefault(version, set()).add(extra)

    drift = {
        package: {v: sorted(extras) for v, extras in versions.items()}
        for package, versions in pins.items()
        if len(versions) > 1
    }
    assert not drift, (
        "extras pin the same package at different versions — the resolver "
        f"would install whichever wins and silently drop the other: {drift}"
    )


def _is_exact(requirement: Requirement) -> bool:
    specifiers = list(requirement.specifier)
    return (
        requirement.url is None
        and len(specifiers) == 1
        and specifiers[0].operator == "=="
        and "*" not in specifiers[0].version
    )


def test_required_kernel_dependencies_pin_every_package_exactly():
    """moves all approved kernel pins into the plain installation surface."""
    project = _load_project_metadata()
    assert project["optional-dependencies"]["kernel"] == [], "retain the compatibility extra"
    requirements = [Requirement(spec) for spec in project["dependencies"]]
    missing = KERNEL_PACKAGES - {canonicalize_name(r.name) for r in requirements}
    assert not missing, f"required kernel dependencies lack {sorted(missing)} (spec 00 §4)"

    loose = [str(r) for r in requirements if not _is_exact(r)]
    assert not loose, f"kernel pins must be exact (`==`, no wildcard): {loose}"


def test_required_kernel_dependencies_name_each_package_once():
    """A package listed twice, even at two exact versions, leaves pip to resolve
    a conflict (or to take the last pin): `"alembic==1.18.4", "alembic==1.18.3"`
    passed both tests above."""
    requirements = [Requirement(spec) for spec in _load_project_metadata()["dependencies"]]
    counts = Counter(canonicalize_name(r.name) for r in requirements)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    assert not repeated, f"required kernel dependencies name these packages more than once: {repeated}"
