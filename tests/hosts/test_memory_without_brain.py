"""An exported agent has no `brain` package, and its memory still works. With `brain` made un-importable (a `None`
entry in sys.modules, as tests/clients/brain/test_clean_core_0549.py poisons it), the memory host, the wiring, the memory
custodian and the Postgres store import, and the file store's error the host catches is the Postgres store's own."""
import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_memory_host_wiring_custodian_and_store_import_with_the_brain_package_blocked():
    code = textwrap.dedent("""
        import sys
        sys.modules["brain"] = None   # `import brain` and `from brain.x import y` now raise ImportError
        from agentogami.capabilities.memory import pg_store
        from agentogami.hosts import memory, memory_erasure, wiring
        assert memory.WorkspaceError is pg_store.MemoryStoreError, memory.WorkspaceError
        assert hasattr(memory_erasure, "purge_memory_rows") and hasattr(wiring, "open_kernel")
        assert not [name for name, module in sys.modules.items() if name.startswith("brain.") and module is not None]
        print("ok")
    """)
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                          env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr[-2000:]
