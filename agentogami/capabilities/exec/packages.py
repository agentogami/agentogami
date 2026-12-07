"""04.57 / D182; design7.3: exact package proposals carry no install authority."""
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentogami.contracts import ApprovalWhen, EffectClass, ToolBinding, ToolSpec
from .runner import execution_conditions, execution_asks


class PackagePin(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    name: str = Field(pattern=r'^[a-z0-9]+(?:-[a-z0-9]+)*$', max_length=128)
    version: str = Field(pattern=r'^[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+|\.post[0-9]+)?$', max_length=64)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class InstallPackages(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    task: str = Field(min_length=1)
    index: str = Field(min_length=1, max_length=2048)
    packages: list[PackagePin] = Field(min_length=1, max_length=32)

    @model_validator(mode='after')
    def unique(self):
        if len({pin.name for pin in self.packages}) != len(self.packages):
            raise ValueError('package lock names must be unique')
        return self


def make_tool(*, timeout_s):
    async def install_packages(action, context):
        """Install the exact reviewed wheel lock offline in the task sandbox."""
        raise RuntimeError('install_packages requires trusted execution dispatch')
    return ToolBinding(spec=ToolSpec(name='install_packages', version='1', input_model=InstallPackages,
        effect=EffectClass.EXECUTE, scopes=('tools.execute',),
        approval=ApprovalWhen(predicate=execution_asks), resolve_preconditions=execution_conditions,
        resolve_resource=lambda args, context: 'exec:task:' + args.task,
        timeout_s=timeout_s, untrusted=True), fn=install_packages)
