"""agentogami's OCR service (~/agentogami-temp/ocr-eval/REPORT.md sections 5 and 7): one PDF page in, its text out.

Runs in its own small container (deploy/ocr/Dockerfile: Ubuntu 24.04's Tesseract 5.3.4 with the `tessdata_best` fas and eng
models, pinned by sha256), so the page images of an untrusted upload are parsed and drawn here, never in the app process.

    POST /ocr?page=<1-based page>&lang=<fas|fas+eng|eng+fas>   body: the PDF's bytes (application/pdf)
        200 {"page": n, "lang": "...", "text": "...", "seconds": s}
        400 a malformed request, 413 a body over MAX_BODY_BYTES, 422 the page cannot be drawn (not a PDF, encrypted, no such
        page), 503 busy (another page is being read), 504 the page took longer than OCR_PAGE_TIMEOUT_S, 500 Tesseract failed
    GET /healthz -> {"ok": true, "tesseract": "5.3.4", "models": {"fas": sha256, "eng": sha256}}

TCP on OCR_PORT (8090), or a Unix socket at OCR_SOCKET when that is set (a container with no network at all).

One page at a time (a semaphore, taken before the body is read; the app's worker sends one page at a time too). The page is drawn in a CHILD process
(`server.py render ...`, pypdfium2 at 300 dpi grayscale, written as a PGM file) and read by a second child (`tesseract`), both
under `nice` and one time budget per page, so a hostile PDF that hangs or crashes PDFium costs one page, not the server.
Standard library only, besides pypdfium2. Errors carry a fixed word, never document text or a parser message.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("OCR_PORT", "8090"))
TESSDATA = os.environ.get("OCR_TESSDATA", "/usr/share/tessdata_best")
# NET-NEW (REFERENCE-PARAMETERS "Knowledge OCR"): the app's MAX_INPUT_BYTES (25 MiB) plus room for nothing else.
MAX_BODY_BYTES = 25 * 1024 * 1024
# NET-NEW: the report measured 2-4 s a page at 4 threads and estimated 3-8 s in production; an A3 page took 17 s. 120 s is
# fifteen times the production estimate, so only a pathological page reaches it.
PAGE_TIMEOUT_S = float(os.environ.get("OCR_PAGE_TIMEOUT_S", "120"))
DPI = 300                    # OBSERVED (REPORT.md section 2: every page was measured at 300 dpi grayscale)
# NET-NEW: an A3 page at 300 dpi is 17.4 million pixels; a larger page is drawn smaller to stay at 36 million (36 MB grey), so a
# poster-sized page cannot exhaust the container's 1 GB.
MAX_PIXELS = 36_000_000
LANGUAGES = ("fas", "fas+eng", "eng+fas")
MAX_PAGE = 1000              # the app's MAX_PDF_PAGES
SOCKET_TIMEOUT_S = 60.0      # NET-NEW: the longest a connection may stay silent while its request or body is read
_WORK = threading.Semaphore(1)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _health():
    version = subprocess.run(["tesseract", "--version"], capture_output=True, text=True, timeout=30)
    first = (version.stdout or version.stderr).splitlines()[0].split()
    return {"ok": True, "tesseract": first[1] if len(first) > 1 else "unknown",
            "models": {name: _sha256(os.path.join(TESSDATA, f"{name}.traineddata")) for name in ("fas", "eng")}}


def render(pdf_path, page, out_path):
    """The child: draw one page as an 8-bit grey PGM at DPI (smaller when it would pass MAX_PIXELS). Exit 3 for an unreadable
    PDF or page, never a traceback with document details."""
    import pypdfium2 as pdfium
    try:
        document = pdfium.PdfDocument(pdf_path)
        if not 1 <= page <= len(document):
            return 3
        sheet = document[page - 1]
        width, height = sheet.get_size()
        scale = DPI / 72
        if width * height * scale * scale > MAX_PIXELS:
            scale = math.sqrt(MAX_PIXELS / (width * height))
        bitmap = sheet.render(scale=scale, grayscale=True)
        if bitmap.n_channels != 1:
            return 3
        rows, stride, wide = bitmap.height, bitmap.stride, bitmap.width
        data = memoryview(bitmap.buffer).cast("B")
        with open(out_path, "wb") as handle:
            handle.write(f"P5\n{wide} {rows}\n255\n".encode("ascii"))
            if stride == wide:
                handle.write(data[:rows * wide])
            else:
                for row in range(rows):
                    handle.write(data[row * stride: row * stride + wide])
        return 0
    except Exception:
        return 3


class OcrRefused(Exception):
    def __init__(self, status, word):
        super().__init__(word)
        self.status, self.word = status, word


def _run(command, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise OcrRefused(504, "page-timeout")
    try:
        return subprocess.run(["nice", "-n", "19", *command], capture_output=True, timeout=left)
    except subprocess.TimeoutExpired:
        raise OcrRefused(504, "page-timeout") from None


def ocr_page(body, page, lang):
    deadline = time.monotonic() + PAGE_TIMEOUT_S
    with tempfile.TemporaryDirectory(prefix="ocr-") as work:
        pdf, image = os.path.join(work, "in.pdf"), os.path.join(work, "page.pgm")
        with open(pdf, "wb") as handle:
            handle.write(body)
        drawn = _run([sys.executable, os.path.abspath(__file__), "render", pdf, str(page), image], deadline)
        if drawn.returncode != 0 or not os.path.exists(image):
            raise OcrRefused(422, "page-unreadable")
        read = _run(["tesseract", image, "stdout", "-l", lang, "--psm", "3", "--tessdata-dir", TESSDATA], deadline)
        if read.returncode != 0:
            raise OcrRefused(500, "tesseract-failed")
        return read.stdout.decode("utf-8", "replace")


def _number(value):
    """A plain ASCII decimal ("²".isdigit() is True, and int("²") raises), else None."""
    return int(value) if value.isascii() and value.isdigit() else None


class Handler(BaseHTTPRequestHandler):
    server_version = "agentogami-ocr"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_S   # review M4: a client that stops sending (or never sends its body) frees its thread

    def log_message(self, format, *args):   # the request line only: no query values, no body
        sys.stderr.write(f"{self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlsplit(self.path).path != "/healthz":
            return self._send(404, {"error": "not-found"})
        return self._send(200, HEALTH)

    def do_POST(self):
        target = urlsplit(self.path)
        if target.path != "/ocr":
            return self._send(404, {"error": "not-found"})
        query = parse_qs(target.query)
        page, lang = _number((query.get("page") or [""])[0]), (query.get("lang") or [""])[0]
        size = _number(self.headers.get("Content-Length", ""))
        if page is None or not 1 <= page <= MAX_PAGE or lang not in LANGUAGES or size is None:
            self.close_connection = True
            return self._send(400, {"error": "bad-request"})
        if size > MAX_BODY_BYTES:
            self.close_connection = True   # the body is never read
            return self._send(413, {"error": "too-large"})
        # review M4: the one-page lock BEFORE the body is read, so at most one body of MAX_BODY_BYTES is in memory at a time
        if not _WORK.acquire(timeout=5):
            self.close_connection = True
            return self._send(503, {"error": "busy"})
        started = time.monotonic()
        try:
            try:
                body = self.rfile.read(size)
            except OSError:
                self.close_connection = True
                return self._send(400, {"error": "bad-request"})
            if len(body) != size:
                self.close_connection = True
                return self._send(400, {"error": "bad-request"})
            text = ocr_page(body, page, lang)
        except OcrRefused as refused:
            return self._send(refused.status, {"error": refused.word})
        except Exception:
            return self._send(500, {"error": "ocr-failed"})
        finally:
            _WORK.release()
        return self._send(200, {"page": page, "lang": lang, "text": text, "seconds": round(time.monotonic() - started, 3)})


def health_check():
    """The container's HEALTHCHECK: 0 when /healthz answers 200, on the Unix socket when OCR_SOCKET is set, else the TCP port."""
    import http.client
    import socket
    try:
        path = os.environ.get("OCR_SOCKET")
        connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
        if path:
            unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            unix.settimeout(5)
            unix.connect(path)
            connection.sock = unix
        connection.request("GET", "/healthz")
        return 0 if connection.getresponse().status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "render":
        sys.exit(render(sys.argv[2], int(sys.argv[3]), sys.argv[4]))
    if len(sys.argv) == 2 and sys.argv[1] == "health":
        sys.exit(health_check())
    HEALTH = _health()
    sys.stderr.write(f"agentogami-ocr on :{PORT}, tesseract {HEALTH['tesseract']}, {os.environ.get('OMP_THREAD_LIMIT', '?')} thread(s)\n")
    socket_path = os.environ.get("OCR_SOCKET")
    if socket_path:
        # A test or a gate on one machine runs the container with no network at all (`--network none`) and reaches it through
        # this Unix socket in a mounted folder; production uses the TCP port on an internal network.
        class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        server = UnixServer(socket_path, Handler)
        os.chmod(socket_path, 0o666)
        server.serve_forever()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
