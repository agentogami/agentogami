"""Private D157 discriminator: a real main-model window refusal, not bad pairs."""
from agentogami.contracts import LimitReached, LimitReason


class ContextExhausted(LimitReached):
    def __init__(self):
        super().__init__(LimitReason.CONTEXT)
