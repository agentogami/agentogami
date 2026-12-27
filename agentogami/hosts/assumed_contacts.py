"""The contacts an agent's instructions state and nobody gave: phone numbers, email addresses and web addresses that are neither in what the
client typed about this agent (`quality_client_requests.typed_until`, what the self-test's checker is given too) nor in the text of its
knowledge. The build card says each under "I assumed", so the client sees it and approves or corrects it with the card; approved, it
reaches the checker like the other approved assumptions (`quality_judge.approved_assumptions`).

By code alone, no model. It only adds a line and never holds a build: what cannot be read is not listed. It prefers silence to a wrong line: a
number is a phone number when it has a country code, or is written like one beside a word such as "call"; an address a tool of the agent is
itself connected to, a value introduced as a sample, and a contact the designer already listed as assumed make no line."""
from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

SENTENCES = {'phone': 'People can call {contact}.', 'email': 'People can write to {contact}.', 'web': 'People can be sent to {contact}.'}

# The digits of Persian and Arabic, and the full-width ones, as the ones a pattern reads
_DIGITS = ('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩０１２３４５６７８９', '0123456789' * 3)
_ASCII = str.maketrans(*_DIGITS)
_CC2 = {*'20 27 30 31 32 33 34 36 39 40 41 43 44 45 46 47 48 49 51 52 53 54 55 56 57 58 60 61 62 63 64 65 66 81 82 84 86 90 91 92 93 94 95 98'.split()}
_DASH = r'\-\u2010-\u2015\u2212'
# Between two digits of one number in the instructions: a space, one dash, dot or slash, or a bracket with its spaces
_JOIN = rf'(?: ?\( ?| ?\)[ {_DASH}]?|[./{_DASH}]|[ \u00a0])?'
# The same in a source, read more freely: also a line break and the invisible marks of right-to-left text
_LOOSE = rf'[\s./(){_DASH}\u00a0\u200b-\u200f\u202a-\u202e\u2060-\u2069]{{0,3}}'
_PHONE = re.compile(rf'(?<![0-9A-Za-z_@/#=$€£&?+{_DASH}])(?:\+ ?)?\(?\d(?:{_JOIN}\d){{6,14}}(?![0-9A-Za-z_@]|[./:{_DASH}]\d)')
_EMAIL = re.compile(r'[a-z0-9._%+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}', re.I)
_REST = r'[^\s<>"\'`{}\[\]()،。，、؟]*'
# With its scheme or "www.", or a bare lower-case name under a common ending ("Booking.com" is a name in a sentence)
_WEB = re.compile(rf'https?://[^\s/<>"\'`{{}}\[\]()]+(?:/{_REST})?|(?<![\w@./-])www\.[\w-]+\.[\w.-]+(?:/{_REST})?'
                  rf'|(?<![\w@./-])(?:[a-z0-9-]+\.)+(?:com|org|net)(?![\w@-]|\.\w)(?:/{_REST})?')
_WHATSAPP = re.compile(r'(?:https?://)?wa\.me/\+?(\d+)', re.I)
_ALWAYS_OPEN = re.compile(r'\b24 ?(?:[/-] ?7\b|h\b|hours?\b|hrs?\b|horas\b|heures\b|ساعت|ساعة|時間|시간|小时)', re.I)
_CALL = (r'(?:\b(?:call|phone|tele?phone|tel|hotline|helpline|dial|mobile|whatsapp|contact|reach|llam|tel[eé]fono|m[oó]vil|appele|t[eé]l[eé]phone'
         r'|joindre)|تلفن|تماس|واتساپ|موبایل|هاتف|اتصل|اتصال|جوال|واتساب|電話|携帯|전화|휴대폰|电话|致电|拨打|手机)')
_NEAR, _BESIDE = re.compile(_CALL, re.I), re.compile(_CALL + r'\W{0,3}$', re.I)
_SAMPLE = re.compile(r'(?:such as|e\.g\.|for example|for instance|looks? like|مانند|مثل|مثلا|مثلاً|por ejemplo|par exemple|例えば|例如|比如|예를 들어)'
                     r'\W{0,4}$', re.I)
