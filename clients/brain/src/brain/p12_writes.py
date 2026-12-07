"""WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, structural rules 3, 4, 5 and 10): update_project and propose_agent_ops as a
prompt-p12 process declares them, with p12's arguments: section tried, a tried line's evidence and the record stamp
(`project_record.ProjectArgsP12`, `designer_ops.OpsRequestP12`).

Their names, bodies, guards, destinations and descriptions are the p11 declarations' own (brain/document_tools.py,
brain/designer_tools.py); only the input model differs, so p11's schemas stay byte for byte. brain/kernel.py offers these two in place
of p11's only at p12. They live in this module, not beside p11's, because a tool module declares each tool name once (compose's
`tools-import` rule): this module is never named in `tools.modules`.
"""
from __future__ import annotations

import dataclasses
import inspect
from contextlib import contextmanager

from agentogami.api import NativeToolLostResponseFixture
from brain import designer_tools, document_tools
from brain.designer_ops import OpsRequestP12
from brain.project_record import ProjectArgsP12
from brain.tool_text import describe

def _offered(binding):
    """`binding` with its native lost-response fixtures retagged: the fixture's setup is p11's (it builds its case around the p11
    declaration's spec and body), so the case it yields carries THIS binding's own spec and callback, which is what the host registers
    at p12 and what the conformance kit's `agentogami test` compares (agentogami/testing/lost_response.py: the yielded case must have the
    declared spec and callback). Review of the p12 default: `agentogami test` on the brain failed that comparison at p12 until this."""
    def retag(declared):
        original = declared.setup

        @contextmanager
        def setup(**ports):
            with original(**ports) as current:
                if current.spec.name != declared.spec.name:
                    # a setup that built another tool's case must not be passed off as this tool's (review of 92997556)
                    raise ValueError(f"the lost-response setup of {declared.spec.name!r} yielded the case of {current.spec.name!r}")
                yield dataclasses.replace(current, spec=declared.spec, callback=declared.callback)
        return dataclasses.replace(declared, setup=setup)
    return binding.model_copy(update={"fixtures": tuple(retag(fixture) if isinstance(fixture, NativeToolLostResponseFixture) else fixture
                                                         for fixture in binding.fixtures)})


# the p11 declarations are reached through their modules, so this module holds exactly one binding per name
update_project_p12 = _offered(describe(document_tools._binding("update_project", inspect.getdoc(document_tools.update_project.fn) or "",
                                                                model=ProjectArgsP12)))

_P12_SPEC = type(designer_tools.propose_agent_ops.spec)(**{**dict(designer_tools.propose_agent_ops.spec), "input_model": OpsRequestP12})
propose_agent_ops_p12 = _offered(designer_tools.propose_agent_ops.model_copy(update={"spec": _P12_SPEC, "fixtures": tuple(
    dataclasses.replace(fixture, spec=_P12_SPEC) if isinstance(fixture, NativeToolLostResponseFixture) else fixture
    for fixture in designer_tools.propose_agent_ops.fixtures)}))
