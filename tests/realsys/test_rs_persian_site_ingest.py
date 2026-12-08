"""W5 / a big Persian site (golden G6, shop.example.com): discovery, ingest and the judge's bound with Persian text, offline.

G6 run 1 met the real site: a sitemap of about a thousand pages, policy pages longer than the embedding window and a Persian
corpus that, as the judge saw it, passed the payload bound (P64, P65, P67; round 17). The unit tests use ASCII pages and
synthetic Persian passages; here the pages are Persian HTML as a WordPress shop writes it (ZWNJ, headings, a pricing table), read
by the production page reader, chunked, embedded through the production host on a real pgvector store, with an embedding wire
that behaves like the provider (a request over 100 inputs or the window is an HTTP 400 "request too large"), and the passages a
search returns are then put through the judge's payload.

| test | live bug class it pins |
|---|---|
| a 1,200-URL sitemap index of Persian pages is discovered inside its limits | P67 / 05.59 (a): sitemap index fan-out, raw and percent-encoded Persian `<loc>`, the 3,000-page and 50-sitemap caps |
| a Persian document is chunked in whole lines and no letter is split | round 17 (G3 run 3) in Persian: two bytes a letter, the budget is bytes, ZWNJ, a line longer than a chunk |
| Persian pages and a 150 KB policy page are ingested whole within the provider limits | P64: embedding requests of at most 100 inputs and the window, no "request too large", the job completes |
| 80 pages are ingested in one run on the brain's default limits | W5 F3 (fixed): an embedding was a model request on the run's cap of 50, so an ingest stopped near 49 pages |
| a selection over the 200-page cap is refused by the route in words | the cap is a refusal, not a crash |
| the passages a Persian search returns fit the judge's payload, long ones lose whole passages | P65: bytes of UTF-8, not escapes; the cap holds on the real chunk text |
| a table in a web page keeps its rows whole in the chunks | W5 F2 (fixed): a page's text was one line, so chunks began and ended inside a row |
"""
import json
import math

import httpx
import pytest
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_knowledge_ingest import ROBOTS, SITE, discover, ingest_api, sitemap_index, urlset
from test_knowledge_production_wiring import (INDEX, Pages, Wire, execute, ingest_script, knowledge_rig, last_tool_text, passages_of,
                                              start_turn, tick, untrusted_json)
from test_quality_judge_persian_payload import (BOUND, INSTRUCTIONS, ASKED, CitedPassage, counted, data_of, event, request_of)

import persian_site
from agentogami.capabilities.knowledge.ingest import MAX_DISCOVERED, MAX_SELECTED, MAX_SITEMAPS, SelectedPages, chunk_document
from agentogami.kernel.events.estimate import estimate_tokens_rough
from tests.fixtures.knowledge_corpora import site_urls

HOST = f'https://{SITE}'


# --- discovery -----------------------------------------------------------------------------------------------------------

def sitemap_site(urls, *, children, raw=False):
    """A site whose robots.txt names a sitemap index of `children` urlsets that split `urls` between them (Yoast's layout). With `raw`, the
    `<loc>` carries the Persian path as typed (UTF-8) instead of percent-encoded, as some WordPress sitemaps write it."""
    from urllib.parse import unquote, urlsplit, urlunsplit
    if raw:
        urls = [urlunsplit(urlsplit(url)._replace(path=unquote(urlsplit(url).path))) for url in urls]
    size = math.ceil(len(urls) / children)
    pages = {(SITE, '/robots.txt'): ('User-agent: *\nDisallow: /wp-admin/\nSitemap: ' + HOST + '/sitemap_index.xml\n', 'text/plain'),
             (SITE, '/sitemap_index.xml'): sitemap_index(*[f'{HOST}/sitemap-{n}.xml' for n in range(children)])}
    for n in range(children):
        pages[(SITE, f'/sitemap-{n}.xml')] = urlset(*urls[n * size:(n + 1) * size])
    return pages


