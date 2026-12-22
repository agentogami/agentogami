---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# افزودن یک اتصال آماده

این صفحه برای چه کسی است: مشارکت‌کنندگانی که سامانه‌ای را اضافه می‌کنند تا طراح بتواند به آن وصل شود — ۱۳ دقیقه خواندن، و برای آزمودن بیشتر

کسی که یک دستیار می‌سازد می‌گوید «باید در Calendly من وقت رزرو کند». اگر Agentogami آن سامانه را از قبل بشناسد، طراح آن را جست‌وجو می‌کند، یک کارت با دکمهٔ **ورود** (یا یک فیلد برای یک کلید) باز می‌کند و آن شخص هرگز نشانی‌ای تایپ نمی‌کند و مستندات API را نمی‌خواند. این دانش یک **اتصال آماده** است: به ازای هر سامانه یک فایل کوچک YAML در `agentogami/data/connections/`. شما سامانه را با یک pull request اضافه می‌کنید که همان فایل را دارد و هیچ چیز دیگر. برای هر سامانه کد موتور لازم نیست و هر ورودی به یک شکل نوشته می‌شود.

این راهنما قالب را فیلد به فیلد، قاعده‌هایی که هر ورودی رعایت می‌کند، بررسی‌های آفلاین، بررسی زنده، و آنچه در pull request بگذارید را توضیح می‌دهد.

## اتصال آماده امروز چه می‌کند

- ابزار `find_connection` طراح، ورودی را با نام یا نام‌های دیگرش پیدا می‌کند و به طراح می‌گوید چه چیزی می‌دهد، شخص چگونه آن را وصل می‌کند و کدام ابزارها داده می‌خوانند و کدام تغییر می‌دهند.
- `record_connection_need` با `catalog: <slug>` کارت را باز می‌کند. سکو نشانی، روش ورود و دامنه‌ها (scopes) را از ورودی شما می‌گیرد، هرگز از مدل.
- وقتی ابزارها فهرست می‌شوند، ابزارهایی که ورودی شما «خواندنی» علامت زده بدون پرسیدن اجرا می‌شوند، تا وقتی که سرور هنوز دقیقاً همان‌ها را که شما بازبینی کردید ارائه می‌دهد («هش بازبینی‌شده» را ببینید). هر ابزار دیگر نوشتن است و هر نوشتن پیش از اجرا از شخص می‌پرسد.

در این نسخه فقط ورودی‌های `kind: mcp` (سرور MCP راه‌دور خود فروشنده، با ورود یا کلید) از کاتالوگ باز و به‌صورت زنده بررسی می‌شوند. قالب انواع دیگر را می‌پذیرد و جست‌وجو آن‌ها را نشان می‌دهد تا طراح به شخص بگوید چه کند، و آن‌ها همان‌طور وصل می‌شوند که بدون کاتالوگ وصل می‌شدند.

## قالب، فیلد به فیلد

JSON Schema در `agentogami/schemas/connection-entry.schema.json` است. یک ورودی کامل:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# Its reviewed_digest is what the stand-in server in test_reviewed_digest.py serves; docs/ADDING-A-CONNECTION.md walks
# through it.
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

