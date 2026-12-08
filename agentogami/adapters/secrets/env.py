"""The environment adapter of the `SecretResolver` port: the dev and CI one (work item 02.49; runtime-hosts.md
section 2 row of 02.49 and section 6 T02.49; spec 01 section 4.1 L55; design section 4.4 L330, section 12.1
L1123, section 12.2 L1212-1223).

The rule, one for every name: a reference `{secret: name}` is read from the variable `AGENTOGAMI_SECRET_<NAME>`,
where `<NAME>` is `name` upper-cased with every character outside `[A-Z0-9]` turned into `_`. So
`acme/prod/postgres-dsn` is `AGENTOGAMI_SECRET_ACME_PROD_POSTGRES_DSN`. Names that differ only in their
punctuation (`a-b` and `a/b`) share a variable; a deploy file avoids that by its naming. `variable_for` is the
rule as a function, so `agentogami check` (02.46) can tell an operator which variable to set without printing any
value.

- Read at each call, never cached: a rotated value needs no restart (spec 01 L55). Without a mapping the adapter
  reads the live `os.environ`, so a variable set after the process started is seen too.
- A variable that is unset, empty or only spaces is `SecretUnavailable(name, NOT_CONFIGURED)`. A value is used
  without its surrounding whitespace, which a `.env` line or a compose file often adds and which no credential
  holds.
- The error carries the reference's name and the kind, never the variable's value, and the adapter logs
  nothing. It makes no network or disk call.

Pattern from hermes-agent@0a374d167 agent/secret_sources/bitwarden.py:BitwardenSource.fetch (L352-355: the
bootstrap token is read from the environment with `.strip()`, and a blank one fails as `NOT_CONFIGURED`) and
agent/secret_sources/onepassword.py (L159: a blank value is an error, not a credential), with changes: Hermes
fetches once at startup and writes the values into `os.environ`; here one `async resolve(ref)` reads one
variable at use and returns a `Secret`, which never prints (contracts), and nothing is written back.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretUnavailable

VARIABLE_PREFIX = "AGENTOGAMI_SECRET_"

_OUTSIDE_NAME = re.compile(r"[^A-Z0-9]")


def variable_for(ref: SecretRef) -> str:
    """The environment variable a reference is read from (the rule in the module docstring)."""
    return VARIABLE_PREFIX + _OUTSIDE_NAME.sub("_", ref.secret.upper())


class EnvSecretResolver:
    """Resolves a reference from the environment, at each call (see the module docstring).

    `environ` is the mapping to read; ``None`` (the default) is the live ``os.environ``.
    """

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self._environ = environ

    async def resolve(self, ref: SecretRef) -> Secret:
        environ = os.environ if self._environ is None else self._environ
        value = environ.get(variable_for(ref), "").strip()
        if not value:
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return Secret(value)
