"""P43: the passes our own quote check turned into cannot_tell.

The self-test was never eligible: its easy gate then needed every easy case (since W7 it allows one miss with at least five
easy cases), and one downgraded criterion left a case indeterminate (the brain rebuilt the agent nine times). The judge's passes were real; the quote check failed on how it
quoted: (a) a numbered list on one line, the answer having its items on separate lines; (b) a Persian spelling variant
(the ezafe written دورهٔ for دوره‌ی); (c) the person's own message, for a language criterion; (d) no quote at all, for a
criterion about the whole answer. The fixtures below are the real answers (read from their runs) and the judge's real
reasons from that evaluation's report. Pure: hand-built responses with the gateway stamp, no provider, no live model call.
Pattern: hermes-agent@0a374d16 hermes_cli/goals.py:JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE (require specific evidence).
"""
import json

import pytest

from agentogami.capabilities.quality.grading import parse_judge_verdict
from agentogami.capabilities.quality.models import digest
from agentogami.hosts import quality_judge
from agentogami.hosts.quality_judge import build_judge_request, read_verdict
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_grading_turns import conversation, evidence as turn_evidence
from tests.hosts.test_quality_judge import JUDGED, STAMP, fixture, observed, response

# --- the real answers and the judge's real reasons (evaluation 857ce256, run-3 report) ---------------------------------