| فیلد | چه چیزی را نگه می‌دارد |
|---|---|
| `catalog_version` | همیشه `1`. |
| `slug` | نام فایل بدون `.yaml`: حرف کوچک، رقم و `_`، با یک حرف شروع می‌شود، حداکثر ۳۲ نویسه. نام سرور وصل‌شده هم می‌شود. |
| `name` | نام سامانه، همان‌طور که مردم می‌نویسند. |
| `also_called` | نام‌های دیگری که شخص ممکن است بگوید: دامنهٔ فروشنده، نام محصول، کلمه‌های ساده («booking page»). حداکثر ۱۲. |
| `what_it_gives` | یک خط: دستیار با آن چه چیزی را می‌تواند بخواند یا انجام دهد. |
| `kind` | `mcp` (سرور MCP راه‌دور خود فروشنده)، `http` (یک API وب)، `database` یا `email`. |
| `reach.url` | نشانی سرور خود فروشنده. برای `mcp` نقطهٔ پایانی MCP راه‌دور. https، نام میزبان عمومی، بدون query string. |
| `auth.type` | `oauth`: شخص روی کارت وارد می‌شود؛ سرور باید بگذارد کلاینت‌ها خودشان ثبت‌نام کنند. `key`: شخص یک کلید را روی کارت می‌چسباند. `oauth_registered`: سرور برنامه‌ای می‌خواهد که دستی ثبت شده باشد؛ هنوز در دسترس نیست. |
| `auth.header` | فقط برای `key`: سرایندی که کلید در آن می‌رود (مثلاً `X-Api-Key`). اگر نگذارید کلید به‌صورت توکن bearer فرستاده می‌شود. |
| `scopes.read`، `scopes.write` | دامنه‌های ورود. امروز کارت فقط دامنه‌های خواندن را می‌خواهد؛ کوچک‌ترین دامنه‌ای را که کار می‌کند بخواهید. |
| `tools.reviewed_digest` | هشی که بررسی زنده چاپ می‌کند. برای `mcp` لازم است. |
| `tools.read` | ابزارهایی که فقط می‌خوانند. هر کدام باید واقعاً فقط بخواند: شما ضامنش هستید. |
| `tools.write` | ابزارهایی که چیزی را تغییر می‌دهند. |
| `tools.personal_data` | ابزارهایی که داده‌های دیگران را نشان می‌دهند یا به آن دست می‌زنند (هر کدام در `read` یا `write` هم فهرست می‌شود). |
| `steps` | برای `key`: حداکثر پنج گام ساده که به شخص می‌گوید کلید را کجا پیدا کند. |
| `probe` | یک خواندن بی‌ضرر بدون آرگومان که کار کردن اتصال را ثابت می‌کند. باید در `tools.read` باشد. |
| `note` | حدود پنج خط برای دستیار: سامانه به چه درد می‌خورد و ابزارهایش چگونه به هم می‌خورند. حداکثر ۶۰۰ نویسه. |
| `source` | صفحهٔ مستندات فروشنده برای سرور یا API. |
| `reviewed` | تاریخ بررسی زندهٔ شما. |

## قاعده‌هایی که هر ورودی رعایت می‌کند

1. **سرور یا API خود فروشنده.** نه رله‌ٔ شخص ثالث و نه سرویس «همهٔ برنامه‌ها در یکی».
2. **هیچ رازی نباشد.** هیچ کلید، توکن، گذرواژه یا راز کلاینتی در هیچ جای فایل نباشد. یک آزمون مقدارهای شبیه راز را رد می‌کند.
3. **ابزاری که علامت فقط‌خواندنی ندارد نوشتن است، و نوشتن همیشه از شخص می‌پرسد.** ابزاری را فقط وقتی زیر `read` بگذارید که بررسی کرده باشید فقط می‌خواند، و فقط تا وقتی که ابزارهای سرور هنوز با بازبینی شما بخوانند (بخش بعد).
4. **کوچک‌ترین دامنه.** اول دامنه‌های خواندن؛ دامنه‌های نوشتن فقط وقتی دستیار باید چیزی را تغییر دهد.
5. **داده‌های دیگران نام برده شود.** ابزاری که رکوردهای دیگران را نشان می‌دهد یا تغییر می‌دهد زیر `personal_data` فهرست می‌شود.
6. **متنی که از سرور می‌آید غیرقابل‌اعتماد است.** سکو هر شرح ابزار را در ۱٬۲۰۰ نویسه می‌بُرد و پیش از اینکه مدل بخواند عبارت‌های شبیه دستور را برمی‌دارد. شرح‌های سرور را در `note` کپی نکنید؛ با کلمه‌های خودتان بنویسید.

