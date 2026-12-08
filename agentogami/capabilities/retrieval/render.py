"""Platform passage rendering (spec 04 v1, 04.31; design section 10.1).

The request tail adds the outer untrusted label to its copy. Canonical results
contain only this escaped data block; dispatch owns result limits and spilling.
Every attribute is HTML-escaped; a passage's text has only `<` and `>`
made inert (`events/untrusted.inert_text`), so `&` and quotes reach the agent as written.
"""

import json
from collections.abc import Mapping, Sequence
from html import escape

from agentogami.contracts import Passage
from agentogami.kernel.events.untrusted import inert_text
from .structure import SourceHits


def _attributes(where, passage_id):
    return ''.join(f' {name}="{escape(value, quote=True)}"' for name, value in (where or {}).get(passage_id, {}).items())



# escape every untrusted field and use one enclosing data block. The result's size
# is the search's to fit (``adapter.fit_passages``), and dispatch spills what is still over the limit. Hermes's outer trust label stays in context/tail.py:labelled.
def render_passages(passages: Sequence[Passage], quality: Mapping[str, object] | None = None, *, left_out: Sequence[Passage] = (),
                    where: Mapping[str, Mapping[str, str]] | None = None, hits: Sequence[SourceHits] | None = None) -> str:
    """``quality`` (96-R, only a quality-enabled spec): passage id -> host-minted SourceRef mapping,
    or the text saying why none could be made. Both are host data, escaped like every field. ``left_out``: the
    matching passages a search left out to fit its result limit (``adapter.fit_passages``); the note counts them and lists
    each one's escaped id and source, so ``fetch_passage`` can reach it.

    R5 (search v2 only; both None for v1, whose output is unchanged): ``where`` maps a passage id to extra attributes (`ref`,
    `section`, `pages`), written after `score`, escaped; ``hits`` adds one `<sources>` block of per-source hit counts.

    A passage whose retriever gave its `address` shows it after `source`, escaped; one without (a hosted index) is unchanged."""
    rows = []
    for passage in passages:
        mark = ''
        if quality and passage.id in quality:
            value = quality[passage.id]
            mark = (' quality_source_refused="' + escape(value, quote=True) + '"' if isinstance(value, str)
                    else ' quality_source="' + escape(json.dumps(dict(value), sort_keys=True,
                        separators=(',', ':')), quote=True) + '"')
        # Where the passage sits in its source (section path and page, page title and URL path, sheet and columns), document text
        address = '' if passage.address is None else f' address="{escape(passage.address, quote=True)}"'
        rows.append(f'<passage id="{escape(passage.id, quote=True)}" '
                    f'source="{escape(passage.source, quote=True)}"{address} score="{passage.score:.2f}"{_attributes(where, passage.id)}{mark}>'
                    f'{inert_text(passage.text)}</passage>')   # `&` and quotes as written
    if hits:
        rows.append('<sources>' + ''.join(f'<source ref="{escape(h.ref, quote=True)}" name="{escape(h.name, quote=True)}" hits="{h.hits}"/>'
                                          for h in hits) + '</sources>')
    if left_out:
        refs = "".join(f'<passage id="{escape(passage.id, quote=True)}" source="{escape(passage.source, quote=True)}"/>'
                       for passage in left_out)
        rows.append(f'<left_out count="{len(left_out)}">{len(left_out)} more matching passages did not fit this result\'s size '
                    'limit; read one in full with fetch_passage by its id, or search again with a narrower query.'
                    f'{refs}</left_out>')
    return "<passages>\n" + ("\n".join(rows) if rows else "[no relevant passages found]") + "\n</passages>"
