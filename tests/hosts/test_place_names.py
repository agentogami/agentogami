"""Studio redesign slice 6: a platform text names only places Studio has, from one list (`agentogami/hosts/place_names.py`).

Platform texts are what reaches the designer or the client: the string literals of the host and the brain package (docstrings and
comments are not texts), the offered brain prompts as rendered (p13, p13l, p14; the rollback packs p8 to p12's own frozen copies are
history), and the brain's skills. Every place in the list exists in Studio's message files with the words the texts use, and no
text names a tab, a panel or an Advanced section Studio does not have.
"""
import ast
import json
import re
from pathlib import Path

import pytest

from agentogami.hosts.place_names import BUTTONS, PLACES, place

ROOT = Path(__file__).resolve().parents[2]
MESSAGES = ROOT / 'ui/src/i18n/messages'
DESTINATIONS = ROOT / 'ui/src/components/agentDestinations.ts'

# Names Studio had before the redesign. A text that still says one sends the client to a place that is gone.
RETIRED = re.compile("|".join(re.escape(name).replace(r"\ ", r"\s+") for name in (
    "Quality tab", "Quality-tab", "Where it works", "Try & runs", "under More", "Review your agent panel", "Activity tab", "Versions tab",
    "Numbers tab", "Knowledge & connections", "Knowledge and connections", "Design tab", "Files tab", "Checks tab", "Tools tab",
    "Live tab", "Agent tab",
    # proof round 1 (2026-11-30, bug 5): what the designer and Settings still said
    "Review your agent", "Documents for your agent", "Documents panel", "Add a document")))
TAB = re.compile(r"\b((?:[A-Z][\w&']*\s+)+)(tab|panel)\b")
CHAIN = re.compile(r"[A-Z][\w ]*? › [A-Z][\w ]*")
# The panels of other products a key's steps describe (a hosting panel's "Access Control tab", WooCommerce's "Advanced tab").
OTHER_PRODUCTS = {'agentogami/hosts/credential_steps.py'}


def _english() -> dict[str, str]:
    found = {}
    for path in sorted(MESSAGES.glob('*en.json')):
        found.update(json.loads(path.read_text(encoding='utf-8')))
    return found


def _persian() -> dict[str, str]:
    found = {}
    for path in sorted(MESSAGES.glob('*fa.json')):
        found.update(json.loads(path.read_text(encoding='utf-8')))
    return found


def _advanced() -> dict[str, str]:
    """Advanced's sections and their English names, as `agentDestinations.ts` lists them."""
    text = DESTINATIONS.read_text(encoding='utf-8')
    block = text[text.index('export const ADVANCED'):text.index('] as const', text.index('export const ADVANCED'))]
    return dict(re.findall(r"\['(\w+)', '([^']+)'\]", block))


def _resolved(ref: str, english, advanced) -> str | None:
    if ref.startswith('ADVANCED:'):
        return advanced.get(ref.removeprefix('ADVANCED:'))
    return english.get(ref)


