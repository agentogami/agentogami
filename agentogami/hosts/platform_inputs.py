"""Every fixed text the platform itself admits a run with. None of them is the client's words, so the readers of what the client
said (the Resume block, the project record, the language of the reply) leave them all out by this one list."""


def platform_inputs() -> tuple:
    from agentogami.hosts.autopilot import REPORT_INPUT, WAKE_INPUT
    from agentogami.hosts.improve_after_build import BUILT_INPUT
    from agentogami.hosts.improve_on_feedback import RAISED_INPUT
    from agentogami.hosts.promised_test import PROMISED_INPUT, UNTESTED_INPUT
    from agentogami.hosts.quality_route import ROUTE_INPUT
    from agentogami.hosts.quality_weekly_start import WEEKLY_INPUT
    return (WAKE_INPUT, REPORT_INPUT, BUILT_INPUT, RAISED_INPUT, ROUTE_INPUT, WEEKLY_INPUT, PROMISED_INPUT, UNTESTED_INPUT)
