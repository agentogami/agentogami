"""The client's own words on whether an action goes through at once: found in his messages, kept whole, by the host.

The Brain names an action and quotes the client (`runs`, connector_drafts.py). What is stored, and shown on the build card, is never
that quote: the host finds it in what the client typed (`Said`, read from the runs a person sent by hosts/client_words.py) and keeps
the whole message when it is short, else the whole sentence, so a "never" the quote left out is on the card. A short reply says little
by itself, so the Brain's message it answered is kept beside it, as the Brain's. Used where an answer is staged and once more before
the build card exists (hosts/buildspec_destination.py), by the same rules."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from brain.designer_ops import _EDGE, folded

MAX_SAID_CHARS = 1_000      # = agentogami/connector_recipes.py MAX_SAID_CHARS (product code cannot import it)
WHOLE_MESSAGE_CHARS = 300   # NET-NEW: a message up to this long is kept whole, a longer one by the sentence of the quote
SHORT_REPLY_CHARS = 80      # NET-NEW: with a message up to this long the Brain's message it answered is kept too


@dataclass(frozen=True)
class Said:
    """One message the client typed, and the Brain's message directly before it in that conversation (None: there was none)."""
    text: str
    asked: str | None = None


# A sentence ends at a full stop or an exclamation mark, or at an empty line. Not at a question mark (the answer to it follows: "At
# once? No.") nor at the dot of "No. 7" or "e.g. this", nor between a heading's colon and its list: when in doubt the sentence is longer
_END = re.compile(r'[.!\u06d4\u2026]+["\'\u00bb\u201d)\]]*(?=\s+(\S))|[\u3002\uff01]+[\u300d\u300f\u201d]*|(?<!:)\n[ \t]*\n')


def _plain(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`text` as `designer_ops.normalize` compares it, with the span of the original each character came from."""
    out, spans = [], []
    for char, span in zip(*folded(text)):
        if char.isspace():
            if out and out[-1] != ' ':
                out.append(' ')
                spans.append(span)
            continue
        for one in char.casefold():
            out.append(one)
            spans.append(span)
    return ''.join(out), spans


def _inside_a_word(left: str, right: str) -> bool:
    """Whether a cut between these two characters splits a word. Scripts written without spaces (Thai, Chinese, Japanese) have no such
    cut to see; the text is widened to the sentence all the same."""
    return all((char.isalnum() or unicodedata.combining(char)) and not ('\u0e00' <= char <= '\u0eff' or '\u2e80' <= char <= '\uffdc')
               for char in (left, right))


def _found(quote: str, text: str) -> tuple[int, int] | None:
    """Where `quote` stands in `text` as whole words, or None."""
    wanted, (plain, spans) = _plain(quote)[0].strip(_EDGE), _plain(text)
    start = plain.find(wanted) if wanted else -1
    while start >= 0:
        end = start + len(wanted)
        if not (start and _inside_a_word(plain[start - 1], plain[start])) and not (
                end < len(plain) and _inside_a_word(plain[end - 1], plain[end])):
            return spans[start][0], spans[end - 1][1]
        start = plain.find(wanted, start + 1)
    return None


def _widened(text: str, start: int, end: int) -> str:
    if len(text.strip()) <= WHOLE_MESSAGE_CHARS:
        return text.strip()
    first, last = 0, len(text)
    for match in _END.finditer(text):
        after = match.group(1)
        if after is not None and (after.islower() or after.isdigit()):
            continue
        if match.end() <= start:
            first = match.end()
        elif match.end() >= end:
            last = match.end()
            break
    return text[first:last].strip()


def _names(action: str, text: str) -> bool:
    """Whether `text` says a word of the action's own name (`cancel_order`: "cancel" or "order")."""
    plain = _plain(text)[0]
    return any(len(word) > 3 and word.casefold() in plain for word in re.split(r'[^A-Za-z0-9]+', action))


NOT_SAID, NO_QUESTION, TOO_LONG = 'not_said', 'no_question', 'too_long'


def answers(action: str, quote: str, messages) -> tuple[list[dict], str | None]:
    """([{'said', 'asked'?}], why): what the client said that `quote` stands for, newest message first, or why nothing counts: he never
    wrote it, a short reply that answers no question and does not name the action, or a sentence too long to show whole."""
    found, why = [], NOT_SAID
    for message in reversed(messages):
        place = _found(quote, message.text)
        if place is None:
            continue
        said = _widened(message.text, *place)
        if len(said) > MAX_SAID_CHARS:
            why = TOO_LONG if why == NOT_SAID else why
            continue
        short = len(said) <= SHORT_REPLY_CHARS and said == message.text.strip()
        if short and message.asked is None and not _names(action, said):
            why = NO_QUESTION
            continue
        found.append({'said': said, **({'asked': message.asked} if short and message.asked is not None else {})})
    return found, None if found else why


def own_answer(action: str, answer: dict, messages) -> bool:
    """Whether a stored answer (`runs` of a declaration) is what the client said, whole, with the question it answered."""
    kept = {key: answer[key] for key in ('said', 'asked') if key in answer}
    return kept in answers(action, answer['said'], messages)[0]


def answered(runs, messages, held=None) -> tuple[dict, str | None]:
    """({action: {'at_once', 'said', 'asked'?}}, None) for the Brain's `runs` {action: RunsAnswer}, or ({}, why in plain words): the
    text the host found for each quote. `held`: the answers the draft holds; one that the same quote still stands for is kept, so
    loading the same folder again changes nothing."""
    kept, refused = {}, {}
    for action, answer in (runs or {}).items():
        found, why = answers(action, answer.said, messages)
        if why is not None:
            refused.setdefault(why, []).append(action)
            continue
        before = (held or {}).get(action) or {}
        same = {key: before[key] for key in ('said', 'asked') if key in before}
        kept[action] = {'at_once': answer.at_once, **(same if before.get('at_once') is answer.at_once and same in found else found[0])}
    if not refused:
        return kept, None
    return {}, 'Nothing was changed: ' + ' '.join(_WHY[why].format(names=', '.join(names[:5])) for why, names in refused.items()) + _ASK


_WHY = {
    NOT_SAID: 'the words given in runs for {names} are not in what the client wrote (whole words of one of their own messages; the '
              'text of a card, a page or your own message is not theirs).',
    NO_QUESTION: 'the words given in runs for {names} are a short reply to no question of yours, so they do not say which action.',
    TOO_LONG: 'the client\'s sentence quoted in runs for {names} is too long to show whole on the build card.'}
_ASK = (' Whether an action goes through at once is their decision: ask them in plain words, naming the action, and copy their answer '
        'exactly into said. Until they answer, leave the action out of runs; it then asks them each time.')
