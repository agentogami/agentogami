"""T01.01: the SDK the kernel runs on is the SDK its pins and spec 01's Appendix A name.

Work item 01.01; spec 01 section 1, section 2 ("Pin exact versions and record the public APIs
used") and Appendix A; design section 13.1 ("Pin exact versions ... and record the public APIs
used") and section 16 A5 ("The PydanticAI names used here match the pinned release").

Two checks, both offline (nothing here touches the network or a model):

* ``test_sdk_pin_matches_appendix``: every required kernel package in ``pyproject.toml`` is
  installed at exactly the pinned version. A mismatch or a missing package fails; it never skips.
  Otherwise a stale environment would run the seam tests (01.12 to 01.17) on an SDK nobody pinned.
* ``test_appendix_a_name_resolves``: every PydanticAI name that Appendix A lists on a kernel path
  (and ``FastMCP``, the in-process server of seam 5) resolves on the installed SDK. A rename in a
  new release fails here first, and the fix stays in the adapters (design A5).

``APPENDIX_A_NAMES`` is Appendix A as data: one entry per name the rows give, with the row it came
from and the state the appendix gives it. Update it in the same commit as the appendix, and move the
pins only in a change that passes T01.01 to T01.18 on the new version (spec 01 section 8).

Not listed: the Harness APIs (``pydantic_ai_harness`` is not installed; spec 04 pins any it uses,
skills use our own loader); G5, because output tools and output functions have no SDK name
of their own (T01.17 builds them); the deprecated ``MCPServerStdio``, ``MCPServerSSE`` and
``MCPServerStreamableHTTP``, and the deprecated ``prepare_tools``, ``history_processors`` and
``instrument=`` kwargs, each checked by its replacement; and ``genai-prices``, whose behaviour
tests/test_kernel_usage_extraction.py checks.

Ported from hermes-agent@0a374d167 tests/conftest.py:require_mcp_2_sdk, with changes: it reads the
exact pin of every required kernel package (Hermes reads one ``mcp==X`` pin), and a missing
package or any version other than the pin fails (Hermes skips when the installed SDK is older).
Ported from hermes-agent@0a374d167 tests/test_old_updater_compat_surface.py:
TestTheFrozenSurfaceStillResolves and TestTheFrozenFileIsSane, with changes: one case per Appendix
A name, resolved by importing the installed module (Hermes resolves statically over a source tree),
and the same guard against a list that has quietly emptied.
"""

from __future__ import annotations

import importlib
import inspect
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Callable, NamedTuple

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10: pytest itself installs tomli there
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Appendix A, as data
# ---------------------------------------------------------------------------

# Spec 01 Appendix A, first paragraph: "reference's installed pydantic_ai_slim-1.107.1 (with pydantic
# 2.13.4, fastmcp 3.4.4, mcp 1.28.1)", pydantic since moved to 2.14.2; section 1: "PydanticAI is pinned at 1.107.1". Since then
# security patches moved PydanticAI to 1.107.7, fastmcp to 3.4.10 and mcp to 1.30.0. pydantic-graph is pydantic-ai-slim's own pin (it requires
# pydantic-graph==1.107.7).
APPENDIX_A_VERSIONS = {
    "pydantic-ai-slim": "1.107.7",
    "pydantic-graph": "1.107.7",
    "pydantic": "2.14.2",
    "fastmcp": "3.4.10",
    "mcp": "1.30.0",
}

# The state Appendix A gives a row. The name in the entry is the one that resolves:
EXISTS = "exists"  # the design's name is on the SDK as stated
DIFFERS = "differs"  # on the SDK, but it behaves differently from the design's reading (T01.17)
RENAMED = "renamed"  # the replacement of a deprecated kwarg or name, which is what we use
BANNED = "banned"  # on the SDK and a bypass path: the T01.17 scan must keep matching it
IGNORED = "ignored"  # on the SDK, an SDK mechanism the kernel never trusts
STATES = {EXISTS, DIFFERS, RENAMED, BANNED, IGNORED}