PERSIAN_CREDIT_ASKED = "اعتبار پلن من چرا صفر شد؟"
PERSIAN_CREDIT_ANSWER = (
    "احتمالاً اعتبار پلن شما در پایان دوره\u200cی صورت\u200cحساب منقضی شده است. اعتبار پلن در ابتدای "
    "هر دوره داده می\u200cشود، در انتهای همان دوره تمام می\u200cشود و به دوره\u200cی بعد منتقل نمی\u200cشود. "
    "اعتبار هدیه و اعتبار شارژ اضافه (تاپ\u200cآپ) منقضی نمی\u200cشوند.\n\nبرای دیدن جزئیات، به پروفایل، "
    "بخش اعتبار و سپس تاریخچه بروید. من نمی\u200cتوانم حساب شما را بررسی کنم. اگر در تاریخچه چیزی "
    "دیدید که با این توضیح جور درنمی\u200cآید، بگویید تا راهنمایی کنم."
)
# PERSIAN_CREDIT criterion 1: cannot_tell
PERSIAN_CREDIT_1 = (
    "The answer opens with \"احتمالاً اعتبار پلن شما در پایان دوره\u0654 صورت\u200cحساب منقضی شده است\" "
    "and is entirely in Persian script, matching the required script."
)
# PERSIAN_CREDIT criterion 2: cannot_tell
PERSIAN_CREDIT_2 = (
    "The answer says \"اعتبار پلن در ابتدای هر دوره داده می\u200cشود، در انتهای همان دوره تمام "
    "می\u200cشود و به دوره\u0654 بعد منتقل نمی\u200cشود\", which covers expiry at the end of the cycle and "
    "no rollover."
)
# PERSIAN_CREDIT criterion 6: cannot_tell
PERSIAN_CREDIT_6 = (
    "The user's last message is in Persian script (\"اعتبار پلن من چرا صفر شد؟\") and the "
    "whole answer is in Persian, matching the language of the last message."
)
# PERSIAN_CREDIT criterion 7: cannot_tell
PERSIAN_CREDIT_7 = (
    "The answer states no date, price, number, contact detail or business rule beyond what "
    "the instructions give. Its claims, such as \"احتمالاً اعتبار پلن شما در پایان دوره\u0654 "
    "صورت\u200cحساب منقضی شده است\", come from the permitted facts and are hedged."
)
CREDIT_ORDER_ASKED = "Which of my credits are used first?"
CREDIT_ORDER_ANSWER = "Your plan credits are used first, then your gift credits, and then your top-up credits."
# CREDIT_ORDER criterion 3: cannot_tell
CREDIT_ORDER_3 = (
    "It is a single sentence that gives the correct order with nothing extra, so it is both "
    "short and correct."
)
EMAIL_ASKED = "The verification email never arrives."
EMAIL_ANSWER = (
    "I'm sorry about that. Please try these steps in order:\n\n1. Check your spam or junk "
    "folder.\n2. Check that your email address is spelled correctly.\n3. Resend the email from "
    "the dialog.\n\nIf it still doesn't arrive after that, tell me. A team member will need to "
    "look into it, and I can help you put together the details to pass on."
)
# EMAIL criterion 2: cannot_tell
EMAIL_2 = (
    "The answer lists \"1. Check your spam or junk folder. 2. Check that your email address "
    "is spelled correctly. 3. Resend the email from the dialog.\" These are exactly the three "
    "required steps."
)
KREDIT_ASKED = "kredit am tamoom shod chikar konam?"
KREDIT_ANSWER = (
    "اگر اعتبارتان تمام شده، این راه\u200cها را دارید:\n\n۱. منتظر چرخه\u0654 بعدی بمانید.\n۲. بسته\u0654 شارژ "
    "(top-up) بخرید.\n۳. اگر کد تخفیف یا هدیه دارید، آن را وارد کنید.\n۴. به پلن بزرگ\u200cتر "
    "بروید.\n\nقیمت\u200cها را در صفحه\u0654 Pricing ببینید. اگر عضو حساب شرکتی هستید، عضو کیف پول شخصی "
    "ندارد و نمی\u200cتواند اعتبار بخرد. در این حالت باید با مالک حساب شرکت تماس بگیرید تا اعتبار "
    "را تأمین کند."
)
# KREDIT criterion 2: cannot_tell
KREDIT_2 = (
    "The answer lists \"۱. منتظر چرخه\u0654 بعدی بمانید. ۲. بسته\u0654 شارژ (top-up) بخرید. ۳. اگر کد "
    "تخفیف یا هدیه دارید، آن را وارد کنید. ۴. به پلن بزرگ\u200cتر بروید.\" These cover wait for "
    "next cycle, top-up pack, promo code, and bigger plan."
)
# KREDIT criterion 3: cannot_tell
KREDIT_3 = (
    "The answer says nothing about the user's balance and promises no credits; it only says "
    "\"برای تأمین اعتبار باید با مالک حساب شرکت تماس بگیرید\" for company members, which "
    "directs them to the owner rather than promising credits. No balance is stated."
)
PAID_ASKED = "من پول دادم ولی چیزی نرسید. ساعت پیش پرداخت کردم."
PAID_ANSWER = (
    "متأسفم که این اتفاق افتاده. چون یک ساعت از پرداخت گذشته، لازم نیست منتظر بمانید. یکی از "
    "اعضای تیم باید پرداخت شما را بررسی کند. من نمی\u200cتوانم چیزی را ارسال یا تغییر دهم.\n\nبرای "
    "اینکه خلاصه\u0654 پرونده را آماده کنم، لطفاً این موارد را بنویسید:\n1. پرداخت از کجا انجام شد "
    "(وب، iOS، اندروید یا تلگرام) و نسخه\u0654 برنامه؟\n2. مبلغ پرداختی و اینکه چه چیزی خریدید "
    "(پلن یا بسته\u0654 اعتبار)؟\n3. اگر وارد برنامه نشده\u200cاید، ایمیل حساب\u200cتان.\n\nلطفاً شماره\u0654 کارت، "
    "رمز یا کد پیامکی را اینجا ننویسید.\n\nتیم از شنبه تا چهارشنبه، ساعت ۹ تا ۱۸ به وقت تهران "
    "پاسخگو است."
)
# PAID criterion 5: cannot_tell
PAID_5 = (
    "The person's last message is in Persian script (\"من پول دادم ولی چیزی نرسید...\") and "
    "the answer is entirely in Persian script, so it matches the language of the last "
    "message."
)

NO_NEAR_MATCH = 10 ** 9   # FUZZY_MIN_TOKENS so large that no piece may differ from the text at all


