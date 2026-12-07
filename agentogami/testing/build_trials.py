"""(verify before you add) for tests that build a draft holding a named query or a connector: the tries first.

`brain.build_agent` refuses a draft whose named queries and connector reads have no passing try of their current version
(hosts/build_checks). A test that stages a query or a connector by hand and then builds makes those tries here, the way the
brain does after the refusal: through the host's real try code (hosts/brain_trials.BrainTrials, which writes the receipt the
check reads), with only the client's systems stood in (the stored login is the one the query was staged against, the schema is
unknown, the database answers with no rows; the API answers 200). Nothing here writes a receipt itself, and a custom tool is
never "tried" here: its receipt is the engine's verdict of a test_scaffold run (hosts/scaffold_execution).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

__all__ = ['try_draft_parts']


async def _never(action, context, name):   # only the generated tools' input models are read here
    raise AssertionError('never run')


def _example(annotation):
    return {int: 1, float: 1.0, bool: True}.get(annotation, 'x')


async def try_draft_parts(destination, *, run_id: str = 'test-tries') -> list[dict]:
    """Make the one try each untried part of the draft `destination` (a kernel build destination) would build needs, and
    return the parts tried. Raises AssertionError for an untried custom tool (run test_scaffold instead)."""
    import httpx
    from agentogami.adapters.http import recipe
    from agentogami.adapters.sql import SqlResult
    from agentogami.adapters.sql.kept import decode
    from agentogami.hosts import build_checks, trial_receipts
    from agentogami.hosts.brain_named_queries import NamedQueryHost
    from agentogami.hosts.brain_trials import BrainTrials
    from agentogami.kernel.compose.kept_queries import module_text
    store, wid, root = destination.store, destination.workspace_id, destination.client.root
    manifest = (await asyncio.to_thread(destination.preconditions, wid))['build_manifest']
    items, _ = await asyncio.to_thread(build_checks.draft_checks, store, wid, manifest, root)
    untried = [item for item in items if item['state'] == 'untried']
    assert not any(item['kind'] == 'custom_tool' for item in untried), (
        'a custom tool is tried by the engine (test_scaffold); this helper never stands in for that verdict', untried)
    records = {record['name']: record for record in manifest.get('kept_queries') or ()}
    modules = {module for module in (manifest['spec'].get('tools') or {}).get('modules') or ()
               if module.startswith(build_checks.CONN_PREFIX)}

    class _StoodIn(BrainTrials):
        """The host's try with the client's database stood in (no rows), the query's own staged login and no schema read."""
        async def _rows(self, binding, query, examples):
            return SqlResult(True, rows=(), columns=())

    async def no_schema(actor, ref, *, expected_revision=None):
        return SimpleNamespace(ok=False, error='stood in', metadata=None)

    def answer(request):
        return httpx.Response(200, json={})

    principal = destination.principal
    trials = _StoodIn(SimpleNamespace(_kernel=None), SimpleNamespace(introspect=no_schema), principal, root,
                      staged_connectors=lambda: tuple(modules),
                      http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer), trust_env=False),
                      environment='prod', run_id=None,
                      record_receipt=lambda **receipt: trial_receipts.append_receipt(store, wid, run_id=run_id, **receipt))
    original = NamedQueryHost._binding
    for item in untried:
        if item['kind'] == 'named_query':
            record = records[item['name']]
            binding, _ = decode(record['declaration'])

            async def staged_login(self, actor, ref, binding=binding):
                return binding, True
            NamedQueryHost._binding = staged_login
            try:
                args = build_checks.query_args(record)
                query = record['declaration']['query']
                kinds = {'str': str, 'int': int, 'float': float, 'bool': bool}
                tried = await trials.named_query({**args, 'name': record['name'], 'examples': {
                    name: _example(kinds[kind]) for name, kind in query['parameters'].items()}})
            finally:
                NamedQueryHost._binding = original
        else:
            module = next(module for module in modules
                          if recipe.decode(recipe.read_declaration(module, module_text(root, module))).name == item['name'])
            declared = recipe.read_declaration(module, module_text(root, module))
            [binding] = [tool for tool in recipe.tools_of(declared, _never) if tool.spec.name == item['operation']]
            fields = binding.spec.input_model.model_fields
            tried = await trials.connector_read(module, item['operation'], {
                name: _example(field.annotation) for name, field in fields.items() if field.is_required()})
        assert (tried.get('receipt') or {}).get('id'), ('the try kept no receipt', item, tried)
    return untried
