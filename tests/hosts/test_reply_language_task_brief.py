"""C1, review of the first version: a task run's input is the objective plus a brief of rows, and only the objective is the
person's. `hosts/task_starter.py:_brief` makes the run input `objective + TASK_BRIEF_SEPARATOR + json` (English keys, the
constraints, the done criteria, the todo list, the new input), and `kernel/runtime/lifecycle.py` makes it the run's user
prompt. Read whole, a Persian objective came back "English" (the brief's English keys and rows outweighed it).

These tests build the input with the real `TaskStarter._brief` (a session that answers its two reads with rows, no
database) and ask the detector for the language of the run's prompt, as the tail does before every request of the run.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from pydantic_ai.messages import ModelRequest, UserPromptPart

from agentogami.hosts.task_starter import TaskStarter
from agentogami.kernel.context.reply_language import reply_language_directive
from agentogami.kernel.context.tasks import TASK_BRIEF_SEPARATOR

ENGLISH = "The person writes in English. Unless your instructions or the person ask for another language, reply in English."
PERSIAN = "The person writes in Persian. Unless your instructions or the person ask for another language, reply in Persian."


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _Session:
    """The two reads of `_brief`, in order: the todo list, then the workspace manifest."""

    def __init__(self, *answers: Any) -> None:
        self._answers = list(answers)

    async def execute(self, statement: Any) -> _Result:
        return _Result(self._answers.pop(0))


def _brief(objective: str, new_input: str | None = None) -> str:
    task = {
        "task_id": "task-1", "objective": objective,
        "constraints": ["Do not spend more than the allowance.", "Never contact a customer."],
        "done_criteria": ["The weekly report of the orders is in the workspace."],
    }
    todos = [{"id": "1", "content": "Collect the orders of the week and write the report", "status": "pending"}]
    uow = SimpleNamespace(session=_Session(todos, {"PLAN.md": {}, "notes/orders.md": {}}),
                          scope=SimpleNamespace(client_id="client", tenant_id="tenant"))
    return asyncio.run(TaskStarter._brief(None, uow, task, new_input))


def _language(prompt: str) -> str | None:
    return reply_language_directive([ModelRequest(parts=[UserPromptPart(content=prompt)])])


def test_the_brief_is_the_real_one_and_follows_the_objective() -> None:
    prompt = _brief("هر هفته گزارش سفارش‌ها را برای من بفرست")
    assert prompt.startswith("هر هفته گزارش سفارش‌ها را برای من بفرست" + TASK_BRIEF_SEPARATOR)
    assert '"constraints": ["Do not spend more than the allowance."' in prompt, "the test's brief is not the real shape"


def test_a_persian_objective_is_persian_whatever_the_briefs_rows_say() -> None:
    assert _language(_brief("هر هفته گزارش سفارش‌ها را برای من بفرست")) == PERSIAN
    assert _language(_brief("هر هفته گزارش سفارش‌ها را برای من بفرست", "Please continue with the report")) == PERSIAN


def test_an_english_objective_is_english_whatever_the_briefs_rows_say() -> None:
    assert _language(_brief("Send me the weekly report of the orders every Monday")) == ENGLISH


def test_an_objective_with_no_words_says_nothing_not_what_the_briefs_rows_say() -> None:
    assert _language(_brief("4412")) is None
