"""review 1 (I1): the words of the client's card for `transition_quality_case`, the way a case leaves the test set apart from a build
(a build's own card lists the questions it retires: `build_retire.py`).

The card read only "Updating a test question" with Allow once and Deny, so a client could retire or set aside a case written from
their own words without seeing it, and with it the request's Go live gate. Now the host reads the case version
when the call is prepared (`hosts/quality._BoundQuality._case_facts`) and puts what the card shows into the preconditions under
`card` (the question, the state now and after, and for a case from the client's words their sentence), so the approval's digest
binds exactly what was shown (invariant 3); the case version's sha256, which the transition checks, binds the same words.
"""
CLIENT_REQUEST = 'client_request'
# what happens to the question, in one sentence a client reads (its states are the platform's own words, never the card's)
SAYS = {'retired': 'Take the test question {} out of the self-test.',
        'quarantined': 'Set the test question {} aside: the self-test does not ask it for now.'}
SHOWN_CHARS = 400   # docs/REFERENCE-PARAMETERS.md: how much of a question or quote the card line shows


def _clip(text) -> str:
    flat = ' '.join(str(text).split())
    return flat if len(flat) <= SHOWN_CHARS else flat[:SHOWN_CHARS].rstrip() + '…'


def card_facts(payload, state, target) -> dict:
    """What the card shows for a case version `payload` in `state`, going to `target`: {question, from, to[, quote]}."""
    facts = {'question': _clip(payload.get('input', '')), 'from': state, 'to': target}
    if payload.get('source') == CLIENT_REQUEST and isinstance(payload.get('quote'), str):
        facts['quote'] = _clip(payload['quote'])
    return facts


def card_text(args, card) -> str:
    """The card's words from the bound facts `card`, or, from a host that reads none, the bare action on the case id."""
    if not card:
        return SAYS[args.state].format(args.version_id[:12])
    text = SAYS[card['to']].format(f'"{card["question"]}"')
    if 'quote' in card:
        text += f" We wrote it from your words: \"{card['quote']}\"."
    return text
