"""04.24: host verifier over the existing owned WorkspaceStore writer/pointer.

Skill-specific core imports stay in the host. The original store supplies its
same writer lock, canonical root, status pointer and durable atomic-write helper.
No independent table, discovery root, copy of the pin verifier or approval API.
"""
import hashlib
import json
import os
from pathlib import Path
import re

from brain.ext.workspace import WorkspaceBusy, WorkspaceError, _atomic_write, _canonical_json, _MAX_STATUS_BYTES


# NET-NEW (REFERENCE-PARAMETERS, "Designed skills"): designed skill pins one workspace keeps
MAX_DESIGNED_SKILLS = 256


class DesignedSkillsFull(ValueError):
    """The workspace keeps as many designed skill versions as it may, all still named by a build or the draft."""


class SkillPackageStore:
    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        return getattr(self._store, name)

    def _skill_location(self, ws_id, name, version, *, create=False):
        """04.24: opaque revision below an existing owned project, never input paths."""
        import stat
        if (type(name) is not str or re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', name) is None
                or type(version) is not str or re.fullmatch(r'[0-9a-f]{64}', version) is None):
            raise WorkspaceError('skill package identity refused')
        from agentogami.kernel.compose.skill_pins import _portable
        _portable(name)
        root = self._find(ws_id)
        path = root / 'skills' / name / 'revisions'
        for directory in [*reversed(root.parents), root, root/'skills', root/'skills'/name, path]:
            if create and not directory.exists():
                directory.mkdir()
            if directory.exists():
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                        or getattr(info, 'st_file_attributes', 0) & 0x400):
                    raise WorkspaceError('skill package contains a link or special file')
        # Reuse _memory_root's native Windows extended path handling. The full
        # immutable digest is retained below long, trusted deployment roots.
        if os.name == 'nt':
            path = Path('\\\\?\\' + str(path.resolve()))
        return path / version

    @staticmethod
    def _skill_manifest_bytes(path):
        """04.20's opened regular/single-link identity guard, with a bounded read."""
        import stat
        from agentogami.kernel.compose.skill_pins import _identity, _link
        before=path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or _link(before)
                or before.st_size>8*1024*1024):
            raise WorkspaceError('skill manifest refused')
        fd=os.open(path,os.O_RDONLY|getattr(os,'O_BINARY',0)|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
        with os.fdopen(fd,'rb') as stream:
            if (_identity(os.fstat(stream.fileno()))!=_identity(before)
                    or _identity(path.lstat())!=_identity(before) or path.resolve(strict=True)!=path):
                raise WorkspaceError('skill manifest changed while being verified')
            raw=stream.read(8*1024*1024+1)
            if (len(raw)!=before.st_size or len(raw)>8*1024*1024
                    or _identity(os.fstat(stream.fileno()))!=_identity(before)
                    or _identity(path.lstat())!=_identity(before)):
                raise WorkspaceError('skill manifest changed while being verified')
        return raw

    def _skill_record(self, ws_id, record):
        """Bounded immutable manifest read; unreferenced staged revisions stay invisible."""
        if (not isinstance(record, dict) or set(record) != {'name','version','pin','approval_id','run_id'}
                or any(type(record[k]) is not str or not record[k] for k in record)
                or re.fullmatch(r'sha256:[0-9a-f]{64}', record['pin']) is None):
            raise WorkspaceError('skill publication pointer refused')
        root = self._skill_location(ws_id, record['name'], record['version'])
        path = root.with_suffix('.json')
        raw=self._skill_manifest_bytes(path)
        manifest = json.loads(raw)
        if any(manifest.get(k) != v for k,v in record.items()):
            raise WorkspaceError('skill manifest differs from publication')
        # The same validator verifies every manifest file before a caller can
        # use a pathname. No partial package, link or renamed file is tolerated.
        from agentogami.capabilities.skills.proposal import scan_skill
        package = scan_skill(record['name'], manifest['files'])
        if package['pin'] != record['pin']:
            raise WorkspaceError('skill manifest pin differs')
        # Reuse the existing bounded, opened-file-identity verifier. Pathname
        # walks here must not be a weaker second implementation of 04.20.
        from agentogami.kernel.compose.skill_pins import _listing, skill_tree_pin
        expected = {''}
        for relative in package['files']:
            parts = relative.split('/')
            expected.update('/'.join(parts[:i]) for i in range(1,len(parts)+1))
        if skill_tree_pin(root) != record['pin'] or set(_listing(root)) != expected:
            raise WorkspaceError('skill package differs from manifest')
        return {**manifest, 'files':package['files']}

    def skill_packages(self, ws_id):
        """04.24/05.44: only complete approved sets from the atomic project pointer."""
        with self.writer(ws_id):
            records = self.status(ws_id).get('skill_packages', {})
            if not isinstance(records, dict) or len(records) > 256:
                raise WorkspaceError('skill publication index refused')
            if any(not isinstance(row,dict) or name != row.get('name') for name,row in records.items()):
                raise WorkspaceError('skill publication index name refused')
            return tuple(self._skill_record(ws_id, row) for name,row in sorted(records.items()))

    def skill_package_root(self, ws_id, name):
        with self.writer(ws_id):
            [record] = [row for row in self.skill_packages(ws_id) if row['name'] == name]
            return self._skill_location(ws_id, name, record['version'])

    def skill_receipt(self, ws_id, package, key):
        """Observe immutable committed publication, including after authority loss."""
        with self.writer(ws_id):
            prior = self.status(ws_id).get('skill_receipts', {}).get(key)
            if prior is None:
                return None
            if prior['fingerprint'] != hashlib.sha256(_canonical_json(package).encode('utf-8')).hexdigest():
                raise WorkspaceError('skill receipt binding changed')
            return self._skill_record(ws_id, prior['record'])

    def _write_revision(self, ws_id, package, record):
        """The immutable revision of `package` (every file, then the manifest), verified whole before it is returned. The
        caller holds the writer and publishes the one pointer after it."""
        root = self._skill_location(ws_id, package['name'], record['version'], create=True)
        if root.is_symlink():
            raise WorkspaceError('skill revision refused')
        root.mkdir(exist_ok=True)
        from agentogami.kernel.compose.skill_pins import _listing, _source_directory
        # Reject pre-existing junctions/hardlinks before writing any bytes,
        # rather than discovering them in the final pin verification.
        _listing(root)
        for path, content in sorted(package['files'].items()):
            target = root / path
            for part in target.relative_to(root).parents:
                if (root/part).is_symlink():
                    raise WorkspaceError('skill revision refused')
            target.parent.mkdir(parents=True, exist_ok=True)
            _source_directory(target.parent)
            if target.exists():
                if target.is_symlink() or target.read_bytes() != content.encode('utf-8'):
                    raise WorkspaceError('immutable skill revision changed')
            else:
                # Crash-left writer temporaries must stay outside the exact
                # immutable tree. This parent was validated above and shares
                # the destination filesystem and original writer lock.
                _atomic_write(target, content, durable=True, temp_dir=root.parent)
        manifest = {**record, 'files':package['files'], 'verdict':package['verdict']}
        manifest_path = root.with_suffix('.json')
        encoded = _canonical_json(manifest)
        if manifest_path.exists():
            if self._skill_manifest_bytes(manifest_path) != encoded.encode('utf-8'):
                raise WorkspaceError('immutable skill manifest changed')
        else:
            _atomic_write(manifest_path, encoded, durable=True)
        self._skill_record(ws_id, record)  # full set and pin before publication
        return manifest

    def skill_commit(self, ws_id, package, *, expected_version, key, run_id, approval_id, check):
        """Reuse memory_commit/commit_agent_binding: immutable bytes, then ONE pointer.

        The pointer includes the exact package pin and same-key receipt. A
        pre-publication failure leaves orphan bytes, never half an active set.
        No independent agent.yaml write is claimed to be atomic with this set.

        The caller's unit holds the run row and the policy lock EXCLUSIVE (`SkillHost.publish`), so the writer's wait is
        bounded: a unit holding a DB lock never waits for the writer without a
        bound. A busy writer is the retryable `WorkspaceBusy`, before any byte.
        """
        with self.writer(ws_id, bounded=True):
            check()  # fresh owner/staff/fence after waiting for the existing writer
            status = self.status(ws_id)
            fingerprint = hashlib.sha256(_canonical_json(package).encode('utf-8')).hexdigest()
            prior = status.get('skill_receipts', {}).get(key)
            if prior is not None:
                if prior['fingerprint'] != fingerprint:
                    raise WorkspaceError('skill receipt binding changed')
                return self._skill_record(ws_id, prior['record'])
            index = status.setdefault('skill_packages', {})
            current = index.get(package['name'])
            if (None if current is None else current['version']) != expected_version:
                raise WorkspaceError('skill publication changed since proposal')
            version = hashlib.sha256(key.encode('utf-8')).hexdigest()
            record = {'name':package['name'], 'version':version, 'pin':package['pin'],
                'approval_id':approval_id, 'run_id':run_id}
            manifest = self._write_revision(ws_id, package, record)
            index[package['name']] = record
            status.setdefault('skill_receipts', {})[key] = {'fingerprint':fingerprint, 'record':record}
            if len(index) > 256:
                raise WorkspaceError('skill publication index exceeds limits')
            text = json.dumps(status, ensure_ascii=False)
            if len(text.encode('utf-8')) > _MAX_STATUS_BYTES:
                raise WorkspaceError('skill publication index exceeds byte limits')
            check()
            _atomic_write(self._find(ws_id)/'status.json', text, durable=True, pre_replace=check)
            return manifest

    # -- designed skills are kept by their pin (review round 1, S2-1) ---------------------------------------------
    def skill_commit_designed(self, ws_id, package, *, run_id, check, named=None):
        """Keep a skill the designer wrote under its PIN: an immutable revision per pin and one pointer entry per pin, so
        editing the skill never removes the bytes an approved build names, and nothing of the staff-approved (04.24) packages,
        which are kept one per name, is touched. Idempotent: a pin already kept changes nothing. The build's approval is the
        approval (the pin is in the spec the client approves), recorded here as `designer-draft`.

        When the index is full, the pins that nothing names are pruned first, their bytes with them: `named` is the set of
        pins a committed build or the current draft names, or a function that reads it; without it nothing is pruned. Still full:
        `DesignedSkillsFull`, in words the designer can act on."""
        with self.writer(ws_id, bounded=True):
            check()
            status = self.status(ws_id)
            index = status.setdefault('designed_skills', {})
            held = index.get(package['pin'])
            if held is not None:
                return self._skill_record(ws_id, held)
            doomed = []
            if len(index) >= MAX_DESIGNED_SKILLS and named is not None:
                keep = named() if callable(named) else named      # read only now, when the index is full
                doomed = [index.pop(pin) for pin in [pin for pin in index if pin not in keep]]
            if len(index) >= MAX_DESIGNED_SKILLS:
                raise DesignedSkillsFull(
                    f'this workspace already keeps {MAX_DESIGNED_SKILLS} versions of its skills, every one used by a build or '
                    'the draft; take skills off with remove_skill and ask the client to build again, then add this one')
            record = {'name': package['name'], 'version': hashlib.sha256(package['pin'].encode('utf-8')).hexdigest(),
                      'pin': package['pin'], 'approval_id': 'designer-draft', 'run_id': run_id}
            manifest = self._write_revision(ws_id, package, record)
            index[package['pin']] = record
            text = json.dumps(status, ensure_ascii=False)
            if len(text.encode('utf-8')) > _MAX_STATUS_BYTES:
                raise WorkspaceError('designed skill index exceeds byte limits')
            check()
            _atomic_write(self._find(ws_id)/'status.json', text, durable=True, pre_replace=check)
            for gone in doomed:         # after the pointer: a crash leaves unreferenced bytes, never a pointer without bytes
                self._drop_revision(ws_id, gone)
            return manifest

    def _drop_revision(self, ws_id, record):
        """Remove a pruned revision's folder and manifest (the writer is held; nothing names this pin)."""
        import shutil
        root = self._skill_location(ws_id, record['name'], record['version'])
        if root.is_symlink():
            raise WorkspaceError('skill revision refused')
        shutil.rmtree(root, ignore_errors=True)
        root.with_suffix('.json').unlink(missing_ok=True)

    def designed_skill_package(self, ws_id, pin):
        """The kept package of this pin, verified whole (files, pin and tree), or None. No writer: a revision is immutable,
        so a reader (the composer's hook, at every assembly) never waits for a design batch."""
        record = (self.status(ws_id).get('designed_skills') or {}).get(pin)
        if record is None:
            return None
        if not isinstance(record, dict) or record.get('pin') != pin:
            raise WorkspaceError('designed skill index entry refused')
        return self._skill_record(ws_id, record)

    def designed_skill_packages(self, ws_id, pins):
        return tuple(package for package in (self.designed_skill_package(ws_id, pin) for pin in sorted(pins))
                     if package is not None)
