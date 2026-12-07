"""The reply language of a built agent, set per turn by the runtime (C1; design section 10.1 layer 7, L981-1000, and law L5;
compose-context.md section 4 "context contributions"; `tail.py`).

The problem: 4 of its 11 self-test failures were an English question answered in
Persian, although the agent's instructions say "Reply in the language the person used. Persian gets Persian script; English
gets English." The same failure is in bakery (P102) and S6. It is random: a case passed in one evaluation and failed in the
next. So an edit of the instructions cannot fix it, and the improvement loop that keeps adding language rules to them only
grows the instructions. A rule the model must always follow belongs in the runtime, not in the prompt.

What this module is: a pure function of the person's last message. `reply_language_directive(messages)` returns one line for
layer 7, or None. `Composer.assemble` gives it to the request tail as its `reply_language` port for a built agent
(`applies_to(spec)`), and the tail joins it after the client's layer-7 text, so it rides after the history on a copy of each
request: never stored, never in the instructions, and so the cache prefix is unchanged (`tail.py`). It is read from the
messages themselves with no copy, so an agent with no client volatile function costs no copy of its history (review of the
first version, which wrapped the volatile function). It is a directive and not a fact the agent may state: layer 1 keeps its
rule "never narrate your choice of language" (`layers.py`), and the wording ("The person writes in English. Unless your
instructions or the person ask for another language, reply in English.") is true of any last message, a number alone
included, and gives way to an agent whose instructions name a language and to a person who asks for another.

Which language, and when it says nothing (every number is a parameter, `docs/REFERENCE-PARAMETERS.md`, "Reply language of a
built agent"; the lists below are documented there too):

- Persian: Arabic-script letters are at least `MAJORITY` of the message's letters, and at least one letter is Persian-only
  (pe U+067E, che U+0686, zhe U+0698, gaf U+06AF, Persian yeh U+06CC, keheh U+06A9), and none is a letter that Persian does
  not use (`_NOT_PERSIAN`: Urdu, Sorani, Arabic, Pashto and Sindhi have them). Arabic dialects write che and pe too but with
  Arabic yeh, kaf or teh marbuta, and Pashto and Sindhi have letters of their own, so none is called Persian. Persian typed
  on an Arabic keyboard (yeh and kaf of Arabic) says nothing, which is safe.
- English: Latin letters are at least `MAJORITY`; there are at least `MIN_ENGLISH_WORDS` different common English words
  (`ENGLISH_FUNCTION_WORDS`), **at least one of them English-only** (not in `SHARED_FUNCTION_WORDS`, the words that Dutch,
  Afrikaans, Danish, Norwegian, Swedish, Spanish, Turkish, Italian, Portuguese or German use too: "is", "of", "my", "i", "for",
  "do", "have", "just", "has"), or the message opens with an English-only question word (`ENGLISH_OPENERS`: "Does Pro include
  Advanced mode?"). Shared words never make English however many there are ("Is my rekening aktief?" is Afrikaans, "Har I en
  plan for studerende?" Danish); the cost is that "Is shipping free?" and "Is my payment confirmed?" say nothing, which is
  safe. And no veto word: a Finglish marker (Persian written in Latin letters: "kredit am tamoom shod chikar konam?"; Finglish
  is not English and naming it English would make the failure worse), one `FOREIGN_MARKERS` word (a word of another
  Latin-script language that English never uses: "het", "niet", "jeg", "kan", "har"), or `FOREIGN_WEAK_MARKERS` words (words
  English also uses: "die", "la", "dat"): one weak word vetoes when the message has no English-only word, and at least two
  different weak words veto when they are at least as many as the message's English-only words. A message with both scripts
  that ends in a Persian word (a short Persian question after an English error log) is not English either. These rules are
  measured on a corpus of 228 foreign and 84 English support messages and a held-out set of 30 and 30
  (`tests/kernel/context/test_reply_language_corpus.py`): zero foreign messages called English **of the measured languages**
  (Dutch, Afrikaans, Danish, Norwegian, Swedish, German, French, Spanish, Portuguese, Italian, Indonesian, Turkish, Vietnamese,
  Tagalog and Finglish; a language not measured is not covered), and raw English recall at least 85% with the sentences the
  rule leaves at None on purpose counted as misses (they are listed there, each with its reason, at most 12).
- A last message with no letters (a number alone, an order id) takes the most recent earlier user message that has letters,
  as the judge does (`capabilities/quality/grading.py:LANGUAGE_CRITERION`: "the language of their earlier messages when it
  has no words, such as a number alone"). A message that has letters but too few to judge ("Thanks!") does not fall back:
  the person may have changed language, so it says nothing.
- Anything else (Arabic, another script, a mix with no clear majority, too few letters, Finglish) says nothing: the
  instructions and the model decide, as before.

What counts as the person's words: the text of the newest user prompt that has letters (a retry prompt or a tool result is
not a user prompt), before the first `<untrusted_tool_result` (the runtime appends rendered attachments to the person's text
in such blocks, `kernel/runtime/lifecycle.py` and `dispatch/attachment_rendering.py`; an English file must not turn a Persian
question into an English one) and before `TASK_BRIEF_SEPARATOR` (a task run's input is the objective plus a brief of rows
with English keys, `hosts/task_starter.py:_brief`; only the objective is the person's), without the tokens that hold a digit,
a URL or an address (an order id, a link). A message longer than
`MAX_CHARS` is read by its first and last halves, so the cost per request is bounded. The compaction note
(`<untrusted_history_summary>`, `context/compaction.py`) is the model's summary, never the person's.

Which agents: `applies_to(spec)`. A built agent has the profile assist or act (`hosts/buildspec_destination.py:
PROFILE_CHOICES`; a draft cannot select another, research and operator are the trusted designer's). The brain is the
operator profile with an internal audience (`brain.kernel.brain_agentspec`), and its own prompt handles its language with the
client. The profile is the discriminator, not the audience (a built staff agent has the internal audience) and not the name
(compose does not know the brain's), and an allow-list of the two built profiles fails closed for a profile added later.

Benchmark: per-turn reply language (ephemeral turn context) → hermes-agent@0a374d16 agent/turn_context.py:compose_user_api_content and _merge_gateway_notes (also agent/title_generator.py:_LANGUAGE_RULE_MATCH_USER/_MACHINE_PREFIXES) → Hermes has no language detector: reply language is only a prompt rule ("same language as the user's ... unless they request otherwise"); its per-turn notes ride the current user message behind the cached prefix, never the system prompt; machine-authored openers are skipped → ours: a runtime-detected Persian/English directive (else nothing), re-rendered every request after the history and never stored; same "unless the person asks otherwise" escape; compaction note and task brief skipped like Hermes's machine prefixes; difference: Hermes never asserts the language, ours does, so false positives are refused by vetoes → tests/kernel/context/test_reply_language*.py
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, Literal

from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart

from agentogami.contracts import AgentSpec, Profile
from agentogami.kernel.context.tasks import TASK_BRIEF_SEPARATOR
from agentogami.kernel.events.carried import carried_words, is_carried

__all__ = [
    "ENGLISH_FUNCTION_WORDS",
    "ENGLISH_OPENERS",
    "FINGLISH_MARKERS",
    "FOREIGN_MARKERS",
    "FOREIGN_WEAK_MARKERS",
    "MAJORITY",
    "MAX_CHARS",
    "MIN_ENGLISH_WORDS",
    "MIN_LETTERS",
    "Language",
    "applies_to",
    "detect_language",
    "reply_language_directive",
]

Language = Literal["english", "persian"]

# The parameters. All NET-NEW (docs/REFERENCE-PARAMETERS.md, "Reply language of a built agent").
MIN_LETTERS: Final = 8
"""Fewest letters (after the digit, URL and address tokens are left out) a message needs for a language to be told."""
MAJORITY: Final = 0.6
"""The share of a message's letters one script needs to count as its clear majority (three letters in five)."""
MIN_ENGLISH_WORDS: Final = 2
"""Fewest different English function words an English message holds."""
MAX_CHARS: Final = 2000
"""Most characters of one message that are read: a longer one is read by its first and last halves. The detector runs before
every model request, so its cost must not grow with the message (a megabyte of text, or one token of 100,000 letters)."""

