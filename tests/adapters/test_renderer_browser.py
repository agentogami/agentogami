"""04.85 actual Chromium target/redirect/TLS guards, synthetic transport only."""
import hashlib
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("case", ["script", "subresource", "redirect", "allowed-redirect", "frame-redirect",
    "resource-redirect", "resource-redirect-allowed", "iframe", "popup", "fetch", "worker", "websocket", "wss",
    "write", "cookie", "cookie-redirect", "authorization", "proxy-loopback", "result-limit", "request-limit",
    "https", "https-untrusted", "https-serviceworker"])
def test_renderer_real_browser_prevents_unselected_requests_and_preserves_native_http_tls(case):
    image = os.environ["AGENTOGAMI_TEST_RENDERER_IMAGE"]
    fixtures = Path(__file__).with_name("renderer_fixtures").resolve()
    args = ["docker", "run", "--rm", "--name", "agentogami-renderer-browser-"+uuid4().hex,
        "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "65534:65534", "--ipc", "none", "--memory", "1073741824", "--memory-swap", "1073741824", "--pids-limit", "128",
        "--tmpfs", "/scratch:rw,nosuid,nodev,size=134217728,mode=1777", "--env", "PYTHONPATH=/app",
        "--mount", f"type=bind,src={fixtures},dst=/fixtures,readonly"]
    if case.startswith("https") and case != "https-untrusted":
        tool = Path(os.environ["AGENTOGAMI_TEST_RENDERER_NSS_DEB"]).resolve(strict=True)
        assert hashlib.sha256(tool.read_bytes()).hexdigest() == "e5b42390b02c21851bc04e9557ec48539a913f9b09637220c4b1db0d1386b3fb"
        args += ["--mount", f"type=bind,src={tool},dst=/test-tools/libnss3-tools_3.98-1ubuntu0.2_amd64.deb,readonly",
            "--tmpfs", "/test-nss:rw,nosuid,nodev,exec,size=8388608,mode=1777"]
    args += ["--entrypoint", "python3", image, "-B", "/fixtures/browser.py", case]
    result = subprocess.run(args, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout+result.stderr