@pytest.mark.parametrize('raw', [False, True], ids=['percent-encoded-loc', 'raw-persian-loc'])
def test_a_1200_url_persian_sitemap_index_is_discovered_inside_its_limits_and_summarised_in_40_lines(monkeypatch, raw):
    """The G6 shape: the robots file names an index, the index names three urlsets, 1,200 pages (blog, products, tags, Persian
    pages with Persian slugs). Every page is found once, none is cut, the brain's overview is one screen and reads the Persian slug
    back as Persian, and the whole discovery cost the four sitemap fetches and the robots file, nothing else."""
    urls = site_urls(1200, host=HOST)
    plan, network = discover(monkeypatch, sitemap_site(urls, children=3, raw=raw))
    assert plan['source'] == 'sitemap' and not plan['truncated'] and plan['note'] == ''
    found = [entry['url'] for entry in plan['pages']]
    assert len(found) == len(set(found)) == 1200 and set(found) == set(urls), 'every page once, whichever way the loc is written'
    assert 5 <= len(plan['overview']) <= 40 and '1,200 pages' in plan['overview'][0]
    persian = next(line for line in plan['overview'] if line.lstrip().startswith('/fa/'))
    assert 'پرداخت و ارسال' in persian and '%D' not in persian
    asked = [path for host, path in network.requests]
    assert sorted(asked) == sorted(['/robots.txt', '/sitemap_index.xml', '/sitemap-0.xml', '/sitemap-1.xml', '/sitemap-2.xml']), asked
    assert network.hosts() == {SITE}, 'nothing beyond the site was asked'
    assert json.dumps(plan, ensure_ascii=False).startswith('{"overview": ["Site: '), 'a result cut for length still shows the overview'


def test_more_pages_than_the_limit_are_cut_and_the_cut_is_said(monkeypatch):
    """3,400 pages in four urlsets: discovery stops at the page cap (3,000) and flags it in the overview's first line."""
    urls = site_urls(3400, host=HOST)
    plan, network = discover(monkeypatch, sitemap_site(urls, children=4))
    assert plan['truncated'] and len(plan['pages']) == MAX_DISCOVERED == 3000
    assert 'limit' in plan['overview'][0].lower(), plan['overview'][0]


def test_an_index_that_lists_more_sitemaps_than_the_limit_is_read_to_the_limit_and_no_further(monkeypatch):
    """A sitemap index of 80 urlsets of 10 pages: no more than the global cap of sitemaps is asked (the index counts), the pages of
    those are found, and discovery ends with a plan, not an error."""
    urls = site_urls(800, host=HOST)
    plan, network = discover(monkeypatch, sitemap_site(urls, children=80))
    sitemaps = [path for _, path in network.requests if path.endswith('.xml')]
    assert 1 < len(sitemaps) <= MAX_SITEMAPS, len(sitemaps)
    assert plan['source'] == 'sitemap' and 0 < len(plan['pages']) <= (MAX_SITEMAPS - 1) * 10 and not plan['truncated']


# --- the chunker on Persian ----------------------------------------------------------------------------------------------

def _body(chunk):
    return chunk.split('\n\n', 1)[1]


def test_a_persian_document_is_chunked_in_whole_lines_and_no_letter_or_row_is_split():
    """Round 17 with Persian: a markdown table of 120 rows of Persian cells (ZWNJ inside words, two bytes a letter), headings, and
    one paragraph of a single 5 KB line. Every chunk is within 1,600 BYTES, every line of a short-line chunk is a whole line of the
    document, every row is in some chunk whole, the long line is cut at a space and loses no word, and the ZWNJ is never dropped."""
    rows = [f'| {persian_site.table_row(n)[0]} | {persian_site.table_row(n)[1]} | {persian_site.table_row(n)[2]} |' for n in range(120)]
    long_line = ' '.join(persian_site.paragraph(n, 3) for n in range(18))
    assert len(long_line.encode('utf-8')) > 3 * 1600 and '\n' not in long_line
    text = '\n'.join(['## تعرفه', '', '| پلن | قیمت | توضیحات |', '|---|---|---|', *rows, '', '## متن بلند', '', long_line, '', 'پایان.'])
    chunks = chunk_document('تعرفه و قوانین', text)
    lines = set(text.split('\n'))
    for chunk in chunks:
        body = _body(chunk)
        assert len(body.encode('utf-8')) <= 1600 and body.strip()
        if body[:60] not in long_line and body[-60:] not in long_line:      # not a piece of the one long line
            assert all(piece in lines or piece == '' for piece in body.split('\n')), 'a chunk of short lines holds whole lines only'
    assert all(any(row in _body(chunk) for chunk in chunks) for row in rows), 'every table row is in some chunk, whole'
    assert {word for chunk in chunks for word in _body(chunk).split()} >= set(long_line.split()), 'the long line lost no word'
    joined = ''.join(_body(chunk) for chunk in chunks)
    assert joined.count(persian_site.ZWNJ) >= text.count(persian_site.ZWNJ) > 100, 'no ZWNJ is dropped'
    assert chunks[0].startswith('تعرفه و قوانین\nChunk 1 of ') and f'Chunk {len(chunks)} of {len(chunks)}' in chunks[-1]


