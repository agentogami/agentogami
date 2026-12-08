"""Skill sources and exact tree pins (04.20; /080/084/094; design 10.2/12.6).

No skill catalog/tool loader lives here (04.21-23). Sources are a client
path through BuildContext, or the exact trusted released repository library.
There is no download, installer, source execution, cwd lookup or version fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import unicodedata
from pathlib import Path

from pydantic import BaseModel

from agentogami.contracts import AgentSpec, LocalSkillSpec, SharedSkillSpec, SpecRejected
from agentogami.kernel.compose.capabilities import CapabilityBuildContext

# Trusted code location, not cwd or an ancestor search. No bundle is shipped yet;
# the release must install this exact repository layout or refs remain unavailable.
_LIBRARY_ROOT = Path(__file__).resolve().parents[3] / "skills"
_FORMAT = "agentogami.skill-tree.v1"
# Ported from openclaw@c074824a27c96d3983043f9eeb33823cd1772d8c
# packages/gateway-protocol/src/schema/skill-library.ts:SKILL_LIBRARY_MAX_* (5-7)
# and src/skills/library/bundle.ts:SKILL_LIBRARY_MAX_PATH_COMPONENTS (19).
_MAX_FILES, _MAX_FILE_BYTES, _MAX_BUNDLE_BYTES = 256, 1024 * 1024, 8 * 1024 * 1024
_MAX_COMPONENTS, _MAX_ENTRIES = 16, 512
_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)|^(?:conin|conout)\$$", re.I)


class SkillPinRefused(ValueError):
    """Fixed diagnostic only: never filesystem exception text, content or absolute paths."""


class _PinConfig(BaseModel):
    """No model-controlled settings: only the existing BuildContext path port is used."""


# Ported from openclaw@c074824a2 src/skills/library/bundle.ts:
# validateSkillBundlePath / validateSkillLibraryPath (109-146), with changes:
# do not inspect forbidden secret/research trees; no executable-bit metadata in
# 's content pin (the same bytes pin identically on Windows/Linux).
def _portable(path: str) -> None:
    parts = path.split("/")
    if (len(path) > 512 or len(parts) > _MAX_COMPONENTS or any(
        not p or p in {".", ".."} or re.search(r'[\\<>:"|?*]', p)
        or any(ord(c) < 32 or ord(c) == 127 for c in p) or p[-1:] in {" ", "."}
        or p != unicodedata.normalize("NFC", p) or _RESERVED.search(p)
        or p.casefold() in {".git", "node_modules", ".agentogami", "archive", "current situation"}
        or p.casefold() == ".env" or p.casefold().startswith(".env.") for p in parts
    )):
        raise SkillPinRefused("skill source contains an unsupported portable path")
    path.encode("utf-8")


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_file_attributes", 0))


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _listing(root: Path):
    found, pending, total, portable_paths = {}, [(root, "")], 0, set()
    while pending:
        directory, prefix = pending.pop()
        info = directory.lstat()
        if directory.resolve(strict=True) != directory or _link(info) or not stat.S_ISDIR(info.st_mode):
            raise SkillPinRefused("skill tree contains a link or special file")
        found[prefix] = _identity(info)
        with os.scandir(directory) as entries:
            for entry in entries:
                total += 1
                if total > _MAX_ENTRIES:
                    raise SkillPinRefused("skill tree exceeds traversal limits")
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                _portable(relative)
                folded = relative.casefold()
                if folded in portable_paths:
                    raise SkillPinRefused("skill tree contains colliding portable paths")
                portable_paths.add(folded)
                # Windows DirEntry.stat reports zero dev/ino/nlink from its
                # enumeration cache. A real lstat supplies opened-file identity
                # and hardlink authority; never weaken that check to fit zeros.
                info = Path(entry.path).lstat()
                if _link(info):
                    raise SkillPinRefused("skill tree contains a link or special file")
                if stat.S_ISDIR(info.st_mode):
                    pending.append((Path(entry.path), relative))
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    found[relative] = _identity(info)
                else:
                    raise SkillPinRefused("skill tree contains a link or special file")
    return found


def _assert_tree_position(root, relative, before):
    """Bind each opened file to the original canonical root and parent identities.

    File identity alone is insufficient if a parent retargeted during traversal:
    its enumerated files may already be outside. Check before opening/reading,
    not merely in the final post-read tree comparison.
    """
    if root.resolve(strict=True) != root:
        raise SkillPinRefused("skill tree changed while being verified")
    parts = relative.split("/")
    for count in range(len(parts)):
        prefix = "/".join(parts[:count])
        directory = root / prefix
        if _identity(directory.lstat()) != before[prefix] or directory.resolve(strict=True) != directory:
            raise SkillPinRefused("skill tree changed while being verified")


# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# tools/skills_guard.py:_content_digest (669-685), adapted to 's full,
# versioned path/hash/size list, not concatenated bytes or a truncated digest.
# OpenClaw bundle.ts:readSkillBundleTree (367-472) supplies bounded traversal,
# reject-links/opened-file identity and re-verification precautions. Unlike its
# installer this function never writes, stages, publishes or executes anything.
def skill_tree_pin(root: Path) -> str:
    return _skill_tree_snapshot(root)[0]


def _skill_tree_snapshot(root: Path, *, _files=None) -> tuple[str, bytes, bool]:
    """04.21/04.59: retain prose and script presence from the same verified tree."""
    try:
        before = _listing(root)
        files = [(rel, info) for rel, info in before.items() if stat.S_ISREG(info[2])]
        if not files or len(files) > _MAX_FILES or not any(rel == "SKILL.md" for rel, _ in files):
            raise SkillPinRefused("skill tree needs SKILL.md and at most 256 files")
        folded = set()
        manifest, total, body = [], 0, b""
        for relative, info in sorted(files):  # plain POSIX strings, never OS Path ordering
            key = relative.casefold()
            if key in folded:
                raise SkillPinRefused("skill tree contains colliding portable paths")
            folded.add(key)
            if info[4] > _MAX_FILE_BYTES:
                raise SkillPinRefused("skill tree exceeds file or total byte limits")
            path = root / relative
            _assert_tree_position(root, relative, before)
            # Ported from openclaw@c074824a2 src/infra/package-update-integrity.ts:hashFile
            # (204), with changes: optional flags for Windows, whose pathname open
            # has no O_NONBLOCK/O_NOFOLLOW guarantee. This is not an open deadline.
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                # Require a regular, single-link, non-reparse opened object and
                # matching identity before reading, including without OS flags.
                opened = os.fstat(stream.fileno())
                if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _link(opened)
                        or _identity(opened) != info or _identity(path.lstat()) != info
                        or path.resolve(strict=True) != path):
                    raise SkillPinRefused("skill tree changed while being verified")
                _assert_tree_position(root, relative, before)
                data = stream.read(_MAX_FILE_BYTES + 1)
                if (_identity(os.fstat(stream.fileno())) != info or _identity(path.lstat()) != info
                        or len(data) != info[4] or len(data) > _MAX_FILE_BYTES):
                    raise SkillPinRefused("skill tree changed while being verified")
            total += len(data)
            if total > _MAX_BUNDLE_BYTES:
                raise SkillPinRefused("skill tree exceeds file or total byte limits")
            if relative == "SKILL.md":
                data.decode("utf-8-sig")
                body = data
            if _files is not None and relative != 'SKILL.md':
                _files[relative] = data   # Every file besides SKILL.md; scripts/ ones are told apart by the caller
            manifest.append([relative, hashlib.sha256(data).hexdigest(), len(data)])
        if _listing(root) != before:
            raise SkillPinRefused("skill tree changed while being verified")
        encoded = json.dumps([_FORMAT, manifest], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # / v1 04.24 places skill scripts in scripts/. Classify the exact
        # pinned manifest, never a second pathname read after verification.
        scripts = any(relative.split("/")[0].casefold() == "scripts" for relative, _ in files)
        return "sha256:" + hashlib.sha256(encoded).hexdigest(), body, scripts
    except SkillPinRefused:
        raise
    except (OSError, ValueError, RuntimeError, UnicodeError):
        raise SkillPinRefused("skill source is unavailable or cannot be verified") from None


def portable(path: str) -> None:
    """The public spelling of `_portable` (a skill file name compose can keep: raises `SkillPinRefused` otherwise), for a host in
    another component (tests/test_private_imports.py)."""
    _portable(path)


def skill_tree_snapshot(root: Path, *, files=None) -> tuple[str, bytes, bool]:
    """The public spelling of `_skill_tree_snapshot` (the pin, the prose and whether scripts exist of one verified skill tree;
    `files`, when given, receives the bytes read), for a host in another component (tests/test_private_imports.py)."""
    return _skill_tree_snapshot(root, _files=files)


def _context(root, env, secrets):
    return CapabilityBuildContext(config=_PinConfig(), binding={}, env=env, models={}, secrets=secrets, root=root)


def _source_directory(path: Path) -> None:
    # Inspect lexical components before resolve erases links/reparse points.
    # Host volume/user ancestors need directory/link policy, not bundle names.
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if _link(info) or not stat.S_ISDIR(info.st_mode):
            raise SkillPinRefused("skill source contains a link or unsupported directory")


def _resolved_source(root, relative, env, secrets):
    _portable(relative)
    _source_directory(root.absolute() / relative)
    # Retain the existing context port and canonical containment authority.
    resolved = _context(root, env, secrets).resolve_path(relative)
    _portable(resolved.relative_to(root.resolve(strict=True)).as_posix())
    _source_directory(resolved)
    return resolved


def _source(entry, *, root, env, secrets):
    if isinstance(entry, LocalSkillSpec):
        if root is None:
            raise SkillPinRefused("local skills require an explicit client package root")
        return _resolved_source(root, entry.path.replace("\\", "/"), env, secrets)
    if isinstance(entry, SharedSkillSpec):
        library, name_version = entry.ref.split("/")
        name, version = name_version.split("@")
        relative = f"{library}/{name}/{version}"
        return _resolved_source(_LIBRARY_ROOT, relative, env, secrets)
    raise SkillPinRefused("skill source must be a client path or an exact released library reference")


def _has_ignored_tools_metadata(data: bytes) -> bool:
    # Ported from hermes-agent@0a374d167 tools/skills_guard.py:THREAT_PATTERNS
    # allowed_tools_field (366-368), with changes: same frontmatter boundary as
    # our loader, pinned bytes only, and its underscore spelling. Return no value
    # from the content, and never import a capability implementation into kernel.
    front = re.match(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", data.decode("utf-8-sig"), re.DOTALL)
    return front is not None and re.search(r"^\s*allowed[-_]tools\s*:", front.group(1), re.I | re.M) is not None


def review_skill_pins(spec: AgentSpec, *, root: Path | None, env: str, secrets, _snapshots=None) -> dict:
    """Proposals only; never rewrite agent.yaml, bundles or the pin under review."""
    result = {}
    for index, entry in enumerate(spec.skills):
        try:
            path = _source(entry, root=root, env=env, secrets=secrets)
            files = {} if _snapshots is not None else None
            pin, body, scripts = _skill_tree_snapshot(path, _files=files)
            result[str(index)] = {"status": "reviewed", "source": ({"path": entry.path} if isinstance(entry, LocalSkillSpec)
                else {"ref": entry.ref}), "pinned": entry.hash, "proposed_hash": pin, "changed": pin != entry.hash}
            if scripts and spec.audience != "internal":
                result[str(index)]["audience_refused"] = True
            if scripts and not {"exec", "code_sandbox"} & set(spec.capabilities):
                # Scripts run in the brain's execution capability (`exec`: the brain's own skills and legacy specs), or in a
                # built agent's code sandbox. The designer offers a built agent only code_sandbox (brain_designer_ops), but
                # compose accepts both because it checks any spec, including those the brain itself and older builds carry.
                result[str(index)]["execution_refused"] = True
            if pin == entry.hash and _has_ignored_tools_metadata(body):
                result[str(index)]["ignored_allowed_tools"] = True
            if (_snapshots is not None and pin == entry.hash
                    and not result[str(index)].get("audience_refused")
                    and not result[str(index)].get("execution_refused")):
                # (prose, listed, the scripts for the task sandbox's input manifest, every other file for skill_view, and the
                # folder the skill is pinned at: its folder under the code sandbox's read-only /skills mount)
                scripts = tuple(('skills/'+pin[7:]+'/'+p, data) for p, data in sorted(files.items())
                                if p.split('/')[0].casefold() == 'scripts')
                _snapshots.append((body, entry.listed, scripts, tuple(sorted(files.items())),
                                   entry.path.rsplit('/', 1)[-1] if isinstance(entry, LocalSkillSpec) else ''))
        except (SkillPinRefused, SpecRejected, ValueError, OSError):
            result[str(index)] = {"status": "unverified", "diagnostic": "Skill source unavailable or unsafe; no pin proposal"}
    return result


def verified_skill_report(report, reviews):
    """Discharge only the static unresolved-source refusals after actual pin checks.

    Standalone pure validation has no trusted filesystem root and remains
    conservative. Composer and check_client supply verified filesystem facts;
    no client flag or configured hash can claim that a source was checked.
    """
    pins, refusals, warnings = [], [], list(report.warnings)
    for refusal in report.refusals:
        if refusal.rule != "skills":
            refusals.append(refusal)
            continue
        review = reviews.get(refusal.where.removeprefix("skills."), {})
        if review.get("audience_refused") is True:
            refusals.append(refusal.model_copy(update={
                "message": "customer audience cannot include skills with scripts",
                "hint": "scripted skills require an explicitly internal audience (04.59)",
            }))
            continue
        if review.get("execution_refused") is True:
            refusals.append(refusal.model_copy(update={
                "message": "skills with scripts require the execution capability or the code sandbox",
                "hint": "enable the governed sandbox execution capability, or the code sandbox, for an internal agent (04.24)",
            }))
            continue
        if review.get("status") == "reviewed" and review.get("changed") is False:
            pins.append({**review["source"], "hash": review["proposed_hash"]})
            if review.get("ignored_allowed_tools") is True:
                warnings.append(refusal.model_copy(update={"where": refusal.where + ".allowed-tools",
                    "message": "allowed-tools metadata is ignored; skills grant no tools or scopes", "hint": None}))
            continue
        message = ("skill content pin does not match the configured hash" if review.get("status") == "reviewed"
                   else "skill source or pin cannot be verified at the trusted root")
        refusals.append(refusal.model_copy(update={"message": message,
            "hint": "check the source and review check --update-pins; no source or configuration is changed"}))
    return report.model_copy(update={"refusals": tuple(refusals), "skill_pins": tuple(pins), "warnings": tuple(warnings)})