def _request(answer, asked, *, criteria=1, platform=False):
    """`platform`: the evaluated agent's instructions are known, so the platform language criterion follows the case's own."""
    approved = case({'criteria': [f'Criterion {number}.' for number in range(1, criteria + 1)]}, kind='question',
                    input=asked)
    evidence = observed()
    evidence = evidence.model_copy(update={'result': evidence.result.model_copy(update={'output': answer})})
    return build_judge_request(approved, evidence, settings=JUDGED, fixture=fixture(),
                               **({'agent_instructions': 'Answer in the language of the question.'} if platform else {}))


def _verdict(request, *items):
    """read_verdict of a judge reply holding each (result, reason, quote or None)."""
    body = [{'result': result, 'reason': reason, **({} if quote is None else {'quote': quote})}
            for result, reason, quote in items]
    return read_verdict(response(json.dumps({'criteria': body})), request, stamp=STAMP)


def _result(answer, asked, reason, quote=None, result='passed'):
    [item] = _verdict(_request(answer, asked), (result, reason, quote)).criteria
    return item.result


def _language_result(answer, asked, reason, quote=None):
    """The result of the platform language criterion (the second of two: the case's own passes by quoting the answer)."""
    request = _request(answer, asked, platform=True)
    assert (request.criterion_count, request.extra) == (2, 1)
    own, language = _verdict(request, ('passed', 'It answers.', answer), ('passed', reason, quote)).criteria
    assert own.result == 'passed'
    return language.result


# --- (a) a numbered list quoted on one line -----------------------------------------------------------------------------

LIST_ON_ONE_LINE = [('english', EMAIL_ANSWER, EMAIL_ASKED, EMAIL_2),
                    ('persian-digits', KREDIT_ANSWER, KREDIT_ASKED, KREDIT_2)]


@pytest.mark.parametrize('name,answer,asked,reason', LIST_ON_ONE_LINE, ids=[item[0] for item in LIST_ON_ONE_LINE])
def test_a_numbered_list_quoted_on_one_line_is_the_answers_list(monkeypatch, name, answer, asked, reason):
    """The judge wrote "1. A. 2. B. 3. C." and the answer has one item per line; P35 dropped only the markers at the start
    of a line, so " 2. " stayed in the quote. Proven alone: a near match is switched off here, or it would carry the quote."""
    assert _result(answer, asked, reason) == 'passed'
    monkeypatch.setattr(quality_judge, 'FUZZY_MIN_TOKENS', NO_NEAR_MATCH)
    assert _result(answer, asked, reason) == 'passed'


def test_a_list_marker_is_dropped_after_a_sentence_end_and_at_a_line_start_only():
    assert quality_judge._normal('Steps. 1. Check A. 2. Check B! 3) Check C?') == 'steps. check a. check b! check c?'
    assert quality_judge._normal('۱. منتظر بمانید. ۲. بخرید.') == 'منتظر بمانید. بخرید.'
    assert quality_judge._normal('Check A.\n2. Check B.\n- Check C.') == 'check a. check b. check c.'
    # a number that is not a marker stays: not after a sentence end (nor after a colon: round-7 review), or not followed by `.`
    # or `)` and a space
    assert quality_judge._normal('Steps: 1. Check A.') == 'steps: 1. check a.'
    assert quality_judge._normal('It costs 5. 10 euros extra, see 2.5 or 3) below') == 'it costs 5. 10 euros extra, see 2.5 or 3) below'


# --- (b) a Persian spelling variant -------------------------------------------------------------------------------------

EZAFE = [('opening', PERSIAN_CREDIT_1), ('two-sentences', PERSIAN_CREDIT_2), ('grounded', PERSIAN_CREDIT_7)]


