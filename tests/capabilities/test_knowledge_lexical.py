"""R1 (STUDY-2026-11 6.3, 9; agentic-rag spec 4.1): the Persian and English keyword analyzer, offline and pure.

The tests state the contract: what folds, what splits, what is bounded, and that the text handed to Postgres is built from
tokens, never parsed by Postgres. The Postgres cases (scope, BM25, the switch) are in test_knowledge_lexical_pg.py.
"""
from __future__ import annotations

import pytest

from agentogami.capabilities.knowledge import lexical
from agentogami.capabilities.knowledge.lexical import (
    MAX_LEXEME_BYTES, MAX_POSITIONS_PER_LEXEME, MAX_QUERY_TERMS, MAX_TSVECTOR_POSITION, fold, lexical_literal,
    query_terms, tokens, tsquery_text)


@pytest.mark.parametrize("raw, expected", [
    ("كتاب", "کتاب"),               # Arabic kaf to Persian kaf
    ("علي", "علی"),                 # Arabic yeh to Persian yeh
    ("موسى", "موسی"),               # alef maksura to Persian yeh
    ("مدرسة", "مدرسه"),             # teh marbuta to heh
    ("خانۀ", "خانه"),               # heh with yeh above to heh
    ("أإآٱ", "اااا"),               # every alef with a mark or wasla to bare alef
    ("مؤسسه", "موسسه"),             # waw with hamza to waw
    ("مسئول", "مسیول"),             # yeh with hamza to Persian yeh
    ("كِتَابٌ", "کتاب"),             # diacritics U+064B-065F deleted
    ("کتاٰب", "کتاب"),               # superscript alef U+0670 deleted
    ("کــتاب", "کتاب"),              # kashida deleted
    ("a‎‏؜‪‮⁦⁩­b", "ab"),   # bidi marks and soft hyphen deleted
    ("۰۱۲۳۴۵۶۷۸۹", "0123456789"),   # Persian digits
    ("٠١٢٣٤٥٦٧٨٩", "0123456789"),   # Arabic-Indic digits
    ("NSTC", "nstc"),               # casefold
    ("ＡＢＣ１２", "abc12"),         # NFKC folds full-width forms
    ("ﻻ", "لا"),                    # NFKC folds a presentation-form ligature
    ("a\x00b", "a b"),              # NUL is a space, never a lexeme character
])
def test_the_fold_maps_every_variant_to_one_form(raw, expected):
    assert fold(raw) == expected


def test_the_fold_is_idempotent():
    for text in ("فناوری‌های ۲۰۳۰ كتاب", "GPT-4 NSTC", "مدرسة ٣٤", "", "‌"):
        assert fold(fold(text)) == fold(text)


def test_persian_and_ascii_digits_are_the_same_term():
    assert tokens("۲۰۳۰") == tokens("2030") == ["2030"]
    assert query_terms("سال ۲۰۳۰") == query_terms("سال 2030")


def test_a_zwnj_word_yields_its_parts_and_the_joined_word():
    # pypdf drops the half-space, so the PDF holds the joined spelling and the question may hold the parts.
    assert "فناوری" in tokens("فناوری‌های")           # the part, and the joined word with its plural stripped
    assert tokens("فناوریهای") == ["فناوری"]
    assert set(tokens("فناوری‌های")) & set(tokens("فناوریهای"))
    assert "سیاستگذاری" in tokens("سیاست‌گذاری") and "سیاستگذاری" in tokens("سیاستگذاری")
    assert {"سیاست", "گذاری"} <= set(tokens("سیاست‌گذاری"))
    assert "میشود" in tokens("می‌شود") and "میشود" in tokens("میشود")
    assert {"می", "شود"} <= set(tokens("می‌شود"))


def test_a_half_space_plural_counts_its_stem_once_like_the_joined_pdf_spelling():
    """Review R1: `کتاب‌ها` gave `['کتاب', 'ها', 'کتاب']` (tf 2) where the PDF spelling `کتابها` gave `['کتاب']` (tf 1)."""
    half_space, pdf = tokens("کتاب‌ها"), tokens("کتابها")
    assert half_space.count("کتاب") == pdf.count("کتاب") == 1
    assert half_space == ["کتاب", "ها"]
    assert tokens("فناوری‌های").count("فناوری") == tokens("فناوریهای").count("فناوری") == 1
    # A joined word that differs from every part keeps its form, and a real repeat of a part still counts.
    assert "سیاستگذاری" in tokens("سیاست‌گذاری") and "میشود" in tokens("می‌شود")
    assert tokens("باز‌باز").count("باز") == 2
    # the stored literal carries one position for the stem in both spellings
    assert lexical_literal(half_space).count("'کتاب':1") == 1 and "'کتاب':1,3" not in lexical_literal(half_space)