_DIRECTIVES: Final[dict[Language, str]] = {
    "persian": "The person writes in Persian. Unless your instructions or the person ask for another language, reply in Persian.",
    "english": "The person writes in English. Unless your instructions or the person ask for another language, reply in English.",
}

# Persian-only letters: pe, che, zhe, gaf, Persian yeh and keheh. Arabic writes yeh and kaf as U+064A and U+0643.
_PERSIAN_ONLY: Final = frozenset("\u067e\u0686\u0698\u06af\u06cc\u06a9")
# Letters Persian never uses that other languages of the script do. Urdu (tteh U+0679, ddal U+0688, rreh U+0691, noon
# ghunna U+06BA, yeh barree U+06D2, heh goal U+06C1, heh doachashmee U+06BE) and Sorani Kurdish (reh with small v below
# U+0695, lam with small v U+06B5, oe U+06C6, yeh with small v U+06CE, ae U+06D5). Arabic (teh marbuta U+0629, alef maksura
# U+0649, yeh U+064A, kaf U+0643: Persian writes yeh and kaf U+06CC and U+06A9, and Arabic dialects write the Persian che and
# pe too, "\u0686\u0645" for "how much"). Pashto (teh, dal and reh with a ring U+067C, U+0689, U+0693, reh and seen with
# dots U+0696, U+069A, kaf with a ring U+06AB, hah with hamza and with three dots U+0681, U+0685, e U+06D0, yeh with a tail
# U+06CD, noon with a ring U+06BC) and Sindhi (swash kaf U+06AA, rnoon U+06BB, tehe U+067F, beheh U+0680, tteheh U+067A,
# teh with three dots U+067D, peheh U+06A6, dyeh U+0684, nyeh U+0683, tcheheh U+0687, dal U+068F, U+068C, U+068A, gueh
# U+06B3, ngoeh U+06B1, reh with four dots U+0699, beeh U+067B). A text with one of them is not Persian though it has a
# Persian-only letter. The cost: Persian typed on an Arabic keyboard (yeh and kaf of Arabic) says nothing, which is safe.
_NOT_PERSIAN: Final = frozenset(
    "\u0679\u0688\u0691\u06ba\u06d2\u06c1\u06be\u0695\u06b5\u06c6\u06ce\u06d5"  # Urdu, Sorani
    "\u0629\u0649\u064a\u0643"  # Arabic
    "\u067c\u0689\u0693\u0696\u069a\u06ab\u0681\u0685\u06d0\u06cd\u06bc"  # Pashto
    "\u06aa\u06bb\u067f\u0680\u067a\u067d\u06a6\u0684\u0683\u0687\u068f\u068c\u068a\u06b3\u06b1\u0699\u067b"  # Sindhi
)

