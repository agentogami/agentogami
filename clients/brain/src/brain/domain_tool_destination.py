"""05.38 `propose_domain_tool`; W7b (B1-01): a custom tool the brain writes, that the engine tests
and registers, and that ships as a tool of the delivered agent.

The platform's own scaffold step (`ext/scaffold.scaffold_tool`) validates the manifest, STATIC-CHECKS the code and the
test shape and writes the immutable version files `tools/<name>/v<N>/`. Nothing runs here. `test_scaffold` runs the tests
in the task sandbox and the ENGINE counts the verdict (W4); when they pass, the engine registers the tool as its generated
module of the client root (`src/agentogami_tool_<sha256>`, hosts/custom_tools.stage), with no client card and no code review
by the client. A tool that declares it changes things (WR2, `side_effects` true) asks the client to approve each
call, as a connector write does. `propose_agent_ops set_tool` switches the module on; the build approval is its activation, and
it ships with Go live, the export and the download; a host runs it only confined, and refuses every call where it has
no confined runner (`hosts/custom_tool_sandbox.py`). The host's registrar
(`hosts/custom_tools.module_for`, injected like the connector stager: product code imports only the api) names the module
up front, or why the scaffold cannot be a tool of a delivered agent. A re-propose of identical files is the same result (a
lost reply replays); different content under an existing version is refused, because versions are immutable.
"""
from __future__ import annotations

import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from brain.build_destination import ToolOutcome
from brain.note_destination import BrainNoteDestination
from brain.ext.workspace import WorkspaceError


class DomainToolArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, hide_input_in_errors=True)
    name: Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9_]{0,63}$')]
    code: Annotated[str, StringConstraints(min_length=1, max_length=65536)]
    tests: Annotated[str, StringConstraints(min_length=1, max_length=65536)]
    manifest: Annotated[str, StringConstraints(min_length=2, max_length=16384)]


TOOL_PREFIX = 'agentogami_tool_'   # = agentogami/custom_tools.PREFIX (product code imports only the api)


def staged_modules(store, workspace_id):
    """The custom tool modules this workspace's own passing tests registered (W7b), for `set_tool` to offer: the module a
    `sandbox_tests_passed` event of the engine names (hosts/scaffold_execution.py records it)."""
    try:
        events = store._events(workspace_id)
    except (OSError, ValueError, WorkspaceError):
        return ()
    return tuple(dict.fromkeys(
        event['payload']['module'] for event in events
        if event.get('type') == 'sandbox_tests_passed' and isinstance(event.get('payload'), dict)
        and isinstance(event['payload'].get('module'), str) and event['payload']['module'].startswith(TOOL_PREFIX)))


def _next(module, refused, manifest=None, impure=None):
    """What the brain does next, in words that say what really happens (B1-01: never "delivered as the export"). a pure
    tool (`impure` None: no host, key, package or file, standard library only) is tested on the workbench with no card."""
    if module is not None and refused is None and impure is None:
        # "pure" is what the platform's check found in the files, never a promise about what the code does
        test = ('Static checks passed, and it counts as pure (it declares no host or key, opens no file and imports only '
                'calculation modules), so test it with test_scaffold on your workbench task (the status line names it): no card, no '
                'network. ')
    else:
        test = ('Static checks passed. Test it with test_scaffold on a task the client approved for sandbox runs (create_task '
                'with an execution_scope; a task without one refuses test_scaffold and says what the scope needs). '
                + (f'It is not pure, so your workbench does not run its tests ({impure}); a tool that declares no host or key, '
                   'opens no file and imports only calculation modules is tested there with no card. '
                   if impure and refused is None else ''))
    if refused is not None:
        return (test + f'It cannot become a tool of the delivered agent as written: {refused}. Change that and propose '
                'the next version.')
    if module is None:
        return test + 'This host cannot register custom tools, so it stays a tested scaffold.'
    writes = manifest is not None and manifest.side_effects
    refs = () if manifest is None else manifest.secret_refs
    return (test + f'When its tests pass, the platform registers it as the tool module {module}; then switch it on with '
            'propose_agent_ops set_tool on that module. It becomes a tool of the agent with the build and runs only in the '
            'platform\'s sandbox, with no network: where that is not set up each call is refused, and a tool '
            'that changes things does not run there yet; tell the client which, and never promise answers it cannot give. '
            'The build card shows the client its purpose, inputs, output and the hash of its code. '
            + ('It declares that it changes things (WR2): every call first asks the client to approve it in plain words, '
               'and a call whose outcome is unclear is never run again. ' + (
                'Its keys are never in the code: it calls secret("<ref>") for the value of a ref it lists in secret_refs ('
                + ', '.join(refs) + '); open one http credential card per ref (record_connection_need, kind http) and the '
                'client enters the value there. ' if refs else 'It uses no key. ')
               + 'In the self-test its requests go to a stand-in, never to the client\'s system. ' if writes else
               'It only reads and gets no key: declare side_effects true (with the hosts in egress) for a tool that '
               'changes things, and a keyed read of a web API is a connector (propose_connector).'))