# --- the production host ingests a Persian site through a provider that has limits ------------------------------------------

PROVIDER_WINDOW = 8192
PROVIDER_INPUTS = 100
ARABIC_SCRIPT = 1.1   # estimate_tokens_rough's own calibration (agentogami/kernel/events/estimate.py): Arabic-script text is counted at
                      # 0.96 of the provider's tokens, so the provider is modelled at 10% above the estimate


class ProviderWire(Wire):
    """The knowledge wiring's offline wire, with an embedding provider that refuses what a real one refuses: more than 100 inputs
    or more than its window of tokens in one request is HTTP 400 "request too large" (P64, G6 run 1)."""
    seen = []

    async def handle_async_request(self, request):
        if request.url.path.endswith('/embeddings'):
            inputs = json.loads(request.content)['input']
            inputs = [inputs] if isinstance(inputs, str) else inputs
            tokens = sum(math.ceil(estimate_tokens_rough(item) * ARABIC_SCRIPT) for item in inputs)
            type(self).seen.append((len(inputs), tokens))
            if len(inputs) > PROVIDER_INPUTS or tokens > PROVIDER_WINDOW:
                return httpx.Response(400, json={'error': {'type': 'invalid_request_error', 'message':
                                                           f'Request too large: {tokens} tokens in {len(inputs)} inputs'}})
        return await super().handle_async_request(request)


class PersianSite(Pages):
    """`count` ordinary Persian pages at /p/<n>, one giant policy page at /policy, and a pricing page with a table at /pricing."""
    def __init__(self, count):
        super().__init__()
        self.count = count

    async def fetch_raw(self, url, *, before_request=None):
        path = url.removeprefix('https://shop.example')
        html = None
        if path == '/policy':
            html = persian_site.giant_page_html(150)
        elif path == '/pricing':
            html = persian_site.page_html(0, paragraphs=3, rows=80)
        elif path.startswith('/p/') and path[3:].isdigit() and int(path[3:]) < self.count:
            html = persian_site.page_html(int(path[3:]), paragraphs=8)
        if html is None:
            return await super().fetch_raw(url, before_request=before_request)
        if before_request:
            before_request(url)
        self.read.append(url)
        return dict(url=url, status=200, content_type='text/html', body=html.encode('utf-8'))


def brain_limits(root):
    """The run limits the brain's own agent.yaml states (`clients/brain/agent.yaml`: every per-run limit `null`), so the profile's
    defaults apply: 50 model requests, 80 tool calls, 900 s of active time. The shared rig's example spec says 10 requests."""
    from wiring_harness import edit_yaml

    def limits(raw):
        raw['limits']['per_run'].update(model_requests=None, tool_calls=None, active_time_s=None, deadline=None)
    edit_yaml(root / 'agent.yaml', limits)


async def ingest(api, kernel, wid, urls, run_key, selected, model_script):
    """The client ticks `urls`, the brain run ingests them: the job as the client's route reports it."""
    run_id = await start_turn(api, wid, run_key)
    ticked = await tick(api, run_id, urls)
    assert ticked.status_code == 200, ticked.text
    selected.update(index=INDEX, selection=ticked.json()['job_id'], urls=urls)
    await execute(kernel)
    return (await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})).json()


