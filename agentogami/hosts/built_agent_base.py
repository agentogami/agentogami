"""The model a NEW built agent starts from, and its output limit (round 17e; (a): every agent but a file writer keeps 8,192).

The resident brain's own role asks for 32,000 output tokens since round 17 (a request its model row caps). A built agent is compiled
from the brain's client spec at several places (the designer's new draft, the BuildSpec compile, its validation, the draft check); each
must start from the same model with at most `DESIGN_DEFAULT_MAX_OUTPUT_TOKENS`, or every built agent inherits 32,000, and a case run's
allowance (its bound is the input plus the output limit at the output price) no longer admits a second request beside a cut one's hold.
"""
from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation

from agentogami.kernel.context.summary_validation import MAX_SUMMARY_TOKENS

DESIGN_DEFAULT_MAX_OUTPUT_TOKENS = 8192
"""What a new draft of a built agent starts from at most: the legacy brain cap (scripts/models.py BRAIN_MAX_TOKENS, the owner's G7-R5
number). A designer raises it for a file writer with `set_model` (FILE_WRITER_MAX_OUTPUT_TOKENS), never by inheritance."""


SUMMARIZER_MAX_OUTPUT_TOKENS = MAX_SUMMARY_TOKENS
"""The output limit a built agent's `summarizer` role asks for: the summary ceiling of (3) (10,000 tokens), Hermes's
`_SUMMARY_TOKENS_CEILING` (OBSERVED, REFERENCE-PARAMETERS "built agent summarizer"). The model row caps it, and the summary's
target follows the cap (`summary_instructions`), so a summary is never asked for more than the row lets it write."""


def base_model(spec) -> tuple[str, int]:
    """(model id, output limit) a new built agent starts from, given the serving client's AgentSpec: its `client` role, else `main`, with
    the output limit at most DESIGN_DEFAULT_MAX_OUTPUT_TOKENS. Its fallback chain is `base_chain`'s, added at the build."""
    from agentogami.hosts.operator_routes import effective
    spec = effective(spec)   # the operator's model route, when it routes the deployment's `client` role
    role = spec.models.get('client', spec.models['main'])
    return role.model, min(role.max_output_tokens, DESIGN_DEFAULT_MAX_OUTPUT_TOKENS)


CHAINED_ROLES = ('main', 'summarizer')
"""The roles of a built agent that take the deployment's chain: its answers and its compaction, both on its own model."""

CHAIN_ROLE_PREFIX = 'client.'
"""A deployment role named `client.<anything>` in `deploy/<env>.models.yaml` is no role a run uses: it names the backup chain of an
agent whose model is that role's `model` (the owner's order of 2026-12-19: the same model on the other gateway first, then the other
model). A model with no such role takes the `client` role's chain, as before."""


def model_chains(spec) -> dict[str, tuple[str, ...]]:
    """{model id: its chain} from the serving deployment's `client.*` roles (`CHAIN_ROLE_PREFIX`); empty when it has none."""
    return {role.model: tuple(role.fallback) for name, role in spec.models.items() if name.startswith(CHAIN_ROLE_PREFIX)}


class BaseChain(tuple):
    """`base_chain`'s answer: the `client` role's chain (a tuple, as before) and `by_model`, the per-model chains (`model_chains`)
    that `with_fallbacks` uses for a role on one of those models."""

    by_model: dict[str, tuple[str, ...]]

    def __new__(cls, chain=(), by_model=None):
        made = super().__new__(cls, chain)
        made.by_model = dict(by_model or {})
        return made


def base_chain(spec) -> BaseChain:
    """The fallback chain a NEW built agent gets (which settles (2) for built agents and amends 's "model only"):
    the serving deployment's `client` role's own `fallback` (`deploy/<env>.models.yaml`), and the per-model chains of its `client.*`
    roles (`model_chains`) for an agent on another model. A deployment with no `client` role gives none: the brain's own `main`
    chain (kernel.BRAIN_FALLBACKS) is the brain's, never a built agent's, so dev and the test stacks build as before."""
    from agentogami.hosts.operator_routes import effective
    spec = effective(spec)   # the operator's model route first (hosts/operator_routes.py)
    role = spec.models.get('client')
    return BaseChain(() if role is None else tuple(role.fallback), model_chains(spec))