def _literals(path: Path):
    """The string constants of one module that are not docstrings."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs]


def _offered_prompts():
    from brain.prompt import _P12_CORE, _p13_static
    from brain.prompt_p14 import p14_static
    names = sorted({name for needs, _ in _P12_CORE for name in needs})
    return {'p13': _p13_static(names), 'p14': p14_static()}


def platform_texts():
    """(where, text) for every platform text."""
    texts = []
    modules = [*sorted((ROOT / 'agentogami').rglob('*.py')), *sorted((ROOT / 'clients/brain/src/brain').rglob('*.py'))]
    for path in modules:
        where = path.relative_to(ROOT).as_posix()
        if where == 'clients/brain/src/brain/prompt.py':
            continue   # its packs are read as rendered below; p8 to p12's frozen copies are the rollbacks
        texts += [(where, text) for text in _literals(path)]
    texts += [(f'prompt {name}', text) for name, text in _offered_prompts().items()]
    texts += [(path.relative_to(ROOT).as_posix(), path.read_text(encoding='utf-8'))
              for path in sorted((ROOT / 'clients/brain/skills').rglob('*.md'))]
    return texts


def test_studios_own_sentences_name_only_places_studio_has():
    """Studio's message files too (Settings, the cards, the empty states): a sentence that sends the person to a retired place is
    wrong the same way. A label that IS an old name (a tab title an older screen still uses) is a name, not a sentence about a place."""
    wrong = []
    for path in sorted(MESSAGES.glob('*en.json')):
        for key, text in json.loads(path.read_text(encoding='utf-8')).items():
            if RETIRED.fullmatch(text):
                continue
            wrong += [f'{path.name} {key}: {found.group(0)!r}' for found in RETIRED.finditer(text)]
    assert not wrong, '\n'.join(wrong)


def test_studios_sentences_send_the_person_only_to_advanced_sections_that_exist():
    """A hint that sends the person to "Advanced › <section>" names a section Advanced has, in both languages. The
    knowledge hints under Talk's composer (a CSV's columns, replacing a file, files the tick did not add) name Advanced › Files, where
    the Documents card now does those jobs; they used to name the Documents panel, which only the old Advanced view showed."""
    advanced = _advanced()
    names = set(advanced.values()) | {text for key, text in _english().items() if key.startswith('advanced.')}
    names_fa = set(advanced.values()) | {text for key, text in _persian().items() if key.startswith('advanced.')}
    english, persian = _english(), _persian()
    wrong = [f'{key}: {found!r}' for key, text in english.items() for found in re.findall(r"Advanced › ([A-Z][\w ]*?\w)(?=[.,;:)]|$| (?:to|where|and|in|from|for)\b)", text)
             if found not in names]
    wrong += [f'{key} (fa): {found!r}' for key, text in persian.items() for found in re.findall(r"پیشرفته › ([^»«.،]+?)(?=»|[.،]|$)", text)
              if found.strip() not in names_fa]
    assert not wrong, '\n'.join(wrong)
    for key in ('studio.knowledgeNotAdded', 'studio.knowledgeLeftCsv', 'studio.knowledgeLeftSame'):
        assert 'Advanced › Files' in english[key] and 'پیشرفته › Files' in persian[key], key


def test_every_place_and_button_is_named_with_the_words_studio_shows():
    english, persian, advanced = _english(), _persian(), _advanced()
    for key, (words, refs) in {**PLACES, **BUTTONS}.items():
        for ref in refs:
            shown = _resolved(ref, english, advanced)
            assert shown is not None, f'{key}: {ref} is not in the UI message files'
            assert shown in words, f'{key}: "{words}" does not say "{shown}" as Studio shows it ({ref})'
            if not ref.startswith('ADVANCED:'):
                assert ref in persian, f'{key}: {ref} has no Persian text'
    assert place('test_report') == 'the Test report in Talk to Brain'
    with pytest.raises(KeyError):
        place('quality')


def test_no_platform_text_names_a_place_studio_does_not_have():
    named = {words for words, _ in PLACES.values()}
    tabs = {words for words, refs in PLACES.values() if refs[0].startswith('tab.') and len(refs) == 1}
    wrong = []
    for where, text in platform_texts():
        for found in RETIRED.finditer(text):
            wrong.append(f'{where}: retired place {found.group(0)!r}')
        if where in OTHER_PRODUCTS:
            continue
        for found in TAB.finditer(text):
            name, kind = found.group(1).strip(), found.group(2)
            if kind == 'panel' or name.removeprefix('The ').removeprefix('the ') not in tabs:
                wrong.append(f'{where}: {found.group(0)!r} is not a place Studio has')
        for found in CHAIN.finditer(text):
            if not any(found.group(0).strip().startswith(words.removeprefix('the ')) or words.endswith(found.group(0).strip())
                       for words in named):
                wrong.append(f'{where}: {found.group(0)!r} is not a place Studio has')
    assert not sorted(set(wrong)), '\n'.join(sorted(set(wrong)))


def test_d836_the_team_chat_and_the_public_link_switch_are_named_as_studio_shows_them():
    """The brain's Go live facts name a live team agent's team chat and a public agent's switch with Studio's own words, in the
    status line and in both designers' test-an-agent playbooks."""
    from brain.phases import GO_LIVE_DOORS
    words = (BUTTONS['team_chat'].words, BUTTONS['public_link'].words)
    texts = {'status line': GO_LIVE_DOORS, **{path.relative_to(ROOT).as_posix(): ' '.join(path.read_text(encoding='utf-8').split())
                                               for path in sorted((ROOT / 'clients/brain/skills').rglob('test-an-agent/SKILL.md'))}}
    assert len(texts) == 3
    for where, text in texts.items():
        assert all(word in text for word in words), where
        assert 'for a team as an API their staff sign in to' not in text, where