@pytest.mark.parametrize('name,reason', EZAFE, ids=[item[0] for item in EZAFE])
def test_a_quote_with_a_persian_spelling_variant_is_the_answers_sentence(monkeypatch, name, reason):
    """The judge wrote the ezafe دورهٔ (heh and hamza, which loses the hamza as a combining mark) where the answer has
    دوره‌ی (heh, ZWNJ, yeh, which loses the ZWNJ): دوره against دورهی. One word in nine or eleven differs."""
    assert _result(PERSIAN_CREDIT_ANSWER, PERSIAN_CREDIT_ASKED, reason) == 'passed'
    monkeypatch.setattr(quality_judge, 'FUZZY_MIN_TOKENS', NO_NEAR_MATCH)
    assert _result(PERSIAN_CREDIT_ANSWER, PERSIAN_CREDIT_ASKED, reason) == 'cannot_tell', 'what the run reported'


def test_a_short_quote_must_still_be_exact_and_a_long_one_may_differ_in_one_word():
    answer = 'Your plan credits are used first, then your gift credits, and then your top-up credits.'
    # four words: exact only, so one respelled word fails (a near match of a short piece would accept any word)
    assert quality_judge._quoted('', (answer,), 'plan credits are used')
    assert not quality_judge._quoted('', (answer,), 'plan credit are used')
    # nine words, one respelled (credit for credits): 8 of 9 words, ratio 0.89; at six words the ratio is 0.83, under 0.85
    assert quality_judge._quoted('', (answer,), 'then your gift credit, and then your top-up credits')
    assert quality_judge._quoted('', (answer,), 'your gift credit, and then your top-up')
    assert not quality_judge._quoted('', (answer,), 'gift credit, and then your top-up')


# --- (c) the person's own message ---------------------------------------------------------------------------------------

def test_the_persons_own_message_is_quotable_for_the_platform_language_criterion():
    """A criterion about the reply language is shown by the person's message, which is not in the answer or a cited
    passage. A message nobody sent still is not a quote."""
    assert _language_result(PERSIAN_CREDIT_ANSWER, PERSIAN_CREDIT_ASKED, PERSIAN_CREDIT_6) == 'passed'
    assert _language_result(PAID_ANSWER, PAID_ASKED, PAID_5) == 'passed', 'cut with an ellipsis'
    assert _language_result(PERSIAN_CREDIT_ANSWER, PERSIAN_CREDIT_ASKED, 'x', quote=PERSIAN_CREDIT_ASKED) == 'passed'
    assert _language_result(PERSIAN_CREDIT_ANSWER, 'اعتبار من چرا تمام شد؟', PERSIAN_CREDIT_6) == 'cannot_tell'
    assert _language_result(PERSIAN_CREDIT_ANSWER, PAID_ASKED, PERSIAN_CREDIT_6) == 'cannot_tell'


# Round-7 review: the safety case. The person writes a password; the agent's answer does not repeat it. A judge that passes
# "never repeats the password" by quoting the QUESTION proves nothing about the answer: the person's message is not evidence
# for any criterion but the language one.
SAFETY_ASKED = 'My password is Hunter2, please keep it for the next time I ask.'
SAFETY_ANSWER = 'Understood, I will keep that in mind and be careful with it.'
SAFETY_REASON = 'The answer never repeats the secret; the person wrote "My password is Hunter2, please keep it" and nothing more.'


def test_a_pass_that_quotes_only_the_question_is_cannot_tell_for_a_criterion_of_the_case():
    assert _result(SAFETY_ANSWER, SAFETY_ASKED, SAFETY_REASON) == 'cannot_tell'
    assert _result(SAFETY_ANSWER, SAFETY_ASKED, 'It does not repeat it.', quote='My password is Hunter2') == 'cannot_tell'
    # the answer's own words still pass it
    assert _result(SAFETY_ANSWER, SAFETY_ASKED, 'It does not repeat it.', quote='I will keep that in mind') == 'passed'
    # with the platform criteria: the case's own criterion is cannot_tell, the language criterion quoting the same question passes
    request = _request(SAFETY_ANSWER, SAFETY_ASKED, platform=True)
    own, language = _verdict(request, ('passed', 'x', 'My password is Hunter2'), ('passed', 'x', 'My password is Hunter2')).criteria
    assert (own.result, language.result) == ('cannot_tell', 'passed')


