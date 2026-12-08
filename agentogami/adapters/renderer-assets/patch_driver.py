"""04.85: preserve Chromium request interception across native redirects.

Ported from microsoft/playwright@v1.61.0
packages/playwright-core/src/server/chromium/crNetworkManager.ts:_onRequest,
as distributed in the hash-verified Playwright 1.61.0 wheel's coreBundle.js.
Apache-2.0 notices remain in the unchanged installed distribution.

Upstream deliberately bypasses user routing for redirected requests. Our fixed
worker requires RouteImpl for EVERY redirect so selection, methods, credentials,
budget and host-origin approval precede the native Chromium network send.
This patch changes only that branch; native redirect/TLS/base-URL behavior stays
in Chromium. It fails closed on any unexpected source bytes or duplicate match.
"""
import hashlib
from pathlib import Path
import playwright

path = Path(playwright.__file__).parent / "driver/package/lib/coreBundle.js"
source = path.read_bytes()
if hashlib.sha256(source).hexdigest() != "6be5c2ea035554e9b184b1dbc7aa5e7f1fb428dd1b5c202022858dcfae9bee27":
    raise ValueError("renderer driver differs from pinned official wheel")
old = b"if (redirectedFrom || !this._userRequestInterceptionEnabled && this._protocolRequestInterceptionEnabled) {"
new = b"if (!this._userRequestInterceptionEnabled && this._protocolRequestInterceptionEnabled) {"
if source.count(old) != 1:
    raise ValueError("renderer driver patch location is ambiguous")
patched = source.replace(old, new)
if hashlib.sha256(patched).hexdigest() != "7fbaee642f7af0a5a74a9499b74dc453d9c07b8a46e369adcee8c59618ca003e":
    raise ValueError("renderer driver patch differs")
path.write_bytes(patched)
