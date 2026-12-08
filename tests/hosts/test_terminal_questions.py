"""T05.15: a typed question completes; the human reply is an ordinary next run."""
import json

import pytest
from sqlalchemy import select
from test_api import ALICE, BOB, CAROL, OPS, Clock, api_client, api_db, on_the_host, serving, start
from wiring_harness import settings_for

from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres


def test_question_ends_turn_and_answer_starts_new_run(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    question = {"questions": [{"question": "Which format?", "choices": ["Short", "Detailed"], "multi_select": False}]}
    model = CensusTransport("anthropic", [ToolCall("final_result", question), Text("A short report.")])

    async def scenario():
        async with serving(settings, root, model=model, clock=Clock()) as api:
            source = (await start(api, ALICE, "question-session")).json()["run_id"]
            [first] = await api.kernel.runtime.claim("question-worker", 1)
            await api.kernel.runtime.execute(first)
            result = (await api.client.get(f"/api/runs/{source}", headers=ALICE)).json()
            assert result["status"] == "completed", result
            assert result["output"] == question, "the actual typed model answer must be terminal and persisted"
            assert result["pending_approvals"] == []
            reply = {"input": "Short", "request_key": "question-answer-key"}
            response = await api.client.post("/api/sessions/question-session/runs", headers=ALICE, json=reply)
            assert response.status_code == 202, response.text
            next_run = response.json()["run_id"]
            assert next_run != source
            assert (await api.client.post("/api/sessions/question-session/runs", headers=ALICE, json=reply)).json() == {"run_id": next_run}
            assert (await api.client.post("/api/sessions/question-session/runs", headers=ALICE,
                json={**reply, "input": "Detailed"})).status_code == 409
            [second] = await api.kernel.runtime.claim("answer-worker", 1)
            assert second.run_id == next_run
            await api.kernel.runtime.execute(second)
            assert (await api.client.get(f"/api/runs/{source}", headers=ALICE)).json() == result
            assert (await api.client.get(f"/api/runs/{next_run}", headers=ALICE)).json()["output"] == "A short report."
            assert len(model.requests) == 2
            async with api.host.engine.connect() as connection:
                runs = (await connection.execute(select(tables.runs).where(
                    tables.runs.c.run_id.in_((source, next_run))))).mappings().all()
                messages = (await connection.execute(select(tables.messages).where(
                    tables.messages.c.run_id.in_((source, next_run))).order_by(tables.messages.c.idx))).mappings().all()
                approvals = (await connection.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id.in_((source, next_run))))).mappings().all()
            assert len(runs) == 2
            assert {row["session_id"] for row in runs} == {"question-session"}
            assert {row["status"] for row in runs} == {"completed"}
            assert approvals == []
            parts = [part for row in messages for part in row["payload"]["parts"]]
            assert any(part.get("part_kind") == "user-prompt" and part.get("content") == "Short" for part in parts)
            output_calls = [part for part in parts if part.get("part_kind") == "tool-call" and part.get("tool_name") == "final_result"]
            assert len(output_calls) == 1
            stored_args = output_calls[0]["args"]
            assert (json.loads(stored_args) if isinstance(stored_args, str) else stored_args) == question
            for foreign in (BOB, CAROL):
                assert (await api.client.get(f"/api/runs/{source}", headers=foreign)).status_code == 404
    on_the_host(root, scenario())


