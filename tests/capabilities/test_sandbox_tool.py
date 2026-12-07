"""04.53 inert EXECUTE declaration; all model commands require host dispatch."""
import importlib.util


def test_run_in_sandbox_declares_execute_task_resource_and_host_only_body():
    assert importlib.util.find_spec('agentogami.capabilities.exec.runner') is not None, '04.53 needs the governed run_in_sandbox declaration'
    from agentogami.capabilities.exec.runner import make_tool
    from agentogami.contracts import EffectClass
    from agentogami.testing.db import run_async
    from pydantic import ValidationError
    import pytest
    binding = make_tool(timeout_s=30.0)
    spec = binding.spec
    assert spec.name == 'run_in_sandbox' and spec.effect is EffectClass.EXECUTE and spec.untrusted
    args = spec.input_model.model_validate({'task': 'task-a', 'argv': ['python', '-c', 'print(1)'], 'timeout_s': 2.0})
    assert spec.resolve_resource(args, None) == 'exec:task:task-a'
    for timeout in (0, -1, float('inf')):
        with pytest.raises(ValidationError):
            spec.input_model.model_validate({'task': 'task-a', 'argv': ['true'], 'timeout_s': timeout})
    with pytest.raises(RuntimeError, match='trusted execution'):
        run_async(binding.fn(None, None))
