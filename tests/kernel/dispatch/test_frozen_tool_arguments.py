"""Every tool with an array or object parameter accepts its arguments as dispatch hands them over.

Dispatch prepares a call (`prepare`: canonical JSON, then a frozen PreparedAction): a JSON list arrives as a tuple and an object as
a mapping proxy. A tool body that re-validates those frozen arguments in strict mode, or a host that tests them with
`isinstance(x, list)` / `isinstance(x, dict)`, refuses a valid call. Live run bf7-uc08 (free SQL's `tables`) and the document search
of the week before (`SearchArgsV2`'s `sources`) were both that defect.

For each brain tool and each built-agent tool this test can construct, every one that declares an array or object parameter gets
a valid example (generated from its own schema, or the hand-written one below), is prepared by the real `prepare`, and its
frozen arguments must validate again with the tool's own input model, as the bodies do. A new tool whose example cannot be made
fails here until it gets one, so the class stays covered."""
from __future__ import annotations

import re

import pytest

from agentogami.contracts import Principal, RunIdentity, ToolBinding, ToolSpec
from agentogami.kernel.dispatch.prepare import prepare

# Hand-written examples for schemas the generator cannot satisfy on its own (cross-field rules, closed vocabularies).
EXAMPLES = {
    'propose_named_query': {'credential': 'reports', 'name': 'ask_database',
                            'tables': {'public.orders': ['id', 'total'], 'public.regions': ['region_id', 'name']}},
    'propose_connector': {'name': 'shop', 'source': 'curl', 'text': 'curl https://api.example.com/orders?number=A1',
                          'public': ['get_stock'], 'keep': {'get_orders': ['status', 'total.amount']},
                          'lookup': {'get_orders': {'param': 'number', 'field': 'number'}},
                          'runs': {'cancel_order': {'at_once': True, 'said': 'cancel it at once'}}},
    'brain.build_agent': {'spec_hash': 'sha256:' + 'a' * 64, 'retire_tests': ['b' * 64]},
    'record_connection_need': {'ref': 'reports', 'service': 'Reporting database', 'kind': 'postgresql', 'scope': 'Read reports',
                               'destination': {'host': 'db.example.com', 'port': 5432, 'database': 'shop', 'schema': 'public',
                                               'driver': 'postgresql'}},
    'propose_agent_ops': {'ops': [{'op': 'set_purpose', 'text': 'Answer from the reports.',
                                   'evidence': {'kind': 'client_words', 'text': 'Answer from the reports'}}]},
    'try_named_query': {'credential': 'reports', 'sql': 'SELECT 1 WHERE (%(a)s IS NULL OR 1 = %(a)s)',
                        'parameters': {'a': 'int?'}, 'examples': {'a': 1}},
}


def _identity():
    principal = Principal(client_id='acme', tenant_id='acme', subject_id='user-1', kind='user', scopes=set())
    return RunIdentity(principal=principal, acting_as=None, session_id='s', run_id='r', segment_id='g', root_run_id='r',
                       parent_run_id=None, policy_revision=1, generation=1)


def _example(schema, defs, depth=0):
    if depth > 6:
        return None
    if '$ref' in schema:
        return _example(defs[schema['$ref'].split('/')[-1]], defs, depth + 1)
    if 'const' in schema:
        return schema['const']
    if 'enum' in schema:
        return schema['enum'][0]
    for key in ('anyOf', 'oneOf'):
        if key in schema:
            options = [option for option in schema[key] if option.get('type') != 'null']
            return _example(options[0] if options else schema[key][0], defs, depth + 1)
    if 'allOf' in schema:
        return _example(schema['allOf'][0], defs, depth + 1)
    if 'default' in schema and schema.get('type') not in ('array', 'object'):
        return schema['default']
    kind = schema.get('type')
    if kind == 'string':
        pattern = schema.get('pattern')
        for candidate in ('x', 'abc', 'a1', 'https://example.com/', '2026-01-01', 'a.b', 'agentogami_kept_' + 'a' * 64):
            if (pattern is None or re.search(pattern, candidate)) and len(candidate) >= schema.get('minLength', 0):
                return candidate
        return 'x' * max(1, schema.get('minLength', 1))
    if kind == 'integer':
        return max(1, schema.get('minimum', 1), schema.get('exclusiveMinimum', 0) + 1)
    if kind == 'number':
        return float(max(1, schema.get('minimum', 1)))
    if kind == 'boolean':
        return True
    if kind == 'array':
        item = _example(schema.get('items') or {'type': 'string'}, defs, depth + 1)
        return [item] * max(1, schema.get('minItems', 1))
    if kind == 'object' or 'properties' in schema:
        found = {}
        for name, field in (schema.get('properties') or {}).items():
            if name in schema.get('required', ()) or field.get('type') in ('array', 'object') or 'anyOf' in field:
                found[name] = _example(field, defs, depth + 1)
        extra = schema.get('additionalProperties')
        if not found and isinstance(extra, dict):
            found['k'] = _example(extra, defs, depth + 1)
        elif not found and extra is not False and 'properties' not in schema:
            found['k'] = 'v'
        return found
    return 'x'


