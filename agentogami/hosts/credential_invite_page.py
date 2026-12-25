"""05.56: the helper's page (`GET /c/{token}`), as one server-rendered HTML document. NEEDS SECURITY REVIEW.

No script, no external file, no cookie, no storage: a plain form posts to the same address and the answer is another plain
page. The page is its own world (a strict Content-Security-Policy: nothing may load, framing is refused), so an unauthenticated
visitor with a link cannot reach, or be handed, anything of the product. Every dynamic text goes through `html.escape`.
The client's words (service name, label) are shown as written; the page's own words are in `STRINGS`, one set per language
(05.57: Persian reads right to left). The steps come from `credential_steps` (English so far).
"""
from __future__ import annotations

from html import escape

__all__ = ["HEADERS", "STRINGS", "render", "render_message"]

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
}

STRINGS = {
    "en": {
        "title": "Connect {service}",
        "intro": "You were sent this link to enter a credential for someone else. Fill in the form. Only they can use it, and "
                 "nobody, including you, can read it back after you save.",
        "madefor": "This link was made for: {label}",
        "where": "Where it connects",
        "host": "Host", "port": "Port", "database": "Database", "schema": "Schema",
        "egress": "This agent connects from the fixed address {ip}.",
        "steps": "Steps",
        "user": "User name", "password": "Password", "value": "Credential",
        "save": "Save", "test": "Test the connection",
        "once": "This link works once and stops working at {expires}. It opens nothing else.",
        "saved_title": "Saved",
        "saved": "The credential was saved. The person who sent you this link can use it now. You can test the connection "
                 "below, or close this page.",
        "used": "This link was already used. If you saved a credential with it, you can test the connection below.",
        "test_ok": "The connection works.",
        "test_unchecked": "The key is saved. It is not checked yet, because this API has nothing to read without a value, such as an "
                          "order number. The first real read checks it. You can close this page.",
        "test_fail": "The connection test did not pass ({code}). Check the details, and ask the person who sent you this link "
                     "to make a new one.",
        "invalid": "This link is not valid.",
        "expired": "This link has expired. Ask the person who sent it to make a new one.",
        "revoked": "This link was withdrawn. Ask the person who sent it to make a new one.",
        "conflict": "The credential changed while you were saving. Reload this page and try again.",
        "input": "Please fill in every field.",
        "unavailable": "The secure store is not available right now. Try again in a few minutes.",
        "busy": "Too many tries. Wait a minute and try again.",
        "error": "Something went wrong. Reload this page and try again.",
        "not_entered": "There is nothing saved with this link to test.",
    },
    "fa": {
        "title": "اتصال {service}",
        "intro": "این پیوند برای شما فرستاده شده تا اطلاعات اتصال را برای شخص دیگری وارد کنید. فرم را پر کنید. فقط او می‌تواند "
                 "از آن استفاده کند و پس از ذخیره، هیچ‌کس، حتی شما، نمی‌تواند آن را دوباره ببیند.",
        "madefor": "این پیوند برای این منظور ساخته شده: {label}",
        "where": "به کجا وصل می‌شود",
        "host": "میزبان", "port": "درگاه", "database": "پایگاه داده", "schema": "طرح",
        "egress": "این دستیار از نشانی ثابت {ip} متصل می‌شود.",
        "steps": "مرحله‌ها",
        "user": "نام کاربری", "password": "گذرواژه", "value": "اطلاعات اتصال",
        "save": "ذخیره", "test": "آزمایش اتصال",
        "once": "این پیوند فقط یک بار کار می‌کند و در {expires} منقضی می‌شود. هیچ چیز دیگری را باز نمی‌کند.",
        "saved_title": "ذخیره شد",
        "saved": "اطلاعات ذخیره شد. کسی که این پیوند را برای شما فرستاده اکنون می‌تواند از آن استفاده کند. می‌توانید اتصال را "
                 "در پایین آزمایش کنید یا این صفحه را ببندید.",
        "used": "این پیوند قبلاً استفاده شده است. اگر با آن اطلاعاتی ذخیره کرده‌اید، می‌توانید اتصال را در پایین آزمایش کنید.",
        "test_ok": "اتصال برقرار است.",
        "test_unchecked": "کلید ذخیره شد. هنوز بررسی نشده است، چون این API بدون یک مقدار، مثلاً شمارهٔ سفارش، چیزی برای خواندن ندارد. "
                          "اولین خواندن واقعی آن را بررسی می‌کند. می‌توانید این صفحه را ببندید.",
        "test_fail": "آزمایش اتصال موفق نبود ({code}). موارد را بررسی کنید و از فرستندهٔ این پیوند بخواهید پیوند تازه‌ای بسازد.",
        "invalid": "این پیوند معتبر نیست.",
        "expired": "این پیوند منقضی شده است. از فرستندهٔ آن بخواهید پیوند تازه‌ای بسازد.",
        "revoked": "این پیوند لغو شده است. از فرستندهٔ آن بخواهید پیوند تازه‌ای بسازد.",
        "conflict": "هنگام ذخیره، اطلاعات تغییر کرد. صفحه را دوباره باز کنید و تلاش کنید.",
        "input": "لطفاً همهٔ فیلدها را پر کنید.",
        "unavailable": "مخزن امن اکنون در دسترس نیست. چند دقیقه دیگر دوباره تلاش کنید.",
        "busy": "تلاش‌های زیاد. یک دقیقه صبر کنید و دوباره تلاش کنید.",
        "error": "مشکلی پیش آمد. صفحه را دوباره باز کنید و تلاش کنید.",
        "not_entered": "با این پیوند چیزی ذخیره نشده که آزمایش شود.",
    },
}

