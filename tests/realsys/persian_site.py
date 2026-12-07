"""A Persian shop's pages (golden G6, shop.example.com) as a site serves them: HTML with the zero-width non-joiner, tables and headings.

`tests/fixtures/knowledge_corpora.py` has the shared corpora (an ASCII page of a hundred chunks, Persian passages sized in
bytes, a 1,200-URL list); this module builds the Persian PAGES themselves, so a test can run them through the production page
reader and the embedding wire.
"""
from __future__ import annotations

ZWNJ = '‌'
SENTENCES = (
    f'پرداخت از طریق درگاه بانکی انجام می{ZWNJ}شود و پس از پرداخت موفق، سفارش شما فعال خواهد شد.',
    f'هزینه ارسال سفارش{ZWNJ}های بالای دو میلیون تومان رایگان است و در تهران همان روز تحویل داده می{ZWNJ}شود.',
    f'در صورت مرجوع کردن کالا تا هفت روز پس از تحویل، مبلغ پرداخت{ZWNJ}شده به حساب شما برگردانده می{ZWNJ}شود.',
    f'پشتیبانی هوشیار۲۴ هر روز از ساعت ۹ صبح تا ۹ شب از طریق تلفن و پیام{ZWNJ}رسان پاسخگوی شماست.')


def paragraph(n: int, sentences: int = 6) -> str:
    return ' '.join(SENTENCES[(n + k) % len(SENTENCES)] + f' ({n}.{k})' for k in range(sentences))


def table_row(n: int) -> tuple[str, str, str]:
    return (f'پلن {n}', f'{n},{n % 10}00,000', f'پشتیبانی هوشیار۲۴ برای پلن {n} هر روز و در ساعت{ZWNJ}های اداری در دسترس است.')


def page_html(n: int, *, paragraphs: int = 8, rows: int = 0) -> str:
    """One page: a title, an h1, paragraphs under h2s, and, when `rows` is set, a pricing table of that many rows."""
    title = f'راهنمای خرید شماره {n} | هوشیار۲۴'
    body = [f'<h1>راهنمای خرید {n}</h1>']
    for k in range(paragraphs):
        if k % 3 == 0:
            body.append(f'<h2>بخش {k // 3 + 1}</h2>')
        body.append(f'<p>{paragraph(n * 7 + k)}</p>')
    if rows:
        body.append('<h2>تعرفه</h2><table><tr><th>پلن</th><th>قیمت (ریال)</th><th>توضیحات</th></tr>')
        body += ['<tr>' + ''.join(f'<td>{cell}</td>' for cell in table_row(r)) + '</tr>' for r in range(rows)]
        body.append('</table>')
    return f'<html><head><title>{title}</title></head><body>{"".join(body)}</body></html>'


def giant_page_html(kilobytes: int = 150) -> str:
    """One page the size of a policy document (G6 run 1's shape, in Persian): about `kilobytes` KB of text, headings every few paragraphs."""
    paragraphs, size, n = [], 0, 0
    while size < kilobytes * 1024:
        n += 1
        text = paragraph(n, 8)
        size += len(text.encode('utf-8'))
        paragraphs.append(f'<h2>بند {n // 6 + 1}</h2><p>{text}</p>' if n % 6 == 1 else f'<p>{text}</p>')
    return f'<html><head><title>قوانین و مقررات کامل هوشیار۲۴</title></head><body><h1>قوانین و مقررات</h1>{"".join(paragraphs)}</body></html>'
