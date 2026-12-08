"""C1: the reply language follows the person's last message across the runs of a session, and no run stores it (golden
reference run 8: an English question answered in Persian; the improvement loop kept adding language rules to the instructions).

A real three-run session through runtime, on Postgres, as `test_volatile_session.py` does it: the first question is English,
the second Persian, the third a number alone. Each run's request ends with the directive of its own last message, and the
number alone takes the Persian of the question before it (the judge's LANGUAGE_CRITERION: "the language of their earlier
messages when it has no words, such as a number alone"). The history the model sees is the history the rows hold:
the directive is on a copy of the request (layer 7, `context/tail.py`) and in no row.

The deployment is the runtime tests' own (`tests/kernel/runtime/execute_harness.py:Rig`); its agent is the assist example.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

# The runtime tests' harness (pytest puts a test folder on `sys.path` only while it collects that folder).
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import Rig, Turn  # noqa: E402
from pydantic_ai.messages import ModelMessagesTypeAdapter  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.testing.db import PgSchema  # noqa: E402

ENGLISH = "The person writes in English. Unless your instructions or the person ask for another language, reply in English."
PERSIAN = "The person writes in Persian. Unless your instructions or the person ask for another language, reply in Persian."


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module (the runtime tests' fixture, `tests/kernel/runtime/conftest.py`)."""
    yield from migrated_runtime_db(pg_schema)


@pytest.mark.postgres
def test_the_directive_follows_the_last_message_of_a_session_and_is_never_stored(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text="One."), Turn(text="Two."), Turn(text="Three.")])
    english = rig.execute("Where is my order, please? What is the number I should give you?")
    persian = rig.execute("سفارش من کجاست؟ شماره‌اش را چطور بدهم؟")
    number = rig.execute("4412")
    assert english.error is None and persian.error is None and number.error is None

    bodies = rig.census.bodies()
    assert len(bodies) == 3, "one request per run"
    # The directive is stated when it changes, after the message it answers, and stays where it was sent: the
    # English one after the first question, the Persian one after the second; the third run's number changes nothing
    for body, last_block, count in zip(bodies, (ENGLISH, PERSIAN, "4412"), (1, 2, 2), strict=True):
        last = body["messages"][-1]
        assert last["role"] == "user"
        assert last["content"][-1] == {"type": "text", "text": last_block}, "not the newest statement, or a restatement"
        assert json.dumps(body, ensure_ascii=False).count("The person writes in") == count, (
            "an earlier run's directive is not where it was sent, or one was sent twice"
        )
    # The history before it is the rows' own: the first question, its answer, the second question, then the third.
    third = json.dumps(bodies[2]["messages"], ensure_ascii=False)
    assert third.index("Where is my order") < third.index("One.") < third.index("سفارش من کجاست") < third.index("Two.") < third.index("4412")
    assert third.index("reply in English") < third.index("سفارش من کجاست") < third.index("reply in Persian")
    for run in (english, persian, number):
        stored = rig.stored(run.lease.run_id)
        parts = ModelMessagesTypeAdapter.dump_json([replace(message, metadata=None) for message in stored])
        assert b"The person writes in" not in parts, "a directive was stored as a part"