def test_each_pair_of_spellings_shares_a_term_in_the_index_and_the_query():
    for with_zwnj, joined in (("فناوری‌های", "فناوریهای"), ("سیاست‌گذاری", "سیاستگذاری"), ("می‌شود", "میشود")):
        assert set(query_terms(with_zwnj)) & set(tokens(joined)), (with_zwnj, joined)
        assert set(query_terms(joined)) & set(tokens(with_zwnj)), (joined, with_zwnj)


def test_latin_terms_pass_through_and_ignore_case():
    assert tokens("NSTC") == tokens("nstc") == ["nstc"]
    assert query_terms("NSTC") == ("nstc",)
    assert tokens("Budget of Iran") == ["budget", "of", "iran"]      # no stop list: BM25's idf handles frequent words


# `GPT-4` also yields the whole code `gpt4` (letters and digits joined by a hyphen are a code); `1-3-1` (digits only),
# `a_b` (letters only) and `3.14` (a dot never joins) are split exactly as before.
@pytest.mark.parametrize("text, expected", [("GPT-4", ["gpt", "4", "gpt4"]), ("1-3-1", ["1", "3", "1"]), ("a_b", ["a", "b"]),
                                            ("3.14", ["3", "14"]), ("a@b.co", ["a", "b", "co"])])
def test_the_split_is_ours_not_the_postgres_parser(text, expected):
    # Postgres's parser reads `1-3-1` as '-1' '-3' '1'. The same tokens must come out of the index side and the query side.
    assert tokens(text) == expected
    assert list(query_terms(text)) == list(dict.fromkeys(expected))


@pytest.mark.parametrize("glued", ["خطا201", "خطا۲۰۱", "خطا٢٠١", "ERROR201"])
def test_letters_and_digits_written_together_are_also_found_by_their_digits(glued):
    """(2), pilot_client lesson 03 L4: `خطا201` was one term, so a question with it never met a document that says `خطای ۲۰۱`."""
    terms = query_terms(f"{glued} یعنی چه؟")
    assert "201" in terms and fold(glued).casefold() in terms
    assert set(query_terms("خطای ۲۰۱")) & set(terms) >= {"201"}
    assert "201" in tokens(f"پیام {glued} روی صفحه")          # the same on the index side


@pytest.mark.parametrize("written", ["AB-1234X", "ab1234x", "AB_1234X", "ab‐1234x"])
def test_a_product_code_matches_however_it_is_written(written):
    """`AB-1234X` was `ab` and `1234x` only: a search for `AB1234X` found nothing. Each spelling now shares the whole code, and its
    number is a term too."""
    terms = set(tokens(written))
    assert {"ab1234x", "1234"} <= terms
    assert set(query_terms("AB1234X")) & terms >= {"ab1234x"}


def test_a_number_alone_and_a_word_alone_are_unchanged():
    assert tokens("201") == ["201"] and tokens("خطای 201") == ["خطای", "201"] and tokens("e-mail") == ["e", "mail"]
    assert tokens("1402/05/12") == ["1402", "05", "12"]


@pytest.mark.parametrize("word, stem", [
    ("کتابها", "کتاب"), ("کتابهای", "کتاب"), ("کتابهایی", "کتاب"), ("بزرگتر", "بزرگ"), ("بزرگترین", "بزرگ"),
])
def test_a_persian_plural_or_comparative_suffix_is_stripped_once(word, stem):
    assert tokens(word) == [stem]


@pytest.mark.parametrize("word", [
    "ها", "های", "تر", "اها", "باتر",          # fewer than 3 letters would stay
    "فناوری", "کتابی", "کتابان", "خانات",       # no 'ی', 'ان' or 'ات' stripping: those broke real matches (study 6.2)
])
def test_a_suffix_is_not_stripped_when_fewer_than_three_letters_stay_or_for_other_suffixes(word):
    assert tokens(word) == [word]