class Name(NamedTuple):
    row: str  # the Appendix A row: "A.1 <design name>" or "A.2 G<n>"
    state: str
    ref: str  # "module:attr.path", or "module:Callable(kwarg)" for a keyword argument


APPENDIX_A_NAMES = (
    # A.1: design names against the real API
    Name("A.1 WrapperModel", EXISTS, "pydantic_ai.models.wrapper:WrapperModel"),
    Name("A.1 WrapperModel", EXISTS, "pydantic_ai.models.wrapper:WrapperModel.request"),
    Name("A.1 WrapperModel", EXISTS, "pydantic_ai.models.wrapper:WrapperModel.request_stream"),
    Name("A.1 WrapperModel", EXISTS, "pydantic_ai.models.wrapper:WrapperModel.count_tokens"),
    Name("A.1 kernel capability first", DIFFERS, "pydantic_ai.capabilities:AbstractCapability.get_ordering"),
    Name("A.1 kernel capability first", DIFFERS, "pydantic_ai.capabilities:CapabilityOrdering"),
    Name("A.1 kernel capability first", DIFFERS, "pydantic_ai.capabilities._ordering:sort_capabilities"),
    Name("A.1 kernel capability first", DIFFERS, "pydantic_ai.capabilities:ToolSearch"),
    Name(
        "A.1 kernel capability first",
        DIFFERS,
        "pydantic_ai.capabilities._pending_messages:PendingMessageDrainCapability",
    ),
    Name("A.1 kernel capability first; A.2 G2", DIFFERS, "pydantic_ai.capabilities:Instrumentation"),
    Name("A.1 async wrap_tool_execute", EXISTS, "pydantic_ai.capabilities:AbstractCapability.wrap_tool_execute"),
    Name("A.1 async wrap_tool_execute", EXISTS, "pydantic_ai.capabilities:AbstractCapability.before_tool_execute"),
    Name("A.1 async wrap_tool_execute", EXISTS, "pydantic_ai.tool_manager:ToolManager.execute_tool_call"),
    Name("A.1 WrapperToolset.call_tool guard", EXISTS, "pydantic_ai.toolsets:WrapperToolset"),
    Name("A.1 WrapperToolset.call_tool guard", EXISTS, "pydantic_ai.toolsets:WrapperToolset.call_tool"),
    Name("A.1 WrapperToolset.call_tool guard", EXISTS, "pydantic_ai.capabilities:AbstractCapability.get_wrapper_toolset"),
    Name("A.1 FilteredToolset, prepare_tools", EXISTS, "pydantic_ai.toolsets:FilteredToolset"),
    Name("A.1 FilteredToolset, prepare_tools", RENAMED, "pydantic_ai.capabilities:PrepareTools"),
    Name("A.1 ApprovalRequired; DeferredToolRequests", EXISTS, "pydantic_ai.exceptions:ApprovalRequired"),
    Name("A.1 ApprovalRequired; DeferredToolRequests", EXISTS, "pydantic_ai.tools:DeferredToolRequests"),
    Name("A.1 ApprovalRequired; DeferredToolRequests", EXISTS, "pydantic_ai.exceptions:UserError"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai:Agent.iter(message_history)"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai:Agent.iter(deferred_tool_results)"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai.tools:DeferredToolResults"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai.tools:ToolApproved"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai.tools:ToolApproved.override_args"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai.tools:ToolDenied"),
    Name("A.1 new run with DeferredToolResults", EXISTS, "pydantic_ai.messages:ToolReturnPart.outcome"),
    Name("A.1 Agent.iter(), node level", EXISTS, "pydantic_ai.run:AgentRun.next"),
    Name("A.1 Agent.iter(), node level", EXISTS, "pydantic_ai._agent_graph:CallToolsNode.model_response"),
    Name("A.1 Agent.iter(), node level", EXISTS, "pydantic_ai.capabilities:AbstractCapability.wrap_node_run"),
    Name("A.1 ModelMessagesTypeAdapter", EXISTS, "pydantic_ai.messages:ModelMessagesTypeAdapter"),
    Name("A.1 instructions; history_processors", EXISTS, "pydantic_ai:Agent(instructions)"),
    Name("A.1 instructions; history_processors", RENAMED, "pydantic_ai.capabilities:ProcessHistory"),
    Name("A.1 async hooks", DIFFERS, "pydantic_ai.capabilities:Hooks"),
    Name("A.1 async hooks", DIFFERS, "pydantic_ai.capabilities:ThreadExecutor"),
    Name("A.1 TestModel, FunctionModel", EXISTS, "pydantic_ai.models.test:TestModel"),
    Name("A.1 TestModel, FunctionModel", EXISTS, "pydantic_ai.models.function:FunctionModel"),
    Name("A.1 UsageLimits", EXISTS, "pydantic_ai.usage:UsageLimits"),
    Name("A.1 UsageLimits", EXISTS, "pydantic_ai.usage:UsageLimits.request_limit"),
    Name("A.1 UsageLimits", EXISTS, "pydantic_ai.usage:UsageLimits.tool_calls_limit"),
    Name("A.1 MCPToolset", EXISTS, "pydantic_ai.mcp:MCPToolset"),
    Name("A.1 MCPToolset", EXISTS, "pydantic_ai.mcp:MCPToolset(client)"),
    Name("A.1 MCPToolset", EXISTS, "pydantic_ai.mcp:MCPToolset(tool_error_behavior)"),
    Name("A.1 MCPToolset", EXISTS, "fastmcp:FastMCP"),
    Name("A.1 not in the design", IGNORED, "pydantic_ai:RunContext.tool_call_approved"),
    Name("A.1 AgentSpec collision", BANNED, "pydantic_ai:AgentSpec"),
    Name("A.1 AgentSpec collision; A.2 G6", BANNED, "pydantic_ai:Agent.from_spec"),
    Name("A.1 AgentSpec collision; A.2 G6", BANNED, "pydantic_ai:Agent.from_file"),
    Name("A.1 the kernel capability", EXISTS, "pydantic_ai.capabilities:AbstractCapability"),
    Name("A.1 retries", EXISTS, "pydantic_ai:ModelRetry"),
    Name("A.1 a function toolset", EXISTS, "pydantic_ai.toolsets:FunctionToolset"),
    Name("A.1 the node before each model request", EXISTS, "pydantic_ai:ModelRequestNode"),
    Name("A.1 the node before each model request", EXISTS, "pydantic_ai._agent_graph:ModelRequestNode._prepare_request"),
    Name("A.1 the attempt-ID header", EXISTS, "pydantic_ai:ModelSettings"),
    Name("A.1 the attempt-ID header", EXISTS, "pydantic_ai.settings:ModelSettings.extra_headers"),
    Name("A.1 zero-retry clients", EXISTS, "pydantic_ai.providers.anthropic:AnthropicProvider"),
    Name("A.1 zero-retry clients", EXISTS, "pydantic_ai.providers.anthropic:AnthropicProvider(anthropic_client)"),
    Name("A.1 zero-retry clients, OpenAI wire", EXISTS, "pydantic_ai.providers.openai:OpenAIProvider"),
    Name("A.1 zero-retry clients, OpenAI wire", EXISTS, "pydantic_ai.providers.openai:OpenAIProvider(openai_client)"),
    Name("A.1 the run's settings meet the model's", EXISTS, "pydantic_ai.settings:merge_model_settings"),
    Name("A.1 extra headers and body on both wires", EXISTS, "pydantic_ai.settings:ModelSettings.extra_body"),
    Name("A.1 compact_messages", EXISTS, "pydantic_ai.models.wrapper:WrapperModel.compact_messages"),
    Name("A.1 cache markers", EXISTS, "pydantic_ai.models.anthropic:AnthropicModelSettings"),
    Name("A.1 cache markers", EXISTS, "pydantic_ai.models.anthropic:AnthropicModelSettings.anthropic_cache"),
    Name(
        "A.1 cache markers",
        EXISTS,
        "pydantic_ai.models.anthropic:AnthropicModelSettings.anthropic_cache_tool_definitions",
    ),
    Name(
        "A.1 cache markers",
        EXISTS,
        "pydantic_ai.models.anthropic:AnthropicModelSettings.anthropic_cache_instructions",
    ),
    Name(
        "A.1 cache markers", EXISTS, "pydantic_ai.models.anthropic:AnthropicModelSettings.anthropic_cache_messages"
    ),
    Name("A.1 fallback", EXISTS, "pydantic_ai.models.fallback:FallbackModel"),
    Name("A.1 settle from reported usage", EXISTS, "pydantic_ai.messages:ModelResponse.usage"),
    Name("A.1 settle from reported usage", EXISTS, "pydantic_ai.usage:RequestUsage.extract"),
    # The SDK hooks the provider types use (02.57, `agentogami/kernel/gateway/provider_types.py`), private ones
    # included: a release that renames one fails here before it reaches a model.
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai._thinking_part:split_content_into_text_and_thinking"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIChatModel._process_response"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIChatModel._streamed_response_cls"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIChatModel._map_tool_call"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIStreamedResponse._map_tool_call_delta"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIStreamedResponse._map_text_delta"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIStreamedResponse._parts_manager"),
    Name("A.1 provider types (02.57)", EXISTS, "pydantic_ai.models.openai:OpenAIStreamedResponse._model_profile"),
    Name(
        "A.1 provider types (02.57)",
        EXISTS,
        "pydantic_ai.profiles.openai:OpenAIModelProfile.openai_chat_send_back_thinking_parts",
    ),
    # The gateway's stream (02.52b's cut-off retry, 02.54's in-place rename): the SDK takes the node's response from
    # the stream object `request_stream` yielded, `sr.get()` once its context ends, in `_streaming_handler`, a local
    # function of `ModelRequestNode.stream` (pydantic_ai 1.107.1 `_agent_graph.py` L646-662, the call at L660). A
    # local function has no name to resolve, so its method is pinned here; the behaviour is pinned by the stream
    # cases of tests/kernel/gateway/test_retry_fallback.py:test_cut_off_tool_call_is_retried_with_a_doubled_limit and
    # tests/kernel/runtime/test_runtime_execute.py:test_a_streamed_tool_call_cut_at_its_output_limit_runs_once_from_
    # its_retry, which fail if the SDK stops calling `get()` on that object there.
    Name("A.1 gateway stream (02.52b)", EXISTS, "pydantic_ai._agent_graph:ModelRequestNode.stream"),
    # The gateway's stream cut (P42): `model.py:_ending_at_a_cut` replaces `_get_event_iterator` on the stream object
    # `request_stream` yielded, which `StreamedResponse.__aiter__` reads from the instance when it first builds its reading
    # (pydantic_ai 1.107.1 `models/__init__.py` L734-820), and relies on the SDK's cancel guard (`iterator_with_cancel_guard`,
    # L797-817, `get_stream_cancel_errors` L837, `cancelled`) for a stream the caller cancelled. The behaviour is pinned by
    # the tests below (`test_the_sdk_reads_the_event_iterator_from_the_stream_object` and `test_a_transport_error_from_the_event_iterator_reaches_the_caller_unless_the_stream_was_cancelled`).
    Name("A.1 gateway stream cut (P42)", EXISTS, "pydantic_ai.models:StreamedResponse._get_event_iterator"),
    Name("A.1 gateway stream cut (P42)", EXISTS, "pydantic_ai.models:StreamedResponse.__aiter__"),
    Name("A.1 gateway stream cut (P42)", EXISTS, "pydantic_ai.models:StreamedResponse.get_stream_cancel_errors"),
    Name("A.1 gateway stream cut (P42)", EXISTS, "pydantic_ai.models:StreamedResponse.cancelled"),
    # The cache-write count on the openai wire (02.66 part 2): `_map_usage` never reads one on this
    # SDK, so `provider_types.py` overrides it on the model and on its stream. A rename fails here; the seam test
    # in `tests/kernel/gateway/test_provider_types.py` fails if the SDK stops calling the hook.
    Name("A.1 provider types (02.66)", EXISTS, "pydantic_ai.models.openai:OpenAIChatModel._map_usage"),
    Name("A.1 provider types (02.66)", EXISTS, "pydantic_ai.models.openai:OpenAIStreamedResponse._map_usage"),
    # One request, one user turn on the openai wire: `provider_types.py` overrides `_map_user_message`, which the SDK's
    # `_map_messages` calls for each request. A rename fails here; the request bodies in
    # `tests/kernel/gateway/test_provider_types.py` (`test_the_persons_message_and_the_tail_are_one_user_message_on_the_openai_wire`)
    # fail if the SDK stops calling it.
    Name("A.1 provider types", EXISTS, "pydantic_ai.models.openai:OpenAIChatModel._map_user_message"),
    # A.2: bypass paths the design does not list (G1 to G9)
    Name("A.2 G1", EXISTS, "pydantic_ai.models:ModelRequestContext.model"),
    Name("A.2 G1", EXISTS, "pydantic_ai.capabilities:AbstractCapability.before_model_request"),
    Name("A.2 G1", EXISTS, "pydantic_ai.capabilities:AbstractCapability.wrap_model_request"),
    Name("A.2 G3", EXISTS, "pydantic_ai.capabilities:AbstractCapability.handle_deferred_tool_calls"),
    Name("A.2 G4", BANNED, "pydantic_ai.tools:Tool(requires_approval)"),
    Name("A.2 G4", BANNED, "pydantic_ai.toolsets:ApprovalRequiredToolset"),
    Name("A.2 G6", BANNED, "pydantic_ai:Agent.override"),
    Name("A.2 G6", BANNED, "pydantic_ai:Agent.iter(model)"),
    Name("A.2 G6", BANNED, "pydantic_ai:Agent.iter(toolsets)"),
    Name("A.2 G6", BANNED, "pydantic_ai:Agent.iter(capabilities)"),
    Name("A.2 G6", BANNED, "pydantic_ai:Agent.iter(spec)"),
    Name("A.2 G7", BANNED, "pydantic_ai.mcp:MCPToolset(sampling_model)"),
    Name("A.2 G7", BANNED, "pydantic_ai.mcp:MCPToolset(sampling_handler)"),
    Name("A.2 G8", BANNED, "pydantic_ai.tools:ToolDefinition.defer_loading"),
    Name("A.2 G8", BANNED, "pydantic_ai.tools:Tool(defer_loading)"),
    Name("A.2 G9", EXISTS, "pydantic_ai.exceptions:SkipToolExecution"),
)

