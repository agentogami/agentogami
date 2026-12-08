"""T04.08: a reusable lost-response fixture, counted at the destination."""

from __future__ import annotations

from importlib import import_module, util

import pytest

from agentogami.testing.db import run_async
from agentogami.testing.fakes.connector import Effect, FakeConnector, LookupResult


def _connector_kit():
    assert util.find_spec("agentogami.testing.connector_fixtures") is not None, (
        "missing shipped connector fixture template"
    )
    return import_module("agentogami.testing.connector_fixtures")


@pytest.mark.parametrize("mode,status,kinds", [
    ("WRITE_IDEMPOTENT", "succeeded", ("send", "send")),
    ("WRITE_RECONCILABLE", "succeeded", ("send", "lookup")),
    ("WRITE_UNSAFE", "unknown", ("send",)),
], ids=["idempotent", "reconcilable", "unsafe"])
def test_connector_fixture_modes(mode, status, kinds):
    kit = _connector_kit()
    connector = FakeConnector(mode)
    payload = {"note": "fixture-04.08"}
    fixture = kit.LostResponseFixture(connector=connector, key="fixture-ref", payload=payload)

    evidence = run_async(kit.check_lost_response_fixture(fixture))

    assert evidence.mode == mode and evidence.status == status
    assert evidence.calls == kinds and evidence.effects == 1
    assert connector.effects == [Effect(seq=1, key="fixture-ref", payload=payload)]
    assert tuple(call.kind for call in connector.calls) == kinds


@pytest.mark.parametrize("answer,final,kind", [
    (LookupResult("found", {"effect": 1, "key": "lookup-ref"}), False, "found"),
    (LookupResult("absent"), True, "absent"),
    (LookupResult("absent"), False, "indeterminate"),
    (LookupResult("indeterminate"), True, "indeterminate"),
    (None, True, "indeterminate"),
    ({"status": "absent", "status_code": 404}, True, "indeterminate"),
    (LookupResult("found", {"effect": 1, "key": "another-ref"}), True, "indeterminate"),
    (LookupResult("found", {"effect": 1}), True, "indeterminate"),
    (LookupResult("found"), True, "indeterminate"),
    (LookupResult("absent", {"effect": 1, "key": "lookup-ref"}), True, "indeterminate"),
    (LookupResult("unclear"), True, "indeterminate"),
    (RuntimeError("secret-lookup-credential"), True, "indeterminate"),
], ids=["match", "final-absence", "pending-absence", "unreadable", "empty", "http-404",
        "foreign-ref", "missing-ref", "missing-receipt", "contradiction", "unknown-status", "error"])
def test_connector_lookup_requires_explicit_reference_evidence(answer, final, kind):
    kit = _connector_kit()
    lookup = getattr(kit, "lookup_by_ref", None)
    assert callable(lookup), "missing shipped lookup_by_ref helper"
    calls = []

    async def destination(ref):
        calls.append(ref)
        if isinstance(answer, Exception):
            raise answer
        return answer

    result = run_async(lookup(destination, "lookup-ref", absent_is_final=final))

    assert result.kind == kind
    assert calls == ["lookup-ref"], "lookup errors must never cause hidden retries"
    assert "secret-lookup-credential" not in result.model_dump_json()
    if kind == "found":
        assert result.receipt == {"effect": 1, "key": "lookup-ref"}
