"""Issue #80, (review I1): a document's AI summary travels with an exported agent and loads again.

Only a FINISHED summary (`done`) and only its text goes into the manifest (never the model, the attempt or the usage); the text is model-written,
so it is scanned for secret-shaped literals like every other string of the export; a loaded export writes it as a finished summary of that content
hash, a malformed one refuses the load before a text is embedded, and an export without it clears it (like the anatomy).
"""
import json

import httpx
import pytest
from sqlalchemy import select, update

from test_client_export_knowledge import host_of
from test_knowledge_load import Route, environment, exported, project
from test_api import api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_quality_knowledge_sources import PAGE, SID, TEXT, attributed_run, db, fresh_index, ingest, vector  # noqa: F401

from agentogami.capabilities.knowledge.store import KnowledgeStore, sources
from agentogami.hosts.client_export_knowledge import read_owned_index, render_index
from agentogami.hosts.knowledge_load import KnowledgeLoadError, load_knowledge, read_export

SUMMARY = "A leaflet about returns: what may be returned, when, and how a refund is paid."


def record(state="done", text=SUMMARY, **more):
    return {"state": state, "sha": "x", "tries": 1, "model": "anthropic:claude-sonnet-4-6", "attempt_id": "att-1",
            "input_tokens": 9000, "output_tokens": 300, **({"text": text} if text is not None else {}), **more}


async def set_summary(engine, value):
    async with engine.begin() as conn:
        await conn.execute(update(sources).values(summary=value))


@pytest.mark.postgres
def test_a_finished_summary_exports_its_text_only_and_an_unfinished_or_failed_one_exports_nothing(db):
    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        plain = json.loads(render_index(await read_owned_index(host_of(engine), run.principal, wid, index))[f"knowledge/{index}/manifest.json"])
        assert "summary" not in plain["sources"][0], "a source with no summary exports exactly what it always did"
        for state, expected in (("done", SUMMARY), ("failed", None), ("attempted", None)):
            await set_summary(engine, record(state, text=SUMMARY if state == "done" else None))
            files = render_index(await read_owned_index(host_of(engine), run.principal, wid, index))
            source = json.loads(files[f"knowledge/{index}/manifest.json"])["sources"][0]
            assert source.get("summary") == expected, state
            if expected:
                assert set(source) == {"source_id", "kind", "source", "content_sha256", "chunks", "summary"}
                assert "att-1" not in json.dumps(files) and "sonnet" not in json.dumps(files) and "9000" not in files[f"knowledge/{index}/manifest.json"]
    db.run(scenario)


@pytest.mark.postgres
def test_a_secret_shaped_string_in_the_summary_is_hidden_and_the_summary_still_exports(db):
    """It used to refuse the export; a key-shaped literal in a summary is now hidden in place (test_knowledge_export_hides_keys.py)."""
    key = "sk-ant-" + "Q" * 40

    async def scenario(engine):
        store, index = KnowledgeStore(engine), fresh_index()
        wid, run = await attributed_run(engine)
        await ingest(store, run, index=index)
        await set_summary(engine, record(text=f"A leaflet. The key is {key}."))
        files = render_index(await read_owned_index(host_of(engine), run.principal, wid, index))
        assert all(key not in text for text in files.values())
        source = json.loads(files[f"knowledge/{index}/manifest.json"])["sources"][0]
        assert source["summary"].startswith("A leaflet. The key is «redacted»") and source["summary"].endswith(".")
        assert source["hidden_spans"] == 1
    db.run(scenario)


def with_summary(value, *, source="src2"):
    files = exported()
    manifest = json.loads(files["knowledge/site/manifest.json"])
    next(item for item in manifest["sources"] if item["source_id"] == source)["summary"] = value
    return {**files, "knowledge/site/manifest.json": json.dumps(manifest)}


@pytest.mark.postgres
def test_a_loaded_export_writes_the_summary_as_finished_and_an_export_without_it_clears_it(api_db, tmp_path):
    from agentogami.testing.db import run_async
    root = project(tmp_path / "p", files=with_summary(SUMMARY))
    settings, environ = environment(api_db, tmp_path, root)
    assert load_knowledge(env="dev", environ=environ, http_client=httpx.AsyncClient(transport=Route()))[0]["embedded"] == 3

    async def rows():
        from agentogami.hosts.bootstrap import bootstrap
        from agentogami.adapters.secrets import EnvSecretResolver
        async with bootstrap(settings, secrets=EnvSecretResolver({})) as host:
            async with host.engine.connect() as connection:
                return [tuple(r) for r in (await connection.execute(select(sources.c.source_id, sources.c.content_sha256, sources.c.summary).where(
                    sources.c.client_id == settings.client_id, sources.c.tenant_id == settings.client_id).order_by(sources.c.source_id))).all()]
    (first, second) = run_async(rows())
    assert first[2] is None and second[2] == {"state": "done", "text": SUMMARY, "sha": second[1], "tries": 1, "model": "export"}
    for relative, text in exported().items():
        (root / relative).write_text(text, encoding="utf-8")
    load_knowledge(env="dev", environ=environ, http_client=httpx.AsyncClient(transport=Route()))
    assert [row[2] for row in run_async(rows())] == [None, None], "an export without a summary clears it, as it clears an anatomy"


@pytest.mark.parametrize("bad", ["", "   ", 7, ["x"], {"text": "x"}, "x" * 6_001, "a summary\u0000with a NUL", "\u0000"])
def test_a_malformed_summary_is_refused_before_anything_is_sent(tmp_path, bad):
    with pytest.raises(KnowledgeLoadError, match="summary"):
        read_export(project(tmp_path, files=with_summary(bad)))


def test_a_summary_passes_through_read_export(tmp_path):
    found = read_export(project(tmp_path, files=with_summary(SUMMARY)))
    sources_read = found[0]["sources"]
    assert [s.get("summary") for s in sources_read] == [None, SUMMARY]
