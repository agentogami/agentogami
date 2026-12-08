"""The real OCR image (deploy/ocr/Dockerfile), built and run with no network at all (`--network none`, reached through a Unix
socket in a mounted folder), read-only, as its non-root user, with production's limits (1 CPU, 512 MB, CPU weight 128), through the app's own client
and gate (`hosts/knowledge_ocr.OcrClient`, `capabilities/knowledge/ocr_gate`).

- The image holds the measured build (Tesseract 5.3.4) and the pinned models; the Persian word list the gate ships
  (`agentogami/data/fas-words.txt`) is exactly the one unpacked from that `fas.traineddata`.
- A hostile request is refused with a fixed word: not a PDF, no such page, a language it does not offer, a body over the limit.
- One real page of the owner's Paper_39 (its text layer is broken), passed by path in AGENTOGAMI_OCR_TEST_PDF and never committed:
  the gate chooses it, OCR's text scores at least 0.85 on the Persian word list, keeps at least one ZWNJ, and is kept.

Run with Docker access: AGENTOGAMI_REQUIRE_DOCKER=1 AGENTOGAMI_OCR_TEST_PDF=~/Downloads/Paper_39.pdf. No live model, no published port.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from agentogami.capabilities.knowledge.ocr_gate import _FA_WORDS, clean_ocr_text, fa_quality, gate_pages, keep_ocr
from agentogami.hosts.knowledge_ocr import OcrClient, OcrPageRefused
from agentogami.kernel.dispatch.attachment_conversion import knowledge_pages
from agentogami.kernel.state.event_loop import run_async

pytestmark = [pytest.mark.docker, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "agentogami-ocr:pytest"
MODELS = {"fas": "99e420969b5ddd2cb135b416316a7ed417c59c4faf9e0d28941348f6448114df",
          "eng": "8280aed0782fe27257a68ea10fe7ef324ca0f8d85bd2fd145d1c2b560bcb66ba"}


def docker(*args, timeout=900):
    done = subprocess.run(["docker", *args], capture_output=True, timeout=timeout)
    if done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:2])} failed: {done.stderr[-600:]!r}")
    return done.stdout


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    if subprocess.run(["docker", "version"], capture_output=True).returncode != 0:
        pytest.skip("Docker is not reachable from this session")
    docker("build", "-q", "-f", str(ROOT / "deploy/ocr/Dockerfile"), "-t", IMAGE, str(ROOT / "deploy/ocr"))
    folder = tmp_path_factory.mktemp("ocr-socket")
    folder.chmod(0o777)
    name = f"agentogami-ocr-test-{uuid4().hex[:8]}"
    docker("run", "-d", "--rm", "--name", name, "--network", "none", "--read-only", "--tmpfs", "/tmp", "--cpus", "1",
           "--memory", "512m", "--cpu-shares", "128", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
           "-e", "OCR_SOCKET=/run/ocr/ocr.sock", "-v", f"{folder}:/run/ocr", IMAGE)
    socket = folder / "ocr.sock"
    try:
        for _ in range(100):
            if socket.exists():
                break
            time.sleep(0.1)
        yield name, socket
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def client(socket):
    return OcrClient("http://ocr", transport=httpx.AsyncHTTPTransport(uds=str(socket)))


def test_the_image_holds_the_measured_build_and_models_and_has_no_network(service):
    name, socket = service

    async def health():
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(socket)), base_url="http://ocr") as http:
            return (await http.get("/healthz")).json()
    assert run_async(health()) == {"ok": True, "tesseract": "5.3.4", "models": MODELS}
    shown = docker("inspect", "-f", "{{.HostConfig.NetworkMode}} {{.Config.User}} {{.HostConfig.ReadonlyRootfs}}", name).decode()
    assert shown.split() == ["none", "10001:10001", "true"]


def test_the_shipped_persian_word_list_is_the_one_inside_fas_traineddata(service):
    listed = docker("run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp", "--entrypoint", "sh", IMAGE, "-c",
                    "cd /tmp && combine_tessdata -u /usr/share/tessdata_best/fas.traineddata fas. >/dev/null 2>&1 && "
                    "dawg2wordlist fas.lstm-unicharset fas.lstm-word-dawg /tmp/words.txt >/dev/null 2>&1 && cat /tmp/words.txt")
    assert listed == _FA_WORDS.read_bytes()


def test_a_hostile_request_is_refused_with_a_fixed_word(service):
    _, socket = service

    async def go():
        ocr = client(socket)
        try:
            for body, page, lang, word in ((b"%PDF-1.7 not really", 1, "fas", "ocr-refused-422"),
                                           (b"not a pdf at all", 1, "fas", "ocr-refused-422"),
                                           (b"%PDF", 1, "ara", "ocr-refused-400"),
                                           (b"%PDF", "\u00b2", "fas", "ocr-refused-400"),
                                           (b"x" * (25 * 1024 * 1024 + 1), 1, "fas", "ocr-refused-413")):
                with pytest.raises(OcrPageRefused, match=word):
                    await ocr.read_page(body, page, lang)
        finally:
            await ocr.close()
    run_async(go())


if os.environ.get("AGENTOGAMI_OCR_TEST_PDF") and Path(os.environ["AGENTOGAMI_OCR_TEST_PDF"]).expanduser().is_file():
    def test_a_broken_paper_39_page_is_gated_read_and_kept_with_its_zwnj(service):
        pdf = os.environ.get("AGENTOGAMI_OCR_TEST_PDF")
        if not pdf or not Path(pdf).expanduser().is_file():
            pytest.skip("AGENTOGAMI_OCR_TEST_PDF names no file (the owner's Paper_39.pdf; never committed)")
        raw = Path(pdf).expanduser().read_bytes()
        _, socket = service

        async def go():
            found = await knowledge_pages(raw, "Paper_39.pdf")
            layers = [page.replace("\0", " ") for page in found.pages]
            gated = {item.page: item for item in gate_pages(layers)}
            assert 17 in gated, "page 17's broken text layer is chosen"
            ocr = client(socket)
            try:
                text = clean_ocr_text(await ocr.read_page(raw, 17, gated[17].lang))
            finally:
                await ocr.close()
            return layers[16], text
        layer, text = run_async(go())
        quality, words = fa_quality(text)
        assert quality >= 0.85 and words >= 100, (quality, words)
        assert "‌" in text, "at least one ZWNJ kept"
        assert keep_ocr(layer, text) and fa_quality(layer)[0] < 0.6
