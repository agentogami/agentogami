"""Fixed declaration decoding for 04.88(5), without execution authority.

The generated client module contains only this factory invocation and data.
Composer replaces its inert callback using the exact assembled SpecRef's host
binding. Neither importing nor constructing a declaration can resolve a secret.
"""
import ast
from dataclasses import asdict
import json

from agentogami.contracts import SecretRef
from . import NamedQuery, SqlBinding, SqlDestination, SqlResult, SqlSshRoute
from .free import FreeSqlAccess
from .tools import free_read, named_read, query_version


# A free-SQL access is the same kept declaration with `tables` in place of `sql` and `parameters`; it has no tenant
# filter (a dedicated database), so every path that rereads the client's mark for `tenant_scoped: false` rereads it for it.
_FREE_FIELDS = frozenset(('name', 'tables', 'tenant_scoped', 'tenant_column', 'row_cap', 'timeout_ms'))


def _candidate(binding, query):
    """The existing 04.88 candidate grammar, shared with its inert loader."""
    if not isinstance(binding, SqlBinding) or not isinstance(query, (NamedQuery, FreeSqlAccess)):
        raise ValueError('kept queries require fixed typed declarations')
    bound = {**asdict(binding), 'credential': binding.credential.secret}
    if binding.ssh is not None:
        bound['ssh'] = {**asdict(binding.ssh), 'credential': binding.ssh.credential.secret}
    if isinstance(query, FreeSqlAccess):
        declared = {'name': query.name, 'tables': {key: list(columns) for key, columns in query.tables.items()},
                    'tenant_scoped': False, 'tenant_column': None, 'row_cap': query.row_cap, 'timeout_ms': query.timeout_ms}
        if query.self_test:   # Only an access with the marker carries the key, so every earlier source is unchanged
            declared['self_test'] = True
        return {'name': query.name, 'version': query_version(binding, query),
                'declaration': {'binding': bound, 'query': declared}}
    declared = {name: getattr(query, name) for name in (
        'name', 'sql', 'tenant_scoped', 'tenant_column', 'row_cap', 'timeout_ms')}
    declared['parameters'] = {name: kind.__name__ for name, kind in query.parameters.items()}
    if query.visitor is not None:   # Only a bound query carries the key, so every earlier source is unchanged
        declared['visitor'] = query.visitor
    if query.optional:              # Likewise, only a query with optional parameters carries this key
        declared['optional'] = sorted(query.optional)
    if query.public:                # Likewise, only a public query
        declared['public'] = True
    if query.lookup is not None:    # Likewise, only a lookup
        declared['lookup'] = dict(query.lookup)
    return {'name': query.name, 'version': query_version(binding, query),
            'declaration': {'binding': bound, 'query': declared}}


def _query_source(candidate):
    declaration = json.dumps(candidate['declaration'], ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False)
    return ('from agentogami.api import kept_read\n'
            'import json\n\n'
            'query = kept_read(json.loads(' + repr(declaration) + '))\n')


def _source_read(module, source):
    """Parse the existing canonical factory/literal grammar without evaluation."""
    prefix = 'from agentogami.api import kept_read\nimport json\n\nquery = kept_read(json.loads('
    suffix = '))\n'
    if not source.startswith(prefix) or not source.endswith(suffix):
        raise ValueError('fixed query source changed')
    declaration = json.loads(ast.literal_eval(source[len(prefix):-len(suffix)]))
    candidate = _candidate(*decode(declaration))
    if module != 'agentogami_kept_' + candidate['version'] or source != _query_source(candidate):
        raise ValueError('fixed query source changed')
    return kept_read(candidate['declaration'])


def decode(declaration):
    """Closed JSON grammar; constructor checks remain the SQL kit's own."""
    try:
        if set(declaration) != {'binding', 'query'}:
            raise ValueError
        bound = declaration['binding']
        if set(bound) != {'client_id', 'tenant_id', 'subject_id', 'credential',
                          'credential_version', 'destination', 'ssh'}:
            raise ValueError
        binding = SqlBinding(**{**bound, 'credential': SecretRef(secret=bound['credential']),
            'destination': SqlDestination(**bound['destination']),
            'ssh': None if bound['ssh'] is None else SqlSshRoute.from_metadata(bound['ssh'])})
        raw = declaration['query']
        if set(raw) in (_FREE_FIELDS, _FREE_FIELDS | {'self_test'}):
            if ('self_test' in raw and raw['self_test'] is not True) or (raw['tenant_scoped'] is not False or raw['tenant_column'] is not None or type(raw['tables']) is not dict
                    or any(type(columns) is not list for columns in raw['tables'].values())):
                raise ValueError
            return binding, FreeSqlAccess(raw['name'], {key: tuple(columns) for key, columns in raw['tables'].items()},
                                          raw['row_cap'], raw['timeout_ms'], self_test='self_test' in raw)
        fields = {'name', 'sql', 'parameters', 'tenant_scoped', 'tenant_column', 'row_cap', 'timeout_ms'}
        if (not fields <= set(raw) <= fields | {'visitor', 'optional', 'public', 'lookup'} or ('visitor' in raw and type(raw['visitor']) is not str)
                or ('public' in raw and raw['public'] is not True) or ('lookup' in raw and type(raw['lookup']) is not dict)
                or ('optional' in raw and (type(raw['optional']) is not list or not raw['optional']
                                           or raw['optional'] != sorted(set(raw['optional']))))):
            raise ValueError
        kinds = {'str': str, 'int': int, 'float': float, 'bool': bool}
        query = NamedQuery(**{**raw, 'parameters': {name: kinds[kind] for name, kind in raw['parameters'].items()},
                              **({'optional': frozenset(raw['optional'])} if 'optional' in raw else {})})
        return binding, query
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('invalid fixed query declaration') from None


def kept_read(declaration):
    binding, query = decode(declaration)

    async def inert(action, tool):
        return SqlResult(False, 'rows_not_approved')

    tool = (free_read if isinstance(query, FreeSqlAccess) else named_read)(binding, query, inert)
    # Host-owned compose reads the frozen constructors, never the input dict.
    tool.fn._agentogami_kept_query = (binding, query)
    return tool
