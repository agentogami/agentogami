"""05.18/05.44 shared immutable build proof, read under the workspace writer.

Extracted from ClientExport._capture: a status ref alone never activates a build.
Export-only mapping and skill restrictions do not govern native admission.
"""
from __future__ import annotations

import hashlib
import json

from agentogami.contracts import AgentSpec, SpecRef
from brain.ext.workspace import WorkspaceBusy, WorkspaceError  # WorkspaceBusy: re-exported for the quality hosts
from agentogami.hosts.kept_queries import verify_kept_sources
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.kernel.compose.skill_pins import _source_directory
from agentogami.kernel.compose.load import spec_hash


def build_manifests(store, wid, *, refused=WorkspaceError, digests=False):
    """Existing bounded immutable namespace reader shared by current/history proofs; with `digests`, each manifest with
    its content digest ('sha256:' + hex, as commit_agent_binding names it)."""
    directory = store._find(wid) / 'design' / 'spec-provenance'
    _source_directory(directory)
    for index, path in enumerate(directory.glob('k-*.json')):
        if index >= 256:
            raise refused('build provenance exceeds traversal limits')
        raw = SkillPackageStore._skill_manifest_bytes(path)
        digest = hashlib.sha256(raw).hexdigest()
        if path.name != f'k-{digest[:16]}.json':
            raise refused('immutable build provenance changed')
        yield ('sha256:' + digest, json.loads(raw)) if digests else json.loads(raw)


def current_receipts(status):
    """The receipts of the current binding: the current version/agent/spec_ref, and, once the binding names its manifest
    (review HIGH-2: status.spec_manifest), only the receipts of that manifest."""
    receipts = {key: row for key, row in (status.get('build_keys') or {}).items()
        if row.get('version') == status.get('spec_current') and row.get('agent_id') == status.get('client_agent_id')
        and row.get('spec_ref') == status.get('spec_ref')}
    pointer = status.get('spec_manifest')
    if pointer is None:
        return receipts
    return {key: row for key, row in receipts.items() if row.get('manifest_sha256') == pointer}


def deployments_of(status, ref):
    """`ref`, and when it is a version the person returned to (its receipt is a restore's), every other SpecRef that same version was
    committed as: its own build and each earlier return to it. A return commits the version under a reference of its own, so what was
    recorded about the version before (its self-test, its Go live) names one of these. Any other build names only itself."""
    rows = [(key, row) for key, row in (status.get('build_keys') or {}).items() if isinstance(row, dict) and row.get('spec_ref')]
    own = ref.model_dump(mode='json')
    returned = next((row for key, row in rows if key.startswith('restore:') and row['spec_ref'] == own), None)
    if returned is None:
        return (ref,)
    return tuple(dict.fromkeys((ref, *(SpecRef.model_validate(row['spec_ref']) for _, row in rows
                                       if (row.get('version'), row.get('spec_hash')) == (returned.get('version'), returned.get('spec_hash'))))))


# What a build card binds for the self-test, which the record of a return leaves out: the version's own build says it
CARD_FIELDS = ('self_test_cap', 'self_test_rigour', 'self_test_rigour_words', 'knowledge_sources')


def own_builds(status):
    """The receipts ((key, row), oldest first) of the current version's own builds, when it is one the person returned to; () for any
    other build. A return and a copy are no build. The receipts are kept in the order they were written (`_write_status`)."""
    if not status.get('spec_ref'):
        return ()
    refs = [ref.model_dump(mode='json') for ref in deployments_of(status, SpecRef.model_validate(status['spec_ref']))[1:]]
    return tuple((key, row) for key, row in (status.get('build_keys') or {}).items()
                 if isinstance(row, dict) and row.get('spec_ref') in refs and not key.startswith(('restore:', 'copy:')))


def own_build(store, wid, status):
    """(receipt keys, manifest) of the newest build of the version the person returned to, or None when it has none here. The keys are
    those of exactly that manifest, so the card that approved it and the limits it binds belong together."""
    found = own_builds(status)
    if not found:
        return None
    newest = found[-1][1]
    keys = tuple(key for key, row in found if (row.get('spec_ref'), row.get('manifest_sha256')) == (newest['spec_ref'], newest.get('manifest_sha256')))
    manifests = [manifest for digest, manifest in build_manifests(store, wid, digests=True)
                 if manifest.get('spec_ref') == newest['spec_ref'] and manifest.get('source_hash') == newest.get('spec_hash')
                 and newest.get('manifest_sha256') in (None, digest)]
    return (keys, manifests[0]) if len(manifests) == 1 else None


def as_on_its_card(store, wid, status, manifest):
    """`manifest`, the current version's committed build, with what its build card showed and the record of a return leaves out (the
    purpose line, what was assumed, the names of its documents) read from the version's own build. To show it, never to build from it."""
    if manifest.get('restore') is None or (own := own_build(store, wid, status)) is None:
        return manifest
    return {**own[1], **manifest}


def card_purpose(store, wid, status, manifest):
    """The reference of the purpose line the current version's build card showed (`manifest` is its committed build's), or None."""
    return (as_on_its_card(store, wid, status, manifest).get('purpose') or {}).get('subject_ref')


def tested_as(status):
    """The SpecRefs (as stored) whose test reports are the current version's own, when it is one the person returned to; () for any
    other build, where the newest report is read and its page says which version it is of."""
    if not status.get('spec_ref'):
        return ()
    refs = deployments_of(status, SpecRef.model_validate(status['spec_ref']))
    return tuple(ref.model_dump(mode='json') for ref in refs) if len(refs) > 1 else ()


