"""D178 additive public partial-operation evidence."""
import pytest
from pydantic import TypeAdapter, ValidationError
from agentogami import api, contracts as c


def test_d178_partial_contract_roundtrip_and_bound():
    assert hasattr(c, "LookupResumable"), "missing D178 validated partial lookup variant"
    cls = c.LookupResumable
    assert api.LookupResumable is cls
    record = cls(op_id="op-1", digest="a" * 64, receipt={"completed_phase": "branch"})
    assert TypeAdapter(c.Lookup).validate_json(record.model_dump_json()) == record
    with pytest.raises(TypeError):
        record.receipt["completed_phase"] = "other"
    for override in ({"receipt": {}}, {"receipt": {"large": "x" * 65536}}, {"digest": "bad"}, {"op_id": ""}):
        with pytest.raises(ValidationError):
            cls.model_validate({**record.model_dump(mode="json"), **override})
    for field in ("op_id", "digest", "receipt"):
        raw = record.model_dump(mode="json")
        del raw[field]
        with pytest.raises(ValidationError):
            TypeAdapter(c.Lookup).validate_python(raw)
