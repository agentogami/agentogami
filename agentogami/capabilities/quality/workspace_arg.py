"""The workspace a quality tool acts on is the run's own, filled by the host.

Live uc22 (2026-11-20): eleven quality tools required `workspace_id`, an id only the platform knows; the brain guessed it or asked
the client for it. Now each quality request's `workspace_id` is optional and absent from the schema the model reads
(`HostWorkspace`). When a call is prepared the host reads the run's verified workspace (`_BoundQuality.run_workspace`) and binds
it, in the write's resource key and, under `workspace_id`, in its hashed preconditions, which its approval and its operation row
keep. Every later step reads that binding (`bound_args`, `bound_workspace`), never the model's text. A model-given id that is not
the run's is refused by name before anything is admitted, and logged: it never selects another workspace.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Annotated

from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

# Optional, validated as before (1 to 128 characters), and left out of the JSON schema a model is offered.
HostWorkspace = SkipJsonSchema[Annotated[str, Field(min_length=1, max_length=128)] | None]

OTHER_WORKSPACE = ("workspace_id is not this conversation's agent: leave it out, the quality tools act on this conversation's own "
                   "agent. Nothing was saved or started")
NO_RUN_WORKSPACE = ("this run has no workspace: the quality tools work only in an agent's own design conversation; nothing was "
                    "started or saved")

log = logging.getLogger(__name__)


class WorkspaceRefused(ValueError):
    """A quality call's workspace refused while it is prepared: dispatch shows `model_reason` (`capability._named_reason`)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.model_reason = reason


def prepared_workspace(publication, args, tool):
    """The workspace a quality call's preparation binds: the run's own, read by the host. `args.workspace_id`, when the model
    gave one, must be that workspace. A host that cannot read the run's workspace (a composition made only to assemble tools)
    keeps the model's id, which its publication check verifies against the run, as before ."""
    read = getattr(publication, 'run_workspace', None)
    own = None if read is None else read()
    given = args.workspace_id
    if own is None:
        if given is None:
            raise WorkspaceRefused(NO_RUN_WORKSPACE)
        return given
    if given is not None and given != own:
        log.warning('quality tool named another workspace, refused: tool %s, run workspace %s', tool, own)
        raise WorkspaceRefused(OTHER_WORKSPACE)
    return own


def bound_workspace(prepared):
    """The workspace a prepared quality action, or its stored operation, binds: its preconditions', else its arguments'
    (a call prepared before whose model-given id the publication check verified)."""
    preconditions = getattr(prepared, 'preconditions', None)
    bound = preconditions.get('workspace_id') if isinstance(preconditions, Mapping) else None
    return bound if isinstance(bound, str) else prepared.args.get('workspace_id')


def bound_args(prepared):
    """A quality action's arguments (a plain dict) with the workspace its preparation bound, in place of the model's (left out,
    or the same id)."""
    from .models import plain
    args = dict(plain(prepared.args))
    wid = bound_workspace(prepared)
    if wid is not None:
        args['workspace_id'] = wid
    return args