هر ابزار در `tools` دقیقاً در یکی از `read` و `write` است. هر نشانی https و عمومی است: نه نشانی IP، نه `localhost`، نه نام میزبان خصوصی یا داخلی.

## هش بازبینی‌شده

سرور می‌تواند ابزاری را پس از بازبینی شما تغییر دهد: یک پارامتر تازه، یک شرح تازه، رفتاری متفاوت پشت همان نام. پس فهرست `read` شما فقط برای ابزارها همان‌طور که دیدید معتبر است. بررسی زنده نام، شرح و طرح‌واره ورودیِ هر ابزار خواندنی را دقیقاً همان‌طور که سرور ارائه می‌دهد هش می‌کند و یک هش برای همه چاپ می‌کند. شما آن را در `tools.reviewed_digest` می‌چسبانید.

هر بار که دستیار یک نفر ابزارهای سرور را فهرست می‌کند، سکو ابزارهای خواندنی را دوباره هش می‌کند. اگر هش هنوز همان هش شماست، خواندن‌های شما خواندن‌اند. اگر یک ابزار خواندنی تغییر کرده یا ناپدید شده باشد، همهٔ ابزارهای ورودی دوباره نوشتن به حساب می‌آیند (مگر اینکه خود سرور آن را فقط‌خواندنی علامت زده باشد)، پس هر فراخوانی از شخص می‌پرسد و به طراح گفته می‌شود که سرور از زمان بازبینی تغییر کرده است. ابزار تازه‌ای که در ورودی شما نیست همیشه نوشتن است. اضافه شدن ابزارهای نوشتن در سرور بازبینی شما را باطل نمی‌کند.

وقتی این اتفاق افتاد، بررسی زنده را دوباره اجرا کنید، ببینید چه چیزی تغییر کرده و با هش تازه یک pull request بفرستید.

## بررسی‌های آفلاین را اجرا کنید

این‌ها در مجموعهٔ آزمون برای هر ورودی و بدون شبکه اجرا می‌شوند:

```bash
.venv/bin/python -m pytest tests/connections -q
```

بررسی می‌کنند هر ورودی با قالب می‌خواند، مقدار شبیه راز ندارد، فقط نشانی‌های https عمومی را نام می‌برد، هر ابزار را در دقیقاً یک دسته فهرست می‌کند و probe آن در خواندن‌هاست. راه‌اندازی مجموعهٔ آزمون در `CONTRIBUTING.md` است.

اگر خود قالب را تغییر دهید (`agentogami/connections.py`)، طرح‌واره را دوباره بنویسید و commit کنید:

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## بررسی زنده را اجرا کنید

بررسی زنده با حساب آزمایشی خودتان با سرور فروشنده صحبت می‌کند. این یک اسکریپت است نه یک آزمون، چون مجموعهٔ آزمون آفلاین می‌ماند.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

بررسی‌های آفلاین را اجرا می‌کند، با کد ورود خود سکو (یا کلید شما) وارد می‌شود، ابزارهای سرور را فهرست می‌کند، probe را فرا می‌خواند و این‌ها را چاپ می‌کند:

- هر ابزاری که سرور فهرست می‌کند، دسته‌ای که ورودی شما به آن می‌دهد، و اینکه سرور آن را فقط‌خواندنی علامت زده یا نه؛
- اینکه probe پاسخ داد یا نه؛
- `reviewed_digest` ابزارهای خواندنی شما. در اجرای اول بررسی کنید هر ابزار خواندنی فقط می‌خواند، هش را در ورودی بچسبانید و بررسی را دوباره اجرا کنید. وقتی می‌گذرد که هر ابزار فهرست‌شده ارائه شود، probe پاسخ دهد و هش بخواند.

