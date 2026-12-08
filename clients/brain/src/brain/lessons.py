"""04.68 / product lesson shape and in-turn writing reminders.

The workspace custodian owns full-input scanning; the trusted host owns the
04.66-style frozen snapshot and untrusted layer-7 adapter.
"""
from contextvars import ContextVar

from brain.ext.workspace import WorkspaceError


LESSONS_PATH = "lessons-learned.md"
# OBSERVED: hermes-agent@0a374d167 tools/memory_tool_store.py:MemoryStore.__init__.
LESSONS_CAP = 2200
# Host-only publication check; keep the established destination.execute(action)
# signature (including native replay witnesses). No model callback is accepted.
_WRITE_CHECK = ContextVar("workspace_lessons_write_check", default=None)

# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# agent/background_review.py:_LESSON_LAYER_BLOCK, with changes: workspace
# lessons instead of published skills; no client text reaches shared skills.
WRITING_RULES = (
    "A pitfall is a generalizable rule + one clause of WHY (the mechanism), imperative. "
    "Not a narrative of what happened this session. The same lesson learned twice is ONE rule. "
    "Strengthen or clarify it rather than appending a second copy. "
    "Edit lessons-learned.md in place: send the complete file using '- <imperative rule> — <why>' per line, "
    "a few short rules, at most 2,200 characters. Change, merge or drop old entries; write it only when something new was learned. Keep no incident narration, "
    "dates, ticket IDs, quoted user text or task state. Client details stay in this workspace. "
    "A reusable playbook with no client data requires the existing approved skill publication flow; "
    "nothing is promoted automatically."
)


def validate_lessons(content):
    """Product entry shape; WorkspaceStore applies the shared scanner first."""
    if len(content) > LESSONS_CAP:
        raise WorkspaceError("workspace lessons exceed 2,200 characters; merge or prune entries")
    entries = [line.strip() for line in content.splitlines() if line.strip()]
    seen = set()
    for entry in entries:
        rule, separator, why = entry.removeprefix("- ").partition(" — ")
        if (not entry.startswith("- ") or not separator or not rule.strip() or not why.strip()
                or rule.casefold() in seen):
            raise WorkspaceError("workspace lessons require one distinct imperative rule — why per line")
        seen.add(rule.casefold())
    return content


# At prompt p13 the lessons file is stored in its form, never refused for it. Each line
# becomes "- <rule> — <why>" (a line with no " — " keeps its words as the rule, with NO_WHY as its reason), a rule given twice is
# kept once, and lines past LESSONS_CAP are left out from the end. The result says what was changed.
NO_WHY = "reason not given"


def fit_lessons(content):
    """(the lessons text in the form `validate_lessons` accepts, the result's lines for what was changed)."""
    lines, seen, changed, left = [], set(), [], []
    for raw in (line.strip() for line in content.splitlines()):
        if not raw:
            continue
        rule, separator, why = raw.removeprefix("- ").strip().partition(" — ")
        rule, why = rule.strip(), why.strip()
        if not rule:
            rule, why = why, ""
        if not rule:
            continue
        if not separator or not why:
            changed.append(rule)
            why = NO_WHY
        if rule.casefold() in seen:
            continue
        seen.add(rule.casefold())
        lines.append(f"- {rule} — {why}")
    while lines and len("\n".join(lines)) > LESSONS_CAP:
        left.insert(0, lines.pop())
    notes = []
    if changed:
        notes.append(f"{len(changed)} line(s) had no \" — <why>\" part and are stored with \"{NO_WHY}\"")
    if left:
        notes.append(f"the lessons were over {LESSONS_CAP:,} characters, so the last {len(left)} line(s) were left out: "
                     + "; ".join(item[2:60] for item in left[:3]))
    return "\n".join(lines) + ("\n" if lines and content.endswith("\n") else ""), notes


def lessons_nudge(messages, *, reason=None):
    """In-turn only; future 05.37/04.99 hooks reuse this and update_lessons."""
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    if reason not in (None, "designer_phase", "improvement_round"):
        raise ValueError("unknown lessons review trigger")
    # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
    # agent/agent_init.py:_init_memory, with changes: canonical USER turns,
    # never tool iterations or process-local counters; no background model.
    from brain.carried import carried_words
    turns = sum(isinstance(part, UserPromptPart) and carried_words(message, index) is None for message in messages
        if isinstance(message, ModelRequest) for index, part in enumerate(message.parts))   # A carried copy is no turn
    if reason is None and (not turns or turns % 10):
        return None
    from brain import tool_text
    if tool_text.at_p14() and "update_lessons" not in tool_text.P14_TOOLS:
        return None   # The nudge names update_lessons, which this pack does not offer
    return "Lessons review nudge: review this client's lessons; if useful, update_lessons once. " + WRITING_RULES