def test_latin_words_are_never_stemmed():
    assert tokens("makers") == ["makers"] and tokens("faster") == ["faster"] and tokens("gas") == ["gas"]


def test_a_stemmer_is_applied_to_persian_script_only():
    assert tokens("tiers") == ["tiers"]
    assert tokens("caha") == ["caha"]


def test_an_over_long_term_is_dropped_and_the_boundary_is_postgres_s():
    assert MAX_LEXEME_BYTES == 2046
    ok = "ا" * 1023                      # two bytes each: 2046 bytes
    assert tokens(ok) == [ok]
    assert tokens("ا" * 1024) == []      # 2048 bytes: Postgres refuses a longer lexeme
    assert tokens("x" * 2046) == ["x" * 2046] and tokens("x" * 2047) == []
    assert query_terms("ا" * 1024 + " word") == ("word",)


def test_hostile_sizes_are_bounded_and_never_raise():
    assert tokens("a" * 100_000) == [] and query_terms("a" * 100_000) == ()
    assert tokens("ا" * 100_000) == []
    big = " ".join(f"w{n}" for n in range(60_000))      # about 350,000 characters, 60,000 distinct words
    terms = query_terms(big)
    assert len(terms) == MAX_QUERY_TERMS
    assert query_terms("x " * 100_000) == ("x",)
    assert len(lexical_literal(tokens(big))) < 1_048_575
    joined_zwnj = "‌".join("ab" for _ in range(50_000))
    assert len(query_terms(joined_zwnj)) <= MAX_QUERY_TERMS


def test_query_terms_are_deduped_and_capped_by_first_appearance():
    assert query_terms("b a b c a") == ("b", "a", "c")
    # letters only: since (2) a word like `t0` is a code and also yields its digits `0`
    words = [f"t{chr(97 + n // 26)}{chr(97 + n % 26)}" for n in range(MAX_QUERY_TERMS + 10)]
    assert query_terms(" ".join(words)) == tuple(words[:MAX_QUERY_TERMS])
    assert query_terms(" ".join(words[::-1])) == tuple(words[::-1][:MAX_QUERY_TERMS])


def test_a_query_of_operators_and_quotes_has_no_terms():
    assert query_terms("' & | ! : * ( )") == ()
    assert query_terms("\"\" '' \\ <-> <> :* & !") == ()
    assert tsquery_text(()) is None and tsquery_text(query_terms("' & | ! : * ( )")) is None
    assert tokens("") == [] and query_terms("") == () and query_terms("   ‌ ‌ ") == ()


def test_operators_in_a_question_are_split_off_never_kept_in_a_term():
    terms = query_terms("what's the cost & (budget) | 'x' !y :* z<->w")
    assert terms == ("what", "s", "the", "cost", "budget", "x", "y", "z", "w")
    for term in terms:
        assert term.isalnum()


def test_tsquery_text_quotes_every_term_and_joins_with_or():
    assert tsquery_text(("a", "b")) == "'a' | 'b'"
    assert tsquery_text(("فناوری",)) == "'فناوری'"
    # Defensive: a term can only be letters and digits, but the quoting is correct for anything.
    assert tsquery_text(("it's",)) == "'it''s'"
    assert tsquery_text(("a\\b",)) == "'a\\\\b'"


def test_the_tsvector_literal_has_positions_and_counts_repeats():
    assert lexical_literal(["a", "b", "a"]) == "'a':1,3 'b':2"
    assert lexical_literal([]) == ""
    assert lexical_literal(["x"]) == "'x':1"


def test_the_tsvector_literal_respects_the_postgres_position_limits():
    assert MAX_POSITIONS_PER_LEXEME == 256 and MAX_TSVECTOR_POSITION == 16383
    many = lexical_literal(["a"] * 1000)
    assert many == "'a':" + ",".join(str(n) for n in range(1, 257))
    # A token past position 16383 is not indexed; the ones before it are.
    long = lexical_literal([f"t{n}" for n in range(20_000)])
    assert "'t16382':16383" in long and "t16383" not in long
    # A chunk of any size renders under Postgres's 1 MB tsvector limit.
    assert len(lexical_literal(["ا" * 1000 + str(n) for n in range(16_383)]).encode()) < 1_048_575