برای ورود، مرورگر به یک نشانی یک‌بارمصرف روی دستگاه شما برمی‌گردد (127.0.0.1، روی درگاهی که سامانه انتخاب می‌کند). توکن در حافظهٔ اسکریپت می‌ماند و هرگز نوشته یا چاپ نمی‌شود. از یک حساب آزمایشی بدون داده‌های واقعی مشتری استفاده کنید.

## در pull request چه بگذارید

- فقط فایل ورودی `agentogami/data/connections/<slug>.yaml`.
- خروجی بررسی زنده (هیچ کلید یا توکنی نشان نمی‌دهد) و تاریخی که اجرایش کردید.
- برای هر ابزار خواندنی یک خط که می‌گوید چرا فقط می‌خواند، و برای هر ابزار `personal_data` یک خط که می‌گوید به داده‌های چه کسی دست می‌زند.
- صفحهٔ مستندات فروشنده برای سرور (همان `source`).

یک نگه‌دار پیش از ادغام بررسی زنده را دوباره اجرا می‌کند.

مثال گام‌به‌گام زیر با همین متن پرشده تمام می‌شود.

## یک مثال گام‌به‌گام

این بخش یک ورودی را از آغاز تا پایان طی می‌کند. «Example Bookings» ساختگی است: وجود ندارد، نشانی‌هایش زیر `example.com` است (که برای مثال‌ها رزرو شده)، و فایلش کنار آزمون‌ها در `tests/connections/example_bookings.yaml` است، نه هرگز در `agentogami/data/connections/`. مجموعهٔ آزمون سه ابزارش را از یک سرور جایگزین کوچک روی دستگاه خودتان ارائه می‌دهد، پس خروجی زیر همان است که بررسی‌ها واقعاً برایش چاپ می‌کنند. ورودی خودتان در `agentogami/data/connections/<slug>.yaml` می‌رود و با سرور واقعی فروشنده بررسی می‌شود.

### امروز چه چیزی را می‌شود اضافه کرد

امروز یک ورودی می‌تواند یک سرور MCP راه‌دور را شرح دهد که شخص به آن وارد می‌شود (`auth.type: oauth`) یا کلیدی می‌گیرد که شخص می‌چسباند (`auth.type: key`). طراح می‌تواند این ورودی‌ها را پیدا کند و کارت اتصالشان را باز کند، و بررسی زنده روی آن‌ها اجرا می‌شود. انواع دیگر اتصال (یک API ساده وب، سروری که نخست باید کلاینتی نزد فروشنده ثبت شود، و بیشتر) در issueهای عمومی پروژه پیگیری می‌شوند. قالب ورودیِ نوع دیگر را می‌پذیرد و جست‌وجوی طراح نشانش می‌دهد، اما کارتش از کاتالوگ باز نمی‌شود و بررسی زنده روی آن اجرا نمی‌شود.

### ۱. ورودی را بنویسید

صفحهٔ مستندات فروشنده برای سرور MCP آن را بخوانید: نشانی‌اش، شخص چگونه وارد می‌شود و چه دامنه‌هایی می‌خواهد. بعد فایل را بنویسید. `reviewed_digest` را فعلاً بگذارید بماند (بررسی زنده آن را در گام ۴ به شما می‌دهد)؛ فایل کامل، همان‌طور که بعد از گام ۴ است:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

### ۲. برای هر ابزار خواندن یا نوشتن را تعیین کنید

شرح و پارامترهای هر ابزار را همان‌طور که سرور ارائه می‌دهد بخوانید (بررسی زنده آن‌ها را فهرست می‌کند). ابزار فقط وقتی خواندنی است که فراخوانی‌اش هیچ جا هیچ چیز را تغییر ندهد: چیزی نسازد، تغییر ندهد، نفرستد، رزرو نکند، پرداخت نکند، حذف نکند و کاری را که این‌ها را انجام می‌دهد شروع نکند. اگر مطمئن نیستید، نوشتن است؛ نوشتن فقط پیش از هر فراخوانی از شخص می‌پرسد، پس اشتباه یک کلیک خرج دارد، اما خواندنِ اشتباه یک تغییر بی‌تأیید.

