"""Research-owned pack and read-only tool limits."""

# --------------------------------------------------------------------------- #
# Research bridge — the copied research pack and its read-only tools (authority:
# RESEARCH-BRIDGE.md; TWO-REPO-PROCEDURE §4 G5; ext/research.py;
# REFERENCE-PARAMETERS §9)
# --------------------------------------------------------------------------- #

# NET-NEW: the copy-in refuses a pack file above this size BEFORE reading it
# (FIRST-SLICE check 2 "oversized input cannot replace the active bundle").
# The published pack is ~20 MB (r17: 20.1 MB); 64 MiB leaves room for growth
# and still rejects a runaway or hostile file.
RESEARCH_PACK_MAX_BYTES: int = 64 * 1024 * 1024
# OBSERVED (HE tools/harness/snapshot.py MAX_RESULT_BYTES at 2946e2d): one tool
# result is capped at 16 KiB; hits are dropped until it fits, truncated=true.
RESEARCH_TOOL_RESULT_MAX_BYTES: int = 16 * 1024
# OBSERVED (HE snapshot.py SEARCH_LIMIT = 8, clamped to 1..30).
RESEARCH_SEARCH_LIMIT: int = 8
RESEARCH_SEARCH_LIMIT_MAX: int = 30
