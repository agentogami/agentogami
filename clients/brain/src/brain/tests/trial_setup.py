"""`brain.trial_tools` declares try_draft's lost-response fixture lazily; the setup is the core test kit's (RF-18b, review I2).

Looked up at the call, as `proposal_setup` is, so importing the tool declaration never creates a workspace or a host."""


def setup(*args, **kwargs):
    from agentogami.testing import brain_draft_trial

    return brain_draft_trial.setup(*args, **kwargs)
