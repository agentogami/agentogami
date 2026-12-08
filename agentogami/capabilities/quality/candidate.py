"""04.99/05.37, quality sections 4/5: one bounded candidate-only editor.

Operations are data, never paths, executable patches or oracle mutations. The
trusted host checks current Composer/deployment authority before publication.
"""
from typing import Annotated, Literal

from pydantic import Field

from agentogami.contracts import AgentSpec, ModelRoleSpec, SpecRef
from .models import Digest, Frozen, Name, QualityScope, Text
from .workspace_arg import HostWorkspace


class InstructionsEdit(Frozen):
    kind: Literal['instructions']
    text: Text
    reason: Text


class ModelRoleEdit(Frozen):
    kind: Literal['model_role']
    role: Name
    value: ModelRoleSpec
    reason: Text


CandidateOperation = Annotated[InstructionsEdit | ModelRoleEdit, Field(discriminator='kind')]


class CandidateRequest(Frozen):
    workspace_id: HostWorkspace = None   # The run's own, filled by the host (`workspace_arg`)
    task: Name
    base: SpecRef
    parent: Digest | None
    # NET-NEW defensive bound on one atomic edit, not an improvement-round cap.
    operations: tuple[CandidateOperation, ...] = Field(min_length=1, max_length=32, strict=False)


class CandidateRecord(Frozen):
    candidate_id: Digest
    scope: QualityScope
    request: CandidateRequest
    spec: AgentSpec
    spec_hash: Digest
    operations_sha256: Digest
    base_proof_sha256: Digest
    op_id: Name
    idempotency_key: Name
    action_digest: Digest
    run_id: Name
    generation: int = Field(ge=0)


def transform(base: AgentSpec, operations: tuple[CandidateOperation, ...]) -> AgentSpec:
    """Return a fresh AgentSpec. No mutable artifact or build binding is written."""
    from agentogami.kernel.compose.load import names_a_file
    if names_a_file(base.instructions):
        raise ValueError('candidate artifact copying is not implemented')
    raw = base.model_dump(mode='json')
    touched = set()
    for operation in operations:
        target = (operation.kind, operation.role if type(operation) is ModelRoleEdit else '')
        if target in touched:
            raise ValueError('candidate contains duplicate edit targets')
        touched.add(target)
        if type(operation) is InstructionsEdit:
            if names_a_file(operation.text):
                raise ValueError('candidate artifact copying is not implemented')
            raw['instructions'] = operation.text
        elif type(operation) is ModelRoleEdit:
            if operation.role not in base.models:
                raise ValueError('candidate model role is unavailable')
            raw['models'][operation.role] = operation.value.model_dump(mode='json')
        else:
            raise ValueError('unsupported candidate operation')
    return AgentSpec.model_validate(raw)
