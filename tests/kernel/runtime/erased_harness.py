"""S5 test helper: plant an `erased_runs` receipt the way the (later) retirement transaction will.

The product writes `erased_runs` only from the retirement transaction (`runtime/run_erasure.py`, S6.1), so
lookup tests insert a receipt directly, derived from the
run's own `runs` and `run_requests` rows (original fingerprint, admitted mode, generation, spec hash). Digests
are fixed placeholders. `status` must be terminal (the table's CHECK), whatever the seeded run's status is.
The `runs` and `run_requests` rows stay: a test that needs the payload decoders to fail patches them.
"""

from __future__ import annotations

from sqlalchemy import text

PLANT = text("""
INSERT INTO erased_runs (client_id, tenant_id, run_id, workspace_id, workspace_owner_subject_id, root_run_id,
    parent_run_id, principal_kind, principal_subject_digest, session_digest, status, mode, generation, spec_hash,
    request_fingerprint, provenance_digest, run_created_at)
SELECT r.client_id, r.tenant_id, r.run_id, :workspace_id, r.principal->>'subject_id', r.root_run_id,
    r.parent_run_id, 'user', repeat('a', 64), repeat('b', 64), :status, r.mode, r.generation, r.spec_hash,
    COALESCE(q.fingerprint, repeat('f', 64)), repeat('c', 64), r.created_at
FROM runs r LEFT JOIN run_requests q
    ON q.client_id = r.client_id AND q.tenant_id = r.tenant_id AND q.run_id = r.run_id
WHERE r.run_id = :run_id
""")


def plant_erased(db, run_id: str, *, status: str = "cancelled", workspace_id: str = "ws_000000000001") -> None:
    db.execute(PLANT, {"run_id": run_id, "status": status, "workspace_id": workspace_id})


async def plant_erased_async(engine, run_id: str, *, status: str = "cancelled",
                             workspace_id: str = "ws_000000000001") -> None:
    async with engine.begin() as conn:
        done = await conn.execute(PLANT, {"run_id": run_id, "status": status, "workspace_id": workspace_id})
        assert done.rowcount == 1, "the run to plant a receipt for is not there"
