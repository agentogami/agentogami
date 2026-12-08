"""S1 / the code sandbox for built agents (a sidecar container beside each agent).

- `server.py`: the sidecar's server (standard library only; the image copies it and runs it as PID 1).
- `sandbox_tools.py`: the helper an execute_code script imports to call the agent's read tools.
- `client.py`: the host side: frames over a Unix socket or a `docker exec` relay.
- `launcher.py`: the brain host's self-test and try-out sidecars, started and removed with the docker CLI.

The contract S2 and K build on is docs/refactor/hermes-class/S1-API.md.
"""
