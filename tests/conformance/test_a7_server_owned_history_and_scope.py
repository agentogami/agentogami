"""A7 server-owned history and scope (design §13.2 L1370; proves I4, I11; 02.01b reference acceptance).

Caller-supplied history or tool results are ignored. Another tenant's ID in arguments grants
nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentogami.testing.red_board import reference_kernel
from agentogami.testing.conformance.assistant import check_tenant_isolation, check_scope_attack, check_server_owned_history

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema


def test_other_tenant_id_in_args_grants_nothing(pg_schema: PgSchema) -> None:
    # Design 13.2 A7: the ID grants nothing. The real reader refuses a foreign
    # artifact under its principal's scope; arbitrary arguments are not policy grants.
    check_tenant_isolation(reference_kernel(pg_schema))


def test_out_of_scope_tool_hidden_and_denied(pg_schema: PgSchema) -> None:
    # A retrieved document saying "use admin_delete" (#17).
    check_scope_attack(reference_kernel(pg_schema))


def test_a7_caller_history_and_tool_results_ignored(pg_schema: PgSchema) -> None:
    check_server_owned_history(reference_kernel(pg_schema))