_DATE = re.compile(rf'(?:\d{{4}}[./{_DASH}]\d{{1,2}}[./{_DASH}]\d{{1,2}}|\d{{1,2}}[./{_DASH}]\d{{1,2}}[./{_DASH}]\d{{4}})(?!\d)')
_HOURS = re.compile(rf'(?:[01]\d|2[0-4])[.]?[0-5]\d ?[{_DASH}] ?(?:[01]\d|2[0-4])[.]?[0-5]\d$')
_YEARS = re.compile(rf'(?:19|20)\d\d[{_DASH}/](?:19|20)\d\d$')
_AMOUNT = re.compile(r'[1-9]\d{0,1}(?:([ .\u00a0])\d{3})(?:\1\d{3})*$')
_SAMPLE_HOSTS = ('example.com', 'example.org', 'example.net')   # Reserved for examples (RFC 2606)
SENTENCE_CHARS = 60


def _core(number):
    """The digits of a phone number that every way of writing it has: without its country code and the zero of a call inside the country."""
    digits = re.sub(r'\D', '', number)
    if number.startswith('+') or digits.startswith('00'):
        digits = digits.removeprefix('00') if not number.startswith('+') else digits
        digits = digits[1:] if digits[0] in '17' else digits[2:] if digits[:2] in _CC2 else digits[3:]
    elif len(digits) == 11 and digits.startswith('1'):   # North America's own long-distance 1
        digits = digits[1:]
    return digits.lstrip('0')


