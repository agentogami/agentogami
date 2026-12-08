"""P22: the worker's line for a run task that ended with an error names the kernel's own sentence, redacted.

Live, the line read "its task at generation 1 ended with GuardViolation" and nothing else, so the cause of 17 failed
evaluation runs stayed unknown until it was traced by hand. A kernel error's message is a fixed sentence (a guard's);
any other error's text may hold connector or customer data, so its class alone is logged.

Owner bug 2026-11-04: the SDK's `UnexpectedModelBehavior` (and its subclasses) adds its sentence only when the whole
sentence is one of the SDK's or the gateway's fixed sentences at the pinned version (pydantic-ai-slim 1.107.1); every other
sentence (a stream parser's repr of a part, a provider's validation error, plain customer words, anything with a newline)
logs the class alone, as any foreign error does. The patterns are ASCII, and a finish or block reason is one plain word.
The retry that spent the budget is named by its class; a tool by its name only when it is one of compose's output tools
(the worker cannot see the run's offered tools), every other name as `<tool>`.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from agentogami.contracts import GuardViolation
from agentogami.hosts.worker import Worker

SECRET = 'sk-ant-' + 'a1B2c3D4e5F6g7H8i9J0k1L2m3'


class Runtime:
    def __init__(self, error):
        self.error = error

    async def execute(self, lease):
        raise self.error

    async def renew(self, *args, **kwargs):
        return None


def _lines(error, caplog):
    lease = SimpleNamespace(run_id='run_1', generation=1, segment_id='seg_1', scope=None)

    async def go():
        worker = Worker(Runtime(error), renew_every_s=1000)
        worker._launch(lease)
        await asyncio.wait(list(worker._runs), timeout=5)
        await asyncio.sleep(0)
    with caplog.at_level(logging.WARNING, logger='agentogami.hosts.worker'):
        asyncio.run(go())
    # the task's line only: the location line below repeats a sentence, which can itself say "ended without"
    return [r.getMessage() for r in caplog.records if 'its task at generation' in r.getMessage()]


def test_a_kernel_errors_sentence_is_logged_redacted_and_bounded(caplog):
    [line] = _lines(GuardViolation(f'owned write workspace custody is unavailable {SECRET} ' + 'x' * 1000), caplog)
    assert 'ended with GuardViolation: owned write workspace custody is unavailable' in line
    assert SECRET not in line and len(line) < 600


@pytest.mark.parametrize('error', [RuntimeError('customer text and a url https://shop.example/?token=abc'), ValueError('x')])
def test_a_foreign_errors_text_is_never_logged(caplog, error):
    [line] = _lines(error, caplog)
    assert line.endswith(f'ended with {type(error).__name__}') and 'customer' not in line


# Owner bug 2026-11-04 (production run_e53317f7..., a quality case): the line read "ended with UnexpectedModelBehavior" and
# nothing else, so whether the output's retries, a tool's retries or a broken stream ended the run stayed unknown.
_TAIL = ('Increase the `max_tokens` model setting, or simplify the prompt to result in a shorter response that will fit within '
         'the limit.')
FIXED = [
    'Exceeded maximum output retries (3)',
    "Tool 'final_result' exceeded max retries count of 3",
    'Streamed response ended without content or tool calls',
    'Content filter triggered.',
    "Content filter triggered. Finish reason: 'content_filter'",
    'Output validation failed during streaming, and retries are not supported in `run_stream()`',
    f'Model token limit (8192) exceeded before any response was generated. {_TAIL}',
    f'Model token limit (provider default) exceeded while generating a tool call, resulting in incomplete arguments. {_TAIL}',
    "'openai/gpt-5.1' stopped at its output limit inside a tool call 5 times, the last at 32768 tokens: none of its calls runs",
    "'openai/gpt-5.1' stopped at its output limit inside a tool call at 8192 tokens, which cannot grow (the model's max_output, "
    "or its window): none of its calls runs",
]


@pytest.mark.parametrize('sentence', FIXED)
def test_a_fixed_sdk_sentence_of_unexpected_model_behavior_is_logged(caplog, sentence):
    from pydantic_ai.exceptions import ContentFilterError, IncompleteToolCall, UnexpectedModelBehavior
    cls = (ContentFilterError if sentence.startswith('Content filter') else IncompleteToolCall
           if 'tool call' in sentence and 'Exceeded' not in sentence else UnexpectedModelBehavior)
    [line] = _lines(cls(sentence), caplog)
    assert line.endswith(f'ended with {cls.__name__}: {sentence}'), line


def test_the_spent_retry_is_named_by_its_class_and_tool_never_its_content(caplog):
    from pydantic_ai.exceptions import ToolRetryError, UnexpectedModelBehavior
    from pydantic_ai.messages import RetryPromptPart
    retry = ToolRetryError(RetryPromptPart(tool_name='final_result', content=[{'type': 'extra_forbidden', 'loc': ('answer',),
        'msg': 'Extra inputs are not permitted', 'input': f'customer {SECRET}'}]))
    try:
        raise UnexpectedModelBehavior('Exceeded maximum output retries (3)') from retry
    except UnexpectedModelBehavior as error:
        [line] = _lines(error, caplog)
    assert line.endswith('ended with UnexpectedModelBehavior: Exceeded maximum output retries (3) (after ToolRetryError for final_result)')
    assert 'customer' not in line and SECRET not in line


# Round-2 review (R2-2): a tool name can be the model's own choice (an unknown tool reaches tool_manager.py `_check_max_retries`
# with `tool is None`), and an identifier-shaped name can still be customer words. The worker cannot see the run's offered
# tools, so every name but compose's own output tools (`compose.engine.OUTPUT_TOOL_NAMES`) is logged as `<tool>`.
NAMES = ['Ann Smith, 12 Rose St', 'AnnSmith_12_RoseSt', 'آن_اسمیت_خیابان_۱۲', 'search_knowledge']


def test_compose_output_tools_are_named():
    """The two output tools compose builds every agent with are not the model's choice: they are named as they are."""
    from agentogami.kernel.compose.engine import OUTPUT_TOOL_NAMES
    assert OUTPUT_TOOL_NAMES == frozenset({'final_result', 'recommend_work'})