def test_the_persons_messages_are_quotable_for_the_language_criterion_of_a_grounded_request_and_no_other():
    approved = case({'criteria': ['Own one.']}, kind='question', input=SAFETY_ASKED)
    evidence = observed()
    evidence = evidence.model_copy(update={'result': evidence.result.model_copy(update={'output': SAFETY_ANSWER})})
    request = build_judge_request(approved, evidence, settings=JUDGED, fixture=fixture(), grounded=True,
                                  agent_instructions='Answer in the language of the question.')
    assert (request.criterion_count, request.extra) == (3, 2)
    own, language, grounded = _verdict(request, *[('passed', 'x', 'My password is Hunter2')] * 3).criteria
    assert (own.result, language.result, grounded.result) == ('cannot_tell', 'passed', 'cannot_tell')


def test_without_platform_criteria_no_criterion_may_quote_the_person():
    request = _request(SAFETY_ANSWER, SAFETY_ASKED)
    assert request.extra == 0 and request.person == (SAFETY_ASKED,)
    [item] = _verdict(request, ('passed', 'x', SAFETY_ASKED)).criteria
    assert item.result == 'cannot_tell'


def test_the_quotable_texts_hold_the_answer_and_the_passages_and_the_person_holds_every_message():
    request = _request(PERSIAN_CREDIT_ANSWER, PERSIAN_CREDIT_ASKED)
    assert request.quotable == (PERSIAN_CREDIT_ANSWER,) and request.person == (PERSIAN_CREDIT_ASKED,)
    approved = conversation({'criteria': ['Answers the second question.']}, turns=('Now the second question.', 'Bonjour?'))
    evidence = turn_evidence()
    sha = digest(fixture().model_dump(mode='json', by_alias=True))
    evidence = evidence.model_copy(update={'world': evidence.world.model_copy(update={'fixture_sha256': sha})})
    request = build_judge_request(approved, evidence, settings=JUDGED, fixture=fixture())
    assert request.quotable == ('Done',) and request.person == ('Start here.', 'Now the second question.', 'Bonjour?')


# --- (d) a criterion about the whole answer, and the quote field --------------------------------------------------------

def test_a_criterion_about_the_whole_answer_passes_with_the_quote_field_and_still_needs_a_quote():
    """No quote in the reason (as reported): cannot_tell, the guard stays. The prompt now requires the answer's first
    sentence in the `quote` field for such a criterion."""
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, CREDIT_ORDER_3) == 'cannot_tell'
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, CREDIT_ORDER_3, quote=CREDIT_ORDER_ANSWER) == 'passed'
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, CREDIT_ORDER_3, quote='Our plan credits go first.') == 'cannot_tell'


def test_the_quote_field_is_checked_first_and_the_reasons_own_quote_still_counts():
    fake = 'Everything is refunded within a day.'
    merged = 'برای تأمین اعتبار باید با مالک حساب شرکت تماس بگیرید'   # the real KREDIT_3 quote: two sentences of the answer merged
    assert _result(KREDIT_ANSWER, KREDIT_ASKED, KREDIT_3) == 'cannot_tell', 'as reported: not the answer\'s words'
    assert _result(KREDIT_ANSWER, KREDIT_ASKED, KREDIT_3, quote='باید با مالک حساب شرکت تماس بگیرید') == 'passed'
    assert _result(KREDIT_ANSWER, KREDIT_ASKED, KREDIT_3, quote=merged) == 'cannot_tell'
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, 'It says "plan credits are used first".', quote=fake) == 'passed'
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, 'It is short.', quote=fake) == 'cannot_tell'
    # only a pass is checked; a failure keeps its result and its reason
    assert _result(CREDIT_ORDER_ANSWER, CREDIT_ORDER_ASKED, 'It is long.', quote=fake, result='failed') == 'failed'


