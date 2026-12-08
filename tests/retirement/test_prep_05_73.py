"""05.73: the package root keeps only the version.

The 05.73 prep guards (the retained hosts and `ext/workspace.py` no longer import `ext/server.py` or `ext/streams.py`; the admin helpers
in `hosts/admin_projection.py` equal the `ext/server.py` originals; one `StreamHub`) were scaffolding for the deletion and retire with
it: the deleted modules cannot be imported (import-linter and `tests/test_import_contracts.py` forbid the layers that remain), and
`ext/workspace_hub.py` is the only hub. What stays is the plain check below."""
from __future__ import annotations


def test_the_package_root_keeps_only_the_version() -> None:
    import types

    import agentogami

    assert agentogami.__all__ == ["__version__"]
    assert [n for n, v in vars(agentogami).items() if not n.startswith("_") and n != "annotations" and not isinstance(v, types.ModuleType)] == []
