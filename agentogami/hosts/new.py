"""`agentogami new <client>`: a client project from the packaged template (work item 02.47; runtime-hosts.md
section 2 row 02.47 and section 6 T02.45-T02.48; design section 12.1 L1150-1164, section 12.3 L1264 and L1271-1277,
section 4.5 L353).

`create_client(client, directory)` copies `agentogami/templates/client/` into a new folder and fills in the client's
name, its package name and the running release. The template is package data, so it works from an installed
wheel with no download. What it does, in this order:

1. **The name.** `<client>` is a project name such as `acme-agent`: lowercase letters and digits, starting with
   a letter, with single hyphens between them, at most 50 characters. The package name is the same with
   `_` for `-` (`acme_agent`), and must not be a Python keyword, a module of the standard library or `agentogami`
   itself, which the client's package would shadow. A name that is refused is explained with one that is valid.
2. **The target.** `./<client>`, or `--dir PATH`, which names the project folder itself. A folder that does not
   exist is created. One that exists and is empty is filled. One that holds anything, or a file, is refused with
   nothing written (LangGraph's rule): the command never overwrites and never deletes what was there.
3. **The rendering, all in memory first.** Every template file is read and filled in before the disk is
   touched, so a defect of the template (a placeholder nobody fills in) stops the command with nothing written.
4. **The writing.** If a write fails, what the command made is taken away again, so no half-written project
   is left to be mistaken for a good one.

**The template's file names.** Every template file ends `.tmpl`, which `new` drops, so pytest, import-linter, the
packaging test, Dependabot and GitHub take none of them for the repository's own code or config (a template
`pyproject.toml` would be one more project; a template `ci.yml` under `.github/` would run). A path part that
starts with `dot_` is written with a leading dot (`dot_github` is `.github`), because setuptools' package-data
globs skip names that start with one. A placeholder is `__NAME__` in a file name or a file's text, replaced with
`str.replace`: `__CLIENT__` (`acme-agent`), `__PACKAGE__` (`acme_agent`), `__AGENTOGAMI_VERSION__` (this release,
`agentogami.__version__`) and `__AGENTOGAMI_REPO__` (where the release's git tag lives). A placeholder the command does
not know is an error, never written out.

Nothing in the generated files is a secret: the deploy files hold references, and `new` prints the names of the
variables to set, never a value.

Pattern from langgraph@49cce0c libs/cli/langgraph_cli/templates.py:create_new (L128-186: "Check if path exists and
is not empty ... Aborting to prevent overwriting files", then copy the template), with changes: the template comes
from package data, not a ZIP download; a target that is a file is refused (LangGraph's `os.listdir` would raise);
the exit code is 2, the code of "the command could not run" (`cli.py`), with one line on stderr.
Pattern from hermes-agent@0a374d167 hermes_cli/profiles.py:create_profile (L1363-1415) and its name rules
(`_PROFILE_NAME_RULE` L270, `_suggest_profile_name` L276-279, `_invalid_profile_name_error` L282-287,
`_RESERVED_NAMES` L208): the name is checked before the disk is touched; an existing folder is never removed
(L1367-1377, "fail closed and name it, never rmtree"); a failure takes away the half-built tree (L1404-1406); the
error for a bad name carries the rule and a name that would do. Changes: the rule is ours (a Python package must
come out of it), the reserved names are the modules a package would shadow, and the tree is built where it will
stay, not in a hidden sibling published with one rename (that would leave the folder with mkdtemp's private
permissions).
"""

from __future__ import annotations

import keyword
import os
import re
import shutil
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from agentogami import __version__
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef

__all__ = ["AGENTOGAMI_REPO", "Created", "NewError", "create_client", "package_name", "render_created"]

AGENTOGAMI_REPO = "agentogami/agentogami"
"""Where the release's git tag lives: the client pins `git+https://github.com/<this>@v<version>`."""

# The references of the template's deploy files (one key variable); `render_created` names their variables.
KEY_REFERENCE = "anthropic_api_key"
DSN_REFERENCE = "postgres_dsn"

_SUFFIX = ".tmpl"
_DOT = "dot_"
_TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")
_PROJECT_NAME = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_MAX_NAME = 50
_TEST_FOLDERS = frozenset({"test", "tests"})  # the client scan treats these folders as test code (check.py)
_NAME_RULE = "use lowercase letters and digits, starting with a letter, with single '-' between them, up to 50 characters"


