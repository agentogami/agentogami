"""04.54 / D173: host-only operator provisioning, absent means disabled.

Operator supplies a JSON file to ProvisionSource.configured(path, scope, clock).
The trusted host passes that source to open_kernel(_pr_provision=source); omit
it to disable open_pr. Scope is the exact client/tenant, not a system scope.
The agent spec must declare exec, tasks and ver, and requester identities must
explicitly hold code.publish. No packaged client enables this by default.
The JSON schema is _Record.model_json_schema(); validate without resolving any
credential by calling source.read(). Keep this file outside client/sandbox write
access. Its evidence_ref identifies the operator's GitHub settings audit: actual
fine-grained token, one selected repository, exact grants and current bypass
membership exclusions. No API independently attests those hidden facts here.

credential_sha256 is computed by the trusted operator from the actual token,
never by a model/tool argument. Every connector use resolves through the existing
SecretResolver, checks that fingerprint and rereads this file. Rotation or any
record change invalidates the approved binding. The write credential has no
administration grant. External admins must invalidate provisioning before policy
changes; observing provider rules cannot make remote administration atomic.

Official semantics: docs.github.com/en/rest/orgs/personal-access-tokens and
docs.github.com/en/rest/repos/rules#get-a-repository-ruleset (hidden bypass data).
NET-NEW: explicit expiring operator record is the manager-approved D173 boundary;
it adds no default author, credential, repository, grant or reviewer identity.
"""
from dataclasses import dataclass
import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import GuardViolation, Secret, SecretErrorKind, SecretRef, SecretUnavailable


class _Record(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    version: int
    client_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    repository: str
    repository_id: int = Field(gt=0)
    actor_id: int = Field(gt=0)
    credential: SecretRef
    credential_version: str = Field(min_length=1)
    credential_sha256: str = Field(pattern='^[0-9a-f]{64}$')
    selected_repository_ids: list[int]
    grants: dict[str, str]
    verified_at: int = Field(ge=0)
    valid_until: int = Field(gt=0)
    credential_expires_at: int = Field(gt=0)
    operator_subject: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)
    author_name: str = Field(min_length=1)
    author_email: str = Field(min_length=1)
    main_policy: dict
    bypass_exclusions: list[dict]


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _validate(value, scope, now):
    if (value.version != 1 or (value.client_id, value.tenant_id) != (scope.client_id, scope.tenant_id)
            or not value.verified_at <= now < value.valid_until <= value.credential_expires_at
            or not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', value.repository)
            or value.repository.split('/')[1] in {'.', '..'}
            or value.selected_repository_ids != [value.repository_id]
            or value.grants != {'metadata': 'read', 'contents': 'write', 'pull_requests': 'write'}
            or not value.author_name.strip() or any(c in value.author_name for c in '<>\r\n\0')
            or not re.fullmatch(r'[^\s<>\x00]+@[^\s<>\x00]+', value.author_email)):
        raise ValueError
    policy = value.main_policy
    if (type(policy.get('id')) is not int or policy['id'] <= 0 or policy.get('target') != 'branch'
            or policy.get('source_type') != 'Repository' or policy.get('source') != value.repository
            or policy.get('enforcement') != 'active'
            or policy.get('conditions') != {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}}
            or type(policy.get('rules')) is not list or type(policy.get('bypass_actors')) is not list):
        raise ValueError
    updates = [rule for rule in policy['rules'] if isinstance(rule, dict) and rule.get('type') == 'update']
    if (len(updates) != 1 or not isinstance(updates[0].get('parameters'), dict)
            or updates[0]['parameters'].get('update_allows_fetch_and_merge') is not False):
        raise ValueError
    actors = []
    for actor in policy['bypass_actors']:
        if (not isinstance(actor, dict) or actor.get('actor_type') not in
                {'Team', 'RepositoryRole', 'Integration', 'OrganizationAdmin', 'DeployKey'}
                or actor.get('bypass_mode') not in {'always', 'pull_request', 'exempt'}
                or not (type(actor.get('actor_id')) is int and actor['actor_id'] > 0
                    or actor.get('actor_type') == 'OrganizationAdmin' and actor.get('actor_id') is None)):
            raise ValueError
        actors.append((actor['actor_type'], actor['actor_id']))
    excluded = []
    for item in value.bypass_exclusions:
        if (set(item) != {'actor_type', 'actor_id', 'subject_id', 'evidence_ref'}
                or type(item['subject_id']) is not int or item['subject_id'] != value.actor_id
                or not isinstance(item['evidence_ref'], str) or not item['evidence_ref'].strip()):
            raise ValueError
        excluded.append((item['actor_type'], item['actor_id']))
    if len(set(actors)) != len(actors) or sorted(actors) != sorted(excluded):
        raise ValueError


@dataclass(frozen=True)
class ProvisionRecord:
    """Canonical immutable operator record; mutable values leave only as copies."""
    _json: str

    @property
    def data(self):
        return json.loads(self._json)

    def __getattr__(self, name):
        data = self.data
        if name not in data:
            raise AttributeError(name)
        return SecretRef.model_validate(data[name]) if name == 'credential' else data[name]

    @property
    def binding(self):
        return hashlib.sha256(self._json.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ProvisionSource:
    path: Path
    scope: object
    clock: object

    @classmethod
    def configured(cls, path, *, scope, clock):
        return None if path is None else cls(Path(path), scope, clock)

    def read(self):
        try:
            # NET-NEW: a settings record is bounded to 64 KiB; no partial parse.
            with self.path.open('rb') as stream:
                data = stream.read(65537)
            if len(data) > 65536:
                raise ValueError
            value = _Record.model_validate_json(data)
            _validate(value, self.scope, self.clock())
            return ProvisionRecord(_canonical(value.model_dump(mode='json')))
        except Exception:
            raise GuardViolation('PR operator provisioning is unavailable or invalid') from None

    def secret_resolver(self, resolve, approved):
        """Passed only to trusted HttpConnector; never a capability or sandbox port."""
        async def pinned(ref):
            try:
                if await asyncio.to_thread(self.read) != approved or ref != approved.credential:
                    raise ValueError
                secret = await resolve(ref)
                if (not isinstance(secret, Secret) or await asyncio.to_thread(self.read) != approved
                        or not hmac.compare_digest(hashlib.sha256(secret.reveal().encode('utf-8')).hexdigest(),
                            approved.credential_sha256)):
                    raise ValueError
                return secret
            except Exception:
                pass
            raise SecretUnavailable(ref.secret, SecretErrorKind.AUTH_FAILED)
        return pinned
