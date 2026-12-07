"""04.24/complete bounded proposal data, without authority or I/O."""
from collections.abc import Mapping
from fnmatch import fnmatchcase
import hashlib
import json
import re
from pathlib import PurePosixPath

from .loader import discover_skills
from .scanner import scan_text
from agentogami.capabilities.tasks.workspace import WorkspaceRefused, _path, _content

# 04.21's skill byte cap; 04.20's file/path-count caps. No truncation.
MAX_BYTES, MAX_FILES = 1024 * 1024, 256
# Ported verbatim from hermes-agent@0a374d167 tools/skill_manager_tool.py:113.
VALID_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')
# Ported from hermes-agent@0a374d167 tools/skills_guard.py:SCANNABLE_EXTENSIONS
# (514-516). Unknown extensions cannot bypass the retained-script scan.
SCANNABLE_EXTENSIONS = {
    '.md', '.txt', '.py', '.sh', '.bash', '.js', '.ts', '.rb', '.yaml', '.yml', '.json', '.toml',
    '.cfg', '.ini', '.conf', '.html', '.css', '.xml', '.tex', '.r', '.jl', '.pl', '.php'}


# The folders a skill may hold beside SKILL.md.
SKILL_DIRS = ('references', 'templates', 'assets', 'scripts')
# Names `agentogami package` leaves out of an image (hosts/package.py:_SKIP_DIRS, _SECRET_FILES, _SKIP_FILES, and the
# `.dockerignore` rule `.*`). A pinned skill missing one of its files would no longer match its pin where it is served,
# so such a name is refused here, where the brain can still rename it (tests/capabilities/test_skill_layout.py checks the
# two lists against each other). Compared without case.
_DROPPED_DIRS = frozenset({'.git', '.github', '.venv', 'venv', 'node_modules', '__pycache__', '.pytest_cache', '.mypy_cache',
                           '.ruff_cache', 'build', 'dist', '.smoke', 'secrets', '.secrets', '.ssh', '.aws', '.gnupg'})
_DROPPED_FILES = ('.env', '.env.*', '*.env', '*.pem', '*.key', '*.crt', '*.cer', '*.p12', '*.pfx', '*.token', 'id_rsa*',
                  'id_ed25519*', 'id_ecdsa*', 'id_dsa*', 'auth.json', '.npmrc', '.netrc', '.pypirc', 'credentials',
                  'credentials.*', '.git-credentials', '*.pyc', '*.sqlite', '*.sqlite3', '.ds_store')


def _dropped(parts):
    """Whether the package step would leave this path out of an image, or the reader would treat it as hidden."""
    folded = [part.casefold() for part in parts]
    return (any(part.startswith('.') for part in folded) or any(part in _DROPPED_DIRS for part in folded[:-1])
            or any(fnmatchcase(folded[-1], pattern) for pattern in _DROPPED_FILES))


class SkillRefused(ValueError):
    """A skill the guard refuses (Hermes `dangerous`), with where and why in words the brain can act on.

    `findings` are `{path, line, what, pattern}`: the file, the line, the scanner's own description of the problem (fixed text,
    never the matched line, which may hold a credential) and the pattern id."""

    def __init__(self, findings):
        self.findings = tuple(findings)
        shown = '; '.join(f"{item['path']} line {item['line']}: {item['what']}" for item in self.findings[:5])
        more = f' (and {len(self.findings) - 5} more)' if len(self.findings) > 5 else ''
        super().__init__(f'dangerous skill proposal refused: {shown}{more}. Reword or remove those lines and send the '
                         'skill again.')


def _record(found):
    return {'path': found.file, 'line': found.line, 'what': found.description, 'pattern': found.pattern_id}


def text_tree_pin(files):
    """The tree pin of text files (path -> text), byte for byte the pin `skill_pins.skill_tree_pin` reads from the
    same files laid out on disk (SK-A2 recomputes it on every read of a kept brain skill)."""
    # Reuse the exact 04.20 manifest encoding. No executable metadata or
    # OS Path order participates; the host re-verifies the immutable package.
    manifest = [[p, hashlib.sha256(t.encode('utf-8')).hexdigest(), len(t.encode('utf-8'))]
                for p, t in sorted(files.items())]
    encoded = json.dumps(['agentogami.skill-tree.v1', manifest], ensure_ascii=False,
                         separators=(',', ':')).encode('utf-8')
    return 'sha256:' + hashlib.sha256(encoded).hexdigest()