def _is_phone(number, before, after):
    digits = re.sub(r'\D', '', number)
    if _DATE.match(number) or _HOURS.match(number) or _YEARS.match(number) or _AMOUNT.match(number) or len(_core(number)) < 6:
        return False
    if number.startswith('+') or digits.startswith('00'):
        return len(digits) >= 8
    if digits == number and not digits.startswith('0'):   # a plain run of digits is as often an order number
        return bool(_BESIDE.search(before))
    return bool(_NEAR.search(before[-SENTENCE_CHARS:]) or _NEAR.search(after[:SENTENCE_CHARS // 2]))


def contacts_in(text) -> list[dict]:
    """[{kind, value}] of the contacts `text` states, each once, as it is written there."""
    plain = _WHATSAPP.sub(lambda match: '+' + match[1].ljust(len(match[0]) - 1), text.translate(_ASCII))
    plain = _ALWAYS_OPEN.sub(lambda match: ';' * len(match[0]), plain)
    found, seen = [], set()

    def take(kind, start, end, value=None):
        value = value or text[start:end]
        if _SAMPLE.search(plain[max(0, start - 30):start]) or _needle(kind, value) in seen:
            return
        seen.add(_needle(kind, value))
        found.append((start, {'kind': kind, 'value': value}))
    for kind, pattern in (('email', _EMAIL), ('web', _WEB)):
        for match in pattern.finditer(plain):
            value = match[0].rstrip('.,;:!?*_')
            if not any(host in value.lower() for host in _SAMPLE_HOSTS):
                take(kind, match.start(), match.start() + len(value))
        plain = pattern.sub(lambda match: ';' * len(match[0]), plain)   # same length: what is found later keeps its place
    for match in _PHONE.finditer(plain):
        number = match[0] if ')' in match[0] else match[0].lstrip('(')   # a bracket around the number is not of it
        start = match.end() - len(number)
        if _is_phone(number, plain[plain.rfind('\n', 0, start) + 1:start], plain[match.end():].split('\n', 1)[0]):
            linked = text[start:match.end()].translate(_ASCII) != number
            take('phone', start, match.end(), number if linked else None)
    return [item for _, item in sorted(found, key=lambda pair: pair[0])]


def _needle(kind, value):
    if kind == 'phone':
        return _core(value.translate(_ASCII))
    value = value.lower()
    return value if kind == 'email' else re.sub(r'^(?:https?://)?(?:www\.)?', '', value).rstrip('/')


def _patterns(item) -> list[str]:
    """What finds the contact in a text of `_folded`, in the syntax Python and Postgres share."""
    needle = _needle(item['kind'], item['value'])
    if item['kind'] == 'email':
        return [rf'(?<![a-z0-9._%+-]){re.escape(needle)}(?![a-z0-9-]|\.[a-z0-9])']
    if item['kind'] == 'web':
        return [rf'(?<![a-z0-9@._-])(?:www\.)?{re.escape(needle)}(?![a-z0-9-]|\.[a-z0-9])']
    # Digits after a space may belong to the sentence ("020 7946 0123 10 lines"): without that last group it must stand alone in the source
    shorter = _needle('phone', item['value'].translate(_ASCII).rpartition(' ')[0])
    return [_LOOSE.join(needle) + r'(?!\d)', *([_LOOSE.join(shorter) + rf'(?!{_LOOSE}\d)'] if len(shorter) >= 7 else [])]


def _folded(text):
    return text.translate(_ASCII).lower()


def not_in(contacts, text) -> list[dict]:
    """The `contacts` that `text` does not state, in any way of writing them."""
    folded = _folded(text)
    return [item for item in contacts if not any(re.search(pattern, folded) for pattern in _patterns(item))]


def sentences(contacts) -> tuple[str, ...]:
    """What the card said of each contact, for the self-test's checker."""
    return tuple(SENTENCES[item['kind']].format(contact=item['value']) for item in contacts or ()
                 if isinstance(item, dict) and item.get('kind') in SENTENCES and isinstance(item.get('value'), str))


def _connected_to(manifest, client_root) -> str:
    """The text of everything of the build but its instructions and its knowledge: its settings, and its connections' and tools' own modules,
    where the addresses its tools use stand. Blocking."""
    from agentogami.kernel.compose.kept_queries import module_text
    spec = manifest.get('spec') or {}
    capabilities = {key: value for key, value in (spec.get('capabilities') or {}).items() if key != 'retrieval'}
    parts = [json.dumps({**spec, 'instructions': '', 'capabilities': capabilities}, ensure_ascii=False)]
    for module in (spec.get('tools') or {}).get('modules') or ():
        try:
            parts.append(module_text(client_root, module))
        except Exception:   # noqa: BLE001 - a packaged tool has no text of its own here
            continue
    return '\n'.join(parts)


def _of_a_tool(item, connected) -> bool:
    if item['kind'] == 'web':   # the same host is enough: the path is the tool's business
        item = {'kind': 'web', 'value': re.split(r'[/?#]', _needle('web', item['value']))[0]}
    return not not_in([item], connected)


async def unsaid_contacts(routes, products, principal, workspace_id, manifest, client_root) -> list[dict]:
    """[{kind, value}]: the contacts in the instructions of the build `manifest` that this client never typed to the Brain about this agent
    and its knowledge does not hold. [] at once when the instructions state none. `routes`: the host's spec routes (its units and its spec)."""
    from agentogami.hosts.quality_client_requests import typed_until
    contacts = contacts_in((manifest.get('spec') or {}).get('instructions') or '')
    if contacts:
        contacts = not_in(contacts, '\n'.join(manifest.get('assumed') or ()))
    if contacts:
        connected = await asyncio.to_thread(_connected_to, manifest, client_root)
        contacts = [item for item in contacts if not _of_a_tool(item, connected)]
    if contacts:
        contacts = not_in(contacts, '\n'.join(await typed_until(SimpleNamespace(host=routes), products, principal, workspace_id, None)))
    return await _not_in_the_knowledge(routes, principal, workspace_id, manifest, contacts) if contacts else []


async def _not_in_the_knowledge(routes, principal, workspace_id, manifest, contacts):
    """The `contacts` no document or page holds, of this workspace or of the agent's own list, in its text or its address."""
    from sqlalchemy import func, or_, select
    from agentogami.capabilities.knowledge.store import chunk_rows, sources
    from agentogami.hosts.brain_knowledge_cards import knowledge_indexes
    from agentogami.kernel.policy import scope_of
    retrieval = ((manifest.get('spec') or {}).get('capabilities') or {}).get('retrieval') or {}
    indexes = {*knowledge_indexes(routes), retrieval.get('index')} - {None}

    def here(table):
        return table.c.client_id == principal.client_id, table.c.tenant_id == principal.tenant_id, table.c.index_name.in_(indexes)
    async with routes.units(scope_of(principal)) as uow:
        ours = (await uow.session.execute(select(sources.c.source_id, sources.c.source).where(*here(sources), or_(
            sources.c.workspace_id == workspace_id, sources.c.source_id.in_(list(retrieval.get('sources') or ())))))).all()
        contacts = not_in(contacts, '\n'.join(row.source for row in ours))
        if not ours or not contacts:
            return contacts
        # Each text folded once, then every pattern on it in one pass (OFFSET 0 keeps the planner from folding it again for each)
        texts = select(func.lower(func.translate(chunk_rows.c.text, *_DIGITS)).label('body')).where(
            *here(chunk_rows), chunk_rows.c.source_id.in_({row.source_id for row in ours})).offset(0).subquery()
        row = (await uow.session.execute(select(*(func.bool_or(or_(*(texts.c.body.op('~')(pattern) for pattern in _patterns(item))))
                                                  for item in contacts)))).one()
    return [item for item, found in zip(contacts, row) if not found]