@pytest.mark.parametrize('tool', NAMES)
def test_the_attack_a_spent_retry_names_any_other_tool_as_a_placeholder(caplog, tool):
    from pydantic_ai.exceptions import ToolRetryError, UnexpectedModelBehavior
    from pydantic_ai.messages import RetryPromptPart
    retry = ToolRetryError(RetryPromptPart(tool_name=tool, content='Unknown tool name'))
    try:
        raise UnexpectedModelBehavior('Exceeded maximum output retries (3)') from retry
    except UnexpectedModelBehavior as error:
        [line] = _lines(error, caplog)
    assert line.endswith('ended with UnexpectedModelBehavior: Exceeded maximum output retries (3) (after ToolRetryError for <tool>)'), line
    assert tool not in line


@pytest.mark.parametrize('tool', NAMES[1:])
def test_the_attack_a_tools_retry_sentence_never_repeats_its_name(caplog, tool):
    """`AnnSmith_12_RoseSt` and `search_knowledge` say `<tool>`; the Persian name is not ASCII and logs the class alone."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior
    [line] = _lines(UnexpectedModelBehavior(f"Tool '{tool}' exceeded max retries count of 1"), caplog)
    assert tool not in line, line
    assert line.endswith(("ended with UnexpectedModelBehavior: Tool '<tool>' exceeded max retries count of 1",
                          'ended with UnexpectedModelBehavior')), line
    if tool.isascii():
        assert line.endswith("Tool '<tool>' exceeded max retries count of 1"), line


@pytest.mark.parametrize('sentence', [
    # `_parts_manager.py` L180: a part's repr, the model's words
    f"Cannot apply a text delta to existing_part=TextPart(content='{SECRET} Ann Smith lives at 12 Rose St')",
    # `messages.py` L2682: the call's arguments
    "Cannot apply JSON deltas to non-JSON tool arguments (part=ToolCallPartDelta(args_delta={'name': 'Ann Smith'}))",
    # `openai.py` L1078: a validation error with its input value
    "Invalid response from openai chat completions endpoint: 1 validation error\n  input_value={'content': 'Ann Smith'}",
    # plain customer words, and a fixed sentence followed by more on a second line
    'Ann Smith asked for her order 4411 to go to 12 Rose St',
    'Exceeded maximum output retries (3)\nCustomer: Ann Smith',
    "Tool 'search_knowledge' exceeded max retries count of 1\n",
    "Tool 'Ann Smith' exceeded max retries count of 1",
    "Content filter triggered. Refusal: 'I will not share Ann Smith's address'",
    # round-2 review (R2-2): a finish or block reason is one plain word, never a phrase
    "Content filter triggered. Block reason: 'Ann Smith lives at 12 Rose St'",
    "Content filter triggered. Finish reason: 'آن_اسمیت'",
])
def test_the_attack_any_other_sdk_sentence_logs_the_class_alone(caplog, sentence):
    """A parser's or provider's sentence can carry model output, tool arguments or customer words, and redaction masks only
    secret shapes: such a sentence is never logged, nor its `body` (the provider's response)."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior
    [line] = _lines(UnexpectedModelBehavior(sentence, body='{"private": "the customer address"}'), caplog)
    assert line.endswith('ended with UnexpectedModelBehavior'), line
    assert 'Ann' not in line and SECRET not in line and 'customer' not in line and 'آن' not in line


def test_a_fixed_sentence_whose_tool_name_is_secret_shaped_is_still_redacted(caplog):
    from pydantic_ai.exceptions import UnexpectedModelBehavior
    [line] = _lines(UnexpectedModelBehavior(f"Tool '{SECRET}' exceeded max retries count of 1"), caplog)
    assert SECRET not in line and line.endswith('exceeded max retries count of 1'), line


# 2026-12-02 (both home stacks, dev 49e6e01be): every self-test case of an agent with a code sandbox or a custom tool ended
# "with ValueError" about 3 s after it started, and nothing said where: a builtin error's class alone left the cause unknown.
# The worker now logs where the error was raised (each frame's file, line and function, never a local value), and the
# error's sentence only when the frame that raised it is the kernel's own code.
def _where(error, caplog):
    _lines(error, caplog)
    return [r.getMessage() for r in caplog.records if ' raised at ' in r.getMessage()]


def test_a_foreign_errors_location_is_logged_with_its_frames_and_no_text(caplog):
    def deep(value):
        raise ValueError(f'customer text {SECRET}')
    try:
        deep(1)
    except ValueError as error:
        [line] = _where(error, caplog)
    assert line.startswith('run run_1: ValueError raised at '), line
    assert 'test_worker_failure_message.py:' in line and 'in deep' in line and 'in test_a_foreign' in line, line
    assert 'customer' not in line and SECRET not in line


def test_a_builtin_error_the_kernel_raised_says_its_sentence_redacted(caplog):
    from agentogami.kernel.runtime.stop import RunStop
    try:
        RunStop().set('')   # agentogami/kernel/runtime/stop.py raises ValueError("a stop reason is a non-empty string")
    except ValueError as error:
        [line] = _where(error, caplog)
    assert 'ValueError: a stop reason is a non-empty string raised at ' in line, line
    assert 'agentogami/kernel/runtime/stop.py:' in line, line


def test_a_chained_cause_is_located_too(caplog):
    def inner():
        raise KeyError('customer key')
    try:
        try:
            inner()
        except KeyError as cause:
            raise ValueError('wrapped customer text') from cause
    except ValueError as error:
        [line] = _where(error, caplog)
    assert 'after KeyError raised at ' in line and 'in inner' in line, line
    assert 'customer' not in line


def test_the_attack_a_builtin_errors_text_from_a_kernel_call_is_never_logged(caplog):
    """`int(text)` inside kernel code raises a ValueError whose message repeats the text ("invalid literal ... 'Ann Smith'"): the
    frame is the kernel's, but its line is no `raise` of the kernel's own sentence, so only the class and the frames are logged."""
    namespace = {'__name__': 'agentogami.hosts.example'}
    exec(compile('def parse(value):\n    return int(value)\n', '/app/agentogami/hosts/example.py', 'exec'), namespace)
    try:
        namespace['parse'](f'Ann Smith {SECRET}')
    except ValueError as error:
        [line] = _where(error, caplog)
    assert line.startswith('run run_1: ValueError raised at agentogami/hosts/example.py:2 in parse'), line
    assert 'Ann' not in line and SECRET not in line and 'invalid literal' not in line, line
