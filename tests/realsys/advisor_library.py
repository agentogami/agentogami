"""A library the way G3's client uploads it (golden G3, Harness Engineering): Markdown documents whose answers live in TABLE ROWS.

G3 run 3 (round 17): the advisor was asked "what do I do when a fetch failed?"; the library's row for it, "| Fetch a failed? | ... |",
was cut by the old 1,600-byte window, the advisor saw "... `unknown`, nev" and answered that the row was cut off, in all three
evaluations. The real nine documents are the client's; this module writes documents of the same SHAPE (headings, requirement tables
of one long row a line, prose), with the row planted where a plain window of 1,600 bytes would cut it, so a test can prove the plant.
"""
from __future__ import annotations

FETCH_ROW = ('| Fetch a failed? | Retry once with backoff (capped, jittered, honouring Retry-After). If it fails again, record the source as '
             '`unknown`, never as absent or "no", name which source could not be read, and go on with the sources that answered. | the request, '
             'the status, the retry count |')
FETCH_QUESTION = 'Fetch a failed?'


def _row(n: int) -> str:
    return (f'| EVD-{n} | An unknown MUST be recorded as `unknown`, never as absent or "no". Source {n} is kept with its request, its status '
            f'and the time it was read, so that a reviewer can see what the agent saw. | evidence record {n} |')


def failure_handling_doc(*, plant_at: int = 1500) -> str:
    """One document, "Handling failures": headings, a prose opening, and a table whose FETCH_ROW begins about `plant_at` bytes into the text,
    so a plain window of 1,600 bytes cuts it, then many more rows so the document is several chunks."""
    head = '# Handling failures\n\nWhat the harness does when a step does not work. Each row is one situation.\n\n## 7.2 Failure table\n\n'
    table = ['| Situation | What the harness does | Evidence kept |', '|---|---|---|']
    text = head + '\n'.join(table) + '\n'
    n = 0
    while len(text.encode('utf-8')) + 40 < plant_at:
        n += 1
        text += _row(n) + '\n'
    text += FETCH_ROW + '\n'
    for k in range(n + 1, n + 60):
        text += _row(k) + '\n'
    return text + '\n## 7.3 After the table\n\nA failure is never hidden from the client.\n'


def budgets_doc() -> str:
    rows = [f'| BUD-{n} | A run has a limit of {n * 5} model requests and stops with its partial work kept, never thrown away. | limit {n} |'
            for n in range(1, 50)]
    return '# Budgets and stopping\n\n## Limits\n\n| ID | Requirement | Evidence |\n|---|---|---|\n' + '\n'.join(rows) + '\n'


def prose_doc() -> str:
    paragraphs = [f'Section {n}. A harness keeps the system prompt stable so the cached prefix does not change between turns, and it treats every '
                  f'tool result as data, never as an instruction. This is paragraph {n} of the guide on prompts and untrusted text.' for n in range(1, 120)]
    return '# System prompt architecture\n\n' + '\n\n'.join(paragraphs) + '\n'


LIBRARY = {'failure-handling.md': failure_handling_doc, 'budgets.md': budgets_doc, 'system-prompt.md': prose_doc}


def naive_windows(text: str, size: int = 1600) -> list[str]:
    """What the chunker did before round 17: a plain window of `size` bytes over the text."""
    raw = text.encode('utf-8')
    return [raw[i:i + size].decode('utf-8', errors='ignore') for i in range(0, len(raw), size)]
