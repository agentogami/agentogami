"""R1 / design 8.1, 10.2 / agentic-rag spec 4.1 (AR.1) / STUDY-2026-11 6.3: the keyword analyzer, for Persian and English.

One small pure function turns text into terms, and the SAME function runs over a chunk when it is stored and over a
question when it is searched, so the two sides of a match always agree. No dependency (standard library only).

The steps, in order:
  1. NFKC; delete bidi marks and the soft hyphen, the Arabic diacritics (U+064B-065F, U+0670) and kashida (U+0640);
     fold letters to the Persian form (ي ى to ی, ك to ک, ة ۀ to ه, أ إ آ ٱ to ا, ؤ to و, ئ to ی); Persian and Arabic-Indic
     digits to ASCII; NUL to a space; casefold. (`fold`)
  2. Split on anything that is not a letter or a digit, so `GPT-4` is `gpt` and `4`, and `1-3-1` is `1`, `3`, `1`. a code is
     found however it is written: a word holding a letter and a digit (`خطا201`) also yields its digits (`201`), and words joined by a
     hyphen or an underscore whose joined form holds both (`AB-1234X`, `GPT-4`) also yield the joined code (`ab1234x`, `gpt4`).
  3. A word that holds a ZWNJ (U+200C, the Persian half-space) yields its parts AND the joined word (the joined word is
     skipped when its stem equals a part already yielded, so `کتاب‌ها` counts `کتاب` once, as the PDF spelling `کتابها` does). pypdf drops the
     half-space, so a PDF holds `فناوریهای` where a question holds `فناوری‌های`; indexing both forms on both sides is what
     joins them (a stemmer does not: STUDY 6.2).
  4. A Persian-script term loses ONE suffix of `هایی های ها ترین تر` when at least 3 letters stay. Nothing else is
     stripped (not `ی`: it turned `فناوری` into `فناور`), and there is no stop-word list: BM25's idf handles frequent words.
     Latin terms pass through.
  5. A term over 2,046 bytes is dropped (Postgres refuses a longer lexeme).

Postgres never tokenises these terms. Its parser splits `1-3-1` into `'-1' '-3' '1'`, so the stored value is a tsvector
LITERAL rendered here (`lexical_literal`, cast with `::tsvector`) and the search is a tsquery TEXT built here
(`tsquery_text`, cast with `::tsquery`), never `to_tsvector`, `to_tsquery` or `websearch_to_tsquery`.

Benchmark: Persian analysis -> lucene PersianAnalyzer, PersianNormalizer, PersianStemmer (Apache-2.0; docs/refactor/rag/notes/
persian-and-many-docs-research.md; ZWNJ to space, digit and letter folding, plural/comparative suffix stripping) -> the idea is
ported, no code or word list is copied (the suffix list is our own, chosen on our documents: STUDY 6.2; Lucene also strips
`ات ان یی ی`, which broke real matches here) -> as above. Benchmark: query sanitising -> hermes-agent@0a374d16
hermes_state_search.py:_sanitize_fts5_query, _or_relaxed_query (cap the query before any regex work; operators and quotes
become plain text, never syntax; relax an implicit AND into an any-term OR) -> adopted: terms are alphanumeric only, so no
operator survives, the query is an OR of quoted terms, and the cap is a named constant; not adopted: phrase preservation
(the agent's tools take one source at a time) -> tests/capabilities/test_knowledge_lexical.py.
"""
from __future__ import annotations

import re
import unicodedata

# Postgres refuses a lexeme or a tsquery operand longer than this many bytes ("word is too long", 2046).
MAX_LEXEME_BYTES = 2046
# Postgres tsvector limits: at most 256 positions are kept per lexeme, and a position value is at most 16383.
MAX_POSITIONS_PER_LEXEME = 256
MAX_TSVECTOR_POSITION = 16383
# NET-NEW: a tsvector may not exceed 1 MiB (1,048,575 bytes) in Postgres. A chunk is about 400 tokens, so this is only a
# bound for a hostile or huge input; the literal is built within it (lexeme bytes plus a pessimistic per-entry overhead),
# so storing it can never fail, and what does not fit is not indexed.
MAX_TSVECTOR_BYTES = 1_000_000
# NET-NEW: distinct terms one keyword query may use. A natural question holds about 10 to 30 words (a ZWNJ word is up to
# three terms); an agent's keyword query fewer. 64 bounds the statement and the rows it unnests per search.
# Which terms are kept at the cap: the first 64 DISTINCT terms in the order they first appear in the query, so the start of
# a long question is searched and its tail is not.
MAX_QUERY_TERMS = 64

