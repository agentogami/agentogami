"""04.54 / brain-growth 4.2: immutable working-copy overlay for PR approval.

Git plumbing supplies the canonical object encoding. No worktree, ambient Git
configuration, hooks, credential helpers, shell commands or network are used.
Call off the event loop; input bytes must come from the verified artifact store.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
import subprocess
import tempfile
from types import MappingProxyType
import unicodedata


@dataclass(frozen=True)
class TreePlan:
    tree: str
    entries: tuple
    blobs: tuple


@dataclass(frozen=True)
class CommitPlan:
    sha: str
    body_json: str

    @property
    def body(self):
        return json.loads(self.body_json)


def plan_commit(tree, *, parent, name, email, timestamp, message):
    """Host-supplied identity/time, captured before approval; never ambient Git config."""
    _sha(tree)
    _sha(parent)
    if (not isinstance(name, str) or not name.strip() or any(c in name for c in '<>\r\n\0')
            or not isinstance(email, str) or not re.fullmatch(r'[^\s<>\x00]+@[^\s<>\x00]+', email)
            or type(timestamp) is not int or timestamp < 0
            or not isinstance(message, str) or not message.endswith('\n') or '\0' in message):
        raise ValueError('PR commit metadata must be explicit and safe')
    date = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    actor = f'{name} <{email}> {timestamp} +0000'
    raw = f'tree {tree}\nparent {parent}\nauthor {actor}\ncommitter {actor}\n\n{message}'.encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='agentogami-pr-commit-') as directory:
        git = _Git(directory)
        git.run('init', '--bare', '--template=', '--object-format=sha1', '.')
        sha = _sha(git.run('hash-object', '-t', 'commit', '--stdin', data=raw))
    person = {'name': name, 'email': email, 'date': date}
    body = {'tree': tree, 'parents': [parent], 'message': message, 'author': person, 'committer': person}
    return CommitPlan(sha, json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False))


def _path(value):
    
    # with changes: refuse Git metadata directories in repository overlays too.
    if type(value) is not str or not value or unicodedata.normalize('NFC', value) != value:
        raise ValueError('PR file path is unsafe')
    win = PureWindowsPath(value)
    if (win.drive or win.root or value.startswith('~') or '\\' in value
            or any(c in value for c in '<>:"|?*')
            or re.search(r'[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\u2060\ufeff]', value)
            or any(not p or p in {'.', '..'} or p.lower() == '.git' or p.endswith(('.', ' '))
                or re.match(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', p, re.IGNORECASE)
                for p in value.split('/')) or PurePosixPath(value).as_posix() != value):
        raise ValueError('PR file path is unsafe')
    return value


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError('PR Git object identity is invalid')
    return value


class _Git:
    def __init__(self, directory):
        self.directory = directory
        # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
        # hermes_cli/web_git.py:_run/_git, with changes: only fixed local Git
        # plumbing, binary stdin, no inherited Git configuration or environment.
        self.env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if k in os.environ}
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0')

    def run(self, *args, data=None):
        try:
            result = subprocess.run(['git', *args], cwd=self.directory, env=self.env,
                input=data, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            raise ValueError('PR Git object planning failed') from None
        if result.returncode:
            raise ValueError('PR Git object planning failed')
        return result.stdout.decode('ascii').strip()


def plan_tree(base, files, deleted):
    """Overlay exact bytes; missing working copies never delete base entries.

    Base must be the complete recursive tree fetched by its immutable tree SHA.
    Reject ambiguous paths and unsafe tree/regular-file/type replacements.
    """
    if (not isinstance(base, dict) or base.get('truncated') is not False
            or not isinstance(base.get('tree'), list)):
        raise ValueError('PR base tree must be complete')
    _sha(base.get('sha'))
    entries = {}
    seen = set()
    for entry in base['tree']:
        if not isinstance(entry, dict):
            raise ValueError('PR base tree is malformed')
        path = _path(entry.get('path'))
        if path in seen:
            raise ValueError('PR base tree repeats a path')
        seen.add(path)
        if entry.get('type') == 'tree' and entry.get('mode') == '040000':
            _sha(entry.get('sha'))
            continue
        if (entry.get('type') != 'blob' or entry.get('mode') not in {'100644', '100755'}
                or path in entries):
            raise ValueError('PR base file type or identity is unsafe')
        entries[path] = {'path': path, 'mode': entry['mode'], 'type': 'blob', 'sha': _sha(entry.get('sha'))}
    with tempfile.TemporaryDirectory(prefix='agentogami-pr-objects-') as directory:
        git = _Git(directory)
        git.run('init', '--bare', '--template=', '--object-format=sha1', '.')
        if _tree(git, entries) != base['sha']:
            raise ValueError('PR base tree does not match its immutable identity')
        base_paths = frozenset(entries)
        directories = {path[:index] for path in entries for index, char in enumerate(path) if char == '/'}
        for path in files:
            _path(path)
            if path in directories or any(path.startswith(parent + '/') for parent in base_paths):
                raise ValueError('PR cannot replace a file or directory with a different type')
        deleted = tuple(deleted)
        if len(set(deleted)) != len(deleted) or set(files) & set(deleted):
            raise ValueError('PR change plan is ambiguous')
        for path in deleted:
            _path(path)
            if path not in entries:
                raise ValueError('PR deletion must name a base file')
            del entries[path]
        blobs = []
        for path, data in sorted(files.items()):
            _path(path)
            if type(data) is not bytes:
                raise ValueError('PR files require exact bytes')
            sha = _sha(git.run('hash-object', '--stdin', data=data))
            mode = entries[path]['mode'] if path in entries else '100644'
            entries[path] = {'path': path, 'mode': mode, 'type': 'blob', 'sha': sha}
            blobs.append((sha, data))
        return TreePlan(_tree(git, entries), tuple(MappingProxyType(entries[path]) for path in sorted(entries)), tuple(blobs))


def _tree(git, entries):
    root = {}
    for path, entry in sorted(entries.items()):
        node = root
        parts = path.split('/')
        for part in parts[:-1]:
            if part in node and not isinstance(node[part], dict):
                raise ValueError('PR cannot replace a file with a directory')
            node = node.setdefault(part, {})
        if parts[-1] in node:
            raise ValueError('PR cannot replace a directory with a file')
        node[parts[-1]] = (entry['mode'], 'blob', entry['sha'])
    def tree(node):
        records = []
        for name, value in node.items():
            mode, kind, sha = ('040000', 'tree', tree(value)) if isinstance(value, dict) else value
            records.append(f'{mode} {kind} {sha}\t{name}'.encode('utf-8') + b'\0')
        return _sha(git.run('mktree', '--missing', '-z', data=b''.join(records)))
    return tree(root)
