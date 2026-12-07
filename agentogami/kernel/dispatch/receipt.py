"""03.06 bounded receipt envelope, version 1 (design 7.3 steps 7-8).

03.12/16/19: destination comparisons use `destination`, never this envelope.
`model_result` is the normalized presentation fallback, stored redacted (a tool's result may carry a secret-shaped value;
the row is durable and replay presents it through the redacting step again). An entry in `omitted`
means those bytes are NOT durable; its hash is evidence, not a lookup result.
"""
from __future__ import annotations

import hashlib
import json

from agentogami.contracts import LimitReached, ToolOutcome
from agentogami.kernel.dispatch.ledger import result_json
from agentogami.kernel.dispatch.prepare import canonical_json
from agentogami.kernel.dispatch.redaction import redacted

MAX_RECEIPT_BYTES = 64 * 1024  # NET-NEW: bounded per-operation evidence, separate from post-COMMIT artifacts.


def bounded_receipt(outcome: ToolOutcome) -> dict:
    destination = None if outcome.receipt is None else outcome.model_dump(mode="json", include={"receipt"})["receipt"]
    raw = result_json(outcome.model_result)
    shown, reason = None, None
    if raw is None:
        reason = "not JSON serializable"
    else:
        try:
            shown = redacted(json.loads(raw))
        except (LimitReached, RecursionError):  # nested too deep to redact whole: the row keeps no part of it
            reason = "too deeply nested to redact"
    value = {"version": 1, "destination": destination, "model_result": shown, "omitted": {}}
    if reason is not None:
        value["omitted"]["model_result"] = {"reason": reason}
    for field in sorted(("model_result", "destination"),
                        key=lambda name: len(canonical_json(value[name]).encode("utf-8")), reverse=True):
        if len(canonical_json(value).encode("utf-8")) <= MAX_RECEIPT_BYTES:
            break
        data = canonical_json(value[field]).encode("utf-8")
        value["omitted"][field] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        value[field] = None
    return value


def receipt_parts(envelope: dict) -> tuple[object, object]:
    """Unwrap v1 for destination comparison and honest stored-result presentation.

    An omitted destination is not an authoritative lookup result. A final success
    stays final even when its raw output did not fit; this never requests a resend.
    """
    if envelope.get("version") != 1:
        raise ValueError("unsupported operation receipt version")
    omitted = envelope["omitted"]
    destination = None if "destination" in omitted else envelope["destination"]
    result = ("Operation completed; the full result was not retained." if "model_result" in omitted
              else envelope["model_result"])
    return destination, result