def read_historical_build(store, wid, principal, status, version, *, client_root):
    """A version's original committed compilation, explicitly NOT current authority.

    A restore receipt is a later deployment of that version; its new identity
    cannot replace the original compiler inputs. Never use the current proposal
    or caller metadata to fill a missing historical record. The same design built again keeps its version number and may leave a second
    record of it: the newest build of the version is the one, as the build card approved last is its authority (`own_build`).
    """
    source = store.spec_provenance(wid, version).get('proposal_hash')
    receipts = [row for row in status.get('build_keys', {}).values()
                if row.get('version') == version and row.get('spec_hash') == source]
    matches = []
    for digest, manifest in build_manifests(store, wid, digests=True):
        ref = manifest.get('spec_ref')
        if (manifest.get('source_hash') != source or manifest.get('restore') is not None
                or not any(row.get('spec_ref') == ref for row in receipts)):
            continue
        parsed = SpecRef.model_validate(ref)
        spec = AgentSpec.model_validate(manifest['spec'])
        meta = manifest['metadata']
        if (parsed.client_id != principal.client_id or parsed.name != wid
                or parsed.spec_hash != spec_hash(spec) or parsed.name != spec.name
                or parsed.version != spec.version or source != 'sha256:' + parsed.version
                or (meta['name'], meta['version']) != (parsed.name, parsed.version)):
            raise WorkspaceError('historical build provenance differs from its receipt')
        verify_kept_sources(manifest.get('kept_queries', ()), spec.tools.modules,
                            client_root=client_root, owner=status['principal'])
        matches.append((digest, manifest))
    if len(matches) > 1:
        newest = next((row['manifest_sha256'] for row in reversed(receipts)
                       if row.get('manifest_sha256') in [digest for digest, _ in matches]), None)
        matches = [match for match in matches if match[0] == newest]
    if len(matches) != 1:
        raise WorkspaceError('historical build provenance is missing or ambiguous')
    return matches[0][1]


def read_committed_build(store, wid, principal, status, *, client_root, refused=WorkspaceError):
    """Caller holds the writer and has rechecked the current workspace owner."""
    return _read_committed(store, wid, principal.client_id, status, client_root=client_root, refused=refused)


def committed_manifest(store, wid, *, client_root):
    """The manifest of the workspace's current committed build, or None when there is none or its record cannot prove one: the
    same checks as `read_committed_build` (the build's client must be the workspace owner's, `status['principal']`, which the
    caller's `owned()` has matched to the principal), and any failure to read a damaged record is "no build", as in
    `_KernelBuildDestination._committed_manifest`. For readers that compile the current design and must know what was built
    from it (RF-02: `built_agent_base.compaction_for` reads only its source hash and summarizer). Caller holds the writer."""
    try:
        status = store.status(wid)
        if not status.get('spec_ref'):
            return None
        return _read_committed(store, wid, status['principal']['client_id'], status, client_root=client_root,
                               refused=WorkspaceError)[2]
    except Exception:
        return None


def _read_committed(store, wid, client_id, status, *, client_root, refused):
    binding = {key: status.get(key) for key in
        ('principal', 'spec_current', 'client_agent_id', 'spec_ref', 'build_keys')}
    ref = SpecRef.model_validate(binding['spec_ref']) if binding['spec_ref'] else None
    receipts = list(current_receipts(status).values())
    if ref is None or ref.client_id != client_id or not receipts:
        raise refused('requires a current committed kernel build')
    pointer = status.get('spec_manifest')
    # The proof reads and hashes the record of every version, and one page asks for it in a dozen places: the page's own memo keeps it
    # for that one request, for exactly this binding. Anything else (a build, a start, an export) proves it anew.
    from agentogami.kernel.runtime.workspace_reads import page_memo
    page, key = page_memo(), ('build', str(store.root), wid, str(client_root), pointer, json.dumps(binding, sort_keys=True, default=str))
    if page is not None and key in page:
        return binding, ref, page[key]
    manifests = []
    for digest, manifest in build_manifests(store, wid, refused=refused, digests=True):
        # review HIGH-2: a binding that names its manifest reads exactly that one (the same spec_ref may have several)
        if (pointer is None or digest == pointer) and manifest.get('spec_ref') == binding['spec_ref'] and any(
                row.get('spec_hash') == manifest.get('source_hash') for row in receipts):
            manifests.append(manifest)
    if len(manifests) != 1:
        raise refused('current build provenance is missing or ambiguous')
    committed = AgentSpec.model_validate(manifests[0]['spec'])
    verify_kept_sources(manifests[0].get('kept_queries', ()), committed.tools.modules,
        client_root=client_root, owner=binding['principal'])
    if page is not None:
        page[key] = manifests[0]
    return binding, ref, manifests[0]


def design_changed(store, wid) -> bool:
    """Whether this workspace has a committed build and a design that differs from it: a change that waits for a build."""
    from brain.designer_destination import read_draft
    with store.writer(wid):
        status = store.status(wid)
        built = {receipt.get('spec_hash') for receipt in (status.get('build_keys') or {}).values()
                 if isinstance(receipt, dict) and receipt.get('version') == status.get('spec_current')}
        if not built:
            return False
        draft = read_draft(store, wid)
        if draft is not None and draft.purpose_at is not None:
            return 'sha256:' + draft.spec_hash not in built
        try:
            content = store.read_file(wid, 'design/proposed-spec.json')
        except Exception:   # noqa: BLE001 - no design beside the build: nothing waits
            return False
        return 'sha256:' + hashlib.sha256(content.encode()).hexdigest() not in built
