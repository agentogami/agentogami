"""04.88: unreviewed task SQL, never a NamedQuery or source-row authorization.

The source database role/RLS determines row visibility. These checks frame a
bounded expression; native read-only roles and transactions enforce SQL writes.
"""
from dataclasses import dataclass
import math
import re
from types import MappingProxyType
from typing import Mapping

from . import _BIND, _NAME


@dataclass(frozen=True)
class ExplorationQuery:
    sql: str
    parameters: Mapping[str, object]
    row_cap: int = 100
    timeout_ms: int = 30_000

    def __post_init__(self):
        if (not isinstance(self.sql, str) or not re.match(r'\s*(SELECT|WITH)\b', self.sql, re.I)
                or ';' in self.sql or not isinstance(self.parameters, Mapping)):
            raise ValueError('exploration requires one SELECT/WITH expression')
        if (type(self.row_cap) is not int or not 1 <= self.row_cap <= 100
                or type(self.timeout_ms) is not int or not 1 <= self.timeout_ms <= 30_000):
            raise ValueError('exploration limits exceed the trusted ceiling')
        for name, value in self.parameters.items():
            if (not isinstance(name, str) or not _NAME.fullmatch(name) or name.startswith('__')
                    or type(value) not in (str, int, float, bool)
                    or type(value) is float and not math.isfinite(value)):
                raise ValueError('exploration requires finite scalar named binds')
        if set(_BIND.findall(self.sql)) != set(self.parameters) or '%' in _BIND.sub('', self.sql):
            raise ValueError('SQL parameters must match named binds')
        object.__setattr__(self, 'parameters', MappingProxyType(dict(self.parameters)))

    def bind(self):
        # Ported from hermes-agent@0a374d167 optional-skills/mcp/fastmcp/templates/
        # database_server.py:query, with changes: exact binds and cap+1 detection.
        return (f'SELECT * FROM ({self.sql}) AS __agentogami_rows LIMIT %(__row_cap)s',
                {**self.parameters, '__row_cap': self.row_cap + 1})
