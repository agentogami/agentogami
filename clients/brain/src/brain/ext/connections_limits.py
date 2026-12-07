"""Connections-owned tester and DB-policy limits (authority: VAULT-AND-CONNECTORS.md sections 6-7;
ext/connections.py). Moved verbatim from agentogami.config in the 05.74 prep; same labels, same values."""

# NET-NEW: bound on ONE connector probe round-trip — a hung endpoint must not
# pin the interview (a test is a ping, not a job; contrast TOOL_EXEC_TIMEOUT_S).
CONNECTION_TEST_TIMEOUT_S: float = 10.0
# PROPOSED (VAULT §7.2 fixes the default row cap for user-approved sampling).
DB_SAMPLE_ROW_CAP: int = 20
