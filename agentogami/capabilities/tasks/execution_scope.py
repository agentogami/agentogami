"""04.59 / immutable task proposal data, never a grant port."""
from datetime import datetime
from urllib.parse import urlsplit
from pydantic import BaseModel, ConfigDict, Field, model_validator
from agentogami.capabilities.exec.packages import PackagePin


class TaskExecutionScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    goal: str = Field(min_length=1)
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    egress_hosts: list[str]
    credential_refs: list[str]
    package_index: str | None
    packages: list[PackagePin] = Field(default_factory=list, max_length=32)
    expires_at: str

    @model_validator(mode="after")
    def exact_scope(self):
        if (len({pin.name for pin in self.packages}) != len(self.packages)
                or self.packages and self.package_index is None):
            raise ValueError('package pins require a unique lock and approved index')
        expiry = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry.utcoffset() is None:
            raise ValueError("execution scope expiry requires a timezone")
        for value in self.egress_hosts:
            target = urlsplit("//" + value)
            if (not target.hostname or target.username or target.password or target.path
                    or target.query or target.fragment or target.port is None
                    or not 1 <= target.port <= 65535 or value != value.lower()):
                raise ValueError("execution destinations require exact lowercase host:port")
        if len(set(self.egress_hosts)) != len(self.egress_hosts) or len(set(self.credential_refs)) != len(self.credential_refs):
            raise ValueError("execution scope entries must be unique")
        if any(not ref.strip() for ref in self.credential_refs):
            raise ValueError("execution credential references must be nonempty")
        if self.package_index is not None:
            index = urlsplit(self.package_index)
            if (index.scheme != "https" or not index.hostname or index.username or index.password
                    or index.query or index.fragment
                    or f"{index.hostname}:{index.port or 443}" not in self.egress_hosts):
                raise ValueError("package index must use an approved HTTPS destination")
        return self
