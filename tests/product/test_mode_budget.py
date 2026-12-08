"""T05.33: modes share the principal's budget (product-ux.md, C10/check 6; I8).

Real host authentication and kernel accounting, with an offline provider transport. No seeded budget rows.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text

_HOST_TESTS = str(Path(__file__).resolve().parents[1] / "hosts")
if _HOST_TESTS not in sys.path:
    sys.path.insert(0, _HOST_TESTS)

from wiring_harness import DSN_VARIABLE, copy_client, edit_yaml, key_secrets, restored_imports, settings_for  # noqa: E402

from agentogami.adapters.secrets import variable_for  # noqa: E402
from agentogami.contracts import SecretRef  # noqa: E402
from agentogami.hosts.api import create_app  # noqa: E402
from agentogami.hosts.auth import authenticator_for  # noqa: E402
from agentogami.hosts.bootstrap import bootstrap  # noqa: E402
from agentogami.hosts.client import load_client, put_client_on_path  # noqa: E402
from agentogami.hosts.check import check_client, render_json, render_text  # noqa: E402
from agentogami.hosts.wiring import open_kernel  # noqa: E402
from agentogami.kernel.state.migrate import upgrade  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text  # noqa: E402
from agentogami.testing.db import PgSchema, isolated_schema, run_async  # noqa: E402

FROZEN = datetime(2001, 2, 3, 12, 0, tzinfo=timezone.utc)
# Fake values for the in-process host's authentication only.
ALICE = "akt-mode-alice-0123456789abcdef0123456789"
BOB = "akt-mode-bob-abcdef0123456789abcdef012345"


@pytest.mark.postgres
def test_mode_switch_does_not_reset_principal_budget(pg_schema: PgSchema, tmp_path: Path) -> None:
    root = copy_client(tmp_path)
    tokens = [
        {"token": {"secret": f"mode/{name}"}, "account": "t1", "user": subject, "scopes": ["text.read"]}
        for name, subject in (("alice", "u1"), ("bob", "u2"))
    ]
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
        budget={"principal_day": {"amount": 80, "currency": "USD"}}, identity={"tokens": tokens},
    ))
    values = {
        variable_for(SecretRef(secret=f"mode/{name}")): token
        for name, token in (("alice", ALICE), ("bob", BOB))
    }
    # Example prices: 100 input + 20 output tokens = 40 + 40 = 80 micro-USD.
    # Brake admission may hold above the allowance; settlement consumes it exactly (design section 9.2).
    census = CensusTransport("anthropic", [Text("Work answer"), Text("Other principal answer")])

    with isolated_schema(pg_schema.url) as schema:
        settings = settings_for(schema, tmp_path, root)

        async def scenario() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()
            async with httpx.AsyncClient(transport=census) as model, bootstrap(
                settings, secrets=key_secrets(**values),
            ) as host:
                async with open_kernel(host, load_client(root, "dev"), http_client=model, clock=lambda: FROZEN) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test",
                    ) as api:
                        async def run(
                            token: str, mode: str, request_key: str, session: str = "shared-session",
                        ) -> dict[str, Any]:
                            headers = {"Authorization": f"Bearer {token}"}
                            started = await api.post(f"/api/sessions/{session}/runs", headers=headers, json={
                                "input": "A plain question", "request_key": request_key, "mode": mode,
                            })
                            assert started.status_code == 202, started.text
                            run_id = started.json()["run_id"]
                            [lease] = await kernel.runtime.claim("mode-budget-worker", 1)
                            assert lease.run_id == run_id
                            await kernel.runtime.execute(lease)
                            result = await api.get(f"/api/runs/{run_id}", headers=headers)
                            assert result.status_code == 200, result.text
                            async with host.engine.connect() as connection:
                                stored_mode = (await connection.execute(text(
                                    "SELECT mode FROM runs WHERE client_id = :client AND run_id = :run"
                                ), {"client": settings.client_id, "run": run_id})).scalar_one()
                                assert stored_mode == mode
                            return result.json()

                        work = await run(ALICE, "work", "work-request")
                        assert work["status"] == "completed"
                        assert len(census.requests) == 1
                        chat = await run(ALICE, "chat", "chat-request")
                        assert chat["status"] == "limit_reached" and chat["limit_reason"] == "budget"
                        assert len(census.requests) == 1, "switching to Chat must not buy another provider request"
                        control = await run(BOB, "chat", "other-principal", session="other-session")
                        assert control["status"] == "completed"
                        assert len(census.requests) == 2, "a different subject retains its own allowance"
                    async with host.engine.connect() as connection:
                        rows = (await connection.execute(text(
                            "SELECT key, allowance, settled, held, period FROM budget_scopes "
                            "WHERE client_id = :client AND kind = 'principal' ORDER BY key"
                        ), {"client": settings.client_id})).mappings().all()
                        assert [dict(row) for row in rows] == [
                            {"key": '["t1","u1"]', "allowance": 80, "settled": 80, "held": 0, "period": "2001-02-03"},
                            {"key": '["t1","u2"]', "allowance": 80, "settled": 80, "held": 0, "period": "2001-02-03"},
                        ]
                        attempts = (await connection.execute(text(
                            "SELECT count(*) FROM reservations WHERE client_id = :client AND run_id = :run"
                        ), {"client": settings.client_id, "run": chat["run_id"]})).scalar_one()
                        assert attempts == 0, "refused admission cannot leave a paid attempt"
                        events = (await connection.execute(text(
                            "SELECT type FROM outbox_events WHERE client_id = :client AND run_id = :run"
                        ), {"client": settings.client_id, "run": chat["run_id"]})).scalars().all()
                        assert events.count("run.limit_reached") == 1

        with restored_imports():
            put_client_on_path(root)
            run_async(scenario())


@pytest.mark.parametrize("allowance", [None, 0, 80], ids=["missing", "zero", "finite"])
def test_check_warns_toggle_without_principal_budget(tmp_path: Path, allowance: int | None) -> None:
    """The existing host accepts modes for every client; absent aggregate spend is a readiness warning.

    An explicitly configured zero is a finite budget too, never mistaken for a missing setting.
    """
    root = copy_client(tmp_path)
    if allowance is not None:
        edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
            budget={"principal_day": {"amount": allowance, "currency": "USD"}},
        ))
    report = check_client(root, "dev", key_secrets(**{DSN_VARIABLE: "postgresql://offline.invalid/test"}))
    assert report.ok and report.validation.ok, "missing principal spend warns without refusing a valid client"
    assert report.validation.refusals == ()
    assert report.composition is not None and report.composition.spend.per_run_micro == 500_000
    warnings = [warning for warning in report.validation.warnings if warning.rule == "mode-principal-budget"]
    encoded = json.loads(render_json(report))
    rendered = render_text(report)
    if allowance is None:
        assert len(warnings) == 1, "the exposed Chat/Work modes need a principal-day budget warning"
        [warning] = warnings
        assert warning.where == "budget.principal_day"
        assert "Chat/Work" in warning.message and "principal" in warning.message
        assert "deploy/dev.yaml" in warning.hint
        assert encoded["validation"]["warnings"] == [warning.model_dump(mode="json")]
        assert "warning [mode-principal-budget] budget.principal_day:" in rendered
        assert rendered.splitlines()[-1].endswith("1 warning")
    else:
        assert warnings == [] and encoded["validation"]["warnings"] == []
        assert "mode-principal-budget" not in rendered
    assert rendered.splitlines()[-1].startswith("check ok (dev)")