# Finglish: Persian in Latin letters. A message with one of these words is never called English. Short on purpose: the
# greetings and verb forms of the evidence ("kredit am tamoom shod chikar konam?", salam, chetori, mersi, lotfan, mikham,
# chera) and their near forms, and the particles of English-Finglish code-switching ("is it possible ke pool ro pas begiram?":
# ke "that", ro the object marker; "order am kojast? is it shipped?": kojast "where"). Words that are also English or common
# elsewhere are left out (bad, man, are, am, in, to, on, dare).
FINGLISH_MARKERS: Final = frozenset({
    "ke", "ro", "kojast", "begiram",
    "salam", "slm", "merci", "mersi", "mamnoon", "mamnun", "lotfan", "chetori", "chetor", "chikar", "chekar", "chera",
    "mikham", "mikhastam", "nemikham", "mishe", "nemishe", "mitoonam", "mitonam", "tamoom", "tamam", "shod", "shode",
    "shodeh", "konam", "konim", "konid", "kardam", "kardid", "khoob", "khub", "kheili", "kheyli", "daram", "nadaram",
    "hastam", "nistam", "sefaresh", "pardakht", "kharid",
})

# Plain English function words of a question or a request. Words that are also Finglish or another language's are left out:
# "in", "to", "on" and "are" are everyday Finglish (the words for "this", "you", "that" and "yes"), "am" splits a Finglish
# possessive, and "a", "an", "no", "man", "bad" and "dare" are words of other languages or of Finglish. "was" is left out
# too: German and Dutch "was" beside German "will" ("Ich will wissen, was das kostet") would make two hits. The words that
# other languages share ("do", "is", "my", ...) stay in the list but are in SHARED_FUNCTION_WORDS: they count as a hit, never as
# the English-only word a message needs.
ENGLISH_FUNCTION_WORDS: Final = frozenset({
    "the", "and", "is", "what", "when", "where", "why", "how", "who", "which", "do", "does", "did", "can", "could", "would",
    "should", "will", "my", "your", "you", "this", "that", "these", "those", "with", "from", "have", "has", "not", "please",
    "thanks", "hello", "there", "they", "their", "it's", "i'm", "don't", "of", "for", "about", "at", "by", "we", "our",
    "it", "if", "or", "but", "any", "some", "just", "only", "were",
    "i", "what's", "isn't", "doesn't", "hasn't", "can't", "didn't", "won't", "i've",
    "yet", "still", "already", "been", "get", "got", "need", "needs", "thank", "much", "many", "than", "then", "again",
    "very", "too", "here", "shipped", "charged", "received", "forgot", "wrong", "twice",
})