# Names that must stay in the list, so that a list emptied by an edit cannot pass. These are the
# names the seams stand on: the model wrapper (A1), the outermost hook and guard (A2), node-level
# persistence (A6), deferred approvals (B1), the message adapter and MCP (seam 5).
ANCHORS = (
    "pydantic_ai.models.wrapper:WrapperModel",
    "pydantic_ai.capabilities:AbstractCapability.wrap_tool_execute",
    "pydantic_ai.toolsets:WrapperToolset.call_tool",
    "pydantic_ai.run:AgentRun.next",
    "pydantic_ai.tools:DeferredToolResults",
    "pydantic_ai.messages:ModelMessagesTypeAdapter",
    "pydantic_ai.models.test:TestModel",
    "pydantic_ai.models.function:FunctionModel",
    "pydantic_ai.mcp:MCPToolset",
)


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def kernel_pins() -> dict[str, str]:
    """The required kernel pins: canonical package name -> version."""
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        specs = tomllib.load(handle)["project"]["dependencies"]
    pins: dict[str, str] = {}
    for spec in specs:
        requirement = Requirement(spec)
        specifiers = list(requirement.specifier)
        assert len(specifiers) == 1 and specifiers[0].operator == "==", (
            f"the kernel must require {requirement.name} with a single `==`, got {spec!r}"
        )
        pins[canonicalize_name(requirement.name)] = specifiers[0].version
    return pins


