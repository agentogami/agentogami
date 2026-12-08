"""04.69 / driver-free bounded arguments and the host's narrow read port."""

from dataclasses import dataclass
from typing import Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SessionSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")

    # NET-NEW: 1,000 chars bounds query parsing; 20 hits bounds DB hydration and
    # output. Five default hits keep a recall turn small. Reject, never coerce.
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def searchable_text(cls, value):
        value = value.strip()
        if not value or "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ValueError("query must be nonempty searchable text")
        return value


@dataclass(frozen=True)
class _BoundSessionSearch:
    search: Callable[[SessionSearchInput], Awaitable[list[dict]]]
