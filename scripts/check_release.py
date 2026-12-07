"""Offline release metadata admission (design §12.6; bounded work item 05.41).

No publication, workflow gate or remote lookup is performed. The caller must
provide trusted local publication evidence; this script cannot authenticate it
or prove remote freshness. A future release workflow must acquire authoritative
evidence again before publication.

Usage: check_release.py --tag vX.Y.Z --date YYYY-MM-DD
    --publication-evidence snapshot.json [--root PATH]

The snapshot is a JSON object with channel="git-tags", complete=true and tags
containing the complete tag-name list supplied by the caller. Missing,
incomplete or malformed evidence is unknown, never an available version.
"""

from __future__ import annotations

import argparse
import ast
from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys


# Ported from hermes-agent@0a374d167 hermes_cli/update_channel.py:STABLE_TAG_RE
# and scripts/releases/semver.py:is_stable_version, with changes: no desktop
# major-version ceiling; ASCII decimal components for canonical vX.Y.Z identity.
STABLE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def read_version(root: Path) -> str:
    """Read the literal source without importing agentogami or its dependencies."""
    module = ast.parse((root / "agentogami/_version.py").read_text(encoding="utf-8"))
    assignments = [node for node in module.body if isinstance(node, ast.Assign)]
    if len(assignments) != 1:
        raise ValueError("Version source must contain one literal __version__ assignment")
    assignment = assignments[0]
    if len(assignment.targets) != 1 or not isinstance(assignment.targets[0], ast.Name) or assignment.targets[0].id != "__version__":
        raise ValueError("Version source must assign __version__")
    version = ast.literal_eval(assignment.value)
    if not isinstance(version, str):
        raise ValueError("Version source must be a string literal")
    if not STABLE_VERSION.fullmatch(version):
        raise ValueError("Version must be canonical stable X.Y.Z")
    return version


def require_date(value: str) -> None:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Date must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Date is not a valid calendar date") from exc


# Ported from pi@a13d35a7 scripts/release.mjs:updateChangelogsForRelease,
# with changes: validate its dated heading without mutating the local record;
# missing, malformed and duplicate sections refuse instead of silently skipping.
def require_changelog(root: Path, version: str, expected_date: str) -> None:
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = list(re.finditer(r"^## (.+)$", text, re.MULTILINE))
    entries: dict[str, str] = {}
    for index, heading in enumerate(headings):
        title = heading.group(1)
        if title == "[Unreleased]":
            continue
        match = re.fullmatch(r"\[([^\]]+)\] - (.+)", title)
        if match is None or not STABLE_VERSION.fullmatch(match.group(1)):
            raise ValueError("Changelog needs canonical dated semver headings")
        entry_version, entry_date = match.groups()
        try:
            require_date(entry_date)
        except ValueError as exc:
            raise ValueError("Changelog date is invalid") from exc
        if entry_version in entries:
            raise ValueError("Changelog contains a duplicate version")
        entries[entry_version] = entry_date
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        if not text[heading.end():end].strip():
            raise ValueError("Changelog entry must describe its changes")
    if entries.get(version) != expected_date:
        raise ValueError("Changelog must contain the core version with the expected date")


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate publication evidence field")
        result[name] = value
    return result


# Ported from deepagents@4394bcd .github/workflows/release.yml:check-version
# (L411-458), with changes: uses git tags; validate a trusted caller's
# offline snapshot, never turn missing/unverifiable evidence into availability.
def require_unpublished(path: Path, tag: str) -> None:
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError) as exc:
        raise ValueError("Publication evidence cannot be verified") from exc
    if not isinstance(evidence, dict) or evidence.get("channel") != "git-tags" or evidence.get("complete") is not True:
        raise ValueError("Publication evidence must be a complete git-tags snapshot")
    tags = evidence.get("tags")
    if not isinstance(tags, list) or any(not isinstance(item, str) or not item for item in tags):
        raise ValueError("Publication evidence must contain a tag-name list")
    if len(set(tags)) != len(tags):
        raise ValueError("Publication evidence contains duplicate tags")
    for item in tags:
        # NUL cannot be represented in an OS argument; never let a launcher
        # truncate the supplied name before Git validates it.
        if "\x00" in item:
            raise ValueError("Publication evidence contains an invalid Git tag name")
        try:
            # Git's builtin verifier owns the complete ref grammar. Prefixing
            # refs/tags/ validates tag names without options or normalization.
            # NET-NEW: 5s bounds a local syntax check; an unavailable/hung
            # verifier leaves the evidence unknown and therefore refused.
            verified = subprocess.run(
                ["git", "check-ref-format", f"refs/tags/{item}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5, check=False,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Publication evidence Git tag verifier is unavailable") from exc
        if verified.returncode != 0:
            raise ValueError("Publication evidence contains an invalid Git tag name")
    if tag in tags:
        raise ValueError(f"{tag} is already published in the supplied snapshot")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--tag", required=True)
    parser.add_argument("--date", required=True, help="Expected changelog date, YYYY-MM-DD")
    parser.add_argument("--publication-evidence", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        version = read_version(args.root)
        # Hermes stable.py:require_stable_identity rejects mismatched payloads.
        if args.tag != f"v{version}":
            raise ValueError("Tag must exactly match the core version: vX.Y.Z")
        require_date(args.date)
        require_changelog(args.root, version, args.date)
        require_unpublished(args.publication_evidence, args.tag)
    except (OSError, ValueError, SyntaxError) as exc:
        # release_dry_run.py forwards this line into a CI log. A plain ValueError carries one of this file's own messages;
        # any other error (an OSError holds a local path) is named by its class only.
        print(f"Release refused: {str(exc) if type(exc) is ValueError else type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"Offline metadata check passed for v{version}; supplied snapshot only; remote freshness unverified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