def test_quotes_and_backslashes_cannot_survive_tokenising_and_are_escaped_if_they_did():
    literal = lexical_literal(tokens("it's a back\\slash \"q\""))
    assert literal == "'it':1 's':2 'a':3 'back':4 'slash':5 'q':6"
    assert "\\" not in literal and '"' not in literal
    # The renderer still escapes, for a caller that hands it something else.
    assert lexical_literal(["it's"]) == "'it''s':1" and lexical_literal(["a\\b"]) == "'a\\\\b':1"


def test_no_token_ever_holds_a_character_the_literal_syntax_treats_specially():
    text = "ab'cd\\ef :1,2 (x) & \"y\" | ! * <->   \t\n"
    for token in tokens(text):
        assert token.isalnum()


def test_module_has_no_dependency_beyond_the_standard_library():
    import ast, inspect
    names = {alias.name.split(".")[0] for node in ast.walk(ast.parse(inspect.getsource(lexical)))
             if isinstance(node, (ast.Import, ast.ImportFrom))
             for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(name=node.module or "")])}
    assert names <= {"__future__", "re", "unicodedata", "agentogami"}, names


# -- R5 review: the literal fold's index, cheaper, must stay the same function ---------------------------------------------------

def _reference_fold_literal_index(text):
    """The first version of `fold_literal_index` (R5, bd2bdf8f): one pass, a character at a time. The fast version must give the same
    folded text and the same index for every input."""
    import unicodedata
    normal = unicodedata.normalize("NFKC", text)
    folded, index, space = [], [], False
    for place, char in enumerate(normal):
        piece = char.translate(lexical._FOLD).casefold().replace("‌", "")
        for one in piece:
            if one.isspace():
                if space:
                    continue
                one, space = " ", True
            else:
                space = False
            folded.append(one)
            index.append(place)
    return "".join(folded), index, normal == text


# every kind of character the fold treats specially, plus plain letters
_ALPHABET = list("ab Z1 \n\t\x00 ") + ["‌", "‌", "ي", "ك", "ة", "۱", "٢", "ً", "ـ", "‎", "­", "ß", "İ", "ﬁ", "Σ", "ς",
                                          "ﷺ", "ǅ", "فناوری", " ", "\r\n", "\x1c"]


def test_the_fast_fold_index_equals_the_per_character_one_for_every_kind_of_character():
    import random
    rng = random.Random(20261107)
    samples = ["", " ", "  ", "‌", "a‌ b", "a ‌ b", "‌ ‌", "ab  ", "  ab", "a\x00 b", "ß ß", "x‌‌y"]
    samples += ["".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 40))) for _ in range(4000)]
    # prose as a chunk holds it: single spaces, half-spaces inside words, and now and then a paragraph break or a letter variant
    words = ["می‌شود", "فناوری‌های", "كتاب", "نوین", "word", "ي", "۱۲۳", "x\u200c\u200cy"]
    samples += [rng.choice(["", "\n\n", " "]).join(rng.choice(words) for _ in range(rng.randint(1, 12))) for _ in range(1500)]
    samples += [" ".join(rng.choice(words) for _ in range(rng.randint(1, 12))) for _ in range(1500)]    # the half-space-only path
    for sample in samples:
        assert lexical.fold_literal_index(sample) == _reference_fold_literal_index(sample), repr(sample)
        assert lexical.fold_literal_index(sample)[0] == lexical.fold_literal(sample), repr(sample)


def test_the_static_tables_of_the_fast_fold_cover_every_character_the_standard_library_calls_white_space():
    """`_PLAIN` is a list, not `\\s`, because a character class of literals is what the fast path can search; it must be the same set."""
    everything = {chr(code) for code in range(0x110000) if chr(code).isspace()}
    assert set(lexical._PLAIN) == everything | {"\0"}
    assert all(len(chr(key).casefold()) == 1 for key in lexical._FOLD) and all(len(value or "x") == 1 for value in lexical._FOLD.values())
    assert {chr(key) for key, value in lexical._FOLD.items() if not value} | {"\u200c"} == lexical._GONE


def test_fold_literal_equals_its_definition_for_every_kind_of_character():
    import random
    rng = random.Random(7)
    samples = ["", " ", "\n", "  a", "a  ", " \u200c ", "\u200c", "\x00", "\x00 ", "a\u2003\u2003b"]
    samples += ["".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 30))) for _ in range(4000)]
    for sample in samples:
        assert lexical.fold_literal(sample) == lexical._RUNS.sub(" ", lexical.fold(sample).replace("\u200c", "")), repr(sample)
