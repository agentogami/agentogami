"""Format limits are measured by code, never estimated by a judge.

uc21 content repurposing (built on Sonnet): the self-test passed the brain's word and character criteria 11 of 11 because the judge
estimated ("roughly 200 characters"), while the answers carried a closing "Figures and quotes used: ..." line the brain's own
instructions had added. The fixtures are the stored outside-set replies (UC21-01, 16 and 19 run 1 fail; UC21-15 run 1 passes its
check). `agentogami/capabilities/output_rules/measure.py` is pure: no quality, no brain. Offline, no model.
"""
from pathlib import Path

from agentogami.capabilities.output_rules import measure

FIXTURES = Path(__file__).parent / 'fixtures' / 'uc21'
LINKEDIN, THREAD, NEWSLETTER = 'LinkedIn post', 'X thread', 'Newsletter section'


def answer(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


def results(text, *checks):
    return [(item.result, item.reason) for item in measure.measure(text, checks)]


def test_uc21_01_the_newsletter_runs_past_its_word_limit_and_ends_on_the_brain_added_line():
    found = results(answer('uc21_01_r1.txt'),
                    {'check': 'words', 'section': LINKEDIN, 'min': 120, 'max': 180},
                    {'check': 'items', 'section': THREAD, 'split': 'slash', 'min': 6, 'max': 8},
                    {'check': 'words', 'section': NEWSLETTER, 'min': 150, 'max': 200},
                    {'check': 'last_line_starts', 'section': NEWSLETTER, 'text': 'Reply and tell me'})
    assert [result for result, _ in found] == ['passed', 'passed', 'failed', 'failed'], found
    words, last = found[2][1], found[3][1]
    assert words.startswith('Newsletter section: ') and words.endswith(' words, limit 150-200'), words
    assert int(words.split(': ')[1].split()[0]) > 200
    assert last.startswith("Newsletter section: last line is 'Figures and quotes used: ") and \
        last.endswith("', must start 'Reply and tell me'"), last


def test_uc21_16_the_reply_line_is_not_last():
    [(result, reason)] = results(answer('uc21_16_r1.txt'),
                                 {'check': 'last_line_starts', 'section': NEWSLETTER, 'text': 'Reply and tell me'})
    assert result == 'failed' and "last line is 'Figures and quotes used: " in reason, reason


def test_uc21_19_the_last_post_carries_the_added_line_past_270_characters():
    """The second turn's reply (the thread again, as 8 posts): post 8 runs to the end of the section, so the closing line is in it."""
    found = results(answer('uc21_19_r1.txt'), {'check': 'items', 'section': THREAD, 'split': 'slash', 'min': 8, 'max': 8},
                    {'check': 'chars_max', 'section': THREAD, 'split': 'slash', 'max': 270},
                    {'check': 'contains', 'section': THREAD, 'text': 'Read the full post'})
    assert [result for result, _ in found] == ['passed', 'failed', 'passed'], found
    assert found[1][1].startswith('X thread: item 8 has ') and found[1][1].endswith(' characters, limit 270'), found[1][1]


def test_uc21_15_the_post_with_no_exclamation_mark_passes():
    assert results(answer('uc21_15_r1.txt'), {'check': 'not_contains', 'section': LINKEDIN, 'text': '!'}) == [
        ('passed', 'LinkedIn post: does not contain \'!\'')]


def test_a_section_starts_at_a_short_heading_line_and_ends_at_the_next_declared_label():
    text = ('## 1. LinkedIn post:\nOne two three.\n\n**X thread**\n1/ First post.\n2/ Second post.\nA closing line.\n\n'
            'LinkedIn post is what I wrote first, and this long line that starts with the label is prose, not a heading line.')
    assert measure.section(text, LINKEDIN, (LINKEDIN, THREAD)) == 'One two three.'
    thread = measure.section(text, THREAD, (LINKEDIN, THREAD))
    assert thread.startswith('1/ First post.') and thread.endswith('a heading line.')
    assert measure.split_items(thread, 'slash')[1].startswith('2/ Second post.\nA closing line.')
    assert measure.section(text, NEWSLETTER, (LINKEDIN, THREAD, NEWSLETTER)) is None
    assert measure.section('X threads\nbody', THREAD, (THREAD,)) is None, 'the label ends at a word boundary'
    assert results(text, {'check': 'absent', 'section': THREAD}) == [('failed', 'X thread: is there, and must not be')]
    assert results(text, {'check': 'absent', 'section': NEWSLETTER}) == [('passed', 'Newsletter section: not there')]
    assert results(text, {'check': 'words', 'section': NEWSLETTER, 'max': 10}) == [('failed', 'Newsletter section: not found')]


def test_items_split_by_a_closed_set_of_markers():
    assert len(measure.split_items('1. a\n2. b\n3) c', 'dot')) == 2
    assert len(measure.split_items('1) a\n2) b', 'paren')) == 2
    assert len(measure.split_items('intro\n- a\n* b\n• c', 'bullet')) == 3, 'text before the first marker is no item'
    assert measure.split_items('a\n\nb\n', 'line') == ['a', 'b']


def test_a_word_is_a_token_with_a_letter_or_digit_and_a_persian_half_space_word_counts_once():
    assert measure.count_words('Hello — world 42 !') == 3
    assert measure.count_words('می‌خواهم بروم') == 2, 'ZWNJ (U+200C) is not whitespace'
    assert measure.count_chars('é') == 1, 'characters are NFC code points'


def test_a_script_written_without_spaces_cannot_be_counted_and_is_never_a_fail():
    for text in ('这是一个很长的句子，没有空格。', 'これは日本語の文章です。'):
        assert measure.count_words(text) is None
        [(result, reason)] = results(text, {'check': 'words', 'max': 3})
        assert result == 'cannot_count' and 'written without spaces' in reason, reason
    assert results('这是', {'check': 'chars_max', 'max': 1}) == [('failed', 'the answer: 2 characters, limit 1')], \
        'characters can always be counted'


def test_the_measure_module_imports_the_standard_library_only():
    """It is reused at run time later (step 2): nothing of quality, the brain or the kernel."""
    import ast
    import sys
    tree = ast.parse(Path(measure.__file__).read_text(encoding='utf-8'))
    names = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert names <= set(sys.stdlib_module_names) | {'__future__'}, names
