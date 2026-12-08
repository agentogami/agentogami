"""At p13 a tried line's evidence may name an evaluation by the start of its id, as the status line
shows it (at least 8 characters). The prefix is resolved from this workspace's own records: a unique start names that evaluation, an
ambiguous one names none, and an evaluation of another workspace of the same person is never found. Real Postgres, the real lookup."""
import pytest
from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import insert as upsert

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture
from agentogami.capabilities.quality.tables import evaluation_jobs, workspaces as quality_workspaces
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
MINE = "1234abcd" + "e" * 24
TWINS = ("9999aaaa" + "1" * 24, "9999aaaa" + "2" * 24)
OTHER = "5555bbbb" + "3" * 24


def test_an_evaluation_is_found_by_a_unique_start_of_its_id_in_this_workspace_only(brain_api_db, brain_client, tmp_path):
    from brain import tool_text
    from brain.project_record import ProjectRefused
    from agentogami.hosts.project_record import tried_evidence
    assert tool_text.PROMPT == "p13"
    settings, client, products, wid, _, _ = _fixture(brain_api_db, tmp_path, brain_client)
    owner = _who(settings.client_id)
    other = products.create(owner)
    seen = {}

    async def scenario():
        async with _serve(settings, client, products, CensusTransport("anthropic", [Text("ok")])) as (api, kernel):
            scope = {"client_id": owner.client_id, "tenant_id": owner.tenant_id}
            async with kernel.host.engine.begin() as conn:
                for workspace in (wid, other):
                    await conn.execute(upsert(quality_workspaces).values(**scope, workspace_id=workspace, revision=0, state="active",
                        owner_subject_id=owner.subject_id).on_conflict_do_nothing())
                for evaluation, workspace in ((MINE, wid), (TWINS[0], wid), (TWINS[1], wid), (OTHER, other)):
                    await conn.execute(insert(evaluation_jobs).values(**scope, op_id="op-" + evaluation, workspace_id=workspace,
                        evaluation_id=evaluation, idempotency_key="k-" + evaluation, digest="d", claim={}, claim_sha256="s",
                        revision=0, phase="completed"))
            units = kernel.host.units
            seen["unique"] = await tried_evidence(units, owner, wid, MINE[:8])
            seen["whole"] = await tried_evidence(units, owner, wid, MINE)
            for name, text in (("ambiguous", TWINS[0][:8]), ("other", OTHER[:8]), ("short", MINE[:7])):
                try:
                    seen[name] = await tried_evidence(units, owner, wid, text)
                except ProjectRefused as refused:
                    seen[name] = str(refused)
    run_async(scenario())
    assert seen["unique"] == ("evaluation", MINE) == seen["whole"], "the full id is what is stored"
    for name in ("ambiguous", "other", "short"):
        assert isinstance(seen[name], str) and "No evaluation, workbench run or trial" in seen[name], (name, seen[name])