_STYLE = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1b1b;--muted:#555;--line:#c9c9c9;--accent:#1a56c4;--on-accent:#fff;--bad:#a30000;--ok:#146c2e;--code:#f3f3f3}
@media (prefers-color-scheme:dark){:root{--bg:#161616;--fg:#f0f0f0;--muted:#b4b4b4;--line:#444;--accent:#8ab4ff;--on-accent:#101010;--bad:#ff8a8a;--ok:#7fd99a;--code:#242424}}
html{background:var(--bg);color:var(--fg)}
body{margin:0;font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Noto Sans Arabic",sans-serif}
main{max-width:40rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.4rem;line-height:1.3;margin:0 0 .75rem}h2{font-size:1.1rem;margin:1.5rem 0 .5rem}
p{margin:.5rem 0}.muted{color:var(--muted)}ol{padding-inline-start:1.4rem}li{margin:.4rem 0}
pre{direction:ltr;text-align:left;background:var(--code);border:1px solid var(--line);border-radius:6px;padding:.75rem;overflow-x:auto;white-space:pre-wrap;word-break:break-word;font:14px/1.4 ui-monospace,Menlo,Consolas,monospace}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:.5rem 0}dt{color:var(--muted)}dd{margin:0;direction:ltr;text-align:start;word-break:break-all}
label{display:block;margin:.9rem 0 .25rem;font-weight:600}
input,textarea{width:100%;box-sizing:border-box;font:inherit;padding:.65rem .7rem;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);direction:ltr;text-align:start}
button{font:inherit;font-weight:600;min-height:44px;padding:.5rem 1.1rem;margin-top:1rem;border:1px solid var(--accent);border-radius:6px;background:var(--accent);color:var(--on-accent);cursor:pointer}
button.quiet{background:transparent;color:var(--accent)}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.msg{padding:.7rem .9rem;border:1px solid var(--line);border-radius:6px;margin:1rem 0}.msg.bad{border-color:var(--bad);color:var(--bad)}.msg.ok{border-color:var(--ok);color:var(--ok)}
"""


def _words(language: str) -> dict:
    return STRINGS.get(language, STRINGS["en"])


def _document(language: str, title: str, body: str) -> str:
    direction = "rtl" if language == "fa" else "ltr"
    return (f'<!doctype html>\n<html lang="{escape(language)}" dir="{direction}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex, nofollow">'
            f'<title>{escape(title)}</title><style>{_STYLE}</style></head><body><main>{body}</main></body></html>')


def render_message(language: str, key: str, *, status_class: str = "bad") -> str:
    """A page that is only a message (an invalid, expired or withdrawn link): no form, no data."""
    text = _words(language)[key]
    return _document(language, text, f'<h1>{escape(text)}</h1>')


def _test_form(w: dict, token: str) -> str:
    return f'<form method="post" action="/c/{escape(token)}/test"><button class="quiet" type="submit">{escape(w["test"])}</button></form>'


def render(view, steps: dict, token: str, *, banner: tuple[str, str] | None = None, saved: bool = False,
           used: bool = False, expires_text: str = "") -> str:
    """The card. `banner` is `(kind, message_key)` or `(kind, text)` for a result of the last action. `saved` is the page
    right after a successful save, `used` the page for a link that is spent (both offer the connection test only)."""
    w = _words(view.language)
    service = str(view.need.get("service") or view.ref)
    parts = [f'<h1>{escape(w["title"].format(service=service))}</h1>']
    if banner is not None:
        kind, key = banner
        parts.append(f'<p class="msg {escape(kind)}" role="status">{escape(w.get(key, key))}</p>')
    if saved or used:
        if saved:
            parts[0] = f'<h1>{escape(w["saved_title"])}</h1>'
        parts.append(f'<p>{escape(w["saved"] if saved else w["used"])}</p>')
        parts.append(_test_form(w, token))
        return _document(view.language, w["title"].format(service=service), "".join(parts))
    parts.append(f'<p>{escape(w["intro"])}</p>')
    if view.label:
        parts.append(f'<p class="muted">{escape(w["madefor"].format(label=view.label))}</p>')
    destination = view.need.get("destination")
    if destination:
        rows = "".join(f'<dt>{escape(w[name])}</dt><dd>{escape(str(destination.get(name, "")))}</dd>'
                       for name in ("host", "port", "database", "schema"))
        parts.append(f'<h2>{escape(w["where"])}</h2><dl>{rows}</dl>')
    if steps.get("egress_ip"):
        parts.append(f'<p>{escape(w["egress"].format(ip=steps["egress_ip"]))}</p>')
    items = []
    for step in steps["steps"]:
        statement = f'<pre>{escape(step["statement"])}</pre>' if step.get("statement") else ""
        items.append(f'<li>{escape(step["text"])}{statement}</li>')
    parts.append(f'<h2>{escape(w["steps"])}</h2><ol dir="ltr" lang="en">{"".join(items)}</ol>')
    if view.kind in {"postgresql", "mysql"}:
        fields = (f'<label for="user">{escape(w["user"])}</label><input id="user" name="user" type="text" required '
                  'autocomplete="off" autocapitalize="off" spellcheck="false" maxlength="8192">'
                  f'<label for="password">{escape(w["password"])}</label><input id="password" name="password" type="password" '
                  'required autocomplete="off" maxlength="8192">')
    elif view.kind == "ssh":
        fields = (f'<label for="value">{escape(w["value"])}</label><textarea id="value" name="value" rows="8" required '
                  'autocomplete="off" autocapitalize="off" spellcheck="false" maxlength="8192"></textarea>')
    else:
        fields = (f'<label for="value">{escape(w["value"])}</label><input id="value" name="value" type="password" required '
                  'autocomplete="off" maxlength="8192">')
    parts.append(f'<form method="post" action="/c/{escape(token)}">{fields}'
                 f'<button type="submit">{escape(w["save"])}</button></form>')
    parts.append(f'<p class="muted">{escape(w["once"].format(expires=expires_text))}</p>')
    return _document(view.language, w["title"].format(service=service), "".join(parts))
