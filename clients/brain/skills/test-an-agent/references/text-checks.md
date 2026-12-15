# Text checks: a limit the client states in numbers

A limit the client states in numbers is a text check, never a criterion: the judge estimates, it does not count.
Code measures a text check.

expected.text_checks lists {check, section, split, min, max, text}:

| check | takes |
|---|---|
| words | min, max or both |
| items | min, max or both, and split (the marker it counts) |
| chars_max | max |
| last_line_starts | text, literal |
| contains | text, literal |
| not_contains | text, literal |
| absent | section only: that part is not in the answer |

- section is a part's heading label (the whole answer when left out); name every labelled part, so each ends where
  the next begins.
- split (slash 1/, dot, paren, bullet, line) applies words and chars_max per item.

Example. The client asked for "a summary of at most 80 words, then up to five action items, and a last line that
starts with Next call:".

    text_checks:
      - {check: words, section: Summary, max: 80}
      - {check: items, section: Action items, split: bullet, max: 5}
      - {check: last_line_starts, text: "Next call:"}
