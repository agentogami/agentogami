"""Brain-owned prompt and notes limits."""

# The design assistant's prompt (HE fix plan F11; the owner's D2, 2026-10-05): its own
# briefing is always-on text, so A-04b's cap, reused; the client's needs are what every
# design traces to, so a NET-NEW cap four times as large (REFERENCE-PARAMETERS §14).
BRAIN_BRIEFING_MAX_CHARS: int = 2_000  # PROPOSED (A-04b), reused
BRAIN_NEEDS_MAX_CHARS: int = 8_000     # NET-NEW

# The hosted public v1 resident system prompt cap (PLATFORM-CONTRACTS section 8), moved verbatim from agentogami/config.py.
HOSTED_SYSTEM_PROMPT_MAX_BYTES: int = 64 * 1024

# What the design assistant tells the model about helpers (the closing summary's "Helpers' limits" and propose_spec's shape hint).
# These are copies of the values the compiler and the legacy helper tool enforce, so the brain's text states the same number:
# SUBAGENT_HELPERS_MAX / SUBAGENT_PROMPT_MAX_CHARS are `agentogami.buildspec_limits` (checked by `buildspec_schema.resolve`) and the
# three bounds are `agentogami.config.SUBAGENT_*` (read by `ext/subagents.py` until 05.73 deletes it).
# `tests/retirement/test_brain_lane_repoints.py` pins every copy equal to its source.
HELPERS_MAX: int = 5                 # NET-NEW (= SUBAGENT_MAX_CONCURRENT)
HELPER_PROMPT_MAX_CHARS: int = 2_000  # PROPOSED (A-04b: always-on <= ~1-2 KB), reused
HELPER_MAX_TURNS: int = 25           # OBSERVED (goose child turn budget)
HELPER_TIMEOUT_S: float = 300.0      # OBSERVED (cline 300 000 ms child timeout)
HELPER_RETURN_TOKEN_CAP: int = 1500  # PROPOSED — ENFORCE (adk uncapped, CONF-08)