def fallbacks_for(committed, source, chain) -> dict[str, tuple[str, ...]]:
    """{role: chain} a compile of the design `source` gives the agent's chat roles that name no chain of their own, by the
    rule of `compaction_for`: a NEW design (no committed build, or one built from another source) gets the deployment's `chain`
    (`base_chain`) on each; an UNCHANGED design gets what its committed build has on each role, so it compiles to exactly its
    committed spec (an agent built before keeps no chain, and is neither "changed since build" nor rebuilt by "already built",
    until its design really changes). `committed` is the committed build's manifest, a host fact."""
    if not isinstance(committed, dict) or committed.get('source_hash') != source:
        given = chain if isinstance(chain, BaseChain) else BaseChain(chain)
        return {role: given for role in CHAINED_ROLES}
    models = (committed.get('spec') or {}).get('models') or {}
    found = {}
    for role in CHAINED_ROLES:
        given = (models.get(role) or {}).get('fallback') if isinstance(models.get(role), dict) else None
        found[role] = tuple(given) if isinstance(given, list) and all(isinstance(item, str) for item in given) else ()
    return found


def with_fallbacks(models: dict, fallbacks) -> dict:
    """`models` (an AgentSpec's `models`, as JSON) with each role of `fallbacks` that names no chain of its own given that chain,
    less the role's own model (a chain never repeats the model it backs). A role on a model the deployment names its own chain for
    (`BaseChain.by_model`) gets that chain instead. A design's own chain is never replaced; no `fallbacks` (a restore, the
    self-check) changes nothing."""
    out = dict(models)
    for role, chain in (fallbacks or {}).items():
        item = out.get(role)
        if not isinstance(item, dict) or item.get('fallback'):
            continue
        chain = getattr(chain, 'by_model', {}).get(item.get('model'), chain)
        rest = [model for model in chain if model != item.get('model')]
        if rest:
            out[role] = {**item, 'fallback': rest}
    return out


def summarizer_role(main):
    """The `summarizer` role a built agent declares so that it compacts a long conversation (W11a; (4), which amends
    (3) "brain only"; design section 10.1 and 12.2's `summarizer` row): its own model, asked for the largest summary
    (3) allows. A request over the model row's output limit is capped to the row, as the brain's is (validation._uses),
    so the role is valid on any row, and the summary is asked for under the capped limit. Compose binds compaction to a spec that declares this role, at the
    window of the main model (composer.py)."""
    from agentogami.contracts import ModelRoleSpec
    return ModelRoleSpec(model=main.model, max_output_tokens=SUMMARIZER_MAX_OUTPUT_TOKENS)


def with_compaction(spec, before=None):
    """`spec` with the summarizer role a designed agent starts with (W11a).

    Added when the spec has none (a draft made before this, or a new one). A summarizer that is exactly the default for the
    main role of `before` (the spec before the same edit) follows the main role to a new model (the designer's `set_model`),
    so a cheaper agent does not pay the first model's price for its summaries. One the designer set itself, by `set_model`
    on the role, is left as it is. Never applied to a compiled spec: a restored version must compile to the spec it was
    built as (rollback_service's self-check)."""
    current, wanted = spec.models.get('summarizer'), summarizer_role(spec.models['main'])
    if current is not None and (before is None or current != summarizer_role(before.models['main'])):
        return spec
    if current == wanted:
        return spec
    raw = spec.model_dump(mode='json')
    raw['models']['summarizer'] = wanted.model_dump(mode='json')
    return type(spec).model_validate(raw)


def compaction_for(committed, source):
    """What a compile of the design `source` gives the agent's `summarizer` role: `True` (the default role), `False` (none) or
    the `ModelRoleSpec` the committed build already has (RF-02, review finding K10).

    A NEW design (no committed build, or its source hash differs from the committed build's) gets the default role, so every
    newly built agent compacts. An UNCHANGED design must compile to exactly its committed spec: an agent built before this
    carried no role and must not show as "changed since build" (the Blueprint compares spec hashes) or be rebuilt by P8's
    "already built" check for a deployment, and one built after it keeps the role it was built with. `committed` is the
    committed build's manifest (`committed_build.committed_manifest`): a host fact, never the brain's word."""
    from agentogami.contracts import ModelRoleSpec
    if not isinstance(committed, dict) or committed.get('source_hash') != source:
        return True
    role = ((committed.get('spec') or {}).get('models') or {}).get('summarizer')
    return False if role is None else ModelRoleSpec.model_validate(role)


