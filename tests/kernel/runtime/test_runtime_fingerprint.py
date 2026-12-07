"""T02.30: the request fingerprint (runtime-hosts.md section 4; I10): the digest a start's dedupe compares.
It needs no database, so it runs in the fast run too (`-m "not slow and not postgres"`)."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys

from agentogami.kernel.runtime import request_fingerprint


def test_request_fingerprint_is_stable_across_processes() -> None:
    """runtime-hosts.md section 4: the fingerprint is the sha256 of (session, input, supersede, mode), mode
    defaulting to `work`, over canonical JSON (sorted keys, no spaces, UTF-8). It is the same in every
    process, whatever its hash seed: a `hash()` would differ between processes and dedupe nothing after a
    restart."""
    canonical = '{"input":"héllo wörld","mode":"work","session_id":"s-1","supersede":false}'
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert request_fingerprint("s-1", "héllo wörld", False) == expected
    assert request_fingerprint("s-1", "héllo wörld", True) != expected
    chat = '{"input":"héllo wörld","mode":"chat","session_id":"s-1","supersede":false}'
    assert request_fingerprint("s-1", "héllo wörld", False, "chat") == hashlib.sha256(chat.encode("utf-8")).hexdigest()

    program = "from agentogami.kernel.runtime import request_fingerprint; print(request_fingerprint('s-1', 'h\\u00e9llo w\\u00f6rld', False))"
    for seed in ("1", "2"):
        done = subprocess.run(
            [sys.executable, "-c", program], env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True, text=True, timeout=120, check=True,
        )
        assert done.stdout.strip() == expected, seed
