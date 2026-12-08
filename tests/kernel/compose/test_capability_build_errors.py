"""A capability's build failure is reported without its text, except a missing module's name (ModuleNotFoundError)."""

import pytest

from compose_harness import EXAMPLE, composer
from test_capability_assembly import PartsDescriptor, _catalog, _spec
from agentogami.contracts import Profile, SpecRejected
from agentogami.kernel.state import SqlUnitOfWorkFactory

SECRET = "sk-live-0123456789-credential"
GENERIC = ["capability alpha: invalid build or capability parts"]


def _raise(error):
    def build(context):
        raise error
    return build


def _import_error(name):
    return ImportError(f"cannot import name 'x' from '{name}' ({SECRET})", name=name)


@pytest.mark.postgres
@pytest.mark.parametrize(("error", "refusals"), [
    (ModuleNotFoundError("No module named 'pathspec'", name="pathspec"),
     ["capability alpha: missing dependency pathspec"]),
    (ModuleNotFoundError(f"No module named 'vendor.sub_pkg' ({SECRET})", name="vendor.sub_pkg"),
     ["capability alpha: missing dependency vendor.sub_pkg"]),
    (_import_error("installed_but_incompatible"), GENERIC),
    (ImportError(f"broken {SECRET}"), GENERIC),
    (ModuleNotFoundError(SECRET), GENERIC),
    (ModuleNotFoundError("x", name=f"not a module name {SECRET}"), GENERIC),
    (ModuleNotFoundError("x", name="x" * 300), GENERIC),
    (RuntimeError(SECRET), GENERIC),
    (ValueError(SECRET), GENERIC),
], ids=["module-not-found", "dotted-name", "incompatible-import", "import-error-no-name", "mnf-no-name",
         "name-is-text", "name-too-long", "runtime", "value"])
def test_build_failure_discloses_only_a_missing_dependency_name(compose_db, monkeypatch, error, refusals):
    descriptor = PartsDescriptor("alpha", _raise(error))
    catalog = _catalog(monkeypatch, alpha=descriptor)
    spec = _spec("alpha").model_copy(update={"profile": Profile.ACT})

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), catalog=catalog, client_root=EXAMPLE)
        reference = await made.register(spec)
        with pytest.raises(SpecRejected) as refused:
            await made.assemble(reference)
        assert refused.value.report["refusals"] == refusals
        assert SECRET not in repr(refused.value.report) and SECRET not in str(refused.value)
        assert descriptor.calls == 1

    compose_db.run(go)