def scan_skill(name, files):
    """Hermes scan_skill, adapted to exact immutable staged files, fail closed.

    The layout is Hermes's (`SKILL.md` plus references/, templates/, assets/ and scripts/); the guard is its
    "agent-created" tier: a dangerous finding refuses (`SkillRefused`), a caution finding passes and is returned in
    `cautions` for the caller to record.

    Model input is text, never host paths/links. No extension/ignore/trust skip,
    replacement decoding, or scanner-exception fallback can approve a file.
    Findings return identifiers only; original matches may contain credentials.
    """
    if (type(name) is not str or not 1 <= len(name) <= 64 or VALID_NAME_RE.match(name) is None
            or name.casefold() in {'archive','current situation','node_modules'}
            or not isinstance(files, Mapping) or not 1 <= len(files) <= MAX_FILES):
        raise ValueError('skill proposal is invalid')
    _path(name)  # the existing portable/device-name guard also governs the directory name
    canonical, folded, total, findings, entries = {}, set(), 0, [], {}
    for path, text in files.items():
        _path(path)
        parts = path.split('/')
        # Ported from Hermes skill_manager_tool.py:_validate_file_path / ALLOWED_SUBDIRS
        # (310-326), restricted to SKILL.md plus scripts/ (04.24).
        if (len(path) > 512 or len(parts) > 16 or path.casefold() in folded
                or any(p.casefold() in {'.git','node_modules','.agentogami','archive','current situation'}
                    or p.casefold()=='.env' or p.casefold().startswith('.env.') for p in parts)
                or not (path == 'SKILL.md' or len(parts) >= 2 and parts[0] in SKILL_DIRS)
                or (path != 'SKILL.md' and _dropped(parts))
                or PurePosixPath(path).suffix.lower() not in SCANNABLE_EXTENSIONS):
            raise ValueError('skill proposal path or file type is invalid: a skill holds SKILL.md and text files under '
                             'references/, templates/, assets/ and scripts/')
        folded.add(path.casefold())
        # Same directory/file identity and 512-entry bound as 04.20's _listing,
        # evaluated on the complete staged tree before filesystem publication.
        for count in range(1,len(parts)+1):
            prefix='/'.join(parts[:count])
            entry=(prefix,count<len(parts))
            prior=entries.setdefault(prefix.casefold(),entry)
            if prior!=entry or len(entries)>512:
                raise ValueError('skill proposal tree has aliases, collisions or excessive entries')
        try:
            data = _content(text, strict=True)   # B2-02 loosened the task workspace's guard only; a skill keeps the stricter one
        except WorkspaceRefused:
            raise ValueError(f'{path} is not plain text or holds a credential-like value; a skill never holds a key, '
                             'token or password (name the credential instead and let the client store it)') from None
        total += len(data)
        if total > MAX_BYTES or b'\0' in data:
            raise ValueError('skill proposal exceeds byte limits or is not text')
        canonical[path] = text
        findings.extend(scan_text(text, path))
    if 'SKILL.md' not in canonical:
        raise ValueError('skill proposal requires SKILL.md')
    [skill] = discover_skills(((canonical['SKILL.md'].encode('utf-8'), True),))
    if skill.name != name:
        raise ValueError('skill proposal name differs from metadata')
    # Ported from hermes-agent@0a374d167 tools/skills_guard.py:_determine_verdict.
    severities = {f.severity for f in findings}
    verdict = 'dangerous' if 'critical' in severities else 'caution' if 'high' in severities else 'safe'
    if verdict == 'dangerous':
        raise SkillRefused(_record(f) for f in findings if f.severity == 'critical')
    return {'name':name, 'files':canonical, 'pin':text_tree_pin(canonical),
            'verdict':verdict, 'findings':sorted({f.pattern_id for f in findings}),
            'cautions':[_record(f) for f in findings if f.severity == 'high']}