def pin_problem(
    package: str, pinned: str, lookup: Callable[[str], str] = installed_version
) -> str | None:
    """Why ``package`` is not installed at ``pinned``, or None when it is."""
    try:
        found = lookup(package)
    except PackageNotFoundError:
        return f"{package}=={pinned} is not installed"
    if found != pinned:
        return f"{package} {found} is installed, but the kernel requires {pinned}"
    return None


def _declares(obj: object, attr: str) -> bool:
    """A field without a class-level value (a dataclass field with no default, a TypedDict key) is
    declared on the class but is not an attribute of it."""
    return attr in getattr(obj, "__dataclass_fields__", {}) or attr in getattr(obj, "__annotations__", {})


def name_problem(ref: str) -> str | None:
    """Why ``ref`` does not resolve on the installed SDK, or None when it does.

    ``module:Obj.attr`` is imported and walked with ``getattr``. ``module:Callable(kwarg)`` also
    needs ``kwarg`` among the callable's parameters.
    """
    target, _, kwarg = ref.partition("(")
    module_name, _, path = target.partition(":")
    try:
        obj = importlib.import_module(module_name)
    except Exception as error:  # a missing module or a missing SDK the module needs
        return f"{module_name} does not import ({type(error).__name__}: {error})"
    parts = path.split(".")
    for index, part in enumerate(parts):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            if index == len(parts) - 1 and _declares(obj, part):
                return None
            return f"{module_name} has no {'.'.join(parts[: index + 1])}"
    if kwarg:
        wanted = kwarg.rstrip(")")
        try:
            parameters = inspect.signature(obj).parameters
        except (TypeError, ValueError) as error:
            return f"{ref} has no signature to check ({error})"
        if wanted not in parameters:
            return f"{target} takes no `{wanted}` argument (it takes {sorted(parameters)})"
    return None


