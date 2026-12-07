"""The BuildSpec authoring schema's limits (HE fix plan F8; checked by `buildspec_schema.resolve()`).

A leaf module on purpose: it imports nothing, so `buildspec_schema` and the legacy `config` can both read it
without a layer or a kernel contract seeing a path to the BuildSpec. Moved verbatim from agentogami.config in
the 05.74 prep.
"""

# What one design may list (HE fix plan F8; the owner's D2, 2026-10-05), checked by
# resolve(). No harness bounds the number of child KINDS, so the count is
# NET-NEW: as many kinds as may run at once (SUBAGENT_MAX_CONCURRENT). A helper's
# instructions are always-on text for each of its runs: A-04b's always-on cap, reused.
SUBAGENT_HELPERS_MAX: int = 5        # NET-NEW (= SUBAGENT_MAX_CONCURRENT)
SUBAGENT_PROMPT_MAX_CHARS: int = 2_000  # PROPOSED (A-04b: always-on <= ~1-2 KB), reused