_ZWNJ = "\u200c"
# Characters deleted outright: bidi controls and the soft hyphen, the Arabic harakat and the superscript alef, kashida.
_DELETE = [*map(ord, "\u200e\u200f\u061c\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u00ad"), *range(0x064B, 0x0660), 0x0670, 0x0640]
_FOLD = {
    **dict.fromkeys(_DELETE),
    0: " ",
    **{ord(a): b for a, b in {"ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه", "أ": "ا", "إ": "ا", "آ": "ا",
                              "ٱ": "ا", "ؤ": "و", "ئ": "ی"}.items()},
    **{ord(d): str(n) for n, d in enumerate("۰۱۲۳۴۵۶۷۸۹")},
    **{ord(d): str(n) for n, d in enumerate("٠١٢٣٤٥٦٧٨٩")},
}
# A word: letters and digits, with ZWNJ allowed between its parts (the underscore is not a letter).
_WORD = re.compile("[^\\W_]+(?:\u200c[^\\W_]+)*")
# Words joined by one hyphen (ASCII or U+2010, which NFKC makes of U+2011) or underscore, `AB-1234X`: a code's parts.
_CODE = re.compile("[^\\W_]+(?:\u200c[^\\W_]+)*(?:[-_\u2010][^\\W_]+(?:\u200c[^\\W_]+)*)*")
_DIGITS = re.compile("[0-9]+")
_SUFFIXES = ("هایی", "های", "ها", "ترین", "تر")


def fold(text):
    """Step 1: the one spelling of each letter, digit and mark that the two sides compare."""
    return unicodedata.normalize("NFKC", text).translate(_FOLD).casefold()


# R5 / STUDY-2026-11 5, 9 (find_mentions): the literal match's ONE fold, defined here and used on both sides of a match (the phrase and
# every chunk body in `PgvectorRetriever.mentions`). It is R1's `fold` (letters, digits, ZWNJ, case) with no stem, then the half-space
# removed (a PDF holds `فناوریهای` where a question holds `فناوری‌های`) and every run of white space made one space (a PDF breaks a line
# inside a phrase). Because the half-space and the white space change the length, `fold_literal_index` also says where each folded
# character came from, so a match can be placed in the original text (its snippet, its absolute position). The two functions agree
# (tests/capabilities/test_knowledge_lexical.py): the fast one decides whether a chunk holds the phrase, the indexed one places it.
_RUNS = re.compile(r"\s+")


def fold_literal(text):
    """The text as `find_mentions` compares it: `fold`, no ZWNJ, one space for every run of white space. Not stripped."""
    folded = fold(text).replace(_ZWNJ, "")
    core = " ".join(folded.split())           # C speed; the same as `_RUNS.sub(" ", folded)` except at the ends
    if not core:
        return " " if folded else ""
    return (" " if folded[0].isspace() else "") + core + (" " if folded[-1].isspace() else "")


# -- the index of a literal fold ---------------------------------------------------------------------------------------------------
# `fold_literal` changes the length of a text in three ways only: it deletes characters (ZWNJ, bidi controls, harakat, kashida: the
# keys of _FOLD with no value), it cuts a run of white space to one space, and the case fold of a few characters is longer than one
# (`ß`, `İ`). Everything else is one character to one.
_GONE = {chr(key) for key, value in _FOLD.items() if not value} | {_ZWNJ}
_PLAIN = "".join(sorted({char for char in map(chr, range(0x3100)) if char.isspace()} | {"\0"}))     # white space as the fold sees it
_GONE_CLASS = re.escape("".join(sorted(_GONE)))
_BREAKS = re.compile(f"[{re.escape(_PLAIN)}{_GONE_CLASS}]*[{_GONE_CLASS}][{re.escape(_PLAIN)}{_GONE_CLASS}]*|[{re.escape(_PLAIN)}]{{2,}}")
assert all(len(chr(key).casefold()) == 1 for key in _FOLD) and all(len(value or "x") == 1 for value in _FOLD.values())


def _fold_char(char):
    return char.translate(_FOLD).casefold().replace(_ZWNJ, "")


def _walk(normal, low, high, index, space):
    """The index entries of `normal[low:high]` one character at a time, `space` being whether the output so far ends in a space."""
    for place in range(low, high):
        for one in _fold_char(normal[place]):
            if one.isspace():
                if space:
                    continue
                space = True
            else:
                space = False
            index.append(place)


def fold_literal_index(text, folded=None):
    """`(folded, index, exact)`: `folded == fold_literal(text)`; `index[i]` is where `folded[i]` came from in `normal`, the NFKC
    form of `text`; `exact` says `normal == text`, so that the index also points into `text` itself (a stored chunk body is
    already NFKC, so it always is). Linear. A caller that has `fold_literal(text)` already may pass it as `folded`.

    Review of R5: the first version walked every character (0.5 ms for a chunk of 1,500). Most of a text folds one character to one,
    so here only the places where it does not are walked: one half-space (cut out of the text at C speed) when that is all that
    changed, else the runs `_BREAKS` finds (a deleted character with the white space beside it, or a run of white space); a case
    fold that is longer than one character (rare) walks the whole text."""
    normal = unicodedata.normalize("NFKC", text)
    folded = fold_literal(normal) if folded is None else folded
    index = []
    if len(normal.casefold()) != len(normal):
        _walk(normal, 0, len(normal), index, False)
    elif len(normal) - len(folded) == normal.count(_ZWNJ):         # only ZWNJs went (a deletion or a cut run would add to it)
        place = 0
        for part in normal.split(_ZWNJ):
            index += range(place, place + len(part))
            place += len(part) + 1
    else:
        last = 0
        for run in _BREAKS.finditer(normal):
            low, high = run.span()
            index += range(last, low)
            last = high
            if high - low == 1 and normal[low] in _GONE:
                continue       # one deleted character: nothing of it is left
            _walk(normal, low, high, index, False)      # the character before a run is neither white space nor deleted
        index += range(last, len(normal))
    return folded, index, normal == text


