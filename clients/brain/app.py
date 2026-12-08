"""clients/brain/app.py: the brain's entry point (release.md row 05.49; design 12.1 `app.py`).

    python clients/brain/app.py            # the host, serving this folder's agent.yaml and deploy/<env>.yaml

It starts the core's one host (`python -m agentogami.hosts`) with `AGENTOGAMI_CLIENT_ROOT` set to this folder and `src/` on
`PYTHONPATH` (the package works from a checkout, installed or not). It imports
nothing from agentogami (the client rule: a client's modules import only `agentogami.api`, and `agentogami.api` does not
expose the host's `main`); the host process puts this folder and its `src/` on `sys.path` itself.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> None:
    os.environ.setdefault("AGENTOGAMI_CLIENT_ROOT", str(ROOT))
    # the host imports this package (src/brain) before it puts the client on its path: from a checkout, without an install
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)
    os.execv(sys.executable, [sys.executable, "-m", "agentogami.hosts", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    main()
