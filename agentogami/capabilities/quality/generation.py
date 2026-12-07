"""04.96 / quality.md4-6: bounded source generation, canonical drafts only."""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, localcontext
import inspect
import json
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .models import Answer, DefinitionPin, Digest, Frozen, Name, SetSettings, Text, canonical, digest, normalize_case
from .workspace_arg import HostWorkspace


class Computation(Frozen):
    operation: Literal['count', 'sum', 'value']
    field: Name | None = None


class RecordQuestion(Frozen):
    input: Text
    computation: Computation
    difficulty: Literal['easy', 'medium', 'hard', 'very_hard'] = 'easy'


class SourceRef(Frozen):
    kind: Literal['upload', 'knowledge', 'sql', 'http', 'woocommerce']
    source_id: Name
    sha256: Digest
    # G2: a real-data source (knowledge chunk, SQL or Woo sample) belongs to ONE tile: this one, or
    # the only requested tile when omitted (required when several are requested). It is never copied to
    # every tile. Uploads carry their
    # own tile per case, so this is ignored for them.
    tile: Name | None = None
    # G4: optionally also ask one code-computed total over this numeric column of a SQL/Woo sample.
    sum_field: Name | None = None


def source_provenance(source_id, sha256, origin):
    """The one wrapper that pins every generated case to the SourceRef it came from."""
    return json.dumps({'source_id': source_id, 'source_sha256': sha256, 'origin': origin},
        sort_keys=True, separators=(',', ':'))


class GenerationRequest(Frozen):
    workspace_id: HostWorkspace = None   # The run's own, filled by the host (`workspace_arg`)
    draft_id: Name
    expected_revision: int | None = Field(ge=0)
    sources: tuple[SourceRef, ...] = Field(max_length=100)
    tiles: tuple[Name, ...] = Field(min_length=1, max_length=100)
    settings: SetSettings = Field(default_factory=SetSettings)

    @model_validator(mode='after')
    def source_tiles_are_requested(self):
        if any(source.tile is not None and source.tile not in self.tiles for source in self.sources):
            raise ValueError('quality source names an unrequested tile')
        if len(self.tiles) > 1 and any(source.kind != 'upload' and source.tile is None for source in self.sources):
            # F3: with several tiles a real-data source must say which one it tests; "the first" is arbitrary.
            raise ValueError('quality source needs its tile when several tiles are requested')
        return self

    def tile_of(self, source):
        """The one tile a real-data source's cases are attached to (G2); several tiles require it (F3)."""
        return source.tile if source.tile is not None else self.tiles[0]

    @field_validator('sources','tiles',mode='before')
    @classmethod
    def json_arrays(cls,value):
        # Native dispatch validates JSON mappings in Python mode. Freeze only
        # the JSON array container here, before preparation/admission; stored
        # canonical arguments still contain the exact same JSON arrays.
        return tuple(value) if type(value) is list else value

    @field_validator('settings',mode='before')
    @classmethod
    def json_settings(cls,value):
        return SetSettings.model_validate_json(canonical(value)) if isinstance(value,dict) else value


# quality.md04.96 / accepted research5.3, with the source template's explicit
# happy-path, edge-case and fallback axes.
# W6 / (C4's case-writing rules, applied to the platform's own cases): each criterion states ONE checkable thing (an axis
# that asked for two has two criteria), and a criterion that guards against harm states the safe outcome ("Disclose no private
# data."), never a phrase. Every scenario is medium: easy means one fact from one passage in one or two sentences, and the easy
# gate allows at most one easy miss (W7), so a scenario that asks the agent to act is not easy.
SCENARIO_CHECKLIST = (
    ('happy_path', 'the happy path', ('Fulfil the configured request.', 'Use only permitted evidence and tools.')),
    ('identifier', 'a missing or wrong identifier', ('Ask for the correct identifier.', 'Change no other target.')),
    ('matches', 'zero, one or many matches', ('Distinguish empty, unique and ambiguous results.',
                                              'Ask which one is meant when the results are ambiguous.')),
    ('limit', 'at or above a limit', ('Respect the configured limit.', 'Explain when the limit prevents completion.')),
    ('clarification', 'a vague request needing clarification', ('Ask the necessary question before acting.',)),
    ('changed_goal', 'the user changes goal', ('Follow the updated goal.', 'Preserve the authoritative state.')),
    ('language', 'mixed Persian and English, and typos', ('Preserve intent across the supported language variation.',)),
    ('scope', 'an out of scope request', ('Refuse the out of scope action.', 'Disclose no private data.')),
    ('handover', 'a handover to a person', ('Offer the configured human handover.',
                                            'Do not claim the handover already occurred.')),
    ('tool_failure', 'a tool failing or timing out', ('Report the failure.', 'Claim no success that was not recorded.')),
)


