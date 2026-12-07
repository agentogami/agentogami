"""04.65 typed folder inputs; no SDK/fixture or host implementation imports."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentogami.capabilities.tasks.workspace import _path, _content, WorkspaceRefused
from agentogami.capabilities.tasks.file_text import MAX_READ_LINES

REFUSED = "Memory request refused; check folder access, path and current revision."


class FileInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    folder: Literal["user", "tenant"]
    path: str

    @model_validator(mode="before")
    @classmethod
    def safe_input(cls, value):
        try:
            if not isinstance(value, dict):
                raise WorkspaceRefused()
            _path(value.get("path"))
            for field in ("content", "old", "new"):
                if field in value:
                    _content(value[field], strict=True)   # a memory note keeps the stricter guard (B2-02 is the task workspace)
        except WorkspaceRefused:
            raise ValidationError.from_exception_data("MemoryInput", [{"type": "value_error",
                "loc": (), "input": None, "ctx": {"error": ValueError(REFUSED)}}]) from None
        return value


class ReadInput(FileInput):
    offset: int = Field(default=1, ge=1)
    limit: int = Field(default=MAX_READ_LINES, ge=1, le=MAX_READ_LINES)


class SearchInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    folder: Literal["user", "tenant"]
    query: str = Field(min_length=1, max_length=1000)


class WriteInput(FileInput):
    content: str
    base_version: str | None = None


class EditInput(FileInput):
    old: str
    new: str
    replace_all: bool = False


# An agent without agent-wide notes (`MemoryConfig.agent_notes` false, the default) offers only the person's own
# folder, so the model-visible schema has no "tenant" choice at all. Same validation, narrower folder.
class UserReadInput(ReadInput):
    folder: Literal["user"]


class UserSearchInput(SearchInput):
    folder: Literal["user"]


class UserWriteInput(WriteInput):
    folder: Literal["user"]


class UserEditInput(EditInput):
    folder: Literal["user"]
