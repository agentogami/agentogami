"""The kernel's ports and the records their signatures need (work item 01.05; spec 01 §4.1 Port
table, §4.2, §5 row 01.05; design §3.3 L217, §4.3, §5 L488–498, §7.1, §12.1–12.2; spec 02
state-events.md L38–41, compose-context.md L14, L42, runtime-hosts.md 02.49; spec 03 §4.2; spec 04
README "Contracts", brain-growth.md L86–88).

Ports are signatures, not behaviour, so these tests pin the shapes: which ports exist, which methods
are `async` (an I/O port is `async def`, a pure in-memory one stays sync), the parameter names
the specs use, and that no annotation reachable from a port resolves to an SDK type (T01.05, the
design's Plan B, §3.3 L217). The expected values are literals from the specs, never recomputed from
the module.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import inspect
import json
import pickle
import sys
import typing
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, Protocol, Union

import pytest
import typing_extensions
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from agentogami import contracts as c

NOW = dt.datetime(2026, 10, 12, 9, 0, tzinfo=dt.timezone.utc)
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)

# sha256 of the empty string: a well-formed digest (64 lowercase hex characters).
DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
IMAGE_DIGEST = "sha256:" + DIGEST

# ---------------------------------------------------------------------------------------------
# The walk behind T01.05: every class and alias an annotation reaches, through Annotated, unions,
# generics, `Callable` argument lists, type aliases (recursive ones once), the fields of a nested
# record, the members of a nested port, and each class's bases.
# ---------------------------------------------------------------------------------------------

# spec 01 §4.6 and 01.09: the SDKs a contract may never name; a port naming one closes Plan B.
SDK_ROOTS = ("pydantic_ai", "pydantic_graph", "pydantic_ai_harness")
# Stronger than the spec's sentence: a port annotation may resolve only to the standard library's
# typing, collections, types, datetime, pathlib, enum and decimal (AgentSpec's money, 01.06), to
# pydantic, and to contracts itself.
ALLOWED_ROOTS = frozenset(
    {"builtins", "typing", "typing_extensions", "collections", "types", "datetime", "pathlib", "enum", "abc",
     "decimal", "contextlib", "pydantic", "agentogami"}
)
OWNED = frozenset({"agentogami.contracts"})


def _name_of(obj: object) -> str:
    qualname = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None) or repr(obj)
    return f"{getattr(obj, '__module__', '?')}.{qualname}"


def reach(root: object, owned: frozenset[str] = OWNED) -> set[str]:
    """Module-qualified names of everything `root` reaches. A name that starts with `<` is an
    annotation that did not resolve, or a record that is not fully built: also a failure."""
    found: set[str] = set()
    seen: set[int] = set()
    aliases: list[str] = []

    def walk_hints(owner: object) -> None:
        try:
            hints = typing.get_type_hints(owner, include_extras=True)
        except NameError as error:
            found.add(f"<unresolved {error}>")
            return
        for hint in hints.values():
            walk(hint)

    def members(cls: type) -> None:
        if issubclass(cls, BaseModel):
            if not cls.__pydantic_complete__:
                found.add(f"<incomplete {_name_of(cls)}>")
            for field in cls.model_fields.values():
                walk(field.annotation)
        elif getattr(cls, "_is_protocol", False):
            walk_hints(cls)
            for member in vars(cls).values():
                if inspect.isfunction(member):
                    walk_hints(member)

    def walk(node: object) -> None:
        if node is None or node is Ellipsis or node is typing.Any:
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                walk(item)
            return
        if isinstance(node, (str, typing.ForwardRef)):
            text = node if isinstance(node, str) else node.__forward_arg__
            if text not in aliases:  # a recursive alias names itself
                found.add(f"<unresolved {text}>")
            return
        if isinstance(node, typing.TypeVar):
            walk(node.__bound__)
            walk(node.__constraints__)
            return
        if type(node).__name__ == "TypeAliasType":
            found.add(_name_of(node))
            if node.__module__ in owned and id(node) not in seen:
                seen.add(id(node))
                aliases.append(node.__name__)
                value = node.__value__
                if isinstance(value, str):
                    # A recursive alias written as one string (01.06's `ConfigValue`): read it in its
                    # module's namespace, as `typing.get_type_hints` reads a string annotation.
                    try:
                        value = eval(value, vars(sys.modules[node.__module__]))  # noqa: S307
                    except NameError as error:
                        found.add(f"<unresolved {error}>")
                        value = None
                walk(value)
                aliases.pop()
            return
        origin = typing.get_origin(node)
        if origin is typing.Annotated:
            walk(typing.get_args(node)[0])  # the rest is metadata, not a type
            return
        if origin is typing.Literal:
            return
        if origin is not None:
            found.add(_name_of(origin))
            for arg in typing.get_args(node):
                walk(arg)
            return
        if inspect.isclass(node):
            for base in node.__mro__:
                found.add(_name_of(base))
            if node.__module__ in owned and id(node) not in seen:
                seen.add(id(node))
                members(node)
            return
        found.add(_name_of(node))  # a special form such as typing.Union

    walk(root)
    return found


def violations(found: set[str], own: tuple[str, ...] = ()) -> list[str]:
    """What a walk reached that a port may not name. `own` skips the planted test classes' module."""
    bad = []
    for name in sorted(found):
        if name.startswith(own) and own:
            continue
        if name.startswith("<") or name.split(".")[0] not in ALLOWED_ROOTS or name.startswith(SDK_ROOTS):
            bad.append(name)
    return bad