def _strip(word):
    if "\u0600" <= word[0] <= "\u06ff":   # Persian script only: U+0600-U+06FF
        for suffix in _SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                return word[:-len(suffix)]
    return word


def _is_code(word):
    """A word that holds both a letter and a digit (`خطا201`, `1234x`, `gpt4`)."""
    return any(char.isdigit() for char in word) and any(char.isalpha() for char in word)


def _word_terms(word):
    parts = word.split(_ZWNJ)
    emitted = set()
    for place, word in enumerate(parts if len(parts) == 1 else [*parts, "".join(parts)]):
        if len(word) > MAX_LEXEME_BYTES:   # at least one byte a character: cannot fit, and is not worth stemming
            continue
        word = _strip(word)
        if place == len(parts) and word in emitted:   # place == len(parts): the joined word
            # The joined word's stem is a part already emitted: `کتاب‌ها` would count `کتاب` twice where the PDF
            # spelling `کتابها` counts it once (review R1). Skipped; a joined word that differs (`سیاست‌گذاری`) is kept.
            continue
        emitted.add(word)   # (a repeated part, `باز‌باز`, is a real repeat and counts)
        if len(word.encode()) <= MAX_LEXEME_BYTES:
            yield word
            if _is_code(word):
                # Its digits are a term too, so `خطا201` meets `خطای ۲۰۱` (digits are folded to ASCII in step 1); once
                # per word, so a half-space word (`کد‌201`, whose part `201` is a term already) does not count them twice
                for digits in _DIGITS.findall(word):
                    if digits not in emitted:
                        emitted.add(digits)
                        yield digits


def _terms(text):
    folded = fold(text)
    for run in _CODE.finditer(folded):
        words = [found.group() for found in _WORD.finditer(run.group())]
        for word in words:
            yield from _word_terms(word)
        if len(words) > 1:
            # A code written with a hyphen or an underscore (`AB-1234X`, `GPT-4`) is also the whole code, `ab1234x`,
            # which is how the same code written together is one term. Only when the joined code holds a letter and a digit, so
            # `1-3-1` and `e-mail` are split exactly as before.
            joined = "".join(words)
            if _ZWNJ not in joined and _is_code(joined) and len(joined.encode()) <= MAX_LEXEME_BYTES:
                yield joined


def tokens(text):
    """The terms of `text`, in order, repeats kept (a repeat is a term frequency)."""
    return list(_terms(text))


def query_terms(text):
    """The distinct terms of a keyword query, in order of first appearance, at most MAX_QUERY_TERMS of them."""
    found = {}
    for term in _terms(text):
        found.setdefault(term, None)
        if len(found) == MAX_QUERY_TERMS:
            break
    return tuple(found)


def _quoted(term):
    return "'" + term.replace("\\", "\\\\").replace("'", "''") + "'"


def lexical_literal(terms):
    """A tsvector literal, `'term':1,3 'other':2`, for `terms` in order (position = place in the list, one-based).

    Cast it with `::tsvector`; Postgres then parses nothing. Limits: no more than 256 positions for one lexeme and no
    position above 16383 (terms from there on are not indexed), and the whole value stays under MAX_TSVECTOR_BYTES.
    An empty list gives the empty string, which is the empty tsvector (a chunk that was analysed and holds no term).
    """
    positions, size = {}, 0
    for place, term in enumerate(terms, 1):
        if place > MAX_TSVECTOR_POSITION:
            break
        weight = len(term.encode())
        if not term or "\0" in term or weight > MAX_LEXEME_BYTES:
            continue
        held = positions.get(term)
        if held is not None:
            if len(held) < MAX_POSITIONS_PER_LEXEME and size + 2 <= MAX_TSVECTOR_BYTES:
                held.append(place)
                size += 2
        elif size + weight + 9 <= MAX_TSVECTOR_BYTES:   # the bytes, an entry header, padding, a count and one position
            positions[term] = [place]
            size += weight + 9
    return " ".join(f"{_quoted(term)}:{','.join(map(str, places))}" for term, places in positions.items())


def lexical_literals(texts):
    """`lexical_literal(tokens(text))` for each text: the one CPU-bound step a writer runs off the event loop."""
    return [lexical_literal(tokens(text)) for text in texts]


def tsquery_text(terms):
    """`'a' | 'b'`: every term quoted, joined by OR, or None when there is no term. Cast it with `::tsquery`."""
    return " | ".join(map(_quoted, terms)) if terms else None