def test_terminal_question_admitted_reply_is_recoverable_from_durable_request(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    question = {"questions": [{"question": "کدام؟ 🌍", "choices": ["🌍" * 8000], "multi_select": False}]}
    model = CensusTransport("anthropic", [ToolCall("final_result", question), Text("Recovered answer.")])

    async def scenario():
        async with serving(settings, root, model=model, clock=Clock()) as api:
            source = (await start(api, ALICE, "lost-reply-session", mode="chat")).json()["run_id"]
            [lease] = await api.kernel.runtime.claim("lost-reply-question-worker", 1)
            await api.kernel.runtime.execute(lease)
            path = f"/api/runs/{source}/question-context"
            assert (await api.client.get(path, headers=ALICE)).json()["output"] == question
            body = {"input": "Exact answer 🌍", "mode": "chat", "request_key": f"question:{source}"}
            admitted = await api.client.post("/api/sessions/lost-reply-session/runs", headers=ALICE, json=body)
            assert admitted.status_code == 202, admitted.text
            # A browser may never receive this response: the durable read must recover it.
            successor = admitted.json()["run_id"]
            context = (await api.client.get(path, headers=ALICE)).json()
            assert context["answerable"] is False
            assert context.get("continuation_run_id") == successor
            replay = await api.client.post("/api/sessions/lost-reply-session/runs", headers=ALICE, json=body)
            assert replay.json() == {"run_id": successor}
            changed = await api.client.post("/api/sessions/lost-reply-session/runs", headers=ALICE,
                json={**body, "input": "Changed answer"})
            assert changed.status_code == 409
            for foreign in (BOB, CAROL):
                assert (await api.client.get(path, headers=foreign)).status_code == 404
                assert (await api.client.get(f"/api/runs/{successor}", headers=foreign)).status_code == 404
            [lease] = await api.kernel.runtime.claim("lost-reply-answer-worker", 1)
            await api.kernel.runtime.execute(lease)
            assert (await api.client.get(path, headers=ALICE)).json()["continuation_run_id"] == successor
            assert (await api.client.get(f"/api/runs/{successor}", headers=ALICE)).json()["output"] == "Recovered answer."
    on_the_host(root, scenario())


@pytest.mark.parametrize("mismatch", ["session", "mode", "subject", "tenant", "kind", "parent", "root",
    "stored-client", "stored-tenant", "stored-subject"])
def test_terminal_question_recovery_refuses_foreign_or_mismatched_native_successor(api_db, tmp_path, mismatch):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    question = {"questions": [{"question": "Where?", "choices": ["Here"], "multi_select": False}]}
    model = CensusTransport("anthropic", [ToolCall("final_result", question)])

    async def scenario():
        async with serving(settings, root, model=model, clock=Clock()) as api:
            source = (await start(api, ALICE, "guarded-source", mode="chat")).json()["run_id"]
            [lease] = await api.kernel.runtime.claim("guarded-question-worker", 1)
            await api.kernel.runtime.execute(lease)
            who = BOB if mismatch == "subject" else CAROL if mismatch == "tenant" else ALICE
            session = "other-session" if mismatch in {"session", "subject", "tenant"} else "guarded-source"
            response = await start(api, who, session, input="Here", mode="work" if mismatch == "mode" else "chat",
                request_key=f"question:{source}")
            assert response.status_code == 202, response.text
            successor = response.json()["run_id"]
            # Native admission creates the row. Corrupted ownership/lineage must
            # still not turn its canonical request key into an authorized link.
            if mismatch in {"kind", "parent", "root"} or mismatch.startswith("stored-"):
                async with api.host.engine.begin() as connection:
                    row = (await connection.execute(select(tables.runs).where(tables.runs.c.run_id == successor))).mappings().one()
                    if mismatch == "kind" or mismatch.startswith("stored-"):
                        field = "kind" if mismatch == "kind" else mismatch.removeprefix("stored-") + "_id"
                        # Principal uses subject_id, client_id and tenant_id.
                        changes = {"principal": {**row["principal"], field: "service" if mismatch == "kind" else "foreign"}}
                        if mismatch in {"stored-client", "stored-tenant"}:
                            # Keep the Run record valid; the foreign coordinates
                            # must break the request/run join, not its parser.
                            changes[field] = "foreign"
                    else:
                        changes = {"parent_run_id" if mismatch == "parent" else "root_run_id": source}
                    await connection.execute(tables.runs.update().where(tables.runs.c.run_id == successor).values(**changes))
            context = await api.client.get(f"/api/runs/{source}/question-context", headers=ALICE)
            assert context.status_code == 200, context.text
            assert "continuation_run_id" in context.json()
            assert context.json()["continuation_run_id"] is None
    on_the_host(root, scenario())


def test_terminal_question_context_binds_owned_source_session_and_chat_mode(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    question = {"questions": [{"question": "Which format?", "choices": ["Short", "Detailed"], "multi_select": False}]}
    model = CensusTransport("anthropic", [ToolCall("final_result", question), Text("Short answer")])

    async def scenario():
        async with serving(settings, root, model=model, clock=Clock()) as api:
            source = (await start(api, ALICE, "chat-question-session", mode="chat")).json()["run_id"]
            [lease] = await api.kernel.runtime.claim("question-context-worker", 1)
            await api.kernel.runtime.execute(lease)
            path = f"/api/runs/{source}/question-context"
            response = await api.client.get(path + "?session_id=forged-session&mode=work", headers=ALICE)
            assert response.status_code == 200, "the question needs an authenticated source-bound session read"
            context = response.json()
            assert context == {"run_id": source, "session_id": "chat-question-session", "mode": "chat",
                "output": question, "answerable": True, "continuation_run_id": None}
            assert (await api.client.get(path)).status_code == 401
            for foreign in (BOB, CAROL):
                assert (await api.client.get(path, headers=foreign)).status_code == 404
            assert (await api.client.get(path, headers=OPS)).status_code == 200
            reply = {"input": "Short", "request_key": "source-bound-chat-answer", "mode": context["mode"]}
            assert (await api.client.post(f"/api/sessions/{context['session_id']}/runs", headers=OPS, json=reply)).status_code == 404
            next_run = (await api.client.post(f"/api/sessions/{context['session_id']}/runs", headers=ALICE, json=reply)).json()["run_id"]
            assert (await api.client.get(path, headers=ALICE)).json()["answerable"] is False
            assert (await api.client.get(path, headers=ALICE)).json()["continuation_run_id"] is None
            [lease] = await api.kernel.runtime.claim("question-chat-answer-worker", 1)
            await api.kernel.runtime.execute(lease)
            async with api.host.engine.connect() as connection:
                modes = (await connection.execute(select(tables.runs.c.mode).where(
                    tables.runs.c.run_id.in_((source, next_run))))).scalars().all()
            assert modes == ["chat", "chat"]
            assert (await api.client.get(f"/api/runs/{next_run}/question-context", headers=ALICE)).status_code == 404
    on_the_host(root, scenario())
