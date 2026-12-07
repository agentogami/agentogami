"""`brain.build` declares its lost-response fixture lazily; the setup is the core test kit's (05.49, 03.25 native F3).

It is looked up at the call, as the old lazy import was, so a test that replaces `agentogami.testing.brain_build.setup` still
takes effect."""


def setup(*args, **kwargs):
    from agentogami.testing import brain_build

    return brain_build.setup(*args, **kwargs)