# Other Latin-script languages (review MAJOR 1, the reviews of C1, and the corpus test). "is", "of", "we", "by", "i", "for",
# "at", "my", "do", "will", "have", "just" and "has" are English function words and also words of Dutch, Afrikaans, Danish,
# Norwegian, Swedish, Spanish, Turkish, Italian, Portuguese or German ("Is het abonnement maandelijks of jaarlijks?" has two
# hits; "Har I mulighed for at sende i dag?" has three), so the rule for English never counts them as evidence
# (`SHARED_FUNCTION_WORDS`): English needs an English-only word or an English-only opener, however many shared words there
# are. That is the principled guard, and no list of the words of one test sentence is needed. Two tiers of vetoes on top:
# FOREIGN_MARKERS: function words of Dutch, Afrikaans, Danish, Norwegian, Swedish, German, French, Spanish, Portuguese,
# Italian, Indonesian, Turkish, Vietnamese and Tagalog that English never uses; one of them vetoes the English directive. They are words
# of the language and not of one sentence (a noun such as "tarjeta" or "kartu" turns up in English as a loan or a file name,
# and "ist", "ini" and "dari" are in "3pm IST", "settings.ini", "Dari language pack"): the lists are not the guard, the rule
# above is. FOREIGN_WEAK_MARKERS: words English also uses ("die", "la", "le", "el", "dat", "pour", "les", "il", "og", "non" in
# "non profit", "las" in "Las Vegas"): one of them vetoes when the message has no English-only word, and at least
# MIN_FOREIGN_WEAK different ones veto when they are at least as many as the message's English-only words, so "Does the plan
# work with Le Monde and El Pais feeds?" (two weak, four English-only) stays English. Words that are plain English too ("per",
# "os", "est", "um", "se", "van", "con", "ons", "mau", "dan", "di", "als", "med", "costa") are not markers: "the price per
# user", "add-ons count toward MAU", "Can Dan ...", "Costa Rica" are English.
# Words added to ENGLISH_FUNCTION_WORDS for recall ("yet", "still", "already", "been", "get", "got", "need", "much", ...) were
# each checked against the foreign half of the corpus; "want" and "help" (Dutch, Afrikaans) and "late" (Norwegian), "arrive"
# (French), "also" (German), "under" and "all" (Scandinavian) were refused.
FOREIGN_MARKERS: Final = frozenset({
    # Dutch, Afrikaans
    "het", "een", "niet", "wat", "dit", "mijn", "maar", "ook", "voor", "zijn", "naar", "kunnen", "nie", "ik", "ek", "jy",
    "jij", "waar", "hoeveel", "vir", "graag", "nog", "jullie", "julle", "hoe", "mij", "wij", "hebben", "heb",
    "heeft", "wil", "omdat", "geen", "bedankt", "alstublieft", "asseblief", "dankie", "hulle",
    "baie", "moet", "moeten", "om", "wel", "daar", "veel", "kry", "nou", "waarom", "wanneer",
    "jouw", "zou", "zal", "wordt", "worden", "gaan", "doen",
    # Danish, Norwegian, Swedish
    "det", "jeg", "ikke", "hvad", "hva", "gerne", "vil", "hvor", "hvordan", "noget", "jag", "inte", "och", "\u00e4r", "vad",
    "hur", "mycket", "ett", "hej", "finns", "fr\u00e5n", "ocks\u00e5",
    "kan", "har", "dere", "ni", "ogs\u00e5", "mulighed", "mulighet",
    # German
    "ich", "nicht", "und", "ein", "eine", "das", "der", "ob", "kann", "mehr", "wir", "wie", "viel", "danke",
    "wann", "warum", "auf", "mein", "meine", "haben", "habe", "m\u00f6chte", "gibt", "noch", "nur", "auch", "aber",
    "oder", "wenn", "dass", "sind", "wird", "k\u00f6nnen", "f\u00fcr",
    # French
    "je", "dans", "avec", "vous", "nous", "mais", "cette", "combien", "quand", "bonjour",
    "oui", "suis", "sont", "tr\u00e8s", "peux", "peut", "veux", "voudrais", "aussi", "pouvez", "livrez", "c'est",
    # Spanish, Portuguese, Italian
    "que", "una", "uma", "puedo", "est\u00e1", "n\u00e3o", "\u00e9", "ou", "sono", "cu\u00e1nto", "quiero", "gracias",
    "hola", "tengo", "voc\u00ea", "obrigado", "quanto", "posso", "preciso", "quero", "ol\u00e1", "tambem",
    "muito", "isso", "questo", "grazie", "ciao", "della", "anche", "perch\u00e9", "cosa", "m\u00eas",
    # Indonesian
    "saya", "bagaimana", "berapa", "tidak", "itu", "untuk", "dengan", "bisa",
    "tolong", "apakah", "sudah", "belum", "kapan",
    # Turkish
    "bir", "i\u00e7in", "kadar", "nas\u0131l", "de\u011fil", "ve", "miyim", "merhaba", "sipari\u015f", "benim",
    # Vietnamese, typed with or without accents (review F2 of C1: "Toi can doi the tin dung cua toi" has the English words
    # "can" and "the")
    "toi", "cua", "khong", "duoc", "minh", "nhe", "vay", "giup", "voi", "roi", "hoi",
    "t\u00f4i", "c\u1ee7a", "kh\u00f4ng", "\u0111\u01b0\u1ee3c", "gi\u00fap", "m\u00ecnh",
    # Tagalog
    "ang", "mga", "naman", "kasi", "kung", "hindi", "ako", "paano", "saan", "kailan",
    "magkano", "salamat", "pwede", "puwede", "gusto", "paki", "namin", "natin",
})
FOREIGN_WEAK_MARKERS: Final = frozenset({
    "dat", "die", "la", "le", "el", "los", "las", "er", "non", "por", "des", "pas", "para", "che", "mig", "de", "pour", "les", "og",
    "il", "ne", "en", "ce", "mon", "mes", "te", "uw", "mag", "dove", "apa", "ada", "yang",
    # Tagalog and Vietnamese words that English uses too, as abbreviations, names or code (C1 review): "send me the PO",
    # "a BA in finance", "set lang to English"; as strong markers each one alone vetoed the English directive
    "po", "ba", "lang", "ko", "ng", "ito", "cho", "ano", "sana",
})
MIN_FOREIGN_WEAK: Final = 2
"""Fewest different weak foreign words that veto the English directive (and no fewer than the English-only function words)."""
SHARED_FUNCTION_WORDS: Final = frozenset({"is", "of", "we", "by", "i", "for", "at", "my", "do", "will", "have", "just", "has"})
"""English function words that Dutch, Afrikaans, Danish, Norwegian, Swedish, Spanish, Turkish, Italian, Portuguese or German
use too: they count toward `MIN_ENGLISH_WORDS` but are never the English-only word a message needs, and not against the weak
foreign words ("Is my rekening aktief?" is Afrikaans)."""
MIXED_PERSIAN_LETTERS: Final = 20
"""Arabic-script letters (with a Persian-only one) that make a mostly-Latin message a mix and not English: a Persian sentence
beside a long English paste. A quoted Persian phrase ("خیلی ممنون", 9 letters) is under it."""