# What the specs name. Each port: method → (is it `async def`, its parameters after `self`).
PORTS: dict[str, dict[str, tuple[bool, tuple[str, ...]]]] = {
    # spec 01 L48; design §5 L488; compose-context.md L55 (writes the snapshot, checks skill hashes)
    "AgentAssembler": {"assemble": (True, ("spec_ref",))},
    # spec 03 §4.2 L72; runtime-hosts.md L46
    "PendingRejector": {"reject_pending": (True, ("uow", "run_id"))},
    "OperationReconciler": {
        "reconcile_admitted": (True, ("run_id",)),
        "resolve_operation": (True, ("op_id", "resolution", "evidence", "actor")),
    },
    # compose-context.md L42: pure
    "ContextFitter": {"fit": (False, ("request",))},
    # spec 01 L51: in-memory
    "StopSignal": {"is_set": (False, ()), "reason": (False, ()), "set": (False, ("reason",))},
    # state-events.md L38: `unit_of_work(scope)`, hooks `before_commit(fn)` and `after_commit(fn)`
    "UnitOfWork": {
        "before_commit": (False, ("fn",)),
        "after_commit": (False, ("fn",)),
        "__aenter__": (True, ()),
        "__aexit__": (True, ("exc_type", "exc", "tb")),
    },
    "UnitOfWorkFactory": {"__call__": (False, ("scope",))},
    # state-events.md L40: put(scope, data, media_type), open(ref), collect_unreferenced(older_than)
    "ArtifactStore": {
        "put": (True, ("scope", "data", "media_type")),
        "open": (True, ("ref",)),
        "collect_unreferenced": (True, ("older_than",)),
    },
    # state-events.md L41: `Exporter.export(batch)`; design §7.8 L753 (exporters read the outbox asynchronously)
    "Exporter": {"export": (True, ("batch",))},
    # spec 04 README "Contracts": build(ctx) is assembly, no I/O
    "CapabilityDescriptor": {"build": (False, ("ctx",))},
    "BuildContext": {"models": (False, ("role",)), "secret": (True, ("ref",)), "resolve_path": (False, ("rel",))},
    "CapabilityStore": {"transaction": (False, ())},
    "CapabilityTransaction": {
        "get": (True, ("table", "key")), "list": (True, ("table", "equal", "limit")),
        "insert": (True, ("table", "values")),
        "compare_and_set": (True, ("table", "key", "expected_revision", "values")),
    },
    # design §5 L497 `async def run`; brain-growth.md L291 (P04-8): result(op_id)
    "ExecutionBackend": {"run": (True, ("req", "limits")), "result": (True, ("op_id",))},
    # runtime-hosts.md 02.49: "one async resolve by reference at use"
    "SecretResolver": {"resolve": (True, ("ref",))},
    # design §12.2 L1239, L1253: the one member the design uses is `deps`
    "ToolContext": {},
    # spec 04 v1 04.31: optional extension; the base protocol is unchanged.
    "CitationToolContext": {"cite": (True, ("source_id", "source"))},
    "CancellationToolContext": {"cancellation_requested": (False, ())},
    "VerificationReader": {"status": (True, ("run_id", "principal"))},
    # spec 04 v1 Contracts and 04.30: both operations require the call's tenant scope.
    "Retriever": {"search": (True, ("query", "scope", "top_k")), "fetch": (True, ("passage_id", "scope"))},
}

NEW_NAMES = [
    "AgentAssembler", "AssembledAgent", "ArtifactMissing", "ArtifactStore", "BlobRef", "BuildContext",
    "CapabilityDescriptor", "CapabilityParts", "ContextFitter", "ExecFile", "ExecLimits", "ExecRequest",
    "ExecResult", "ExecutionBackend", "Exporter", "FitRequest", "Instruction", "OperationReconciler", "PendingRejector",
    "Scope", "Secret", "SecretErrorKind", "SecretRef", "SecretResolver", "SecretUnavailable", "SpecRef",
    "ToolBinding", "ToolContext", "ToolsetBinding", "UnitOfWork", "UnitOfWorkFactory",
    "Passage", "TenantScope", "Retriever",
    "CitationToolContext",
    "CancellationToolContext",
    "CapabilityStore", "CapabilityStoreContext", "CapabilityTransaction",
    "VerificationReader",
]


def _public_protocols() -> set[str]:
    return {name for name in c.__all__ if getattr(getattr(c, name), "_is_protocol", False)}


def test_ports_free_of_sdk_types():
    """T01.05 (spec 01 §5 row 01.05; §3.3 L217): no annotation reachable from a port resolves to a
    `pydantic_ai` type. The walk follows the nested records and ports, unions, generics, callables
    and bases, and it also refuses any annotation that does not resolve, so a name that cannot be
    read is not read as clean."""
    for port in PORTS:
        found = reach(getattr(c, port))
        assert [name for name in found if name.startswith(SDK_ROOTS)] == [], port
        assert violations(found) == [], port
    # The walk is not vacuous: it reaches the records and enums a port's signature names.
    assembler = reach(c.AgentAssembler)
    assert {"agentogami.contracts.AssembledAgent", "agentogami.contracts.RunScope", "agentogami.contracts.Profile",
            "agentogami.contracts.SpecRef"} <= assembler
    assert {"agentogami.contracts.ToolSpec", "agentogami.contracts.ToolContext"} <= reach(c.CapabilityDescriptor)


def test_every_public_contract_is_free_of_sdk_types():
    """The same walk over every class in `__all__` (records, enums, ports): contracts is a leaf, and
    no field of any record can name an SDK type either."""
    for name in c.__all__:
        obj = getattr(c, name)
        if inspect.isclass(obj):
            assert violations(reach(obj)) == [], name


# ---------------------------------------------------------------------------------------------
# The walk catches what it must: planted ports that name an SDK type in every position.
# ---------------------------------------------------------------------------------------------

