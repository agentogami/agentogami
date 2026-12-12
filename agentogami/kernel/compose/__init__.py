"""Compose: the only builder of kernel agents (design section 4.1 L225, section 4.3 L311, section 4.6
L363-367; spec 02 compose-context.md; work item 02.90, the skeleton).

- `load_agent_spec`, `load_deploy`, `spec_hash` (`load.py`): `agent.yaml` and `deploy/<env>.yaml` read
  and validated, and the spec's content hash;
- `DeploySpec` and its records, `period_allowances` (`deploy.py`): the deploy file's stage-2 schema,
  on which 02.55 ships `deploy/dev.yaml`;
- `collect_bindings`, `gather_bindings` (`tools.py`): the client's `@tool(ToolSpec)` tools and its legacy
  tools through 02.72's adapter (02.02 part a), by import path, raising or reporting;
- `validate`, `ValidationReport`, `Refusal` (`validation.py`): the section 10.3 rules over a spec and a
  deploy file, pure, every refusal at once, and the warnings that are reported and not refused (02.91,
  02.92);
- `load_profile`, `ResolvedProfile`, `RunLimitNumbers` (`profiles.py`): the packaged `profiles/assist.yaml`
  and `act.yaml`, each stacked on the one before, with the default limits for what an AgentSpec
  omits (02.92);
- `build_engine` (`engine.py`): the PydanticAI `Agent`, the kernel capability first, every toolset
  guarded, the model governed, instrumentation off;
- `check_composition`, `composition_report`, `CompositionReport` (`construction.py`): the production
  construction check `build_engine` and `Composer.check` run, and the report of what an agent runs with,
  `agentogami.kernel` first (02.93, A3);
- `scan_client`, `ClientCheck`, `ScanProblem` (`scan.py`): the client scan of design section 4.5 L353, and the
  kernel's own construction scan (`scan_tree`) (02.93);
- `load_capability`, `load_capabilities`, `CapabilityRefused` (`capabilities.py`, 04.01): a capability's descriptor
  imported by id from the catalog map the host gives (`Composer(catalog=...)`), only for the ids a spec enables, and
  refused when it cannot be loaded. Compose never imports `agentogami.capabilities` (`.importlinter`);
- `Composer` (`composer.py`): the contracts' `AgentAssembler`: `validate` gives the report, `register`
  refuses a spec with a refusal and writes the spec snapshot once per hash, `assemble` builds the agent
  from it, `composition_report` reports it.

Compose imports the kernel components below it and never runtime or hosts (`.importlinter`): runtime
receives built agents through the `AgentAssembler` port. Not built here: the BuildSpec compile
(`agentogami/buildspec_compile.py`, 02.94) and the CLI `agentogami check` (`hosts/check.py`, 02.46, on this
package's loaders, `validate` and `scan_client`); the `research` and `operator` profiles are spec 04's.
"""

from agentogami.kernel.compose.composer import CeilingPort, Composer
from agentogami.kernel.compose.compaction import build_compaction
from agentogami.kernel.compose.construction import CompositionReport, check_composition, composition_report
from agentogami.kernel.compose.deploy import (
    DeployBudgetSpec,
    DeployModelSpec,
    DeploySpec,
    GoogleAllowSpec,
    GoogleSpec,
    QaPersonSpec,
    IdentitySpec,
    PricesSpec,
    ProviderSpec,
    StateSpec,
    TokenSpec,
    period_allowances,
)
from agentogami.kernel.compose.engine import build_engine
from agentogami.kernel.compose.load import load_agent_spec, load_deploy, spec_hash
from agentogami.kernel.compose.profiles import ProfileError, ProfileNotBuilt, ResolvedProfile, RunLimitNumbers, load_profile
from agentogami.kernel.compose.scan import ClientCheck, ScanProblem, scan_client
from agentogami.kernel.compose.tools import collect_bindings
from agentogami.kernel.compose.validation import Refusal, ValidationReport, validate

__all__ = [
    "CeilingPort",
    "ClientCheck",
    "Composer",
    "CompositionReport",
    "DeployBudgetSpec",
    "DeployModelSpec",
    "DeploySpec",
    "GoogleAllowSpec",
    "GoogleSpec",
    "QaPersonSpec",
    "IdentitySpec",
    "PricesSpec",
    "ProfileError",
    "ProfileNotBuilt",
    "ProviderSpec",
    "Refusal",
    "ResolvedProfile",
    "RunLimitNumbers",
    "ScanProblem",
    "StateSpec",
    "TokenSpec",
    "ValidationReport",
    "build_compaction",
    "build_engine",
    "check_composition",
    "collect_bindings",
    "composition_report",
    "load_agent_spec",
    "load_deploy",
    "load_profile",
    "period_allowances",
    "scan_client",
    "spec_hash",
    "validate",
]
