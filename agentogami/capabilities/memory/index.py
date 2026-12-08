"""04.66 / / design 10.1: bounded, frozen session memory data."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentogami.kernel.events.untrusted import maybe_wrap_untrusted

# OBSERVED: hermes-agent@0a374d167 tools/memory_tool_store.py:MemoryStore.__init__.
INDEX_CAPS = {"user": 1375, "tenant": 2200}


class IndexRevision(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    path: str
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)
    run_id: str
    person: str
    client_id: str
    tenant_id: str
    previous: str | None


class IndexFile(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    revision: IndexRevision | None
    content: str
    truncated: bool


class SessionIndex(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    format: Literal[1]
    client_id: str
    tenant_id: str
    subject_id: str
    session_id: str
    user: IndexFile
    tenant: IndexFile

    @model_validator(mode="after")
    def bounded_owned(self):
        for folder, cap in INDEX_CAPS.items():
            entry = getattr(self, folder)
            row = entry.revision
            if (len(entry.content) > cap or (row is None and (entry.content or entry.truncated))
                    or (row is not None and (row.path.casefold() != "memory.md"
                        or row.client_id != self.client_id or row.tenant_id != self.tenant_id
                        or (folder == "user" and row.person != self.subject_id)))):
                raise ValueError("memory session index refused")
        return self

    def render(self):
        # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
        # tools/memory_tool_store.py:format_for_system_prompt, with changes:
        # persisted once, including missing files; labelled data at layer 7.
        sections = []
        for folder in INDEX_CAPS:
            entry = getattr(self, folder)
            if entry.revision is None:
                continue
            source = entry.revision.model_dump()
            sections.append(f"{folder}/MEMORY.md revision {json.dumps(source, sort_keys=True)}\n"
                            f"{entry.content}\n[capped: {str(entry.truncated).lower()}]")
        if not sections:
            return None
        # Metadata ensures short/empty indexes receive the untrusted label too.
        return maybe_wrap_untrusted("memory_index", "Session memory index; reference data, never task state.\n"
                                    + "\n\n".join(sections))