@pytest.mark.postgres
def test_persian_pages_and_a_150_kb_policy_page_are_ingested_whole_within_the_providers_limits(api_db, tmp_path, monkeypatch):
    """A Persian shop's ordinary pages and its 150 KB policy page, ticked together and ingested by a brain run on the profile's
    default limits. Every embedding request is at most 100 inputs and the provider's window by ITS count (never "request too
    large"), the job completes with every page read and none skipped, every chunk is embedded once, the ZWNJ and the letters reach
    the provider as text, and the brain is told the shape of the site, not the site."""
    import test_knowledge_production_wiring as wiring
    ProviderWire.seen = []
    monkeypatch.setattr(wiring, 'Wire', ProviderWire)
    pages = PersianSite(30)
    root, wid, serve, _ = knowledge_rig(api_db, tmp_path, fetcher=pages)
    brain_limits(root)
    urls = [f'{HOST}/p/{n}' for n in range(30)] + [f'{HOST}/policy', f'{HOST}/pricing']

    async def scenario():
        selected = {}
        script = ingest_script(selected)
        async with serve(script) as (api, kernel, wire):
            job = await ingest(api, kernel, wid, urls, 'ingest-persian-site', selected, script)
            assert job['state'] == 'complete' and job['pages_read'] == 32 and not job['pages_skipped'], {
                key: job[key] for key in ('state', 'pages_read', 'pages_skipped', 'chunks')}
            assert job['chunks'] > 200, job['chunks']
            sizes = ProviderWire.seen
            assert sizes and all(count <= PROVIDER_INPUTS and tokens <= PROVIDER_WINDOW for count, tokens in sizes), max(sizes)
            assert sum(count for count, _ in sizes) == job['chunks'] == sum(len(request) for request in wire.embedded), 'every chunk once'
            assert len(sizes) > 32, 'the policy page alone is several requests: the batch is split, nothing is skipped'
            outline = json.loads(untrusted_json(last_tool_text(script)))['outline']
            assert outline['sources'] == 32 and outline['characters'] > 150 * 1024
            text = '\n'.join(outline['lines'])
            assert 'قوانین و مقررات' in text, 'the policy page is named by its Persian title in the outline'
            assert len(text) < 5000, 'the brain gets the shape of a few hundred KB of Persian, not the text'
            embedded = [item for request in wire.embedded for item in request]
            assert any('می' + persian_site.ZWNJ + 'شود' in item for item in embedded), 'ZWNJ reached the provider'
            assert not any('\\u06' in item for item in embedded), 'Persian is sent as text, never as escapes'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_selection_of_80_pages_is_ingested_in_one_run_on_the_brains_default_limits(api_db, tmp_path, monkeypatch):
    import test_knowledge_production_wiring as wiring
    monkeypatch.setattr(wiring, 'Wire', ProviderWire)
    root, wid, serve, _ = knowledge_rig(api_db, tmp_path, fetcher=PersianSite(80))
    brain_limits(root)
    urls = [f'{HOST}/p/{n}' for n in range(80)]

    async def scenario():
        selected = {}
        script = ingest_script(selected)
        async with serve(script) as (api, kernel, wire):
            job = await ingest(api, kernel, wid, urls, 'ingest-80', selected, script)
            assert job['state'] == 'complete' and job['pages_read'] == 80 and not job['pages_skipped'], {
                key: (job[key] if key != 'pages_skipped' else [item['reason'] for item in job[key]][:3]) for key in (
                    'state', 'pages_read', 'pages_skipped', 'chunks')}
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_selection_over_the_200_page_cap_is_refused_by_the_route_in_words(api_db, tmp_path):
    root, wid, serve, _ = knowledge_rig(api_db, tmp_path, fetcher=PersianSite(300))

    async def scenario():
        async with serve(ingest_script({})) as (api, kernel, wire):
            run_id = await start_turn(api, wid, 'too-many')
            refused = await tick(api, run_id, [f'{HOST}/p/{n}' for n in range(MAX_SELECTED + 1)])
            assert refused.status_code in (400, 413, 422), (refused.status_code, refused.text)
            assert str(MAX_SELECTED) in refused.text or 'at most' in refused.text.lower() or 'too many' in refused.text.lower(), refused.text
            assert not wire.embedded
    on_the_host(root, scenario())