# ---------------------------------------------------------------------------
# T01.01
# ---------------------------------------------------------------------------

KERNEL_PINS = kernel_pins()


@pytest.mark.parametrize("package, pinned", sorted(KERNEL_PINS.items()))
def test_sdk_pin_matches_appendix(package: str, pinned: str) -> None:
    """The installed version of every required kernel package is its pin, exactly.

    Fails, never skips: a missing package or a stale environment would let every seam test run on
    an SDK that Appendix A does not describe. Fix: ``pip install -e ".[kernel]" --group dev``.
    """
    problem = pin_problem(package, pinned)
    assert problem is None, f"{problem}. Install the pins: pip install -e \".[kernel]\" --group dev"


@pytest.mark.parametrize("package, stated", sorted(APPENDIX_A_VERSIONS.items()))
def test_appendix_a_versions_are_the_kernel_pins(package: str, stated: str) -> None:
    """The versions Appendix A states are the versions the kernel requires.

    The appendix is a check of one SDK version. If the pins move and this list does not (or the
    other way round), the appendix would describe an SDK that is not the one that ships.
    """
    assert KERNEL_PINS.get(package) == stated, (
        f"Appendix A states {package} {stated}, but the kernel requires "
        f"{KERNEL_PINS.get(package)!r}: update both in one commit, with the appendix"
    )