def _structured(schema, defs, depth=0):
    if not isinstance(schema, dict) or depth > 8:
        return False
    if '$ref' in schema:
        return _structured(defs.get(schema['$ref'].split('/')[-1], {}), defs, depth + 1)
    if any(_structured(option, defs, depth + 1) for key in ('anyOf', 'oneOf', 'allOf') for option in schema.get(key, ())):
        return True
    if depth > 0 and schema.get('type') in ('array', 'object'):
        return True
    return any(_structured(field, defs, depth + 1) for field in (schema.get('properties') or {}).values())


def _specs():
    from agentogami.kernel.compose.tools import collect_bindings
    from brain import kernel, project_files, trial_tools
    found = {}
    for binding in (*collect_bindings([kernel.MODULE]), project_files.project_list, project_files.project_read,
                    trial_tools.try_draft):
        found[binding.spec.name] = binding
    # built-agent tools: retrieval's full tier, a free-SQL access and a named query with optional parameters
    from agentogami.capabilities.retrieval.tools import offered_specs
    from agentogami.capabilities.retrieval import tools as retrieval_tools
    for spec in offered_specs('full'):
        body = next((value for value in vars(retrieval_tools).values() if callable(value)
                     and getattr(value, '__name__', '') in (spec.name, '_' + spec.name)), None)
        found[spec.name] = ToolBinding(spec=spec, fn=body) if body is not None else spec
    from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination
    from agentogami.adapters.sql.free import FreeSqlAccess
    from agentogami.adapters.sql.tools import free_read, named_read
    from agentogami.contracts import SecretRef
    binding = SqlBinding('c', 't', 's', SecretRef(secret='db'), '0', SqlDestination('db.example.com', 5432, 'shop', 'public'))

    async def unused(action, declaration):
        raise AssertionError
    found['ask_database'] = free_read(binding, FreeSqlAccess('ask_database', {'public.orders': ('id',)}), unused)
    query = NamedQuery('find', 'SELECT 1 WHERE (%(a)s IS NULL OR 1 = %(a)s)', {'a': int}, False, None, 1, 1000,
                       optional=frozenset({'a'}))
    found['find'] = named_read(binding, query, unused)
    # every other capability's tools declared at module level
    import importlib
    import pkgutil
    import agentogami.capabilities as capabilities
    for module in pkgutil.walk_packages(capabilities.__path__, 'agentogami.capabilities.'):
        try:
            loaded = importlib.import_module(module.name)
        except Exception:   # noqa: BLE001 - a module that needs an optional dependency is not a tool module here
            continue
        for value in vars(loaded).values():
            if isinstance(value, (ToolBinding, ToolSpec)):
                found.setdefault((value.spec if isinstance(value, ToolBinding) else value).name, value)
    return found


def _spec(item):
    return item.spec if isinstance(item, ToolBinding) else item


def _body_source(item):
    """The source of the tool's body (through its guard and description wrappers), or '' when it has none here."""
    import inspect
    if not isinstance(item, ToolBinding) or item.fn is None:
        return ''
    try:
        return inspect.getsource(inspect.unwrap(item.fn))
    except (OSError, TypeError):
        return ''


SPECS = _specs()
STRUCTURED = sorted(name for name, item in SPECS.items() if _structured(
    _spec(item).input_model.model_json_schema(), _spec(item).input_model.model_json_schema().get('$defs', {})))
_CONCRETE = re.compile(r'isinstance\([^)]*args[^)]*,\s*\(?\s*(list|dict)\b')


def test_the_tools_with_array_or_object_parameters_are_found():
    assert {'propose_named_query', 'try_named_query', 'ask_database', 'propose_agent_ops', 'search_knowledge'} <= set(STRUCTURED)


@pytest.mark.parametrize('name', STRUCTURED)
def test_a_tools_frozen_arguments_validate_again_as_its_body_reads_them(name):
    item = SPECS[name]
    spec = _spec(item)
    schema = spec.input_model.model_json_schema()
    example = EXAMPLES.get(name) or _example(schema, schema.get('$defs', {}))
    try:
        expected = spec.input_model.model_validate(example)
    except Exception as error:   # noqa: BLE001
        pytest.fail(f'{name}: no valid example ({type(error).__name__}); add one to EXAMPLES: {example!r}')
    prepared = prepare(_identity(), spec, tool_call_id='call-1', args=example)
    frozen = prepared.args
    # what a body may always do: read the arguments as JSON (`prepared.model_dump(mode='json')['args']`, or thawed)
    from agentogami.contracts import _thaw
    assert spec.input_model.model_validate(_thaw(frozen)) == expected, name
    assert prepared.model_dump(mode='json')['args'] == _thaw(frozen)
    source = _body_source(item)
    # what a body must never do with the frozen views: re-validate them strictly, or test their concrete type
    if 'model_validate(dict(' in source and 'prepared.args' in source:
        assert spec.input_model.model_validate(dict(frozen)) == expected, f'{name}: its body re-validates the frozen args'
    assert not _CONCRETE.search(source), f'{name}: its body tests its arguments with isinstance(..., list/dict)'
