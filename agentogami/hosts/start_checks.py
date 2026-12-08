"""The host's start checks, before any database (`python -m agentogami.hosts`, `__main__.py` steps 2 and 3), in one place,
so the agent appliance's model screen checks a changed agent with exactly what the host's next start will check
(Docker feature step 4; the step's review, I2).

`check_start` raises what `hosts/refusals.py` turns into one line: `SettingsError` from the deploy file's environment or a
client's services, `SpecRejected` with `validate`'s report (the task sandbox's execution binding and the verified skill
pins included, as `hosts/wiring.py:open_kernel` assembles them). The client's folder must already be on `sys.path`
(`put_client_on_path`), since `validate` imports the spec's tool modules.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import SecretResolver, SpecRejected
from agentogami.hosts.client import ClientFiles, check_environment
from agentogami.hosts.settings import HostSettings
from agentogami.kernel.compose import validate

__all__ = ["check_start"]


def check_start(settings: HostSettings, client: ClientFiles, environ: Mapping[str, str] | None,
                secrets: SecretResolver) -> Any:
    """The checks a start makes before any database; returns the configured task sandbox (None without one)."""
    check_environment(client)
    from agentogami.hosts.services import check_client_services
    check_client_services(settings, client)  # a client's services refuse a start they cannot serve (SettingsError)
    from agentogami.hosts.requirements import profile_requirements
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    sandbox = configured_task_sandbox(environ)
    execution = None if sandbox is None else sandbox.bind(units=None, fence=None, artifacts=None,
        clock=None, execution_scope=None, environment=client.deploy.environment)
    from agentogami.hosts.code_sandbox import configured_code_sandbox
    code_sandbox = configured_code_sandbox(environ)   # S1 / checked with the same binding the host builds
    if code_sandbox is not None:
        execution = code_sandbox.bind(execution, client.deploy.environment)
    verdict = validate(client.spec, client.deploy, catalog=CATALOG,
                       act_requirements=profile_requirements(client.spec.profile),
                       execution=execution, _client_root=client.root)
    if client.spec.skills:
        # Pinned skills are verified at the client root, as host assembly does (wiring.py: review_skill_pins and
        # verified_skill_report); pure validation alone always refuses them (the brain's playbooks).
        from agentogami.kernel.compose.skill_pins import review_skill_pins, verified_skill_report
        verdict = verified_skill_report(verdict, review_skill_pins(
            client.spec, root=client.root, env=client.deploy.environment, secrets=secrets))
    if not verdict.ok:
        raise SpecRejected(verdict.as_report())
    return sandbox