@pytest.mark.parametrize("name", APPENDIX_A_NAMES, ids=lambda name: name.ref)
def test_appendix_a_name_resolves(name: Name) -> None:
    """Every Appendix A name resolves on the installed SDK (design A5): no network, no model call.

    The state is the one the appendix gives: a deprecated kwarg is checked by its replacement
    (``renamed``), and a ``banned`` name must stay on the SDK so that the T01.17 scan keeps matching
    what it bans.
    """
    problem = name_problem(name.ref)
    assert problem is None, (
        f"Appendix A ({name.row}, {name.state}): {problem}. Renames stay inside the adapters "
        f"(design A5): fix the adapter and the appendix row, then this list"
    )


# ---------------------------------------------------------------------------
# The checks themselves can fail (so a pass means something)
# ---------------------------------------------------------------------------


def test_the_checks_reject_a_wrong_pin_and_a_wrong_name() -> None:
    assert pin_problem("pydantic", "0.0.0"), "a pin that differs from the installed version must fail"
    assert pin_problem("no-such-package-xyz", "1.0.0"), "a package that is not installed must fail"
    assert name_problem("pydantic_ai:NoSuchName"), "a name the module lacks must fail"
    assert name_problem("pydantic_ai:Agent.no_such_method"), "a missing attribute must fail"
    assert name_problem("no_such_module_xyz:Anything"), "a module that does not import must fail"
    assert name_problem("pydantic_ai:Agent.iter(no_such_kwarg)"), "a missing keyword argument must fail"
    assert name_problem("pydantic_ai.settings:ModelSettings.no_such_key"), "a missing field must fail"
    assert name_problem("pydantic_ai:Agent.iter(message_history)") is None
    assert name_problem("pydantic_ai.settings:ModelSettings.extra_headers") is None


