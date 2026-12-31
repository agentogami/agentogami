"""The calls that continue a run take no history and no tool result from their caller (I11; design section 7.1 L582: "never from
the caller"): the runtime reads them from its own `messages` rows, which `test_resume_uses_server_history_only`
(`tests/kernel/runtime/test_runtime_recover.py`) proves on a real run.

This half needs no database. It lives here, with the tests every pull request runs, because the runtime's own test files do not all
fit a pull request's time budget: a new parameter once reached `dev` unseen while this check sat in that file.
"""
import inspect

from agentogami.kernel.runtime.lifecycle import Runtime

REQUIRED = inspect.Parameter.empty
POSITIONAL = inspect.Parameter.POSITIONAL_OR_KEYWORD
KEYWORD = inspect.Parameter.KEYWORD_ONLY


def test_resume_claim_and_execute_take_no_history_from_a_caller() -> None:
    # `claim`'s two private switches only narrow which runs a worker takes (`_ordinary_only`: a kind of run; `_waited_s`: runs that
    # waited that long, while an agent moves to another version). Each is named by its caller and changes nothing by default.
    for method, expected in (
        (Runtime.resume, [("run_id", POSITIONAL, REQUIRED), ("actor", POSITIONAL, REQUIRED)]),
        (Runtime.claim, [("worker_id", POSITIONAL, REQUIRED), ("n", POSITIONAL, REQUIRED),
                         ("_ordinary_only", KEYWORD, False), ("_waited_s", KEYWORD, 0.0)]),
        (Runtime.execute, [("lease", POSITIONAL, REQUIRED)]),
    ):
        parameters = list(inspect.signature(method).parameters.values())[1:]
        assert [(parameter.name, parameter.kind, parameter.default) for parameter in parameters] == expected
