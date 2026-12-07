"""04.86 / opt-in fixed HTTP probes owned by trusted host/catalog code.

No endpoint or declaration comes from a request/model. Current person authority
remains CredentialService's.
"""
import asyncio
import copy
from dataclasses import dataclass
import math

from agentogami.adapters.http.connector import (
    BasicAuth, DestinationContract, HeaderAuth, HttpConnector, KeyPairAuth, QueryAuth,
)
from agentogami.adapters.http.web import checked_url, create_web_client
from agentogami.contracts import GuardViolation, NotFound, OutcomeKind, Secret, SecretRef
from agentogami.hosts import credential_rows as rows
from agentogami.kernel.policy import scope_of


@dataclass(frozen=True)
class HttpCredentialProbe:
    # P82: a declaration whose `credential_versions` are not pinned once at start but read from the stored rows when it is USED
    # (a test, a shop call): `pin_current` returns the copy bound to those revisions, and every locked row check, every sealed
    # read and the success proof use that copy, so a change DURING the use is still refused. A class attribute, not a field,
    # so no probe's proof digest changes. Hermes reads the stored credential on each use (agent/credential_pool.py:_refresh_entry,
    # hermes-agent@0a374d16) and has no process-wide pin; ours also refuses a change that lands mid-operation.
    pins_current = False
    client_id: str
    tenant_id: str
    subject_id: str
    ref: SecretRef
    credential_versions: tuple
    destination: DestinationContract
    path: str
    timeout_s: float
    max_response_bytes: int
    success_status: int
    success_json: tuple

    def __post_init__(self):
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.client_id, self.tenant_id, self.subject_id)):
            raise ValueError("probe needs an exact owner scope")
        if not isinstance(self.ref, SecretRef) or not isinstance(self.destination, DestinationContract):
            raise ValueError("probe needs a fixed destination and credential ref")
        auth = self.destination.auth
        refs = ((auth.ref,) if isinstance(auth, (HeaderAuth, QueryAuth)) else
                (auth.username, auth.password) if isinstance(auth, BasicAuth) else
                (auth.key, auth.secret) if isinstance(auth, KeyPairAuth) else ())
        versions = tuple(tuple(pair) for pair in self.credential_versions)
        if (not refs or self.destination.credential is not None or self.destination.scheme != "https"
                or any(len(pair) != 2 for pair in versions)
                or len({ref.secret for ref in refs}) != len(versions)
                or any(not isinstance(ref, SecretRef) or type(version) is not int or version < 0
                       for ref, version in versions)
                or {ref for ref, _ in versions} != set(refs) or self.ref not in refs):
            raise ValueError("probe needs exact versions of every authenticated ref")
        if (not isinstance(self.path, str) or not self.path.startswith("/") or self.path.startswith("//")
                or "?" in self.path or "#" in self.path):
            raise ValueError("probe needs one fixed path without query or fragment")
        checked_url(f"{self.destination.scheme}://{self.destination.host}{self.path}")
        if (type(self.timeout_s) not in (int, float) or not math.isfinite(self.timeout_s) or self.timeout_s <= 0
                or type(self.max_response_bytes) is not int or self.max_response_bytes < 1):
            raise ValueError("probe needs explicit positive time and byte bounds")
        evidence = tuple(tuple(pair) for pair in self.success_json)
        if (type(self.success_status) is not int or not 200 <= self.success_status < 300 or not evidence
                or any(len(pair) != 2 for pair in evidence)
                or any(type(key) is not str or not key or type(value) not in (str, int, bool)
                       for key, value in evidence)
                or len({key for key, _ in evidence}) != len(evidence)):
            raise ValueError("probe needs explicit authenticated identity evidence")
        object.__setattr__(self, "credential_versions", versions)
        object.__setattr__(self, "success_json", evidence)

    @property
    def key(self):
        return self.client_id, self.tenant_id, self.subject_id, self.ref.secret

    @property
    def declared(self):
        """The registered declaration: this probe itself, or the one a per-use pin was made from."""
        return self.__dict__.get("_declared", self)

    def pinned(self, revisions):
        """A copy of this declaration bound to `revisions` ({ref: revision}; a ref with no row is revision 0, as at start)."""
        use = copy.copy(self)
        object.__setattr__(use, "credential_versions",
            tuple((ref, revisions.get(ref.secret, 0)) for ref, _ in self.credential_versions))
        object.__setattr__(use, "_declared", self.declared)
        return use

    def accepts(self, outcome):
        # A public GET 200 cannot prove authentication. The trusted endpoint
        # must also return the configured identity fields with exact types.
        return (outcome.kind == OutcomeKind.SUCCESS and outcome.status == self.success_status
                and type(outcome.body) is dict
                and all(type(outcome.body.get(key)) is type(expected) and outcome.body.get(key) == expected
                        for key, expected in self.success_json))