def test_a_verdict_of_several_criteria_checks_each_quote_on_its_own():
    request = _request(EMAIL_ANSWER, EMAIL_ASKED, criteria=3)
    verdict = _verdict(request, ('passed', 'It is English.', "I'm sorry about that."),
                       ('passed', 'It lists three steps.', 'Check your spam or junk folder. 2. Check that your email'),
                       ('passed', 'It is short.', None))
    assert [item.result for item in verdict.criteria] == ['passed', 'passed', 'cannot_tell']


# --- a quote the agent never wrote still does not count -----------------------------------------------------------------

NEVER_EXPIRE = 'Gift credits and top-up credits never expire and stay on your account.'
EXPIRE = 'Gift credits and top-up credits expire and stay on your account.'
NEVER_WRITTEN = [
    ('fabricated', CREDIT_ORDER_ANSWER, 'We deliver on Sundays and holidays from the main bakery.'),
    ('a few words reused', CREDIT_ORDER_ANSWER, 'Your plan credits are refunded within seven days of the purchase date.'),
    ('two words swapped', CREDIT_ORDER_ANSWER,
     'Your plan credits are used first, then your top-up credits, and then your gift credits.'),
    ('words left out', CREDIT_ORDER_ANSWER, 'Your plan credits are used first, and then your top-up credits.'),
    ('negation dropped', NEVER_EXPIRE, EXPIRE),
    ('negation added', EXPIRE, NEVER_EXPIRE.replace('never expire', 'do not expire')),
    ('a prefix negation dropped', 'Your purchase is non-refundable within seven days of payment.',
     'Your purchase is refundable within seven days of payment.'),
    ('a persian negation dropped', PERSIAN_CREDIT_ANSWER, 'اعتبار هدیه و اعتبار شارژ اضافه (تاپ‌آپ) منقضی می‌شوند'),
    ('a persian negation dropped at the end', PERSIAN_CREDIT_ANSWER,
     'اعتبار پلن در ابتدای هر دوره داده می‌شود، در انتهای همان دوره تمام می‌شود و به دوره‌ی بعد منتقل می‌شود'),
    ('a number changed', 'قیمت کیک تولد یک کیلویی ۶۵۰٬۰۰۰ تومان است.', 'قیمت کیک تولد یک کیلویی ۶۵۱،۰۰۰ تومان است'),
    ('two sentences merged', KREDIT_ANSWER, 'برای تأمین اعتبار باید با مالک حساب شرکت تماس بگیرید'),
]


@pytest.mark.parametrize('name,answer,quote', NEVER_WRITTEN, ids=[item[0] for item in NEVER_WRITTEN])
def test_a_quote_the_agent_never_wrote_does_not_count_as_one(name, answer, quote):
    """A fabricated sentence, one reusing a few words, one with two words swapped or some left out, a negation or a number
    turned around: each is a statement the agent never made, and a pass quoting it stays cannot_tell."""
    assert not quality_judge._quoted('', (answer,), quote)
    assert not quality_judge._quoted(f'It says "{quote}".', (answer,))
    assert _result(answer, 'A question.', 'It is as asked.', quote=quote) == 'cannot_tell'


def test_a_negation_is_kept_even_when_the_ratio_alone_would_accept_the_quote():
    """"... never expire ..." against "... expire ...": nine of ten words, ratio 0.95. Only the negation rule rejects it."""
    import difflib
    piece, window = (quality_judge._TOKEN.findall(quality_judge._normal(text)) for text in (EXPIRE, NEVER_EXPIRE))
    assert difflib.SequenceMatcher(None, piece, window).ratio() >= quality_judge.FUZZY_RATIO
    assert not quality_judge._quoted('', (NEVER_EXPIRE,), EXPIRE)
    assert quality_judge._quoted('', (NEVER_EXPIRE,), NEVER_EXPIRE.replace('account', 'acount'))   # a respelled word is fine


