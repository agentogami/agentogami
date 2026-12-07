"""T05.17 / T05.38c: every tool the packaged brain holds, module and capability alike, has a classification in the census.

The census (agentogami/testing/brain_census.CLASSES) states each tool's effect and approval. The assembled production
composition is compared with it both ways: an unclassified tool, a classified tool the brain no longer has, and a tool
whose class drifted all fail. The designer's own tools are named here so a new one cannot slip in unclassified."""
from pathlib import Path

import httpx
import pytest
from tests.clients.test_brain_client import (BRAIN, _brain_secrets, _offline_brain_client, _offline_sandbox, brain_db)  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel

from agentogami.testing.brain_census import CLASSES, classification_problems
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async



def assembled_specs(brain_db, tmp_path: Path):
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def scenario():
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [Text('ok')])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, _offline_brain_client(), http_client=http, _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(tmp_path / 'workspaces')) as kernel:
                    return await kernel.composer.assemble(kernel.spec_ref)

    from agentogami.kernel.dispatch import KernelToolCapability
    engine = run_async(scenario()).engine
    [capability] = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    return {spec.name: spec for spec in capability.registry.specs}


@pytest.mark.postgres
def test_designer_tool_census_classes(brain_db, tmp_path):
    """T05.38c: every tool in the assembled brain is classified, and the designer's tools have exactly their declared class."""
    specs = assembled_specs(brain_db, tmp_path)
    assert classification_problems(specs) == []
    designer = {
        'record_connection_need': ('write_idempotent', 'never'), 'test_connection': ('read', 'never'),
        'introspect_database': ('read', 'never'), 'propose_connector': ('write_idempotent', 'never'),
        'propose_domain_tool': ('write_idempotent', 'never'), 'propose_pages': ('read', 'never'),
        'ingest_pages': ('write_unsafe', 'never'), 'ingest_document': ('write_unsafe', 'never'),
        'remove_source': ('write_unsafe', 'never'),   # P70
        'get_page_selection': ('read', 'never'), 'propose_cases': ('write_idempotent', 'never'),
        'eval_run': ('write_reconcilable', 'never'),   # (p13 holds no run_agent_test, its older name)
        'propose_agent_ops': ('write_idempotent', 'never'),
    }
    assert {name: CLASSES[name] for name in designer} == designer
    assert {name: (specs[name].effect.value, specs[name].approval.kind) for name in designer} == designer


def test_an_unclassified_misclassified_or_missing_tool_is_a_census_problem():
    # the version is named: the census follows the process's prompt (p12 by default since 2026-11-19), CLASSES is p11's
    from types import SimpleNamespace as NS
    real = {name: NS(effect=NS(value=effect), approval=NS(kind=approval)) for name, (effect, approval) in CLASSES.items()}
    assert classification_problems(real, 'p11') == []
    extra = {**real, 'sneaky_tool': NS(effect=NS(value='read'), approval=NS(kind='never'))}
    assert classification_problems(extra, 'p11') == ['sneaky_tool: not classified in the census']
    drift = {**real, 'ingest_pages': NS(effect=NS(value='write_idempotent'), approval=NS(kind='never'))}
    assert classification_problems(drift, 'p11') == ["ingest_pages: census says ('write_unsafe', 'never'), the tool is ('write_idempotent', 'never')"]
    gone = {name: spec for name, spec in real.items() if name != 'propose_connector'}
    assert classification_problems(gone, 'p11') == ['propose_connector: classified but the brain does not hold it']


def test_rf22_the_census_follows_the_prompt_version():
    """RF-22: p11 holds update_project; the p10 rollback holds design_decision, write_adr and update_briefing instead."""
    from types import SimpleNamespace as NS
    from agentogami.testing.brain_census import P10_ONLY_CLASSES, classes_for
    p11 = {name: NS(effect=NS(value=e), approval=NS(kind=a)) for name, (e, a) in CLASSES.items()}
    assert classification_problems(p11, 'p11') == [] and CLASSES['update_project'] == ('write_idempotent', 'never')
    assert not set(P10_ONLY_CLASSES) & set(CLASSES)
    p10 = {name: NS(effect=NS(value=e), approval=NS(kind=a)) for name, (e, a) in classes_for('p10').items()}
    assert classification_problems(p10, 'p10') == [] and 'update_project' not in p10
    assert classification_problems(p10, 'p11') == ['design_decision: not classified in the census',
        'update_briefing: not classified in the census', 'write_adr: not classified in the census',
        'update_project: classified but the brain does not hold it']



def test_ws_a_the_census_holds_the_project_reads_only_at_p12():
    """WS-A: project_list and project_read are classified READ / never for p12 only; at p11 holding one is a census problem."""
    from types import SimpleNamespace as NS
    from brain import project_files, trial_tools
    from agentogami.testing.brain_census import P12_ONLY_CLASSES, classes_for
    # RF-18b: and try_draft, the trial of the unbuilt draft (READ, never asked; p12 only)
    real = {binding.spec.name: binding.spec for binding in (project_files.project_list, project_files.project_read,
                                                            trial_tools.try_draft)}
    assert {name: (spec.effect.value, spec.approval.kind) for name, spec in real.items()} == P12_ONLY_CLASSES
    p12 = {name: NS(effect=NS(value=e), approval=NS(kind=a)) for name, (e, a) in classes_for('p12').items()}
    assert classification_problems(p12, 'p12') == []
    assert classification_problems(p12, 'p11') == ['project_list: not classified in the census',
                                                   'project_read: not classified in the census',
                                                   'try_draft: not classified in the census']