# English-only words that open a question. One of them as the first word of the message is enough: "Does Pro include
# Advanced mode?" has no second function word. Words that are also another language's are left out: "do", "is", "can" and
# "will" (Portuguese, Dutch, Turkish, German), and "did" (Finglish for "saw"), as the words above that are left out.
ENGLISH_OPENERS: Final = frozenset({
    "does", "what", "what's", "why", "how", "when", "where", "who", "which", "whose", "could", "would", "should",
})

_UNTRUSTED_BLOCK: Final = re.compile(r"<untrusted_tool_result", re.IGNORECASE)
_SUMMARY_NOTE: Final = "<untrusted_history_summary>"
_WORD: Final = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_ARABIC_SCRIPT: Final = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))
_LATIN_END: Final = 0x0250  # Basic Latin, Latin-1 Supplement, Latin Extended-A and -B


def _sample(text: str) -> str:
    """`text`, or its first and last halves of `MAX_CHARS` when it is longer: linear in `MAX_CHARS`, not in the message."""
    if len(text) <= MAX_CHARS:
        return text
    half = MAX_CHARS // 2
    return text[:half] + " " + text[-half:]


def _words(text: str) -> str:
    """`text` without the tokens that are not words: those that hold a digit, a URL (`://`, `www.`) or an address (`@`).
    Token by token, in one pass: a pattern that matches "any run of non-spaces holding one of these" backtracks quadratically
    on one long token with none of them, and the run is the person's own text."""
    return " ".join(
        token for token in text.split()
        if not (any(char.isdecimal() for char in token) or "://" in token or "@" in token or "www." in token)
    )


