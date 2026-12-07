"""The census (design §12.5 "Census", §13.2 A1–A2): what the real kernel recorded, matched one to one
with what ran, in words; an empty list is clean.

- `ToolCensus` (`tools.py`, work item 02.70): the tool census. It is dispatch's `DispatchObserver`
  and records each callable run at the connector boundary; `check` lists the mismatches (A2).
- `tool_census` and `ToolCensusView` (`view.py`, work item 02.76): one run's tool census, the
  `ToolCensus` joined with what the run stored. Each connector invocation (`Invocation`) carries
  the token a guard redeemed for it, and each minted token its record (`AuditRecord`: a free
  read's audit event), matched by ID; `decision(tool)` is dispatch's decision, `mismatches()`
  every mismatch (A2).
- `CensusTransport` (`models.py`, work items 02.50 and 02.51): the model census. An httpx transport
  under the gateway's SDK clients that answers scripted replies on both anthropic wires, as a stream
  when the request asks for one (`Cut` cuts it, `Text(delay=...)` slows it), and records each HTTP
  request with its attempt ID; `check` matches each request to exactly one reservation. `Error` can
  carry a `Retry-After` and a code, and `ToolCall` calls a tool (02.52).
- `model_census` (`models.py`, work item 02.56, which completes A1): a run's `ModelCensus`, the requests
  the transport received (`CensusRequest`) against the run's attempt records (`CensusAttempt`), matched
  one to one by attempt ID (`mismatches`); a `Labelled` reply names the attempt of the request it
  answered (`attempt_for`). The reference kernel's `model_census(run_id)` calls it (02.01). Each
  request gives when it was sent (`sent_at`, from the transport's `stamp`) and the tool results it
  carries (`tool_results`, each a `RequestToolResult`): A6's audit case reads both (02.01).
- `Paced` and `VirtualClock` (`models.py`): a stream body of raw frames played on a virtual clock that is also the
  gateway's progress clock, for the stream progress rule. adds `EMPTY_STREAM` (a 200 whose body has no event) and
  `keep_alives_only` (a 200 that sends only keep-alive comments before its first event).
"""

from agentogami.testing.census.models import (
    CensusAttempt,
    CensusRequest,
    CensusTransport,
    EMPTY_STREAM,
    Cut,
    Error,
    InBandError,
    Labelled,
    ModelCensus,
    Paced,
    Recorded,
    Reply,
    RequestToolResult,
    SentRequest,
    Text,
    ToolCall,
    VirtualClock,
    attempt_mismatches,
    keep_alives_only,
    model_census,
)
from agentogami.testing.census.tools import (
    EARLY_STUB,
    Denied,
    Minted,
    Ran,
    Redeemed,
    Refused,
    RefusedResponse,
    ToolCensus,
)
from agentogami.testing.census.view import AuditRecord, Invocation, ToolCensusView, tool_census

__all__ = [
    "EARLY_STUB",
    "EMPTY_STREAM",
    "AuditRecord",
    "CensusAttempt",
    "CensusRequest",
    "CensusTransport",
    "Cut",
    "Denied",
    "Error",
    "InBandError",
    "Invocation",
    "Labelled",
    "Minted",
    "ModelCensus",
    "Paced",
    "Ran",
    "Recorded",
    "Redeemed",
    "Refused",
    "RefusedResponse",
    "Reply",
    "RequestToolResult",
    "SentRequest",
    "Text",
    "ToolCall",
    "ToolCensus",
    "ToolCensusView",
    "VirtualClock",
    "attempt_mismatches",
    "keep_alives_only",
    "model_census",
    "tool_census",
]
