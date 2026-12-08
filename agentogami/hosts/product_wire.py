"""05.72 / 05.12: response models for the product reads that used to return plain dicts.

Each model describes what the route sends today (field names and order follow the dicts built in
clients/brain/src/brain/ext/{vault,connections,scaffold,workspace}.py and agentogami/buildspec_schema.py:spec_diff). The routes use
them with `response_model_exclude_unset=True`, so the dict goes in and the same keys and values come out: a model never adds,
drops or renames a wire key. scripts/gen_wire_types.py emits them into ui/src/api/generated.ts for Studio.
"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Wire(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class _Open(_Wire):
    """A shape the host reads from a file or an engine dict: the named keys are typed, any other key passes through."""
    model_config = ConfigDict(populate_by_name=True, extra="allow")


class VaultLastTest(_Wire):
    ok: bool
    at: str
    error: str | None


class VaultSecret(_Wire):
    """Listing entry: metadata and ref only, never a value (VAULT-AND-CONNECTORS 2/6)."""
    workspace_id: str
    name: str
    kind: str
    scopes: list[str]
    created_at: str
    rotated_at: str | None
    revoked: bool
    last_test: VaultLastTest | None
    backend: str
    destination: str | None  # the URL the connection test probes (G2-sbx-C2); null for db_dsn
    ref: str


class VaultSecretList(_Wire):
    secrets: list[VaultSecret]


class ConnectionVerdict(_Wire):
    ok: bool
    name: str
    kind: str
    error: str | None
    event_id: str


class ScaffoldManifest(_Open):
    name: str
    version: int
    purpose: str
    side_effects: bool
    secret_refs: list[str]
    egress: list[str]
    dependencies: list[str]
    reads: list[str]
    writes: list[str]
    traces_to: list[str]


class SandboxReport(_Open):
    """The persisted sandbox-test transcript (SCAFFOLD-SAFETY 4)."""
    ok: bool
    exit_code: int | None = None
    stdout: str | None = None
    stderr: str | None = None
    at: str | None = None


class ScaffoldedTool(_Wire):
    """The EXACT reviewed content and the approval_hash a confirmation binds to (SCAFFOLD-SAFETY 5)."""
    name: str
    version: int
    versions: list[int]
    manifest: ScaffoldManifest
    code: str
    tests: str
    code_diff: str | None  # unified diff vs the previous version on a re-scaffold; null on a first version
    approval_hash: str
    tests_passed: bool
    sandbox_report: SandboxReport | None
    approved: bool
    registered: bool


class ScaffoldedToolList(_Wire):
    tools: list[ScaffoldedTool]


class ResolvedSpec(_Open):
    """A resolved BuildSpec (agentogami.buildspec_schema.resolve): the spec plus the card closure."""
    v: int
    toggles: dict[str, bool] = Field(default_factory=dict)
    dials: dict[str, Any] = Field(default_factory=dict)
    sandbox: dict[str, Any] = Field(default_factory=dict)
    store_path: str = ""
    system_prompt: str = ""
    ask_user: bool = False
    enabled_cards: list[str]
    auto_enabled: list[str]


class CurrentSpec(_Wire):
    resolved: ResolvedSpec | None
    version: int | None


class SpecVersion(_Wire):
    resolved: ResolvedSpec


class SpecDiffIds(_Wire):
    diffs: list[str]


class SpecDiffCards(_Wire):
    added: list[str]
    removed: list[str]


class SpecDialChange(_Wire):
    key: str
    from_: Any = Field(alias="from")
    to: Any


class SpecDiffDials(_Wire):
    changed: list[SpecDialChange]


class SpecDiff(_Wire):
    """PLATFORM-CONTRACTS 6.4 diff artifact: from/to merged into spec_diff()'s answer."""
    from_: int = Field(alias="from")
    to: int
    schema_version: int = Field(alias="schema")
    cards: SpecDiffCards
    dials: SpecDiffDials
    system_prompt_changed: bool
    evidence: dict[str, Any]