class NewError(Exception):
    """`new` could not run: the name or the target is refused, or a write failed. `message` is one line for the
    operator; it holds no secret (there is none to hold)."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class Created:
    """A project `new` made: its client name, package name, folder as the caller gave it and files (paths
    relative to the folder, `/`-separated, sorted)."""

    client: str
    package: str
    target: Path
    files: tuple[str, ...]


def package_name(client: str) -> str:
    """The package name for the project name `client` (``acme-agent`` gives ``acme_agent``). Raises `NewError` for
    a name that is not a project name, with a name that would do."""
    problem = _problem(client)
    if problem is not None:
        raise NewError(f"{client!r} is not a valid project name: {problem} (for example: {_suggest(client)})")
    return client.replace("-", "_")


def create_client(client: str, directory: Path | None = None) -> Created:
    """Make the client project `client` in `directory` (``./<client>`` by default) from the packaged template.
    Raises `NewError` with nothing written when the name or the folder is refused, and with nothing left behind
    when a write fails."""
    package = package_name(client)
    target = Path(client) if directory is None else directory
    existed = os.path.lexists(target)
    if existed and not target.is_dir():
        raise NewError(f"{target}: exists and is not a folder; nothing was written")
    try:
        occupied = existed and any(target.iterdir())
    except OSError as error:
        raise NewError(f"{target}: cannot be read ({error.strerror or type(error).__name__}); nothing was written") from None
    if occupied:
        raise NewError(f"{target}: the folder exists and is not empty; nothing was written")
    tokens = {
        "__CLIENT__": client,
        "__PACKAGE__": package,
        "__AGENTOGAMI_VERSION__": __version__,
        "__AGENTOGAMI_REPO__": AGENTOGAMI_REPO,
    }
    rendered = dict(_render(tokens))
    # What a failed write takes away again: the whole new branch of folders, or the contents of the empty
    # folder the caller made.
    made = None if existed else _first_missing(target)
    try:
        target.mkdir(parents=True, exist_ok=True)
        for relative, text in rendered.items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    except BaseException as error:
        _take_away(target, made)
        if isinstance(error, OSError):
            reason = error.strerror or type(error).__name__
            raise NewError(f"{target}: could not write the project ({reason}); nothing was left behind") from None
        raise
    return Created(client=client, package=package, target=target, files=tuple(sorted(rendered)))


def render_created(created: Created) -> str:
    """What `new` prints when it made a project: where, then the next steps. The variables are named, and no
    value is asked for or shown."""
    shown = str(created.target)
    folder = f'"{shown}"' if " " in shown else shown
    key = variable_for(SecretRef(secret=KEY_REFERENCE))
    dsn = variable_for(SecretRef(secret=DSN_REFERENCE))
    return "\n".join(
        [
            f"created {created.client} in {shown} ({len(created.files)} files, pinned to agentogami {__version__})",
            "",
            "next steps:",
            f"  1. cd {folder}",
            f"  2. set {key} (your Anthropic key) in your environment;",
            "     the project holds a reference to it, never its value",
            "  3. agentogami check --env dev",
            f"  4. agentogami dev    (serves the agent here; it starts a throwaway database with Docker unless {dsn}",
            "     names one)",
            "  5. agentogami run    (in a second terminal, in this folder: chat with the agent)",
        ]
    )


def _problem(client: str) -> str | None:
    """Why `client` is not a project name, or ``None``."""
    if len(client) > _MAX_NAME or not _PROJECT_NAME.match(client):
        return _NAME_RULE
    package = client.replace("-", "_")
    if package == "agentogami":
        return "its package would shadow agentogami itself"
    if package in sys.stdlib_module_names or keyword.iskeyword(package):
        return f"its package {package!r} is a Python keyword or a module of the standard library"
    if package in _TEST_FOLDERS:
        return f"`agentogami check` reads a folder named {package!r} as test code, where agentogami.testing may be imported"
    return None


def _suggest(name: str) -> str:
    """A valid project name close to `name` (Hermes `_suggest_profile_name`)."""
    candidate = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:_MAX_NAME]
    for option in (candidate, f"{candidate}-agent"):
        if _problem(option) is None:
            return option
    return "acme-agent"


def _render(tokens: Mapping[str, str]) -> Iterator[tuple[str, str]]:
    """Each template file as (its path in the new project, its filled-in text), in path order. Raises `NewError`
    for a placeholder `tokens` does not fill, or a file that does not end `.tmpl`: those are the template's own
    defects, found before anything is written."""
    root = resources.files("agentogami") / "templates" / "client"
    if not root.is_dir():
        raise NewError("the client template is missing from this install of agentogami")
    for source, text in sorted(_template_files(root)):
        yield _fill_path(source, tokens), _fill(text, tokens, source)


def _template_files(folder: Any) -> Iterator[tuple[str, str]]:
    """(path below `folder`, text) of every file below it. `folder` is a `Traversable`, so a zipped install reads
    as well as a folder does."""
    for entry in folder.iterdir():
        if entry.is_dir():
            for path, text in _template_files(entry):
                yield f"{entry.name}/{path}", text
        else:
            yield entry.name, entry.read_text(encoding="utf-8")


def _fill_path(source: str, tokens: Mapping[str, str]) -> str:
    parts = []
    for part in source.split("/"):
        part = _fill(part, tokens, source)
        parts.append("." + part[len(_DOT) :] if part.startswith(_DOT) else part)
    if not parts[-1].endswith(_SUFFIX):
        raise NewError(f"the template file {source} does not end {_SUFFIX}")
    parts[-1] = parts[-1][: -len(_SUFFIX)]
    return "/".join(parts)


def _fill(text: str, tokens: Mapping[str, str], source: str) -> str:
    for token, value in tokens.items():
        text = text.replace(token, value)
    left = _TOKEN.search(text)
    if left is not None:
        raise NewError(f"the template file {source} holds the placeholder {left.group()}, which nothing fills in")
    return text


def _first_missing(target: Path) -> Path:
    """The first folder of `target`'s path that does not exist yet (the root of what `mkdir` will make)."""
    first = target
    while not os.path.lexists(first.parent):
        first = first.parent
    return first


def _take_away(target: Path, made: Path | None) -> None:
    """Undo a failed write: remove what was made (`made` is the first new folder), or empty the folder that was
    there (it was empty, so everything in it is ours). Hermes `create_profile` L1404-1406."""
    if made is not None:
        shutil.rmtree(made, ignore_errors=True)
        return
    for child in target.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
