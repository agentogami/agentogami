"""How a host turns knowledge OCR on (AGENTOGAMI_OCR_URL) and which governed route re-embeds an OCR'd source. Offline."""
from __future__ import annotations

import importlib.util
import logging
import socket
import socketserver
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentogami.hosts.__main__ import _ocr_worker
from agentogami.hosts.knowledge_ocr import EmbeddingUnavailable, KnowledgeOcr, OcrClient, OcrPageRefused, OcrUnavailable, deploy_embedders, ocr_url
from agentogami.hosts.knowledge_wiring import ocr_configured
from agentogami.kernel.state.event_loop import run_async

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), ("  ", None),
    ("http://ocr:8090", "http://ocr:8090"), ("http://ocr:8090/", "http://ocr:8090"), ("https://ocr.internal", "https://ocr.internal"),
])
def test_the_ocr_address_is_a_plain_http_address_or_none(value, expected):
    environ = {} if value is None else {"AGENTOGAMI_OCR_URL": value}
    assert ocr_url(environ) == expected and ocr_configured(environ) is (expected is not None)


@pytest.mark.parametrize("value", ["ftp://ocr:21", "http://user:pw@ocr:8090", "http://ocr:8090/?x=1", "http://ocr:8090/#a",
                                   "ocr:8090", "http://"])
def test_any_other_address_is_refused_never_guessed(value):
    with pytest.raises(ValueError, match="AGENTOGAMI_OCR_URL"):
        ocr_url({"AGENTOGAMI_OCR_URL": value})
    assert ocr_configured({"AGENTOGAMI_OCR_URL": value}) is False


def kernel(knowledge=object()):
    host = SimpleNamespace(engine=None, artifacts=None, units=None, secrets=None, settings=SimpleNamespace(client_id="c1"))
    return SimpleNamespace(knowledge=knowledge, host=host, client=SimpleNamespace(spec=None, deploy=None))


def test_the_host_runs_the_worker_only_for_a_knowledge_spec_with_the_address_set(monkeypatch, caplog):
    monkeypatch.delenv("AGENTOGAMI_OCR_URL", raising=False)
    assert _ocr_worker(kernel()) is None, "unset: OCR is off, the jobs wait"
    monkeypatch.setenv("AGENTOGAMI_OCR_URL", "http://ocr:8090")
    assert _ocr_worker(kernel(knowledge=None)) is None, "a spec without knowledge ingest has no OCR"
    worker = _ocr_worker(kernel())
    assert isinstance(worker, KnowledgeOcr) and worker.client_id == "c1"
    run_async(worker.close())
    monkeypatch.setenv("AGENTOGAMI_OCR_URL", "http://user:secret@ocr:8090")
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts"):
        assert _ocr_worker(kernel()) is None
    assert "knowledge OCR is off" in caplog.text and "secret" not in caplog.text


class Secrets:
    async def resolve(self, ref):
        return SimpleNamespace(reveal=lambda: "sk-test-not-a-key")


def client(per_run=40_000_000, role="openai:text-embedding-3-small", supported=True):
    prices = SimpleNamespace(model_dump=lambda: {"currency": "USD", "input": 20_000, "output": 0, "cache_read": 0, "cache_write": 0})
    model = SimpleNamespace(prices=prices, embedding_dimensions_supported=supported, window=8192)
    providers = {
        "openai": SimpleNamespace(wire="openai", base_url="https://api.openai.test/v1", api_key="ref:openai", models={
            "text-embedding-3-small": model}, unbilled_errors_source=None),
        "router": SimpleNamespace(wire="openai", base_url="https://router.test/v1", api_key="ref:router", models={
            "baai/bge-m3": SimpleNamespace(prices=prices, embedding_dimensions_supported=False, window=8194)}, unbilled_errors_source="x"),
        "claude": SimpleNamespace(wire="anthropic", base_url="https://a.test", api_key="ref:a", models={"other": model},
                                  unbilled_errors_source=None),
    }
    spec = SimpleNamespace(models={"embedding": SimpleNamespace(model=role)},
                           budget=SimpleNamespace(per_run_micro=per_run, currency="USD", per_deployment_day_micro=None))
    deploy = SimpleNamespace(providers=providers, budget=SimpleNamespace(principal_day=None))
    return SimpleNamespace(spec=spec, deploy=deploy)