class BrainDomainToolDestination(BrainNoteDestination):
    def __init__(self, bound, registrar=None, purity=None):
        super().__init__(bound)
        self.registrar = registrar   # W7b: hosts/custom_tools.module_for; None: this host cannot register custom tools
        self.purity = purity         # Hosts/pure_tools.impurity; None: the brain is told the approved-task path only

    def resource(self, name, tool='propose_domain_tool'):
        if tool != 'propose_domain_tool':
            raise WorkspaceError('unknown domain tool action')
        self.bound._status(self.workspace_id)
        return f'brain:workspace:{self.workspace_id}:tools/{name}'

    def execute(self, action, *, check=None):
        from brain.ext.scaffold import ScaffoldError, manifest_hash
        prepared = action.prepared
        args = DomainToolArgs.model_validate(dict(prepared.args))
        if (prepared.tool, prepared.tool_version, prepared.resource_key) != (
                'propose_domain_tool', '1', self.resource(args.name)):
            raise WorkspaceError('domain tool destination binding changed')
        wid = self.workspace_id
        try:
            manifest_dict = json.loads(args.manifest)
        except (ValueError, RecursionError):
            return ToolOutcome.no_effect_failure(model_result='REFUSED: the manifest is not valid JSON')
        with self.store.writer(wid):
            self.bound._status(wid)
            if check is not None:
                check()
            try:
                staged = self.stage(args.name, args.code, args.tests, manifest_dict)
            except ScaffoldError as error:
                return ToolOutcome.no_effect_failure(model_result=f'REFUSED by the safety checks: {str(error)[:600]}')
            if 'immutable' in staged:
                return ToolOutcome.no_effect_failure(model_result=staged['immutable'])
            manifest = staged.pop('manifest')
            result = json.dumps({'ok': True, 'name': args.name, 'version': manifest.version,
                'manifest_hash': manifest_hash(manifest), 'approval_hash': staged['approval_hash'],
                **({} if staged['module'] is None else {'module': staged['module']}),
                **({} if staged['numbered'] is None else {'version_note': staged['numbered']}),
                'next': _next(staged['module'], staged['refused'], manifest, staged['impure'])})
        return ToolOutcome.success(receipt={'name': args.name, 'version': manifest.version}, model_result=result)

    def stage(self, name, code, tests, manifest_dict):
        """The scaffold step both `propose_domain_tool` and 's `load_agent` take, with the writer held: the manifest, the
        static checks and the immutable version files (`scaffold_tool`), the module the registrar names and the purity
        check. {'manifest', 'approval_hash', 'module' (None: none), 'refused' (why it cannot be an agent's tool, or None),
        'impure' (why it is not pure, None when pure, '' when this host cannot tell), 'numbered' (the platform's note when it
        filled in the manifest's version, or None)}, or {'immutable': refusal} when that
        version holds other files. ScaffoldError from the safety checks."""
        from brain.ext.scaffold import ScaffoldManifest, _all_versions, approval_hash, numbered_manifest, scaffold_tool
        wid = self.workspace_id
        manifest_dict, numbered = numbered_manifest(manifest_dict, max(_all_versions(self.store, wid, name), default=0),
            lambda sent: self._holds(name, code, tests, ScaffoldManifest.from_dict(sent)))
        manifest = ScaffoldManifest.from_dict(manifest_dict)
        base = f'tools/{name}/v{manifest.version}'
        same = self._holds(name, code, tests, manifest)
        if same is False:
            return {'immutable': (f'REFUSED: {name} v{manifest.version} already exists with different content; versions are '
                                  f'immutable, so propose the next version')}
        if same is None:
            scaffold_tool(self.store, wid, name, code, tests, manifest_dict)
            self.store.record_event(wid, 'domain_tool_scaffolded', {'name': name, 'version': manifest.version,
                'approval_hash': approval_hash(self.store, wid, name, manifest.version)})
        files_hash = approval_hash(self.store, wid, name, manifest.version)
        module = refused = None
        if self.registrar is not None:
            principal = getattr(self.bound, 'principal', None)      # whose stored keys a keyed write means (WR2)
            owner = None if principal is None else {key: getattr(principal, key)
                                                    for key in ('client_id', 'tenant_id', 'subject_id')}
            try:
                module = self.registrar(manifest.to_dict(), code, files_hash, owner=owner)
            except ValueError as error:
                refused = str(error)[:600]
        # The same check the workbench applies when test_scaffold runs (that one decides; this one only tells)
        impure = ('' if self.purity is None else   # '': not known here, so the approved-task path only
                  self.purity(manifest.to_dict(), code, tests))
        return {'manifest': manifest, 'approval_hash': files_hash, 'module': module, 'refused': refused, 'impure': impure,
                'numbered': numbered}

    def _holds(self, name, code, tests, manifest):
        """Whether the workspace's files of this version are exactly these; None when there is no such version yet."""
        base = f'tools/{name}/v{manifest.version}'
        try:
            return (self.store.read_file(self.workspace_id, f'{base}/tool.py') == code
                    and self.store.read_file(self.workspace_id, f'{base}/test_tool.py') == tests
                    and json.loads(self.store.read_file(self.workspace_id, f'{base}/manifest.json')) == manifest.to_dict())
        except WorkspaceError:
            return None
