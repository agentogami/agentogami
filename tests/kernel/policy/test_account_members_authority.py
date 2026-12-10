"""Who can put a person into an account. Only the team routes (the owner's invite and removal, the person's own Join and
Leave, and the sign-in that counts as joining) write `account_members`; the host's registry only reads it at start. No brain
module, tool or model has a path to the table: a prompt-injected "invite x@evil" has no code to reach. The guard is tested by its
attack: the code that could write a membership is pinned to its callers (as pins the approval rules).
"""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
WRITES = {"invite", "accept", "remove", "set_role"}
READS = {"Membership", "MembershipRefused", "ROLES", "list_memberships", "invitations_for", "team_of", "MAX_MEMBERS", "INVITES_PER_DAY",
         "PENDING_INVITE_S", "INVITE_WINDOW_S"}
# The only modules that may import the writer: the registry's start-up read, and the team routes (slice 4) with the
# sign-in hook, which lives beside them (as open sign-up's lives in `hosts/open_signup.py`), never in the kernel's packages.
IMPORTERS = {"agentogami/hosts/identity_registry.py", "agentogami/hosts/team_routes.py"}
WRITERS = {"agentogami/hosts/team_routes.py"}


def _python_files():
    for root in ("agentogami", "clients"):
        yield from (path for path in (REPO / root).rglob("*.py") if "__pycache__" not in path.parts)


def test_only_the_registry_and_the_team_routes_import_the_membership_rows_and_only_the_routes_write_them():
    importers, writers = {}, set()
    for path in _python_files():
        name = path.relative_to(REPO).as_posix()
        if name == "agentogami/kernel/policy/account_members.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "agentogami.kernel.policy.account_members":
                importers.setdefault(name, set()).update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module == "agentogami.kernel.policy" and any(
                    alias.name == "account_members" for alias in node.names):
                importers.setdefault(name, set()).add("*module*")
            elif isinstance(node, ast.Import) and any(alias.name.startswith("agentogami.kernel.policy.account_members")
                                                      for alias in node.names):
                importers.setdefault(name, set()).add("*module*")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITES
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in ("account_members", "am")):
                writers.add(name)
    assert set(importers) <= IMPORTERS, importers
    for name, names in importers.items():
        if name not in WRITERS:
            assert names <= READS, f"{name} may only read memberships: {sorted(names - READS)}"
    assert writers <= WRITERS, writers


def test_the_brain_never_reaches_the_membership_rows():
    for path in (REPO / "clients").rglob("*.py"):
        assert "account_members" not in path.read_text(encoding="utf-8"), path