def test_the_re_embedding_takes_the_indexs_own_model_on_an_openai_route_under_the_steps_cap():
    async def go():
        make = deploy_embedders(units=None, client=client(), secrets=Secrets(), client_id="c1")
        routed = await make("t1", "text-embedding-3-small", 1536)
        assert routed.model_id == "text-embedding-3-small" and routed._asked == 1536
        assert routed.window == 8192, "the deploy file's window reaches the re-embedding's batching"
        await routed.close()
        fixed = await make("t1", "baai/bge-m3", 1024)   # The index pinned to another model than today's role
        assert fixed.model_id == "baai/bge-m3" and fixed._asked is None, "a route that selects no size is asked for none"
        assert fixed.window == 8194, "the index's own model's window, not today's role's"
        await fixed.close()
        with pytest.raises(EmbeddingUnavailable, match="no-embedding-route"):
            await make("t1", "unknown-model", 1536)
        with pytest.raises(EmbeddingUnavailable, match="no-embedding-route"):
            await make("t1", "other", 1536)   # only an OpenAI-compatible wire embeds
        uncapped = deploy_embedders(units=None, client=client(per_run=None), secrets=Secrets(), client_id="c1")
        with pytest.raises(EmbeddingUnavailable, match="no-budget-cap"):
            await uncapped("t1", "text-embedding-3-small", 1536)
    run_async(go())


@pytest.mark.parametrize("status, kind", [(500, OcrPageRefused), (504, OcrPageRefused), (422, OcrPageRefused), (413, OcrPageRefused),
                                          (503, OcrUnavailable), (502, OcrUnavailable)])
def test_a_page_the_service_could_not_do_is_refused_and_only_an_unreachable_or_busy_service_retries(status, kind):
    """Review I2."""
    async def go():
        ocr = OcrClient("http://ocr:8090", transport=httpx.MockTransport(lambda request: httpx.Response(status, json={"error": "x"})))
        try:
            with pytest.raises(kind):
                await ocr.read_page(b"%PDF", 1, "fas")
        finally:
            await ocr.close()
    run_async(go())


def server_module():
    spec = importlib.util.spec_from_file_location("ocr_server", ROOT / "deploy/ocr/server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_service_reads_only_plain_ascii_numbers():
    """Review M4: "²".isdigit() is True and int("²") raises, which was a 500 and a dropped connection."""
    number = server_module()._number
    assert number("12") == 12 and number("0") == 0 and number("²") is None and number("٣") is None and number("") is None and number("-1") is None


def test_the_service_answers_busy_before_it_reads_a_body_and_times_out_a_silent_client(tmp_path):
    """Review M4: the one-page lock comes before the body is read, so a second request's body never sits in memory; a socket timeout
    is set, so a stalled client cannot hold a thread."""
    module = server_module()
    assert module.Handler.timeout == 60.0

    class Busy:
        def acquire(self, timeout=None):
            return False

        def release(self):
            raise AssertionError("never taken")
    module._WORK = Busy()

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
    path = str(tmp_path / "s.sock")
    server = UnixServer(path, module.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        client.connect(path)
        client.sendall(b"POST /ocr?page=1&lang=fas HTTP/1.1\r\nHost: x\r\nContent-Length: 1000000\r\n\r\n")   # no body is ever sent
        answer = client.recv(4096).decode("ascii", "replace")
        assert answer.startswith("HTTP/1.0 503") and "busy" in answer + client.recv(4096).decode("ascii", "replace")
        client.close()
    finally:
        server.shutdown()
        server.server_close()


def test_the_container_takes_one_thread_and_a_small_cpu_share():
    """Review I1: under cgroup v2 `nice` orders only the container's own processes; the compose block's weight is what yields to the app."""
    docker_file = (ROOT / "deploy/ocr/Dockerfile").read_text(encoding="utf-8")
    assert "OMP_THREAD_LIMIT=1" in docker_file
    block = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for line in ("mem_limit: 512m", "cpus: 1.0", "cpu_shares: 128", 'OMP_THREAD_LIMIT: "1"'):
        assert line in block, line
    assert "chat keeps the CPU" not in block