def test_the_name_list_cannot_pass_vacuously() -> None:
    refs = [name.ref for name in APPENDIX_A_NAMES]
    assert len(refs) == len(set(refs)), "a name appears twice in APPENDIX_A_NAMES"
    assert len(refs) >= 75, f"APPENDIX_A_NAMES shrank to {len(refs)} names: a row was dropped?"
    assert {name.state for name in APPENDIX_A_NAMES} <= STATES
    for anchor in ANCHORS:
        assert anchor in refs, f"{anchor} fell out of APPENDIX_A_NAMES: the list was cut, not updated"
    assert all(ref.startswith(("pydantic_ai", "fastmcp:")) for ref in refs), "Appendix A names PydanticAI and FastMCP"


# ---------------------------------------------------------------------------
# P42 / the SDK behaviour the gateway's stream cut stands on (`gateway/model.py:_ending_at_a_cut`)
# ---------------------------------------------------------------------------


def _stream_of(events: Callable[[object], object], *, cancelled: bool = False) -> object:
    """A minimal `StreamedResponse` whose class's own event iterator must never be read, and whose instance gets
    `events(stream)` as its `_get_event_iterator`, the way the gateway replaces it."""
    from dataclasses import dataclass
    from datetime import datetime, timezone

    from pydantic_ai.models import ModelRequestParameters, StreamedResponse

    @dataclass
    class Stream(StreamedResponse):
        async def _get_event_iterator(self):  # type: ignore[no-untyped-def]
            raise AssertionError("the class's own _get_event_iterator was read, not the instance's")
            yield  # pragma: no cover

        @property
        def model_name(self) -> str:
            return "pin"

        @property
        def provider_name(self) -> str | None:
            return None

        @property
        def provider_url(self) -> str | None:
            return None

        @property
        def timestamp(self) -> datetime:
            return datetime(2026, 1, 1, tzinfo=timezone.utc)

    stream = Stream(model_request_parameters=ModelRequestParameters())
    stream._cancelled = cancelled
    stream._get_event_iterator = lambda: events(stream)  # type: ignore[method-assign]
    return stream


def _drain(stream: object) -> list[object]:
    import asyncio

    async def read() -> list[object]:
        return [event async for event in stream]  # type: ignore[attr-defined]

    return asyncio.run(read())


