"""A key the person pastes into their own Studio chat moves into their vault before the message is admitted.

`vault_pasted_keys` runs in the host route that takes the person's message (the design chat, the Try-it chat of their own agent,
a fresh continuation, Home), before anything is stored or sent to a model. Each key `find_pasted_keys` finds is sealed as the
person's pending key (`CredentialService.store_pasted`, kind `pasted`) and replaced in the message by a reference,
`[key stored: <kind>, ref pasted_<16 hex>]`, so the stored message, the events, the model request, the transcript and the exports
carry only that. The brain may name the reference; no tool or resolver releases a pending key, and only the person's own click
on the card Studio draws for the reference uses it for a connection or deletes it (`/api/credentials/<ref>/use`, `DELETE`).

The reference is derived from the person and the message's request key, never from the value, so a replay of the same message is
the same text (the run's fingerprint matches) and finds its key already stored. A key that cannot be stored (no credential
authority on this host, or for this person) is dropped with a note (`DROPPED`), as the kernel's own admission does for every
other route (a visitor's key is not the client's credential and is never vaulted)."""

from __future__ import annotations

import hashlib
import logging
from uuid import uuid4

from agentogami.contracts import GuardViolation, NotFound, SecretUnavailable
from agentogami.kernel.events.pasted_keys import DROPPED, mask_pasted_keys
from agentogami.kernel.events.redact import register_secret_value

_log = logging.getLogger(__name__)


def stored_reference(label: str, ref: str) -> str:
    """The words that stand where the key was. Studio's card matches this form (`ui/src/components/PastedKeyCard.tsx`)."""
    return f"[key stored: {label}, ref {ref}]"


def pasted_ref(principal, request_key: str, n: int) -> str:
    seed = "\x00".join((principal.client_id, principal.tenant_id, principal.subject_id, request_key, str(n)))
    return "pasted_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


async def vault_pasted_keys(credentials, principal, text: str, request_key: str) -> str:
    """`text` with each pasted key moved into `principal`'s vault and a reference in its place (the module docstring)."""
    found = []
    marker = uuid4().hex

    def hold(item, n):
        found.append((n, item))
        return f"\x00{marker}:{n}\x00"

    held = mask_pasted_keys(text, hold)
    if not found:
        return text
    words = {}
    for n, item in found:
        register_secret_value(item.value)   # belt and braces: should the value reach a stream or an event, it is redacted
        ref = pasted_ref(principal, request_key, n)
        try:
            if credentials is None:
                raise NotFound("no credential service")
            await credentials.store_pasted(principal, ref, item.value)
            words[n] = stored_reference(item.label, ref)
        except (NotFound, GuardViolation, SecretUnavailable) as refused:
            _log.info("a pasted key was dropped, not stored: %s", type(refused).__name__)
            words[n] = DROPPED
    for n, said in words.items():
        held = held.replace(f"\x00{marker}:{n}\x00", said)
    return held
