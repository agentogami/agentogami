"""03.06 bounded receipt and honest replay fallback; no artifact write before COMMIT."""
from agentogami.contracts import ToolOutcome
from agentogami.kernel.dispatch import receipt
from agentogami.kernel.dispatch.prepare import canonical_json
import pytest


@pytest.mark.parametrize("destination,result", [({"id": "one"}, {"answer": 1}),
    ({"id": "one"}, "界" * 70_000), ({"opaque": "界" * 70_000}, "done")], ids=["normal", "large-result", "large-receipt"])
def test_durable_receipt_byte_bound_and_explicit_omission(destination, result):
    envelope = receipt.bounded_receipt(ToolOutcome.success(receipt=destination, model_result=result))
    assert len(canonical_json(envelope).encode("utf-8")) <= receipt.MAX_RECEIPT_BYTES
    assert envelope["version"] == 1
    unwrap = getattr(receipt, "receipt_parts", None)
    assert callable(unwrap), "replay and lookup require one explicit envelope-unwrapping seam"
    stored_destination, stored_result = unwrap(envelope)
    if result == "done":
        assert stored_result == "done", "oversized destination evidence must not discard a small normalized result"
    if "destination" not in envelope["omitted"]:
        assert stored_destination == destination
    else:
        assert stored_destination is None
        assert set(envelope["omitted"]["destination"]) == {"sha256", "bytes"}
    if "model_result" not in envelope["omitted"]:
        assert stored_result == result
    else:
        assert stored_result == "Operation completed; the full result was not retained."
        assert envelope["omitted"]["model_result"]["bytes"] > 0


@pytest.mark.parametrize("result", [
    "found sk-ant-" + "r8T2" * 8,
    {"rows": [{"token": "sk-ant-" + "r8T2" * 8}]},
    ["a", ("b", "sk-ant-" + "r8T2" * 8)],
], ids=["text", "dict", "nested"])
def test_the_stored_receipt_holds_the_redacted_result_not_the_raw_one(result):
    """05.73 review: a write tool's model_result was stored raw in the durable operation envelope before presentation redacted
    the copy the model reads. The row holds the redacted result; the destination evidence (compared byte for byte) is untouched."""
    secret = "sk-ant-" + "r8T2" * 8
    envelope = receipt.bounded_receipt(ToolOutcome.success(receipt={"id": "one"}, model_result=result))
    stored = canonical_json(envelope)
    assert secret not in stored and "[REDACTED]" in stored
    assert envelope["destination"] == {"id": "one"}
    assert receipt.receipt_parts(envelope)[1] == envelope["model_result"]


@pytest.mark.parametrize("result", [
    "found sk-ant-" + "r8T2" * 3 + "\u200b" + "r8T2" * 5,
    {"rows": [{"token": "sk-ant-" + "r8T2" * 3 + "\u202e" + "r8T2" * 5}]},
    # the split falls after the pattern's minimum length: the tail used to survive "[REDACTED]<ZWSP>"
    "found " + ("sk-ant-api03-" + "r8T2" * 10)[:30] + "\u200b" + ("sk-ant-api03-" + "r8T2" * 10)[30:],
    {"rows": [{"token": ("sk-ant-api03-" + "r8T2" * 10)[:30] + "\u200b" + ("sk-ant-api03-" + "r8T2" * 10)[30:]}]},
], ids=["text", "nested", "text-late-split", "nested-late-split"])
def test_the_stored_receipt_redacts_a_secret_split_by_an_invisible_character(result):
    """05.74 review: the durable row shares the presentation walker, so a key split by a zero-width or bidi character is not
    stored whole either."""
    envelope = receipt.bounded_receipt(ToolOutcome.success(receipt={"id": "one"}, model_result=result))
    stored = canonical_json(envelope)
    assert "r8T2r8T2r8T2" not in stored.replace("\u200b", "").replace("\u202e", "") and "[REDACTED]" in stored


def test_a_result_too_deep_to_redact_is_omitted_from_the_receipt_not_stored_raw():
    deep = "sk-ant-" + "r8T2" * 8
    for _ in range(230):  # inside the JSON writer's own depth limit, past the redaction walk's
        deep = [deep]
    envelope = receipt.bounded_receipt(ToolOutcome.success(receipt={"id": "one"}, model_result=deep))
    assert envelope["model_result"] is None and envelope["omitted"]["model_result"]["reason"] == "too deeply nested to redact"
    assert "r8T2" not in canonical_json(envelope)
    assert receipt.receipt_parts(envelope)[1] == "Operation completed; the full result was not retained."
