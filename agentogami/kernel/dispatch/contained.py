"""A contained tool's uncertain outcome is a failed call. Driver-free (no SQLAlchemy), so the public capability
(`dispatch.capability`, reachable from `agentogami.api`) and the recovery cycle (`dispatch.reconciliation`) share one rule."""
from agentogami.contracts import EffectClass, OutcomeKind, ToolOutcome


# What the model reads of a contained tool whose outcome the lookup could not tell: the stable code (a one-word `error`, as
# the attempts log reads codes) and a fixed sentence, never the error's own text (its class and traceback are logged).
CONTAINED_FAILURE = {"ok": False, "error": "tool_failed",
                     "reason": "The call failed inside the platform and changed nothing outside it. Try again, or take another way."}


def settle_contained(tool, outcome):
    """`outcome` as recorded. A contained WRITE_RECONCILABLE tool's effects are the platform's own records, with nothing
    outside to reconcile, so an outcome its lookup left uncertain (in the call, or in recovery after its worker died) is a failed
    call the model reads and the run goes on from: its operation is `failed` and its resource free. Every other tool's is unchanged."""
    if (outcome.kind is OutcomeKind.UNCERTAIN and tool.contained is True
            and tool.effect is EffectClass.WRITE_RECONCILABLE):
        return ToolOutcome.no_effect_failure(model_result=CONTAINED_FAILURE)
    return outcome