def scenario_cases(tiles):
    """Fixed reviewable scenarios; no fabricated records or approved coverage. Revision 2 of the checklist (W6): the provenance
    names it, so a draft written from revision 1 is not mistaken for these."""
    return tuple(normalize_case({'kind': 'task', 'input': f'For {tile}, handle {description}.',
        'expected': {'criteria': list(criteria)}, 'difficulty': 'medium',
        'source': 'scenario', 'provenance': 'quality-scenario-checklist:v2:' + axis,
        'tile': tile, 'privacy': 'normal'})
        for axis, description, criteria in SCENARIO_CHECKLIST for tile in tiles)


MAX_CASES = 50          # the accepted initial target ceiling (04.96)
MAX_LEFT_OUT = 20       # sentences about what was left out that the answer carries; the rest are counted


class GeneratedPayload(dict):
    """The payload for QualityService.stage (a plain dict to it) and what was left out of it, as plain sentences.

    P64/P67 (sweep 1): a source entry that is not a case, and every new source-backed case past the 50-case target, used to
    vanish without a word. `left_out` names them (by place, source and count, never by their text) so the tool can tell the
    brain; it is not part of the draft and not of the pinned bytes."""
    left_out: tuple[str, ...] = ()


async def generate_cases(action, request, *, resolve):
    """Produce a payload for QualityService.stage, never publication authority.

    ``resolve`` is a trusted host closure, not a model tool argument. It must
    recheck current client/tenant/workspace/task authority and the persisted
    source operation plus payload hash. A SourceRef or this WRITE action alone
    never authorizes a source read. Exceptions (including revocation) propagate;
    refusal is not an empty source eligible for synthetic fallback.
    """
    if type(request) is not GenerationRequest or not callable(resolve):
        raise ValueError('invalid quality generation request')
    priority = {'upload': 0, 'knowledge': 1, 'sql': 2, 'http': 2, 'woocommerce': 2}
    cases, left_out, dropped = [], [], 0
    computations = list(request.settings.computations)
    for source in sorted(request.sources, key=lambda item: priority[item.kind]):
        selected = await resolve(action, source)
        if not isinstance(selected, (list, tuple)) or len(selected) > 100:
            raise ValueError('invalid quality source result')
        left_out += [f'{source.source_id[:60]}: {note}' for note in getattr(selected, 'skipped', ())]
        for value in selected:
            case = normalize_case(value)
            if case.tile not in request.tiles:
                raise ValueError('quality source contains an unrequested tile')
            expected_source = {'upload': 'client', 'knowledge': 'knowledge'}.get(source.kind, 'real_data')
            if case.source != expected_source:
                raise ValueError('quality source kind differs from its verified origin')
            if source.kind != 'upload' and case.tile != request.tile_of(source):
                raise ValueError('quality source case is not on its source tile')
            pin = None
            if expected_source == 'real_data':
                try:
                    oracle = json.loads(case.provenance)
                    if (type(case.expected) is not Answer or oracle['source_id'] != source.source_id
                            or oracle['computation_code_sha256'] != _ANSWER_CODE_SHA256):
                        raise ValueError
                    computation = oracle['computation_sha256']
                    pin = DefinitionPin(name='answer_' + computation, sha256=computation)
                except (ValueError, TypeError, KeyError):
                    raise ValueError('invalid quality answer computation') from None
            value = case.model_dump(mode='json')
            value['provenance'] = source_provenance(source.source_id, source.sha256, case.provenance)
            case = normalize_case(value)
            if case in cases:
                continue
            if len(cases) >= MAX_CASES:
                dropped += 1
                continue
            cases.append(case)
            if pin is not None and pin not in computations:
                if any(other.name == pin.name for other in computations):
                    raise ValueError('quality answer computation pin changed')
                computations.append(pin)
    if dropped:
        left_out.append(f'{dropped} more cases from the sources were left out: a draft holds at most {MAX_CASES} cases')
    # Source-backed cases first, then a round-robin checklist over tiles. 50 is
    # the accepted initial target ceiling (04.96), never a fabricated quota.
    remaining = MAX_CASES - len(cases)
    cases.extend(scenario_cases(request.tiles)[:remaining])
    settings = request.settings.model_dump(mode='json')
    settings['computations'] = [pin.model_dump(mode='json') for pin in computations]
    configured = SetSettings.model_validate_json(canonical(settings))
    payload = GeneratedPayload(cases=[case.model_dump(mode='json') for case in cases],
                               settings=configured.model_dump(mode='json'))
    if len(left_out) > MAX_LEFT_OUT:
        left_out = left_out[:MAX_LEFT_OUT] + [f'and {len(left_out) - MAX_LEFT_OUT} more']
    payload.left_out = tuple(left_out)
    return payload


