"""04.57/D182: an explicit operator binding, never READ bridge authority."""
from types import SimpleNamespace

import pytest

from agentogami.capabilities.exec.descriptor import descriptor
from agentogami.contracts import EffectClass, GuardViolation


def test_pip_only_from_approved_index():
    context = SimpleNamespace(config=SimpleNamespace(timeout_s=30.0), _pr=None, _installer=True)
    tools = {binding.spec.name: binding for binding in descriptor.build(context).tools}
    assert 'install_packages' in tools, 'D182 requires a separately bound governed installer'
    tool = tools['install_packages'].spec
    assert tool.effect is EffectClass.EXECUTE and tool.scopes == {'tools.execute'}
    args = tool.input_model.model_validate({'task': 'task', 'packages': [
        {'name': 'six', 'version': '1.17.0', 'sha256': 'a'*64}], 'index': 'https://example.com/simple/'})
    with pytest.raises(GuardViolation):
        tool.resolve_preconditions(args, SimpleNamespace())
    inert = descriptor.build(SimpleNamespace(config=context.config, _pr=None))
    assert {binding.spec.name for binding in inert.tools} == {'run_in_sandbox', 'run_code'}


def test_installer_task_scope_binds_exact_package_hash():
    from agentogami.capabilities.tasks.execution_scope import TaskExecutionScope
    scope = TaskExecutionScope.model_validate({'goal': 'install the reviewed helper',
        'image_digest': 'sha256:'+'1'*64, 'egress_hosts': ['example.com:443'],
        'credential_refs': [], 'package_index': 'https://example.com/simple/',
        'packages': [{'name': 'six', 'version': '1.17.0', 'sha256': 'a'*64}],
        'expires_at': '2099-01-01T00:00:00Z'})
    assert scope.packages[0].sha256 == 'a'*64


def test_installer_only_exec_composition_retains_shipped_install_binding(tmp_path):
    from pathlib import Path
    from agentogami.capabilities.exec.descriptor import ExecConfig
    from agentogami.contracts import AgentSpec, ExecLimits
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose.capabilities import CheckedCapability
    from agentogami.kernel.compose.parts import build_parts
    from agentogami.kernel.dispatch.execution import _ExecutionBinding
    client = load_client(Path(__file__).resolve().parents[2]/'examples'/'assist_minimal','dev')
    raw = client.spec.model_dump(mode='json')
    raw.update(profile='act',audience='internal')
    class NeverRun:
        async def run(self,*args):
            raise AssertionError('composition must not execute')
        async def result(self,*args):
            raise AssertionError('composition must not observe execution')
    def never_request(*args):
        raise AssertionError('composition must not construct a request')
    execution = _ExecutionBinding(NeverRun(),'isolated',ExecLimits(cpus=1.0,
        memory_bytes=64*1024*1024,max_processes=24,wall_time_s=30.0,output_bytes=4096),
        {name:never_request for name in ('run_in_sandbox','run_code','install_packages')},'dev')
    checked = CheckedCapability(descriptor=descriptor,config=ExecConfig(timeout_s=30.0),
        problems=(),version=descriptor.version,provides=descriptor.provides,
        requires=descriptor.requires,config_schema=None)
    parts = build_parts({'exec':checked},spec=AgentSpec.model_validate(raw),deploy=client.deploy,
        models={},secrets=object(),root=tmp_path,execution=execution)
    assert {binding.spec.name for binding in parts['exec'].tools} == {
        'run_in_sandbox','run_code','install_packages'}, 'installer binding requires unrelated PR or skills service'
