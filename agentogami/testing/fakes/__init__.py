"""Model fakes and the fake connector (work item 00.6; spec 00 §4; design §12.5).

- Model fakes (`model.py`), on PydanticAI's `FunctionModel` and `TestModel`, record every request
  they receive in `.requests`, streamed or not, retries included (A1, design §13.2). `fault(kind)`
  scripts a provider failure of one class.
- The fake connector (`connector.py`) is a write destination in one of design §8.3's write
  classes, with lost responses and an effect log (B3, design §13.3).
- The fault exporter (`exporter.py`, work item 02.23) is an `Exporter` scripted to deliver, raise or hang,
  recording what it was given and what it delivered (A4's "exporter down").
- The fake capability (`capability.py`, `capability_alpha.py`, `capability_beta.py`, work item 04.01) is a
  `CapabilityDescriptor` for the catalog tests, kept out of the shipped catalog; import it by module path.
- The legacy core's `FakeModel` (`agentogami.llm`) is no longer re-exported here (05.75 prep): the gateway's scripted
  answers are `agentogami.testing.census`. The legacy core never imports `agentogami.testing`.
"""

from agentogami.testing.fakes.connector import (
    ConnectorCall,
    Effect,
    FakeConnector,
    IdempotencyKeyReused,
    LookupNotSupported,
    LookupResult,
    Mode,
    ResponseLost,
)
from agentogami.testing.fakes.exporter import ExporterDown, ExporterMode, FaultExporter
from agentogami.testing.fakes.model import (
    CountingTestModel,
    FaultKind,
    RecordedRequest,
    RequestRecorder,
    Responder,
    ScriptedModel,
    ScriptExhausted,
    ScriptItem,
    fault,
)

__all__ = [
    "ConnectorCall",
    "CountingTestModel",
    "Effect",
    "ExporterDown",
    "ExporterMode",
    "FakeConnector",
    "FaultExporter",
    "FaultKind",
    "IdempotencyKeyReused",
    "LookupNotSupported",
    "LookupResult",
    "Mode",
    "RecordedRequest",
    "RequestRecorder",
    "Responder",
    "ResponseLost",
    "ScriptExhausted",
    "ScriptItem",
    "ScriptedModel",
    "fault",
]