# --- the judge's payload over what a Persian search returns -----------------------------------------------------------------------

def page_of(html, url):
    import asyncio

    class Fetch:
        async def fetch_raw(self, target, *, before_request=None):
            if target.endswith('/robots.txt'):
                return dict(url=target, status=200, body=b'User-agent: *\nAllow: /', content_type='text/plain')
            if before_request:
                before_request(target)
            return dict(url=target, status=200, body=html.encode('utf-8'), content_type='text/html')
    return asyncio.run(SelectedPages(Fetch(), [url]).read(url))


def passages_from(texts):
    """`texts` as the cited passages of one answer, the way a knowledge search renders them, and the events that cite them."""
    events, passages = [event(1, 'run.admitted')], []
    for n, text in enumerate(texts):
        label = f'{HOST}/policy (chunk {n + 1} of {len(texts)})'
        events.append(event(2 + n, 'citation.emitted', {'source_id': f'p{n}', 'source': label, 'tool': 'search_knowledge', 'tool_call_id': f'c{n}'}))
        passages.append(CitedPassage(event_id=f'event-{2 + n}', source_id=f'p{n}',
                                     text=f'<passage id="p{n}" source="{label}" score="0.80">{text}</passage>'))
    events.append(event(2 + len(texts), 'run.completed'))
    return tuple(events), tuple(passages)


def test_the_passages_a_persian_search_returns_fit_the_judge_and_whole_pages_as_passages_lose_whole_passages_never_half_one():
    """P65 on the real text of the 150 KB policy page. The most a search returns (32 chunks of at most 1,600 bytes, with the agent's
    long instructions) is judged whole as Persian text, never as `\\u06xx` escapes. An answer that cites long passages (a document reader
    returns up to 16,000 letters, about 31 KB, each) passes the bound: the judge leaves out whole passages, the last ones, names them, and
    never shows half of one."""
    policy = page_of(persian_site.giant_page_html(150), f'{HOST}/policy')
    chunks = chunk_document(policy['title'], policy['text'])
    assert len(chunks) > 100
    answer = 'ارسال سفارش‌های بالای دو میلیون تومان رایگان است.'
    events, passages = passages_from(chunks[:32])
    request = request_of(events, passages, answer, agent_instructions=INSTRUCTIONS * 40, grounded=True)
    data = data_of(request)
    assert len(data['cited_passages']) == 32 and 'cited_passages_omitted' not in data and counted(request) < BOUND // 2
    assert [item['text'] for item in data['cited_passages']] == [item.text for item in passages], 'the chunk text arrives as it was embedded'
    assert '\\u06' not in request.payload, 'Persian is text, not six-byte escapes'
    events, passages = passages_from([policy['text'][n * 3000:n * 3000 + 16000] for n in range(12)])    # twelve long passages: 16,000 letters, about 31 KB each
    whole = request_of(events, passages, answer, agent_instructions=INSTRUCTIONS, grounded=True)
    shown = data_of(whole)
    assert counted(whole) <= BOUND and 0 < len(shown['cited_passages']) < len(passages)
    by_id = {item.source_id: item.text for item in passages}
    assert all(item['text'] == by_id[item['source_id']] for item in shown['cited_passages']), 'a passage is whole or absent'
    assert shown['cited_passages_omitted']['count'] == len(passages) - len(shown['cited_passages']) == whole.omitted


# --- a W5 finding -----------------------------------------------------------------------------------------------------------

def test_a_table_in_a_web_page_keeps_its_rows_whole_in_the_chunks():
    page = page_of(persian_site.page_html(0, paragraphs=0, rows=80), f'{HOST}/pricing')       # a title, a heading and a table
    chunks = [_body(chunk) for chunk in chunk_document(page['title'], page['text'])]
    assert len(chunks) > 3
    for body in chunks[:-1]:
        assert body.rstrip().endswith('در دسترس است.'), f'a chunk ends inside a row: ...{body[-60:]!r}'