FakeAgent = type("Agent", (), {"__module__": "pydantic_ai.agent"})
FakeSession = type("AsyncSession", (), {"__module__": "sqlalchemy.ext.asyncio"})


class _Subclass(FakeAgent):
    pass


class _Holder(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    agent: FakeAgent


class _ParamPort(Protocol):
    def go(self, agent: FakeAgent) -> None: ...


class _ReturnPort(Protocol):
    def go(self) -> FakeAgent: ...


class _OptionalPort(Protocol):
    def go(self, agent: FakeAgent | None = None) -> None: ...


class _GenericPort(Protocol):
    def go(self) -> dict[str, tuple[FakeAgent, ...]]: ...


class _CallableArgPort(Protocol):
    def go(self, hook: Callable[[FakeAgent], Awaitable[None]]) -> None: ...


class _CallableReturnPort(Protocol):
    def go(self, hook: Callable[[str], Awaitable[FakeAgent]]) -> None: ...


class _AnnotatedPort(Protocol):
    def go(self, agent: Annotated[FakeAgent, "metadata"]) -> None: ...


class _RecordPort(Protocol):
    def go(self) -> _Holder: ...


class _BasePort(Protocol):
    def go(self) -> _Subclass: ...


class _AttributePort(Protocol):
    agent: FakeAgent


class _NestedPort(Protocol):
    def go(self, other: _ParamPort) -> None: ...


class _UnresolvablePort(Protocol):
    def go(self, thing: NoSuchTypeAnywhere) -> None: ...  # noqa: F821


class _AdapterPort(Protocol):
    def go(self, session: FakeSession) -> None: ...


_Tree = typing_extensions.TypeAliasType("_Tree", Union[list["_Tree"], FakeAgent])
_CleanTree = typing_extensions.TypeAliasType("_CleanTree", Union[list["_CleanTree"], int])


class _AliasPort(Protocol):
    def go(self, tree: _Tree) -> None: ...


class _CleanAliasPort(Protocol):
    def go(self, tree: _CleanTree) -> None: ...


class _CleanPort(Protocol):
    def go(
        self, names: list[str], hook: Callable[[BaseModel], Awaitable[None]], blob: dict[str, JsonValue],
        when: dt.datetime | None = None,
    ) -> tuple[c.BlobRef, ...]: ...


OWNED_HERE = OWNED | {__name__}

PLANTED = [
    pytest.param(_ParamPort, "pydantic_ai.agent.Agent", id="parameter"),
    pytest.param(_ReturnPort, "pydantic_ai.agent.Agent", id="return"),
    pytest.param(_OptionalPort, "pydantic_ai.agent.Agent", id="optional"),
    pytest.param(_GenericPort, "pydantic_ai.agent.Agent", id="generic-inside-generic"),
    pytest.param(_CallableArgPort, "pydantic_ai.agent.Agent", id="callable-argument"),
    pytest.param(_CallableReturnPort, "pydantic_ai.agent.Agent", id="callable-return"),
    pytest.param(_AnnotatedPort, "pydantic_ai.agent.Agent", id="annotated"),
    pytest.param(_RecordPort, "pydantic_ai.agent.Agent", id="field-of-a-nested-record"),
    pytest.param(_BasePort, "pydantic_ai.agent.Agent", id="base-class"),
    pytest.param(_AttributePort, "pydantic_ai.agent.Agent", id="attribute"),
    pytest.param(_NestedPort, "pydantic_ai.agent.Agent", id="member-of-a-nested-port"),
    pytest.param(_AliasPort, "pydantic_ai.agent.Agent", id="recursive-alias"),
    pytest.param(_AdapterPort, "sqlalchemy.ext.asyncio.AsyncSession", id="adapter-type-outside-the-allowlist"),
    pytest.param(_UnresolvablePort, "<unresolved name 'NoSuchTypeAnywhere' is not defined>", id="unresolvable-name"),
]


@pytest.mark.parametrize(("port", "offender"), PLANTED)
def test_the_walk_catches_a_planted_type(port, offender):
    assert offender in violations(reach(port, OWNED_HERE))


def test_the_walk_passes_clean_annotations_and_stops_on_a_recursive_alias():
    assert violations(reach(_CleanPort, OWNED_HERE), own=(__name__,)) == []
    assert violations(reach(_CleanAliasPort, OWNED_HERE), own=(__name__,)) == []
    # A planted SDK type behind a pydantic JSON alias is not hidden, and the alias is walked once.
    assert "pydantic_ai.agent.Agent" in reach(_AliasPort, OWNED_HERE)


# ---------------------------------------------------------------------------------------------
# The port table: names, sync or async, parameter names.
# ---------------------------------------------------------------------------------------------


def test_the_ports_are_exactly_the_specs_and_all_lists_them():
    """Spec 01 L46–55 (as refined by spec 02 and 04) names these ports; a Protocol added to `__all__`
    without a row in the table above fails here, so no port escapes T01.05."""
    assert _public_protocols() == set(PORTS)
    assert set(NEW_NAMES) <= set(c.__all__)
    assert len(c.__all__) == len(set(c.__all__))


@pytest.mark.parametrize(("port", "method"), [(p, m) for p, ms in PORTS.items() for m in ms])
def test_each_port_method_is_async_exactly_when_it_does_io(port, method):
    """Nothing blocks the loop, so a port that reaches the database, the filesystem, a secret
    store or a sandbox is `async def`; a pure in-memory one (the stop signal, the context fit, the
    commit hooks, a capability's `build`) stays sync."""
    is_async, params = PORTS[port][method]
    function = vars(getattr(c, port))[method]
    assert inspect.iscoroutinefunction(function) is is_async, f"{port}.{method}"
    assert tuple(inspect.signature(function).parameters)[1:] == params, f"{port}.{method}"


def test_the_ports_are_runtime_checkable():
    """Bootstrap asserts that it wired every port (T02.40), so each is an `isinstance` target."""
    for port in PORTS:
        assert getattr(getattr(c, port), "_is_runtime_protocol", False) is True, port


class _ToyUnitOfWork:
    def __init__(self, scope: c.Scope) -> None:
        self.scope = scope
        self.hooks: list[Callable[[], Awaitable[None]]] = []

    def before_commit(self, fn: Callable[[], Awaitable[None]]) -> None:
        self.hooks.append(fn)

    def after_commit(self, fn: Callable[[], Awaitable[None]]) -> None:
        self.hooks.append(fn)

    async def __aenter__(self) -> _ToyUnitOfWork:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool | None:
        return None


class _ToyStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def put(self, scope: c.Scope, data: bytes, media_type: str) -> c.BlobRef:
        name = f"blob{len(self.blobs)}"
        self.blobs[name] = data
        return c.BlobRef(name=name, sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    async def open(self, ref: c.BlobRef) -> bytes:
        try:
            return self.blobs[ref.name]
        except KeyError:
            raise c.ArtifactMissing(ref.name, "missing") from None

    async def collect_unreferenced(self, older_than: dt.datetime) -> int:
        return 0


class _ToyResolver:
    async def resolve(self, ref: c.SecretRef) -> c.Secret:
        return c.Secret("v-" + ref.secret)


class _ToyExporter:
    def __init__(self) -> None:
        self.batches: list[tuple[c.Event, ...]] = []

    async def export(self, batch: Sequence[c.Event]) -> None:
        self.batches.append(tuple(batch))


def test_toy_adapters_satisfy_the_ports_and_the_records_compose():
    """A port is useful only if an adapter written against the spec's shapes fits it and its records
    hand over: the toy store returns a `BlobRef` that its own `open` takes back."""
    scope = c.Scope(client_id="acme", tenant_id="plant-1")
    uow = _ToyUnitOfWork(scope)
    assert isinstance(uow, c.UnitOfWork)
    assert isinstance(lambda scope: uow, c.UnitOfWorkFactory)
    store, resolver = _ToyStore(), _ToyResolver()
    assert isinstance(store, c.ArtifactStore) and isinstance(resolver, c.SecretResolver)
    assert not isinstance(object(), c.ArtifactStore)

    async def flow() -> tuple[bytes, str]:
        ref = await store.put(scope, b"report", "text/plain")
        secret = await resolver.resolve(c.SecretRef(secret="db_password"))
        with pytest.raises(c.ArtifactMissing):
            await store.open(ref.model_copy(update={"name": "gone"}))
        return await store.open(ref), secret.reveal()

    assert asyncio.run(flow()) == (b"report", "v-db_password")


def test_the_exporter_port_takes_a_batch_of_events_and_a_raise_means_not_delivered():
    """02.23 (state-events.md L41; design section 7.8 L753): `Exporter.export(batch)` takes the committed
    envelopes of a relay's pass and returns nothing; a toy that records the batch satisfies the port, and
    an object without `export` does not. What a raise means (the relay sends the batch again) is the
    relay's rule, proven in tests/kernel/events/test_relay.py."""
    exporter = _ToyExporter()
    assert isinstance(exporter, c.Exporter) and not isinstance(object(), c.Exporter)
    event = c.Event(
        schema_version=1, event_id="e1", seq=1, ts=NOW, type=c.EventType.PROGRESS_NOTICE, client_id="acme",
        session_id="s1", run_id="r1", segment_id=None, root_run_id="r1", parent_run_id=None, op_id=None,
        attempt_id=None, payload={},
    )

    asyncio.run(exporter.export([event]))
    assert exporter.batches == [(event,)]
    assert typing.get_type_hints(c.Exporter.export)["batch"] == Sequence[c.Event]
    assert typing.get_type_hints(c.Exporter.export)["return"] is type(None)


# ---------------------------------------------------------------------------------------------
# AgentAssembler: SpecRef and AssembledAgent (spec 01 L48).
# ---------------------------------------------------------------------------------------------


def _scope(**changes: object) -> c.RunScope:
    limits = c.Limits(model_requests=10, tool_calls=20, active_time_s=60.0, policy_denials=3, spend=1_000_000)
    fields = dict(allowed_tools=frozenset({"search"}), limits=limits, depth=0, deadline=DEADLINE)
    return c.RunScope(**{**fields, **changes})


def _spec_ref(**changes: object) -> c.SpecRef:
    fields = dict(client_id="acme", name="assistant", version="1.2.0", spec_hash="spec-abc123")
    return c.SpecRef(**{**fields, **changes})


class _Engine:
    """Stands in for an SDK agent: the contract holds it, and never looks inside."""


def _assembled(**changes: object) -> c.AssembledAgent:
    fields = dict(
        spec_hash="spec-abc123", profile=c.Profile.ASSIST, ceiling=_scope(), sdk_version="1.107.1",
        engine=_Engine(),
    )
    return c.AssembledAgent(**{**fields, **changes})


def test_spec_ref_and_assembled_agent_have_the_specs_fields():
    assert list(c.SpecRef.model_fields) == ["client_id", "name", "version", "spec_hash"]
    assert list(c.AssembledAgent.model_fields) == ["spec_hash", "profile", "ceiling", "sdk_version", "engine", "answer_signals",
                                                  "reply_tools", "conversation_tags", "output"]
    assert _assembled().answer_signals is False   # Off unless compose says the spec asks for it
    assert _assembled().output is None   # No typed answer unless the spec names one
    assert _assembled().reply_tools == ()   # None unless compose found a tool marked `reply`
    assert _assembled().conversation_tags == ()   # The ids of the spec's tag list, none unless it has one
    agent = _assembled()
    assert agent.profile is c.Profile.ASSIST and agent.ceiling == _scope()
    for field in ("client_id", "name", "version", "spec_hash"):
        with pytest.raises(ValidationError):
            _spec_ref(**{field: " "})
    with pytest.raises(ValidationError):
        _spec_ref(extra="x")
    for field in ("spec_hash", "sdk_version"):
        with pytest.raises(ValidationError):
            _assembled(**{field: ""})
    with pytest.raises(ValidationError):
        _assembled(profile="expert")


def test_the_engine_is_opaque_and_never_dumped_or_printed():
    """`engine` is typed `object`: the record never imports the SDK agent it holds (§3.3 L217). It is
    required, taken as it is (no copy, no check), and a dump or a repr leaves it out, so a composition
    report built from the record cannot try to serialize a live agent."""
    engine = _Engine()
    agent = _assembled(engine=engine)
    assert agent.engine is engine
    assert "engine" not in agent.model_dump() and "_Engine" not in repr(agent)
    assert c.AssembledAgent.model_fields["engine"].annotation is object
    with pytest.raises(ValidationError):
        c.AssembledAgent(**{k: v for k, v in dict(
            spec_hash="s", profile=c.Profile.ASSIST, ceiling=_scope(), sdk_version="1").items()})
    with pytest.raises(ValidationError):
        agent.engine = _Engine()


# ---------------------------------------------------------------------------------------------
# ContextFitter: FitRequest (compose-context.md L42, gateway-budget.md 02.53).
# ---------------------------------------------------------------------------------------------


def test_fit_request_carries_counts_and_no_messages():
    """The gateway counts conservatively (02.53) and hands context three integers, so `fit` is pure
    and no SDK message type crosses the port."""
    assert list(c.FitRequest.model_fields) == ["window", "input_tokens", "output_limit"]
    request = c.FitRequest(window=200_000, input_tokens=1_000, output_limit=4_096)
    assert (request.window, request.input_tokens, request.output_limit) == (200_000, 1_000, 4_096)
    for changes in ({"window": 0}, {"window": -1}, {"input_tokens": -1}, {"output_limit": -1},
                    {"window": 1.5}, {"input_tokens": "5"}, {"input_tokens": True}):
        with pytest.raises(ValidationError):
            c.FitRequest(**{**dict(window=10, input_tokens=1, output_limit=1), **changes})
    with pytest.raises(ValidationError):
        c.FitRequest(window=10, input_tokens=1, output_limit=1, messages=[])


# ---------------------------------------------------------------------------------------------
# UnitOfWork: Scope (state-events.md L38).
# ---------------------------------------------------------------------------------------------


def test_scope_is_a_tenant_scope_or_a_system_scope_and_never_both_by_default():
    """`Scope(client_id, tenant_id)` comes from the `Principal`; `Scope.system(client_id)` is for the
    scanner and relay only (state-events.md L38). The tenant is required, `None` meaning system, so
    a caller cannot reach system scope by leaving the tenant out."""
    assert list(c.Scope.model_fields) == ["client_id", "tenant_id"]
    tenant = c.Scope(client_id="acme", tenant_id="plant-1")
    system = c.Scope.system("acme")
    assert (system.client_id, system.tenant_id) == ("acme", None)
    assert system != tenant and system != c.Scope(client_id="acme", tenant_id="acme")
    assert len({tenant, system, c.Scope.system("acme")}) == 2  # hashable, so a scope can key a cache
    with pytest.raises(ValidationError):
        c.Scope(client_id="acme")
    for changes in ({"client_id": ""}, {"client_id": " "}, {"tenant_id": ""}, {"tenant_id": "  "}):
        with pytest.raises(ValidationError):
            c.Scope(**{**dict(client_id="acme", tenant_id="plant-1"), **changes})
    with pytest.raises(ValidationError):
        c.Scope.system(" ")
    with pytest.raises(ValidationError):
        tenant.tenant_id = None


# ---------------------------------------------------------------------------------------------
# ArtifactStore: BlobRef and ArtifactMissing (state-events.md L40, 02.12).
# ---------------------------------------------------------------------------------------------

BLOB = dict(name="k3j9x0a7q2", sha256=DIGEST, size=5)


def test_blob_ref_has_the_artifact_rows_name_hash_and_size_types():
    """02.12: "the row insert takes a `BlobRef`", so bytes always precede the row. The row keeps flat
    columns (`name`, `sha256`, `size`), and the three field types are the same objects' behaviour: a
    drift would let a ref the store issued fail at the row."""
    assert list(c.BlobRef.model_fields) == ["name", "sha256", "size"]
    for field in ("name", "sha256", "size"):
        assert repr(c.BlobRef.model_fields[field]) == repr(c.Artifact.model_fields[field]), field
    ref = c.BlobRef(**BLOB)
    row = dict(
        client_id="acme", tenant_id="plant-1", created_at=NOW, artifact_id="art-1", media_type="text/plain",
        data_class="tool_result", owner="user-1", run_id=None, tool_call_id=None,
    )
    assert c.Artifact(**row, **ref.model_dump()).name == ref.name


@pytest.mark.parametrize("changes", [
    {"name": ""}, {"name": "../etc/passwd"}, {"name": "a/b"}, {"name": ".hidden"}, {"name": "a b"},
    {"sha256": ""}, {"sha256": "ABC"}, {"sha256": DIGEST.upper()}, {"sha256": DIGEST[:-1]},
    {"size": -1}, {"size": 1.5}, {"size": "5"}, {"size": True},
])
def test_blob_ref_refuses_what_the_artifact_row_refuses(changes):
    with pytest.raises(ValidationError):
        c.BlobRef(**{**BLOB, **changes})
    with pytest.raises(ValidationError):
        c.BlobRef(**BLOB, extra="x")


def test_artifact_missing_names_the_blob_and_why():
    """02.12: a missing file or a hash mismatch is a repairable `ArtifactMissing` error."""
    for reason in ("missing", "hash_mismatch"):
        error = c.ArtifactMissing("k3j9x0a7q2", reason)
        assert (error.name, error.reason) == ("k3j9x0a7q2", reason)
        assert str(error) == f"artifact k3j9x0a7q2: {reason}"
        copy_ = pickle.loads(pickle.dumps(error))
        assert (copy_.name, copy_.reason) == ("k3j9x0a7q2", reason)
    with pytest.raises(ValueError):
        c.ArtifactMissing("k3j9x0a7q2", "corrupt")
    assert not issubclass(c.ArtifactMissing, c.KernelStop)


# ---------------------------------------------------------------------------------------------
# CapabilityDescriptor: BuildContext, CapabilityParts (spec 04 README "Contracts").
# ---------------------------------------------------------------------------------------------


async def _tool_body(action: object, ctx: object) -> object:
    return None


def _tool_spec() -> c.ToolSpec:
    class Args(BaseModel):
        query: str

    return c.ToolSpec(
        name="kb.search", version="1", input_model=Args, effect=c.EffectClass.READ, scopes=frozenset(),
        approval=c.ApprovalNever(),
    )


def test_capability_parts_fields_are_spec_04s_and_default_to_nothing():
    """Spec 04 README (later than spec 01's `tool_specs, sdk_parts`): tools, toolsets, instructions,
    processors and sdk_capabilities. The SDK objects (toolsets, processors, harness capabilities) are
    opaque (`object`). 03.14 adds opaque offline fixtures; 04.90 adds the optional verifier port."""
    assert list(c.CapabilityParts.model_fields) == [
        "tools", "toolsets", "instructions", "processors", "sdk_capabilities", "fixtures", "verifier"]
    empty = c.CapabilityParts()
    assert empty.verifier is None
    assert (empty.tools, empty.toolsets, empty.instructions, empty.processors, empty.sdk_capabilities) == (
        (), (), (), (), ())
    spec = _tool_spec()
    toolset, processor, harness = _Engine(), _Engine(), _Engine()
    parts = c.CapabilityParts(
        tools=[c.ToolBinding(spec=spec, fn=_tool_body)],
        toolsets=[c.ToolsetBinding(toolset=toolset, specs=[spec])],
        instructions=[c.Instruction(layer=3, text="Answer from the knowledge base.")],
        processors=[processor], sdk_capabilities=[harness],
    )
    assert parts.tools[0].spec == spec and parts.tools[0].fn is _tool_body
    assert parts.toolsets[0].toolset is toolset and parts.processors == (processor,)
    assert parts.sdk_capabilities == (harness,) and isinstance(parts.tools, tuple)
    assert empty.fixtures == () and parts.tools[0].fixtures == ()
    fixture = object()
    assert c.CapabilityParts(fixtures=(fixture,)).fixtures == (fixture,)
    assert c.ToolBinding(spec=spec, fn=_tool_body, fixtures=(fixture,)).fixtures == (fixture,)
    class Reader:
        async def status(self, run_id: str, principal: c.Principal) -> c.VerificationStatus:
            return c.VerificationStatus.UNVERIFIED
    reader = Reader()
    assert c.CapabilityParts(verifier=reader).verifier is reader
    with pytest.raises(ValidationError):
        c.CapabilityParts(verifier={"status": "passed"})
    # The SDK objects are held as `object`: the walk over the record reaches no SDK type.
    assert violations(reach(c.CapabilityParts)) == []


def test_bindings_and_instructions_refuse_what_cannot_work():
    spec = _tool_spec()
    with pytest.raises(ValidationError):
        c.ToolBinding(spec=spec, fn="not callable")
    with pytest.raises(ValidationError):
        c.ToolBinding(spec=None, fn=_tool_body)
    with pytest.raises(ValidationError):
        c.ToolsetBinding(specs=[spec])
    for layer in (0, 9, -1, 1.5, "3", True):
        with pytest.raises(ValidationError):
            c.Instruction(layer=layer, text="x")
    for text in ("", None):
        with pytest.raises(ValidationError):
            c.Instruction(layer=1, text=text)
    for layer in range(1, 9):  # design §10.1: layers 1 to 8
        assert c.Instruction(layer=layer, text="x").layer == layer


def test_tool_context_replaces_the_tool_spec_stub():
    """01.03 left `ToolContext` as `Any` in `ToolSpec.resolve_resource` and `lookup_outcome`
    (review 01.03 M-4); 01.05 defines it as an SDK-free Protocol with the one member the design uses,
    `deps` (§12.2 L1239, L1253), and `ToolSpec` names it."""
    assert c.ToolSpec.__pydantic_complete__ is True
    assert "agentogami.contracts.ToolContext" in reach(c.ToolSpec)
    assert "deps" in typing.get_type_hints(c.ToolContext)

    class _Ctx:
        deps = object()

    assert isinstance(_Ctx(), c.ToolContext) and not isinstance(object(), c.ToolContext)
    spec = c.ToolSpec(
        name="a.b", version="1", input_model=_tool_spec().input_model, effect=c.EffectClass.READ, scopes=frozenset(),
        approval=c.ApprovalNever(), resolve_resource=lambda args, ctx: ctx.deps,
    )
    assert spec.resolve_resource(None, _Ctx()) is _Ctx.deps


# ---------------------------------------------------------------------------------------------
# ExecutionBackend: ExecRequest, ExecLimits, ExecResult (brain-growth.md L86–88).
# ---------------------------------------------------------------------------------------------

EXEC_FILE = dict(path="data/input.csv", ref=BLOB)
EXEC_REQUEST = dict(
    op_id="op-1", image_digest=IMAGE_DIGEST, argv=("python", "-c", "print(1)"), files=(EXEC_FILE,),
    scratch_quota_bytes=1_048_576, egress_hosts=("pypi.org",),
)
EXEC_LIMITS = dict(cpus=1.0, memory_bytes=536_870_912, max_processes=64, wall_time_s=30.0, output_bytes=65_536)
EXEC_RESULT = dict(
    op_id="op-1", exit_code=0, stdout_excerpt="1\n", stderr_excerpt="", truncated=False, timed_out=False,
    scratch_files=(EXEC_FILE,), journal_ref="journal-op-1",
)


def test_exec_records_have_the_specs_fields():
    assert list(c.ExecRequest.model_fields) == [
        "op_id", "image_digest", "argv", "files", "scratch_quota_bytes", "egress_hosts"]
    assert list(c.ExecLimits.model_fields) == ["cpus", "memory_bytes", "max_processes", "wall_time_s", "output_bytes"]
    assert list(c.ExecResult.model_fields) == [
        "op_id", "exit_code", "stdout_excerpt", "stderr_excerpt", "truncated", "timed_out", "scratch_files",
        "journal_ref"]
    request = c.ExecRequest(**EXEC_REQUEST)
    assert request.argv == ("python", "-c", "print(1)") and request.files[0].ref == c.BlobRef(**BLOB)
    assert c.ExecLimits(**EXEC_LIMITS).wall_time_s == 30.0
    result = c.ExecResult(**EXEC_RESULT)
    assert result.exit_code == 0 and result.scratch_files[0].path == "data/input.csv"


@pytest.mark.parametrize("changes", [
    {"op_id": " "}, {"image_digest": "python:3.12"}, {"image_digest": "sha256:abc"}, {"image_digest": DIGEST},
    {"image_digest": "sha256:" + DIGEST.upper()}, {"argv": ()}, {"argv": ("",)}, {"argv": ["ls", 1]},
    {"scratch_quota_bytes": -1}, {"scratch_quota_bytes": 1.5}, {"egress_hosts": ("",)},
])
def test_exec_request_refuses_what_cannot_run_safely(changes):
    """The image is pinned by digest (never a mutable tag), the command is not empty, and the quota is
    a non-negative integer."""
    with pytest.raises(ValidationError):
        c.ExecRequest(**{**EXEC_REQUEST, **changes})
    with pytest.raises(ValidationError):
        c.ExecRequest(**EXEC_REQUEST, network="host")


@pytest.mark.parametrize("changes", [
    {"cpus": 0}, {"cpus": -1.0}, {"cpus": float("inf")}, {"cpus": float("nan")}, {"cpus": "1"},
    {"memory_bytes": 0}, {"memory_bytes": 1.5}, {"max_processes": 0}, {"max_processes": True},
    {"wall_time_s": 0}, {"wall_time_s": float("inf")}, {"output_bytes": 0}, {"output_bytes": "5"},
])
def test_exec_limits_are_finite_and_positive(changes):
    with pytest.raises(ValidationError):
        c.ExecLimits(**{**EXEC_LIMITS, **changes})
    missing = dict(EXEC_LIMITS)
    del missing["wall_time_s"]
    with pytest.raises(ValidationError):  # no default: a run without a wall time is a bug
        c.ExecLimits(**missing)


@pytest.mark.parametrize("changes", [
    {"op_id": ""}, {"exit_code": "0"}, {"exit_code": 0.5}, {"exit_code": True}, {"truncated": "no"},
    {"timed_out": 1}, {"journal_ref": ""}, {"scratch_files": ({"path": "", "ref": BLOB},)},
])
def test_exec_result_refuses_what_it_cannot_report(changes):
    with pytest.raises(ValidationError):
        c.ExecResult(**{**EXEC_RESULT, **changes})
    missing = {k: v for k, v in EXEC_RESULT.items() if k != "journal_ref"}
    with pytest.raises(ValidationError):  # every field is required, so none is forgotten
        c.ExecResult(**missing)


# ---------------------------------------------------------------------------------------------
# SecretResolver: SecretRef, Secret, SecretUnavailable (spec 01 L55; design §12.1 L1123, §12.2).
# ---------------------------------------------------------------------------------------------

VALUE = "hunter2-correct-horse"


def test_secret_ref_is_the_secret_name_from_the_deploy_file():
    """`SecretRef` is the `{secret: name}` reference from `deploy/<env>.yaml`: the name, never a value."""
    assert list(c.SecretRef.model_fields) == ["secret"]
    assert c.SecretRef.model_validate({"secret": "db_password"}).secret == "db_password"
    for bad in ({}, {"secret": ""}, {"secret": " "}, {"secret": "db", "value": VALUE}, {"secret": 5}):
        with pytest.raises(ValidationError):
            c.SecretRef.model_validate(bad)


def test_a_secret_never_prints_its_value():
    secret = c.Secret(VALUE)
    shown = [
        repr(secret), str(secret), f"{secret}", f"{secret!r}", "%s" % secret, "%r" % secret,
        format(secret, ">30"), repr([secret]), repr({"k": secret}), str((secret,)),
        repr(c.SecretUnavailable("db_password", "auth_failed")),
    ]
    assert [text for text in shown if VALUE in text] == []
    assert repr(secret) == "Secret('**********')" and str(secret) == "**********"
    assert secret.reveal() == VALUE


def test_a_secret_is_not_a_string_and_does_not_compare_as_one():
    secret = c.Secret(VALUE)
    assert not isinstance(secret, str) and secret != VALUE and secret == secret
    assert bool(secret) is True


def test_a_secret_refuses_what_is_not_a_secret():
    """A non-string is a bug in the adapter; an empty or blank value is a failed lookup that must not
    pass for a credential (Hermes `ErrorKind.EMPTY_VALUE`). The error never carries the value."""
    for bad in (b"hunter2", None, 5, ["hunter2"]):
        with pytest.raises(TypeError) as caught:
            c.Secret(bad)
        assert "hunter2" not in str(caught.value)
    for bad in ("", " ", "\n\t "):
        with pytest.raises(ValueError):
            c.Secret(bad)


def test_a_secret_cannot_be_serialized_pickled_or_inspected():
    """Spec 01 L55: a `Secret` never prints, serializes or enters an event. JSON refuses it, an event
    or an operation receipt (JSON values only) refuses it, pickle refuses it (so no cache, queue or
    checkpoint stores it), and it has no `__dict__` to read the value from."""
    secret = c.Secret(VALUE)
    with pytest.raises(TypeError):
        json.dumps({"k": secret})
    with pytest.raises(ValidationError):
        c.ToolOutcome(kind=c.OutcomeKind.SUCCESS, receipt={"k": secret}, model_result=None, artifact_refs=(), usage=None)
    for protocol in range(0, pickle.HIGHEST_PROTOCOL + 1):
        with pytest.raises(TypeError) as caught:
            pickle.dumps(secret, protocol=protocol)
        assert VALUE not in str(caught.value)
    with pytest.raises(TypeError):
        vars(secret)
    assert not hasattr(secret, "__dict__")
    for attribute in ("_value", "other"):
        with pytest.raises(AttributeError):
            setattr(secret, attribute, "x")
    with pytest.raises(AttributeError):
        del secret._value
    assert secret.reveal() == VALUE


def test_a_secret_copies_to_itself():
    """It is immutable, so `copy` and `deepcopy` (a record's `model_copy(deep=True)`) share it."""
    secret = c.Secret(VALUE)
    assert copy.copy(secret) is secret and copy.deepcopy([secret])[0] is secret


def test_secret_error_kinds_follow_hermes_error_kind():
    """Hermes `agent/secret_sources/base.py:ErrorKind`, without `binary_missing` (a helper-CLI failure
    this port has no use for). "A failed refresh fails the call as an auth error" (spec 01 L55)."""
    assert {kind.value for kind in c.SecretErrorKind} == {
        "not_configured", "ref_invalid", "auth_failed", "auth_expired", "network", "empty_value", "timeout",
        "internal"}
    error = c.SecretUnavailable("db_password", "auth_expired")
    assert error.name == "db_password" and error.kind is c.SecretErrorKind.AUTH_EXPIRED
    assert str(error) == "secret 'db_password' is unavailable: auth_expired"
    copy_ = pickle.loads(pickle.dumps(error))
    assert (copy_.name, copy_.kind) == ("db_password", c.SecretErrorKind.AUTH_EXPIRED)
    assert c.SecretUnavailable("db", c.SecretErrorKind.NETWORK).kind is c.SecretErrorKind.NETWORK
    with pytest.raises(ValueError):
        c.SecretUnavailable("db_password", "oops")
    assert not issubclass(c.SecretUnavailable, c.KernelStop)


# ---------------------------------------------------------------------------------------------
# Carry-over from the 01.04 review: Approval.requested_by and decided_by are names.
# ---------------------------------------------------------------------------------------------


def _approval(**changes: object) -> dict:
    fields = dict(
        approval_id="appr-1", op_id="op-1", digest=DIGEST, tool_version="1", requested_by="user-1",
        reviewers=c.ReviewerRule(roles=frozenset({"approver"}), count=1), decided_by=None, policy_revision=1,
        expires_at=DEADLINE, revision=0, status=c.ApprovalStatus.PENDING,
    )
    return {**fields, **changes}


def test_approval_requested_by_and_decided_by_are_names():
    """A blank requester or decider names nobody, so separation of duties (`not_requester`) could be
    satisfied by two blanks: both are `_Name`, and `decided_by` stays `None` until a decision."""
    assert c.Approval(**_approval()).decided_by is None
    approval = c.Approval(**_approval(decided_by="user-2", status=c.ApprovalStatus.APPROVED))
    assert (approval.requested_by, approval.decided_by) == ("user-1", "user-2")
    for field in ("requested_by", "decided_by"):
        for blank in ("", " ", "\t\n"):
            with pytest.raises(ValidationError):
                c.Approval(**_approval(**{field: blank}))
    with pytest.raises(ValidationError):
        c.Approval(**_approval(requested_by=None))
    with pytest.raises(ValidationError):
        c.Approval(**_approval(decided_by=5))
    assert c.Approval.model_fields["requested_by"].annotation is str  # the pattern is metadata
    assert "pattern" in repr(c.Approval.model_fields["requested_by"])
    assert "pattern" in repr(c.Approval.model_fields["decided_by"])


# ---------------------------------------------------------------------------------------------
# The ports are not behaviour: contracts adds no clock, I/O or SDK to import.
# ---------------------------------------------------------------------------------------------


def test_the_ports_section_sits_between_the_row_shapes_and_the_errors():
    """Placement (the manager's merge): the ports are one delimited section after `SpecSnapshot` and
    before the Errors section, so the 01.06 `AgentSpec` append at the end of the file merges cleanly."""
    source = inspect.getsource(c)
    spec_snapshot = source.index("class SpecSnapshot(")
    ports = source.index("# Ports (work item 01.05")
    errors = source.index("# Errors (spec 01 §4.1")
    assert spec_snapshot < ports < errors
    assert source.index("class AgentAssembler(") > ports and source.index("class SecretResolver(") < errors
    assert source.index("class ArtifactMissing(") > errors  # the new errors close the Errors section
