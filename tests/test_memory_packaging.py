"""04.65 memory and its reused 04.48 helpers import from the actual wheel."""
import subprocess
import sys
from pathlib import Path

import pytest

from test_packaging import wheel

# 05.49: `agentogami.hosts.memory` still imports the workspace store (`brain.ext.workspace`), which is the brain package's
# until the hosts that read it move behind a plug-in seam (tests/fixtures/core_imports_brain.txt lists them), so the isolated
# import of the wheel finds the brain package's source beside it.
BRAIN_SRC = Path(__file__).resolve().parents[1] / "clients" / "brain" / "src"


@pytest.mark.slow
def test_memory_wheel_ships_and_imports_reused_file_helpers(wheel):
    required = {"agentogami/capabilities/memory/descriptor.py", "agentogami/capabilities/memory/adapter.py",
        "agentogami/capabilities/memory/ports.py", "agentogami/capabilities/tasks/file_text.py",
        "agentogami/capabilities/tasks/workspace.py", "agentogami/hosts/memory.py", "agentogami/testing/memory.py"}
    assert not required - set(wheel.namelist()), "memory's reused file tools must ship with the capability"
    script = "\n".join(("import sys", "sys.path.insert(0, " + repr(str(wheel.filename)) + ")",
        "sys.path.append(" + repr(str(BRAIN_SRC)) + ")",
        "import agentogami", "assert agentogami.__file__.startswith(" + repr(str(wheel.filename)) + ")",
        "from agentogami.capabilities.memory.descriptor import descriptor",
        "from agentogami.capabilities.memory.adapter import ReadInput, EditInput",
        "from agentogami.hosts.memory import MemoryHost", "print('wheel memory imports passed')"))
    result = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