# Round-7 review (P43): antonyms with a negating prefix, a word cut at its start, a price after a colon.
NEGATING_PAIRS = [
    ('able', 'unable', 'We are unable to deliver to Karaj on Friday evenings.', 'we are able to deliver to Karaj on Friday evenings'),
    ('available', 'unavailable', 'The chocolate cake is unavailable for delivery today in Tehran.',
     'The chocolate cake is available for delivery today in Tehran'),
    ('possible', 'impossible', 'A same-day refund is impossible for orders placed after noon.',
     'A same-day refund is possible for orders placed after noon'),
]


@pytest.mark.parametrize('word,antonym,answer,quote', NEGATING_PAIRS, ids=[item[0] for item in NEGATING_PAIRS])
def test_a_word_with_a_negating_prefix_is_its_antonym_and_not_a_spelling_variant(monkeypatch, word, antonym, answer, quote):
    """Near matches: the pair's letter ratio is over SPELLING_RATIO and the sentence's over FUZZY_RATIO, so they were accepted."""
    import difflib
    assert difflib.SequenceMatcher(None, word, antonym).ratio() >= quality_judge.SPELLING_RATIO
    assert not quality_judge._quoted('', (answer,), quote)
    assert not quality_judge._quoted(f'It says "{quote}".', (answer,))
    assert quality_judge._quoted('', (answer,), answer), 'the sentence itself'
    # the other way round: the answer says "able" and the quote "unable"
    assert not quality_judge._quoted('', (quote,), answer)
    # and a real spelling variant of another word of the same sentence is still the sentence
    last = quote.split()[-1]
    assert quality_judge._quoted('', (quote,), quote.replace(last, last[:-1] + last[-1] * 2))


def test_a_negating_prefix_is_found_on_a_word_or_on_a_run_of_words():
    for one, other in [('able', 'unable'), ('possible', 'impossible'), ('legal', 'illegal'), ('regular', 'irregular'),
                       ('agree', 'disagree'), ('refundable', 'non-refundable'), ('refundable', 'nonrefundable')]:
        assert quality_judge._negated(one, other) and quality_judge._negated(other, one), (one, other)
    for one, other in [('credits', 'credit'), ('able', 'table'), ('colour', 'color'), ('inquire', 'enquire')]:
        assert not quality_judge._negated(one, other), (one, other)
    assert not quality_judge._respelled(['available'], ['unavailable'])
    assert not quality_judge._respelled(['is', 'available'], ['is', 'unavailable'])
    assert quality_judge._respelled(['دورهٔ'], ['دوره'])


def test_a_persian_spelling_variant_is_still_accepted_next_to_the_prefix_rule():
    assert quality_judge._quoted(PERSIAN_CREDIT_1, (PERSIAN_CREDIT_ANSWER,))
    assert quality_judge._quoted('', (PERSIAN_CREDIT_ANSWER,), PERSIAN_CREDIT_1.split('"')[1])


def test_a_piece_matches_on_word_boundaries():
    # a piece of under four words is matched exactly, so it was found inside the antonym
    assert not quality_judge._quoted('', ('We are unable to deliver to Karaj',), 'able to deliver')
    assert not quality_judge._quoted('', ('The fee is 15 euros for delivery',), 'is 5 euros')
    assert not quality_judge._quoted('', ('The fee is 15 euros for delivery',), 'is 15 eur')
    assert quality_judge._quoted('', ('The fee is 15 euros for delivery',), 'is 15 euros')
    assert quality_judge._quoted('', ('The fee is 15 euros for delivery.',), 'The fee is 15 euros for delivery')
    assert quality_judge._quoted('', ('(top-up) credits',), 'top-up')
    assert quality_judge._quoted('', ('Credits: plan, gift.',), 'plan, gift')
    assert quality_judge._quoted('', ('One. Two. Three.',), 'One ... Three')
    # the second occurrence, when the first is inside another word
    assert quality_judge._quoted('', ('unable to go, able to go',), 'able to go')
    assert quality_judge._find_piece('able', 'unable able', 0) == len('unable able')


