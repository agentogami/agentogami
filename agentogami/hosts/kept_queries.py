"""04.88(5): inert fixed-query files beneath the existing workspace writer.

Activation belongs exclusively to the existing approved kernel build. Staging
creates immutable data and a canonical factory invocation in the client's
existing import path; it neither registers a tool nor changes a workspace bind.
"""
import hashlib
import json
from pathlib import Path

from brain.ext.workspace import WorkspaceError, _atomic_write, _canonical_json
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.kernel.compose.kept_queries import check_module_sources  # noqa: F401  (05.49: it moved below hosts, brain-free)
from agentogami.kernel.compose.skill_pins import _source_directory


def query_source(candidate):
    """Only a fixed factory and JSON literal; no submitted Python is accepted."""
    from agentogami.adapters.sql.kept import _query_source
    return _query_source(candidate)


def _directory(path):
    # Reuse the approved-package no-link walk, including Windows reparse points.
    _source_directory(path.parent)
    path.mkdir(exist_ok=True)
    _source_directory(path)
    return path


def _candidate_path(store, wid, name, version, *, create=False):
    if type(version) is not int or version < 1 or type(name) is not str:
        raise WorkspaceError('invalid kept query identity')
    root = store._find(wid) / 'design' / 'kept-queries'
    if create:
        _directory(root)
    else:
        _source_directory(root)
    digest = hashlib.sha256(_canonical_json([name, version]).encode()).hexdigest()
    return root / ('q-' + digest[:24] + '.json')


def _immutable(path, text):
    if path.exists() or path.is_symlink():
        if SkillPackageStore._skill_manifest_bytes(path) != text.encode('utf-8'):
            raise WorkspaceError('kept query immutable candidate changed')
    else:
        _atomic_write(path, text, durable=True)


def stage_kept_query(products, actor, wid, client_root, binding, query, *, version):
    from agentogami.hosts.buildspec_candidate import kept_query_candidate

    candidate = kept_query_candidate(binding, query)
    if (binding.client_id, binding.tenant_id, binding.subject_id) != (
            actor.client_id, actor.tenant_id, actor.subject_id):
        raise WorkspaceError('kept query credential owner differs from workspace owner')
    module = 'agentogami_kept_' + candidate['version']
    record = {**candidate, 'registered_version': version,
              'module': module, 'source': query_source(candidate)}
    store = products.owned(actor, wid)
    with store.writer(wid):
        products.owned(actor, wid)
        path = _candidate_path(store, wid, query.name, version, create=True)
        # Refuse an occupied revision before staging any alternative source.
        if path.exists() and SkillPackageStore._skill_manifest_bytes(path) != _canonical_json(record).encode():
            raise WorkspaceError('kept query immutable candidate changed')
        directory = _directory(Path(client_root).absolute() / 'src')
        package = _directory(directory / module)
        _immutable(package / '__init__.py', record['source'])
        _immutable(path, _canonical_json(record))
    return record


def _validate_record(record):
    from agentogami.adapters.sql.kept import decode
    from agentogami.hosts.buildspec_candidate import kept_query_candidate

    try:
        binding, query = decode(record['declaration'])
        candidate = kept_query_candidate(binding, query)
        expected = {**candidate, 'registered_version': record['registered_version'],
            'module': 'agentogami_kept_' + candidate['version'], 'source': query_source(candidate)}
        if (type(record['registered_version']) is not int or record['registered_version'] < 1
                or record != expected):
            raise ValueError
        return binding
    except (KeyError, TypeError, ValueError, AttributeError):
        raise WorkspaceError('kept query candidate identity changed') from None


def capture_kept_queries(store, wid, client_root, proposed):
    """Read only exact selected revisions, never discover a process-wide tool set."""
    records = []
    with store.writer(wid):
        owner = store.status(wid)['principal']
        for selected in proposed.get('registered_tools', ()):
            name, version = selected['name'], selected['version']
            # Other existing trusted tool modules retain their own path.
            directory = store._find(wid) / 'design' / 'kept-queries'
            if not directory.exists():
                continue
            path = _candidate_path(store, wid, name, version)
            if not path.exists():
                continue
            record = json.loads(SkillPackageStore._skill_manifest_bytes(path))
            binding = _validate_record(record)
            if (record['name'], record['registered_version']) != (name, version):
                raise WorkspaceError('kept query candidate revision changed')
            if {key: getattr(binding, key) for key in owner} != owner:
                raise WorkspaceError('kept query credential owner changed')
            if _kept_source(client_root, record['module']) != record['source'].encode():
                raise WorkspaceError('kept query source changed')
            records.append(record)
    return tuple(records)


def _kept_source(client_root, module):
    """The bytes of a kept query's module at the client root, read inertly (no link, a regular file).

    P114: a stack rebuild regenerates the client root, so an older build's package can be gone. That is the
    build-proof refusal, never a raw FileNotFoundError (a 500 and a traceback on every Quality poll)."""
    package = Path(client_root).absolute() / 'src' / module
    try:
        _source_directory(package)
        return SkillPackageStore._skill_manifest_bytes(package / '__init__.py')
    except FileNotFoundError:
        raise WorkspaceError('kept query source is missing from this server\'s client package') from None


def verify_kept_sources(records, modules, *, client_root=None, owner=None):
    """A narrow export allowlist, checked again after each publication wait."""
    sources = {}
    for record in records:
        binding = _validate_record(record)
        if owner is not None and {key: getattr(binding, key) for key in owner} != owner:
            raise WorkspaceError('kept query credential owner changed')
        module = record['module']
        if module not in modules or module in sources:
            raise WorkspaceError('kept query differs from selected modules')
        if client_root is not None and _kept_source(client_root, module) != record['source'].encode():
            raise WorkspaceError('kept query source changed')
        sources[module] = record['source']
    return sources
