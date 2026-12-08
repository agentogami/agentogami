"""T03.22 I14: real composition, approval/admission and fake isolated backend."""

from __future__ import annotations

from typing import TYPE_CHECKING
from pathlib import Path
import sys

from agentogami.testing.conformance.execution import check_execute_isolation

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

def test_i14_execute_only_in_isolated_backend(pg_schema: PgSchema) -> None:
    # Reuse the actual runtime harness; no generic act reference kernel or second loop.
    runtime_tests = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")
    previous_path = list(sys.path)
    sys.path.insert(0, runtime_tests)
    try:
        from execution_backend_harness import ExecutionCase
        from runtime_harness import migrated_runtime_db
        database = migrated_runtime_db(pg_schema)
        db = next(database)
        try:
            check_execute_isolation(lambda mode, environment: ExecutionCase(db, mode, environment))
        finally:
            database.close()
    finally:
        sys.path[:] = previous_path
