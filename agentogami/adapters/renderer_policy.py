"""04.85 / connections-knowledge 4-6 / I14: private host-supplied resource scope.

Only a trusted authenticated host constructs this policy. D192 permits bounded
public rendering resources; each new exact endpoint still needs its host ACK.
The unchanged 04.52 broker owns DNS and connect-time address validation; a URL
check is never an SSRF proof. Explicit resource manifests remain useful for tests.
"""
from dataclasses import dataclass
import asyncio
import math
import time
from urllib.parse import urlsplit, urlunsplit

from agentogami.adapters.egress_broker import authority


class RenderOutcomeUnknown(RuntimeError):
    """A launched browser's effects/results are unacknowledged; never auto-replay."""


class RenderCancelledUnknown(asyncio.CancelledError):
    """Cancellation stays cancellation while the ingest result retains uncertainty."""


def canonical_resource(url):
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url:
        raise ValueError("invalid renderer URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("renderer requires credential-free HTTP(S)")
    host = parsed.hostname.lower().rstrip(".")
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    host = "[" + host + "]" if ":" in host else host
    authority(f"{host}:{port}")
    default = (parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)
    return urlunsplit((parsed.scheme, host if default else f"{host}:{port}", parsed.path or "/", parsed.query, ""))


def endpoint(url):
    parsed = urlsplit(canonical_resource(url))
    host = parsed.hostname
    host = "[" + host + "]" if ":" in host else host
    return f"{host}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"


@dataclass(frozen=True)
class RenderPolicy:
    documents: tuple[str, ...]
    resources: tuple[str, ...]
    expires_at: float
    public_resources: bool = False

    def __post_init__(self):
        if type(self.public_resources) is not bool:
            raise ValueError("invalid renderer resource authority")
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at):
            raise ValueError("invalid renderer expiry")
        for field in ("documents", "resources"):
            urls = tuple(sorted(set(canonical_resource(url) for url in getattr(self, field))))
            object.__setattr__(self, field, urls)
        if not self.documents or len(self.documents) > 200 or len(self.resources) > 256:
            raise ValueError("renderer manifest exceeds bounded selection")

    @property
    def endpoints(self):
        return tuple(sorted(set(endpoint(url) for url in self.documents + self.resources)))

    def authorize(self, url, *, document):
        if time.time() >= self.expires_at:
            raise ValueError("renderer policy expired")
        target = canonical_resource(url)
        allowed = self.documents if document else self.documents + self.resources
        if target not in allowed and (document or not self.public_resources):
            raise ValueError("renderer URL is outside trusted selection")
        return target