async def pin_current(uow, actor, probe):
    """P82: `probe` bound to the revision each of its refs holds NOW, read in `uow` (no lock: `locked_http_rows` locks and
    compares the same revisions before anything is released). A probe that pins at start is returned unchanged. The pin lives
    for ONE use, so a card entered after the app started is tested and read at its own revision, while an entry that lands
    between the pin and the check still ends that use as `credential_changed`."""
    if not probe.pins_current:
        return probe
    revisions = {}
    for ref, _ in probe.credential_versions:
        try:
            row = await rows.owned(uow, ref.secret, actor)
        except NotFound:
            row = None  # a foreign companion is an opaque failed binding in `locked_http_rows`
        revisions[ref.secret] = 0 if row is None else row["revision"]
    return probe.pinned(revisions)


async def locked_http_rows(service, uow, actor, probe):
    """The same policy-first/sorted-row check gates release and result acceptance."""
    if probe.pins_current and probe.declared is probe:
        raise GuardViolation("this probe reads its credential revisions per use; pin it first")
    await service._authorize(uow, actor)
    matches = (probe.key == (actor.client_id, actor.tenant_id, actor.subject_id, probe.ref.secret)
               and service._http_probes.get(probe.key) is probe.declared)
    current = {}
    for ref, version in sorted(probe.credential_versions, key=lambda pair: pair[0].secret):
        try:
            row = await rows.owned(uow, ref.secret, actor, lock=True)
        except NotFound:
            row = None  # foreign companion is an opaque failed binding, never released
        current[ref.secret] = row
        if (row is None or row["revision"] != version or row["kind"] != "http"
                or row["destination"] is not None):
            matches = False
        # Finish acquiring the same sorted group even on mismatch. Completion
        # needs the captured root lock without acquiring it out of order.
    await service._authorize(uow, actor)  # current identity after all row-lock waits
    return current, matches


async def _bounded_http(operation, timeout_s):
    
    # PostgresDriver._bounded, with changes: fixed HTTP metadata codes.
    # The monotonic deadline spans key lookup, custody waits, send and close.
    task = asyncio.create_task(operation())
    async def stop():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
        if not done:
            return {"ok": False, "error": "http_probe_timeout"}
        return task.result()
    finally:
        if not task.done():
            cleanup = asyncio.create_task(stop())
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError
        elif not task.cancelled():
            task.exception()  # retrieve a simultaneous failure, never log backend text


async def probe_http(service, actor, root_row, probe):
    async def perform():
        try:
            prepared = {}
            # Prepare through the existing resolver, with external key I/O
            # outside custody locks. Never nest single-ref release UOWs.
            for ref, version in sorted(probe.credential_versions, key=lambda pair: pair[0].secret):
                resolver = service._resolver(actor, ref.secret, revision=version)
                candidate = await resolver._prepare(ref)
                if not isinstance(candidate, tuple):
                    return {"ok": False, "error": "http_probe_failed"}
                prepared[ref.secret] = (resolver, candidate)
            async with service._kernel.host.units(scope_of(actor)) as uow:
                current, matches = await locked_http_rows(service, uow, actor, probe)
                if (not matches or root_row["ref"] != probe.ref.secret
                        or current[probe.ref.secret]["revision"] != root_row["revision"]
                        or current[probe.ref.secret]["destination"] != root_row["destination"]
                        or current[probe.ref.secret]["probe_generation"] != root_row["probe_generation"]):
                    return {"ok": False, "error": "http_probe_failed"}
                fields = ("client_id", "tenant_id", "ref", "owner_subject_id", "revision",
                          "key_id", "kind", "destination", "nonce", "ciphertext")
                for ref, (_, (observed, _)) in prepared.items():
                    if any(current[ref][name] != observed[name] for name in fields):
                        return {"ok": False, "error": "http_probe_failed"}
                # Final current authority and all version checks precede all
                # decryptions without an await. No mixed-version partial release.
                values = {}
                for ref, (resolver, (observed, key)) in prepared.items():
                    value = resolver._decrypt(observed, key)
                    if not isinstance(value, Secret):
                        return {"ok": False, "error": "http_probe_failed"}
                    values[ref] = value
                async def secret(requested):
                    return values[requested.secret]  # exact declared refs only; no ambient fallback
                factory = service._http_client_factory or create_web_client
                async with factory(max_response_bytes=probe.max_response_bytes) as client:
                    connector = HttpConnector(client, probe.destination, secret=secret, env="prod")
                    outcome = await connector.send("GET", probe.path, timeout_s=probe.timeout_s)
                    ok = probe.accepts(outcome)
                    # Body/error text (including numeric/escaped echoes) never
                    # crosses the host boundary, even after kit sanitization.
                    result = {"ok": ok, "error": None if ok else "http_probe_failed"}
                    del outcome
                return result
        except Exception:
            return {"ok": False, "error": "http_probe_failed"}
    return await _bounded_http(perform, probe.timeout_s)
