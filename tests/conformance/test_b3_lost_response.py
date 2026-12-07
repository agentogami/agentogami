"""B3: registered writes lose the destination's reply, then recover (03.14, I7)."""
from agentogami.testing.lost_response import check_b3_lost_response


def test_b3_lost_response_per_class(pg_schema) -> None:
    proofs = check_b3_lost_response(pg_schema)
    assert {(proof.mode, proof.cancelled): (proof.status, proof.calls) for proof in proofs} == {
        ("WRITE_IDEMPOTENT", False): ("succeeded", ("send", "send")),
        ("WRITE_IDEMPOTENT", True): ("unknown", ("send",)),
        ("WRITE_RECONCILABLE", False): ("succeeded", ("send", "lookup")),
        ("WRITE_RECONCILABLE", True): ("succeeded", ("send", "lookup")),
        ("WRITE_UNSAFE", False): ("unknown", ("send",)),
        ("WRITE_UNSAFE", True): ("unknown", ("send",)),
    }
    assert all(proof.effects == 1 for proof in proofs)
