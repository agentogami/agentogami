"""The state component (design section 4.3 L318 and section 8; spec 02 state-events.md; work item
02.10): the async engine, the unit of work with its commit hooks, the scoped read repositories, and
the migrations (`agentogami.kernel.state.migrate`, kept out of this import so it needs no Alembic).

state holds durable control state on Postgres and nothing else: no business rules (design section
4.3 L318) and no fallback store (section 4.1 rule 3). It is the lowest kernel layer: it imports only
`agentogami.contracts` (`.importlinter`, `kernel-layers`).
"""

from agentogami.kernel.state import tables
from agentogami.kernel.state.engine import make_engine
from agentogami.kernel.state.event_loop import run_async
from agentogami.kernel.state.repositories import RunRepository, SegmentRepository, artifact_names
from agentogami.kernel.state.tables import CLIENT_WIDE_TENANT
from agentogami.kernel.state.uow import SqlUnitOfWork, SqlUnitOfWorkFactory

__all__ = [
    "CLIENT_WIDE_TENANT",
    "RunRepository",
    "SegmentRepository",
    "SqlUnitOfWork",
    "SqlUnitOfWorkFactory",
    "artifact_names",
    "make_engine",
    "run_async",
    "tables",
]
