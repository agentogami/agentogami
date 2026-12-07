"""04.51 abrupt-process checkpoint driver. No models, retries or cleanup."""
import json
import os
from pathlib import Path
import sys
from datetime import datetime

import agentogami
from agentogami.capabilities.exec.journal import ExecutionJournal
from agentogami.contracts import ExecRequest, ExecLimits, Principal
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.engine import make_engine
from agentogami.testing.db import run_async

payload = json.loads(sys.stdin.readline())
root = Path(__file__).resolve().parents[3]
assert Path(agentogami.__file__).resolve().is_relative_to(root / "agentogami")


def crash():
    print(json.dumps({"origin": agentogami.__file__, "checkpoint": payload["checkpoint"]}), flush=True)
    os._exit(86)


async def main():
    engine = make_engine(payload["url"], pooled=False)
    principal = Principal.model_validate(payload["principal"])
    journal = ExecutionJournal(SqlUnitOfWorkFactory(engine), principal=principal,
        run_id=payload["run_id"], generation=payload["generation"], clock=lambda: datetime.fromisoformat(payload["now"]))
    if payload["checkpoint"] == "before":
        crash()
    await journal.begin(principal, ExecRequest.model_validate(payload["request"]),
        ExecLimits.model_validate(payload["limits"]), payload["container"], network_mode="none")
    crash()


run_async(main())