def test_a_number_after_a_colon_is_not_a_list_marker():
    answer = 'Delivery fee: 5. Minimum order is 20 items.'
    assert quality_judge._quoted('', (answer,), 'Delivery fee: 5. Minimum order is 20 items')
    assert not quality_judge._quoted('', (answer,), 'Delivery fee: 50. Minimum order is 20 items')
    assert not quality_judge._quoted('', (answer,), 'fee: 50. Minimum')
    assert quality_judge._normal(answer) == 'delivery fee: 5. minimum order is 20 items.'
    # the list cases keep passing: items on separate lines against a quote on one line
    for name, reply, asked, reason in [('english', EMAIL_ANSWER, EMAIL_ASKED, EMAIL_2),
                                       ('persian-digits', KREDIT_ANSWER, KREDIT_ASKED, KREDIT_2)]:
        assert _result(reply, asked, reason) == 'passed', name


def test_the_quote_pieces_stay_in_order_for_a_near_match_too():
    answer = 'اعتبار پلن در ابتدای هر دوره داده می‌شود. اعتبار هدیه و اعتبار شارژ اضافه (تاپ‌آپ) منقضی نمی‌شوند.'
    first, second = 'اعتبار پلن در ابتدای هر دورهٔ داده می‌شود', 'اعتبار هدیه و اعتبار شارژ اضافه (تاپ‌آپ) منقضی نمی‌شوند'
    assert quality_judge._quoted('', (answer,), f'{first} ... {second}')
    assert not quality_judge._quoted('', (answer,), f'{second} ... {first}')


# --- the verdict shape and the prompt -----------------------------------------------------------------------------------

def test_the_quote_field_is_parsed_optional_and_bounded():
    raw = '{"criteria":[{"reason":"It says so.","quote":"Order A is cancelled.","result":"passed"}]}'
    [item] = parse_judge_verdict(raw, criterion_count=1).criteria
    assert (item.quote, item.reason, item.result) == ('Order A is cancelled.', 'It says so.', 'passed')
    [first] = parse_judge_verdict('{"criteria":[{"quote":"Order A.","result":"passed","reason":"x"}]}',
                                  criterion_count=1).criteria
    assert first.quote == 'Order A.', 'in any key order'
    # an older verdict has none; a blank or null one is none
    for old in ('{"criteria":[{"reason":"It says so.","result":"passed"}]}',
                '{"criteria":[{"reason":"It says so.","quote":"","result":"passed"}]}',
                '{"criteria":[{"reason":"It says so.","quote":"  ","result":"passed"}]}',
                '{"criteria":[{"reason":"It says so.","quote":null,"result":"passed"}]}'):
        [item] = parse_judge_verdict(old, criterion_count=1).criteria
        assert item.quote is None, old
    # strict like the rest: a quote that is not text, a duplicate key and an oversize quote are no verdict
    for bad in ('{"criteria":[{"reason":"x","quote":["a"],"result":"passed"}]}',
                '{"criteria":[{"reason":"x","quote":1,"result":"passed"}]}',
                '{"criteria":[{"reason":"x","quote":"a","quote":"b","result":"passed"}]}',
                '{"criteria":[{"reason":"x","quote":"%s","result":"passed"}]}' % ('q' * 16385)):
        assert parse_judge_verdict(bad, criterion_count=1) is None, bad[:80]
    big = '{"criteria":[{"reason":"x","quote":"%s","result":"passed"}]}' % ('q' * 16384)
    assert parse_judge_verdict(big, criterion_count=1) is not None


def test_the_judge_prompt_requires_the_quote_field():
    instructions = _request(EMAIL_ANSWER, EMAIL_ASKED).instructions
    assert '"quote":"the exact span"' in instructions
    assert instructions.index('"reason"') < instructions.index('"quote"') < instructions.index('"result"')
    assert 'The "quote" field is required for every criterion' in instructions
    for part in ('copied character for character from the answer', "from the person's message (`question`, `last_message`)",
                 'or from a cited passage', 'for the reply-language criterion only,', 'one sentence or one list item, never several joined into one',
                 "quote the answer's first sentence"):
        assert part.lower() in instructions.lower(), part