def resolved_summarizer(compaction, main):
    """The role `compaction` (`compaction_for`) asks for, given the agent's own `main` role: the default, the one given, or None.

    A role given (the committed build's) is kept only while it is on the agent's own model. When `main` has moved (the operator
    changed the client's base model and the design did not change), the summarizer follows it, as `with_compaction` makes it follow a
    `set_model`: never a summary paid at the old model's price, or refused because that model is no longer routed (RF-02 review 2)."""
    if compaction is True:
        return summarizer_role(main)
    if compaction is False:
        return None
    return compaction if compaction.model == main.model else summarizer_role(main)


def default_compile_meta(client_spec, *, name: str, version: str, compaction=True, fallbacks=None, **given):
    """The compiler's trusted record for a build of a BuildSpec (the text path, `propose_spec`): the serving client's base model
    (`base_model`) and, as for a designed draft (`with_compaction`), the `summarizer` role on that same model, so the agent compacts
    a long conversation (RF-02, review finding K10). `compaction` is `compaction_for`'s answer: the default for a new
    design, the committed build's own role (or none) for an unchanged one. The role goes in the record (`CompileMeta.summarizer`)
    and so in the build's metadata, and a restore compiles from that record: a version built before has none and restores
    without it. `fallbacks` is `fallbacks_for`'s answer: the main role's chain goes in the host's record
    (`BuildMeta.fallback`; the public `CompileMeta` is unchanged), the summarizer's in its role; none given, none added."""
    from agentogami.contracts import ModelRoleSpec
    from agentogami.hosts.buildspec_candidate import BuildMeta
    model_id, max_output = base_model(client_spec)
    main = ModelRoleSpec(model=model_id, max_output_tokens=max_output)
    summarizer = resolved_summarizer(compaction, main)
    roles = with_fallbacks({'main': main.model_dump(mode='json'),
                            **({} if summarizer is None else {'summarizer': summarizer.model_dump(mode='json')})}, fallbacks)
    return BuildMeta(name=name, version=version, model=model_id, max_output_tokens=max_output,
                     fallback=tuple(roles['main'].get('fallback') or ()),
                     summarizer=None if summarizer is None else ModelRoleSpec.model_validate(roles['summarizer']),
                     **given)


# PROPOSED (REFERENCE-PARAMETERS "A designed agent's day limit"): the day limit a designed agent gets when its design names none, in
# the deployment budget's currency (USD on the reference deployments). A plain answer of a small answer-only agent was measured at about
# USD 0.006, so 5 a day is roughly 800 such answers: far above a small business's normal day, and low enough to stop a runaway or an
# abused public link within the day. It is not the deployment's own day cap (`budget.per_deployment_day`), which every client shares.
DESIGNED_DAY_LIMIT = Decimal('5')
DESIGNED_DAY_LIMIT_VARIABLE = 'AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT'
"""The operator's own default for designed agents (an amount such as `20.00` in the deployment budget's currency), read from the
environment on every call; unset or empty: `DESIGNED_DAY_LIMIT`. A host that runs the designer refuses to start with a value that is not
a positive amount (`hosts/brain.py:check_client`)."""


def designed_day_setting() -> Decimal | None:
    """The operator's default day limit for designed agents (`AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT`), None when unset. Raises
    ValueError, naming the variable, for a value that is not a positive, finite amount."""
    text = os.environ.get(DESIGNED_DAY_LIMIT_VARIABLE, '').strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        raise ValueError(f'{DESIGNED_DAY_LIMIT_VARIABLE} must be a positive amount such as 20.00 (the day limit a designed agent '
                         'gets when its design names none, in the deployment budget\'s currency)')
    return amount


def designed_day_default(maximum) -> Decimal | None:
    """The day limit a design that names none takes: the operator's setting, else `DESIGNED_DAY_LIMIT`, held to `maximum` (the
    deployment's own `budget.per_deployment_day`, the most a design may set). None when the deployment names no day limit (dev)."""
    if maximum is None:
        return None
    return min(designed_day_setting() or DESIGNED_DAY_LIMIT, Decimal(str(maximum)))