def _is_arabic_script(letter: str) -> bool:
    code = ord(letter)
    return any(first <= code <= last for first, last in _ARABIC_SCRIPT)


def detect_language(text: str) -> Language | None:
    """The language of `text` (see the module docstring), or None when it cannot be told."""
    words = _words(_sample(text))
    letters = [char for char in words if char.isalpha()]
    if len(letters) < MIN_LETTERS:
        return None
    total = len(letters)
    if sum(1 for char in letters if _is_arabic_script(char)) / total >= MAJORITY:
        seen = set(letters)
        return "persian" if seen & _PERSIAN_ONLY and not seen & _NOT_PERSIAN else None
    if sum(1 for char in letters if ord(char) < _LATIN_END) / total >= MAJORITY:
        tokens = _WORD.findall(words.lower().replace("\u2019", "'"))
        if any(token in FINGLISH_MARKERS for token in tokens):
            return None
        if any(token in FOREIGN_MARKERS for token in tokens):
            return None
        english = {token for token in tokens if token in ENGLISH_FUNCTION_WORDS}
        english_only = (english - SHARED_FUNCTION_WORDS) or ({tokens[0]} if tokens and tokens[0] in ENGLISH_OPENERS else set())
        weak = {token for token in tokens if token in FOREIGN_WEAK_MARKERS}
        if weak and (not english_only or (len(weak) >= MIN_FOREIGN_WEAK and len(weak) >= len(english_only))):
            return None
        arabic = sum(1 for char in letters if _is_arabic_script(char))
        if arabic and set(letters) & _PERSIAN_ONLY and (
            arabic >= MIXED_PERSIAN_LETTERS or _is_arabic_script(next(char for char in reversed(letters)))
        ):
            return None  # a Persian sentence beside a long English paste, or a message that ends in Persian: not English
        if english_only and (len(english) >= MIN_ENGLISH_WORDS or tokens[0] in ENGLISH_OPENERS):
            return "english"
    return None


def _person_text(messages: Sequence[ModelMessage]) -> str | None:
    """The person's words in the newest user prompt that has letters (see the module docstring), or None."""
    for message in reversed(messages):
        if not isinstance(message, ModelRequest):
            continue
        for index in reversed(range(len(message.parts))):
            part = message.parts[index]
            if not isinstance(part, UserPromptPart):
                continue
            content = part.content
            text = content if isinstance(content, str) else "\n".join(item for item in content if isinstance(item, str))
            if is_carried(message, index):
                text = carried_words(text)[0]   # The person's words, never the platform's English line
            if text.lstrip().startswith(_SUMMARY_NOTE):
                continue
            text = _sample(_UNTRUSTED_BLOCK.split(text.split(TASK_BRIEF_SEPARATOR, maxsplit=1)[0], maxsplit=1)[0])
            if any(char.isalpha() for char in _words(text)):
                return text
    return None


def reply_language_directive(messages: Sequence[ModelMessage]) -> str | None:
    """The layer-7 line for a request that carries `messages`, or None (see the module docstring)."""
    text = _person_text(messages)
    language = None if text is None else detect_language(text)
    return None if language is None else _DIRECTIVES[language]


def applies_to(spec: AgentSpec) -> bool:
    """Whether `spec` is a built agent, which `Composer.assemble` gives the directive (see the module docstring). A built
    agent with the private code sandbox composes as `operator`; the brain, also `operator`, never has `code_sandbox`
    (it has `exec`), so the capability tells them apart and any other operator agent still gets nothing."""
    return spec.profile in (Profile.ASSIST, Profile.ACT) or (
        spec.profile is Profile.OPERATOR and "code_sandbox" in spec.capabilities)