برای Example Bookings:

- `list_event_types` خواندن است: انواع جلسه‌ای را که می‌شود رزرو کرد برمی‌گرداند و پارامتری ندارد.
- `get_availability` خواندن است: وقت‌های آزاد یک نوع جلسه را برمی‌گرداند؛ تنها پارامترش فقط می‌گوید کدام نوع.
- `create_booking` نوشتن است: وقتی را رزرو می‌کند، که تقویم را تغییر می‌دهد و به شخص رزروشده خبر می‌دهد. نام و نشانی ایمیل می‌گیرد، پس در `personal_data` هم هست.

probe خواندنی است که پارامتر نمی‌خواهد، پس بررسی می‌تواند آن را بی‌آرگومان فرا بخواند: اینجا `list_event_types`.

### ۳. بررسی‌های آفلاین را اجرا کنید

```bash
.venv/bin/python -m pytest tests/connections -q
```

وقتی می‌گذرند که هر ورودی، از جمله ورودی شما، از قالب و قاعده‌ها پیروی کند:

```text
............................................                            [100%]
44 passed in 4.71s
```

(با اضافه شدن ورودی‌ها و بررسی‌ها این عدد زیاد می‌شود.) شکست، ورودی و مشکل را نام می‌برد، مثلاً `reach.url is not an https address`.

### ۴. بررسی زنده را اجرا کنید و هش را بچسبانید

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

در اجرای اول هنوز هشی نیست که بخواند، پس بررسی هشی را که باید بچسبانید چاپ می‌کند و نمی‌گذرد:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
The read tools as served now hash to the digest below. If you reviewed them (each one only reads), paste it into the entry as tools.reviewed_digest and run the check again:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
NOT PASSED: see above.
```

بررسی کنید فهرست با ورودی شما می‌خواند و هر ابزار علامت‌خورده با `read` واقعاً فقط می‌خواند (گام ۲). بعد مقدار خط `reviewed_digest:` را، با `sha256:` و همه‌چیز، در `tools.reviewed_digest` کپی کنید و بررسی را دوباره اجرا کنید:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

هش برای ابزارهای یکسان روی هر دستگاه یکی است، پس نگه‌داری که بررسی را اجرا کند همان خط را می‌گیرد. اگر فروشنده بعداً یک ابزار خواندنی را تغییر دهد، هش دیگر نمی‌خواند و آن ابزارها دوباره از شخص می‌پرسند تا وقتی که کسی بازبینی‌شان کند و هش تازه را بفرستد.

### ۵. pull request را باز کنید

pull request فقط فایل ورودی را دارد. متنش، پرشده برای Example Bookings:

```markdown
Adds the ready connection `example_bookings` (Example Bookings).

Vendor documentation: https://docs.bookings.example.com/mcp

Live check, run on 2026-12-11 with a test account:

    The server lists 3 tool(s):
      create_booking                           write                        no read-only mark
      get_availability                         read                         no read-only mark
      list_event_types                         read                         no read-only mark
    OK: the probe list_event_types answered.
    OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
    PASSED: paste this output into your pull request.

Read tools, and why each only reads:
- list_event_types: returns the kinds of meeting; no parameters, changes nothing.
- get_availability: returns free slots of one kind of meeting; its parameter only picks the kind.

Personal data:
- create_booking: takes the booked person's name and email address.
```

## گام بعدی

- آمادهٔ فرستادنش هستید؟ برای گام‌های pull request [CONTRIBUTING.md](../../../CONTRIBUTING.md) را بخوانید.
- ببینید یک دستیار چگونه از ابزارهایش استفاده می‌کند: [ابزارهای کنترل‌شده و MCP](MCP-AND-TOOLS.md).