def test_the_sdk_reads_the_event_iterator_from_the_stream_object() -> None:
    """P42 / `StreamedResponse.__aiter__` calls `self._get_event_iterator()` when it first builds its reading
    (pydantic_ai 1.107.1 `models/__init__.py` L820), so a function set on the instance wins over the class's method:
    the events come from it, the SDK adds the last part's end event after them, and a reading that ends without an error
    is `complete` (L817). The gateway's `_ending_at_a_cut` ends a cut stream that way, and settles it `None` itself. If
    the SDK binds the method at class level, the cut would reach the caller as an error again and the retry never run."""
    import httpx
    from pydantic_ai.messages import PartEndEvent, PartStartEvent

    async def events(stream):  # type: ignore[no-untyped-def]
        try:
            for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="hel"):
                yield event
            raise httpx.ReadTimeout("timed out")
        except httpx.TransportError:  # swallowed, as the gateway's replacement does: the reading just ends
            return

    stream = _stream_of(events)
    seen = _drain(stream)
    assert isinstance(seen[0], PartStartEvent) and isinstance(seen[-1], PartEndEvent)  # the SDK's own part end last
    assert seen[-1].part.content == "hel"  # type: ignore[attr-defined]
    assert stream.get().state == "complete"  # type: ignore[attr-defined]


def test_a_transport_error_from_the_event_iterator_reaches_the_caller_unless_the_stream_was_cancelled() -> None:
    """P42 / the SDK's cancel guard (`iterator_with_cancel_guard`, L797-817) lets a transport error through
    unless the stream was cancelled (`StreamedResponse.cancelled`), where it is the teardown of `cancel()` and is
    swallowed. The gateway re-raises a transport error to the guard for a cancelled stream (it does not take it for a cut
    to retry), and this is what ends the cancelled stream quietly."""
    import httpx
    import pytest

    async def fails(stream):  # type: ignore[no-untyped-def]
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="hel"):
            yield event
        raise httpx.ReadError("connection torn down")

    with pytest.raises(httpx.ReadError):
        _drain(_stream_of(fails))
    cancelled = _stream_of(fails, cancelled=True)
    _drain(cancelled)  # swallowed: no error
    assert cancelled.get().state == "interrupted"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# The SDK sentence the gateway types as an empty 200 stream (`gateway/errors.py:is_empty_stream`)
# ---------------------------------------------------------------------------


def test_the_sdk_raises_the_empty_stream_sentence_from_both_wires_stream_open() -> None:
    """(Issue #160, request 6): `errors.classify` types the SDK's `UnexpectedModelBehavior` as `Transient(server)` only
    when its message EQUALS `EMPTY_STREAM_SENTENCE` (invariant 8: an exact name, never a part of a message). That sentence is
    what the pinned SDK raises from both wires' stream open when its peek at the first event finds none (pydantic_ai 1.107.1
    `models/anthropic.py:AnthropicModel._process_streamed_response` L984, `models/openai.py:OpenAIChatModel.
    _process_streamed_response` L1192). If a release rewords it, the empty stream fails the run again with no retry: this
    test fails first. The worker logs the same sentence whole (`hosts/worker.py:_SDK_SENTENCES`)."""
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.models.openai import OpenAIChatModel

    from agentogami.hosts.worker import _SDK_SENTENCES
    from agentogami.kernel.gateway.errors import EMPTY_STREAM_SENTENCE

    for opening in (AnthropicModel._process_streamed_response, OpenAIChatModel._process_streamed_response):
        source = inspect.getsource(opening)
        peek, raised = source.find("first_chunk = await peekable_response.peek()"), source.find("raise UnexpectedModelBehavior(")
        assert 0 <= peek < raised, opening.__qualname__
        assert source.find(f"'{EMPTY_STREAM_SENTENCE}'", raised) > raised, opening.__qualname__
    assert _SDK_SENTENCES.fullmatch(EMPTY_STREAM_SENTENCE)
