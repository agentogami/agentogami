"""03.25 / design 10.3: the actual one-host act service factories.

This is a trusted construction plan, not a claim that a process is listening.
The production host connects these same factories; tests exercise the real app
and scanner/reconciler instead of substituting capability-present Booleans.
"""
from agentogami.kernel.compose.validation import _ActRequirements


def act_requirements():
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    from agentogami.kernel.dispatch.resolution import OperatorQueue
    from agentogami.kernel.state import make_engine
    try:
        from agentogami.hosts.approval_routes import approval_router
    except ImportError:
        approval_router = None  # optional service extra absent: act refuses
    return _ActRequirements(postgres=make_engine, approval_endpoint=approval_router,
        scanner=Scanner, reconciler=OperationRecovery, operator_queue=OperatorQueue)


def profile_requirements(profile):
    """Supply existing services for inherited requirements; unsupported ones refuse."""
    from agentogami.kernel.compose.profiles import ProfileError, load_profile
    try:
        required = load_profile(profile).requires
    except ProfileError:
        return None  # validate retains its ordinary unbuilt/broken-profile refusal.
    return act_requirements() if required else None
