"""Who may record what an unknown write did, and that nothing but a person's HTTP request reaches it. The journey (a
person's answer, another person's 404, a wrong digest's 409, the resume and the model's reading) is
tests/hosts/test_draft_trial_journey.py::test_the_person_records_what_an_unknown_write_did_and_the_conversation_goes_on_without_a_resend."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.contracts import NotFound, Principal, PrincipalKind
from agentogami.hosts.unknown_routes import _may_act
from agentogami.testing.db import run_async

ROOT = Path(__file__).resolve().parents[2]


class _Refusing:
    """An authority and a unit of work that must never be reached: the kind check refuses first."""
    async def current(self, *args):
        raise AssertionError("a service, a trigger or a model is refused before any identity read")


@pytest.mark.parametrize("kind", [PrincipalKind.SERVICE, PrincipalKind.TRIGGER])
def test_no_service_trigger_or_platform_wake_may_record_an_outcome(kind):
    actor = Principal(client_id="c", tenant_id="t", subject_id="u1", kind=kind, scopes=frozenset({"operator"}))
    with pytest.raises(NotFound):
        run_async(_may_act(SimpleNamespace(session=None), _Refusing(), actor, "run_x"))


def test_only_the_host_routes_and_the_operator_command_reach_the_resolution_writer():
    """No tool, capability or brain module names the resolution writer or these routes: a model can reach them only with a
    person's bearer token, which it never holds."""
    allowed = {"agentogami/kernel/dispatch/resolution.py", "agentogami/kernel/dispatch/reconciliation.py",
               "agentogami/hosts/reconcile.py", "agentogami/hosts/unknown_routes.py", "agentogami/hosts/api.py",
               "agentogami/hosts/staff_desk.py",   # the staff's own route for a live agent's visitors, behind the same person's token
               "agentogami/hosts/wiring.py", "agentogami/hosts/requirements.py", "agentogami/contracts.py"}
    found = set()
    for base in ("agentogami", "clients"):
        for path in (ROOT / base).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or rel in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            names |= {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                      for alias in node.names}
            modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
            if names & {"resolve_operation", "unknown_router", "OperatorQueue"} or "agentogami.hosts.unknown_routes" in modules:
                found.add(rel)
    assert found == set(), found
