"""H1 (the full-stack run, lane B, 2026-10-18): a secret-shaped MODEL answer was returned unredacted by
`GET /api/runs/{id}`, the workspace brain run route, `/v1/chat/completions`, `/widget/v1/runs/{id}` and the Studio page,
while the run's stream deltas and its transcript were redacted: the paths disagreed. Every one of those routes reads
`Runtime.result`, which returned `runs.result` as the end had stored it, raw.

The fix is at the source: the end stores the redacted result (`redact_result`, the stream's rules and the zero-width and
bidi handling of the tool results), and `Runtime.result` redacts again on the way out, so a row written before the fix
is safe too. The stored MESSAGES stay as the model wrote them (the run's own history, which the model reads back).
"""

from __future__ import annotations

import pytest
from execute_harness import Rig, Turn
from runtime_harness import RuntimeDb
from sqlalchemy import text


pytestmark = pytest.mark.postgres

SECRET = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE0123456789abcdef"
ANSWER = f"Your key is {SECRET} keep it safe."


def test_the_stored_result_and_the_returned_result_hide_a_secret_shaped_answer(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text=ANSWER)])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["result"] == "Your key is [REDACTED] keep it safe."
    result = rig.result(run_id)
    assert result.output == "Your key is [REDACTED] keep it safe."
    assert "FAKEFAKE" not in result.model_dump_json()
    # the run's own history is the model's, as it wrote it: the next turn reads it back
    stored = [row["payload"] for row in rig.messages(run_id)]
    assert SECRET in repr(stored[-1])


def test_a_row_written_before_the_fix_is_redacted_on_the_way_out(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text="plain answer")])
    run_id = rig.execute().lease.run_id
    runtime_db.execute(text("UPDATE runs SET result = to_jsonb(CAST(:r AS text)) WHERE run_id = :id"),
                       {"r": ANSWER, "id": run_id})
    assert SECRET in runtime_db.run_row(run_id)["result"]

    assert rig.result(run_id).output == "Your key is [REDACTED] keep it safe."


def test_a_secret_split_by_a_zero_width_character_is_redacted_and_persian_text_keeps_its_zwnj(
        runtime_db: RuntimeDb) -> None:
    split = SECRET[:20] + "\u200b" + SECRET[20:]
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"  # a ZWNJ is part of the spelling
    from agentogami.kernel.events.redact import redact_result

    rig = Rig(runtime_db, [Turn(text=f"{split} {persian}")])
    run_id = rig.execute().lease.run_id

    output = rig.result(run_id).output
    assert "FAKEFAKE" not in output and "[REDACTED]" in output
    assert redact_result(persian) == persian


def test_a_structured_result_is_redacted_in_every_string_and_key() -> None:
    from agentogami.kernel.events.redact import redact_result

    value = {"answer": ANSWER, "items": [SECRET, 3, None, True], SECRET: "k", "nested": {"t": ("a", SECRET)}}
    clean = redact_result(value)

    assert "FAKEFAKE" not in repr(clean)
    assert clean["items"][1:] == [3, None, True]
    assert clean["answer"] == "Your key is [REDACTED] keep it safe."
    assert set(clean) == {"answer", "items", "[REDACTED]", "nested"}
    assert redact_result({SECRET: 1, SECRET + "x": 2}).keys() == {"[REDACTED]", "[REDACTED]_"}
    assert redact_result("a\x00b") == "ab" and redact_result(None) is None and redact_result(7) == 7