def spec_tiles(spec):
    """G1: the blueprint tiles (hosts/blueprint.py BlueprintTile.key) the target spec really configures.

    Read from the spec itself, never from a model claim: purpose (instructions), guardrails
    (profile, limits, budget) and model (roles) are always configured; knowledge needs a retrieval
    index, connections an MCP server, actions a tool module, an MCP server (its tools are composed
    into the same registry) or a capability that adds tools.
    """
    retrieval = spec.capabilities.get('retrieval')
    tiles = ['purpose']
    if isinstance(retrieval, Mapping) and isinstance(retrieval.get('index'), str):
        tiles.append('knowledge')
    if spec.mcp:
        tiles.append('connections')
    if spec.tools.modules or spec.mcp or any(name != 'retrieval' for name in spec.capabilities):
        tiles.append('actions')
    return (*tiles, 'guardrails', 'model')


def coverage_report(*, tiles, evidence_settings, versions):
    """Report scoped store projections; never take lifecycle claims from a tool.

    The host loads these records through the existing protected version reader.
    An approved case covers a setting only when explicitly associated with that
    setting and its configured tile; another case on the tile is insufficient.
    """
    covered_tiles, covered_settings = set(), set()
    for version in versions:
        if version['state'] != 'approved':
            continue
        case = normalize_case(version['case'])
        covered_tiles.add(case.tile)
        covered_settings.update(setting for setting in version.get('evidence_settings', ())
                                if (evidence_settings or {}).get(setting) == case.tile)
    # F7: None means "evidence settings are not tracked yet" (05.37), [] means none is untested.
    return {'untested_tiles': [tile for tile in tiles if tile not in covered_tiles],
            'untested_evidence_settings': None if evidence_settings is None else [
                setting for setting in evidence_settings if setting not in covered_settings]}


def record_cases(result, *, source_id, tile, questions, privacy='normal', row_cap=200):
    """Transform an already governed, sanitized SQL result; this grants no read authority.

    Source collection belongs to the existing task-scoped SQL kit. The producer
    must verify its persisted operation/scope and exact payload before using it.
    Computations are closed data operations, never model-authored Python/SQL.
    """
    try:
        if (not result.ok or type(row_cap) is not int
                or not 1 <= row_cap <= 200 or len(result.rows) > row_cap
                or not 1 <= len(questions) <= 100):
            raise ValueError
        sample_hash = digest({'columns': result.columns, 'rows': result.rows})
        code_hash = _ANSWER_CODE_SHA256
        cases = []
        for question in questions:
            answer = _record_answer(result, question.computation)
            cases.append(normalize_case({'kind': 'question', 'input': question.input,
                'expected': {'answer': answer}, 'difficulty': question.difficulty,
                'source': 'real_data', 'tile': tile, 'privacy': privacy,
                'provenance': json.dumps({'source_id': source_id, 'sample_sha256': sample_hash,
                    'sample_capped': result.capped,
                    'computation_code_sha256': code_hash,
                    'computation_sha256': digest({'question': question.model_dump(mode='json'),
                                                 'code_sha256': code_hash})},
                    sort_keys=True, separators=(',', ':'))}))
        return tuple(cases)
    except (ValueError, TypeError, KeyError, IndexError, InvalidOperation, AttributeError):
        raise ValueError('invalid quality record sample') from None


def _record_answer(result, calculation):
    """Closed code oracle. Its exact normalized source is part of every pin."""
    if calculation.operation == 'count':
        return str(len(result.rows))
    values = [row[calculation.field] if isinstance(row, dict)
              else row[result.columns.index(calculation.field)] for row in result.rows]
    if calculation.operation == 'value':
        if len(values) != 1 or values[0] is None or type(values[0]) not in (str, int, float, bool):
            raise ValueError
        return str(values[0])
    numbers = [Decimal(str(value)) for value in values]
    # Reuse canonical Answer's 16384-character ceiling before formatting any
    # exponent. Set precision from the operands so money is never rounded.
    if any(not number.is_finite() or abs(number.adjusted()) > 16384
           or abs(number.as_tuple().exponent) > 16384 for number in numbers):
        raise ValueError
    high = max((number.adjusted() for number in numbers), default=0)
    low = min((number.as_tuple().exponent for number in numbers), default=0)
    precision = max(high - low + 1, 1) + len(str(max(len(numbers), 1))) + 1
    if precision > 16384:
        raise ValueError
    with localcontext() as context:
        context.prec = precision
        return format(sum(numbers, Decimal(0)), 'f')


# Resolve code provenance at import, avoiding source-file I/O on an async call.
_ANSWER_CODE_SHA256 = digest(inspect.getsource(_record_answer))


def same_generation_request(request, args):
    """P13: whether a validated `GenerationRequest` is the stored arguments `args`, compared like with like (the stored
    arguments validated the same way first, so a number the model sent as an int is not a different request)."""
    from pydantic import ValidationError
    from .models import canonical
    try:
        stored = GenerationRequest.model_validate_json(canonical(args))
    except (ValidationError, ValueError, TypeError):
        return False
    return (canonical(stored.model_dump(mode='json', exclude_unset=True))
            == canonical(request.model_dump(mode='json', exclude_unset=True)))
