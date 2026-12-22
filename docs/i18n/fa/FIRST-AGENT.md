---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# نخستین دستیار شما: از یک کلون تا یک پاسخ

این صفحه برای چه کسی است: توسعه‌دهندگان پایتون که می‌خواهند ببینند موتور ابزار خودشان را اجرا می‌کند — ۵ دقیقه خواندن، حدود ۱۰ دقیقه دنبال کردن مراحل

پنج مرحله: نصب، ساختن یک پروژه، نوشتن یک ابزار، اجرای آن و گفتگو با دستیار. به Python 3.12، یک کلید API از Anthropic و Docker نیاز دارید (یا یک پایگاه داده Postgres 16 با pgvector که خودتان دارید).

## ۱. نصب

از یک کلون این مخزن:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## ۲. ساختن یک پروژه

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

پروژه یک دستیار (`agent.yaml`)، پرامپت آن (`prompts/system.md`)، یک ابزار (`text.word_count`، در `src/my_agent/tools/words.py`) و فایل‌های استقرار خود را دارد. فایل `README.md` پروژه همهٔ فایل‌ها را توضیح می‌دهد.

## ۳. نوشتن یک ابزار

فایل `src/my_agent/tools/units.py` را بسازید:

```python
from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class Distance(BaseModel):
    km: float


@tool(ToolSpec(name="units.km_to_miles", version="1", input_model=Distance, effect=EffectClass.READ,
               scopes=frozenset({"units.read"}), approval=NEVER))
async def km_to_miles(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Convert a distance in kilometres to miles."""
    args = Distance.model_validate(action.prepared.args)
    return ToolOutcome.success(receipt=None, model_result=f"{args.km * 0.621371:.2f} miles")
```

یک خط به `src/my_agent/tools/__init__.py` اضافه کنید تا ماژول ابزارهای دستیار آن را داشته باشد:

```python
from my_agent.tools.units import km_to_miles
```

و یک خط به `prompts/system.md` اضافه کنید تا دستیار بداند کی از آن استفاده کند:

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

ابزار یک `AuthorizedAction` دریافت می‌کند: آرگومان‌هایی که اعتبارسنجی و مجاز شده‌اند، نه متن خامی که مدل نوشته است. ابزاری که چیزی را بیرون از سیستم تغییر می‌دهد (نوشتن) باید اعلام کند چگونه تأیید می‌شود؛ [MCP-AND-TOOLS.md](MCP-AND-TOOLS.md) و نمونهٔ `write_tools.py` در پروژه را ببینید.

## ۴. اجرای آن

مقدار کلید مدل را در محیط خودتان تنظیم کنید (هرگز در یک فایل)، سپس میزبان توسعه را راه بیندازید:

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev` این کارها را می‌کند:

- دستیار را فقط روی همین دستگاه و در نشانی `http://127.0.0.1:8000` ارائه می‌دهد (نشانی عمومی رد می‌شود) و مستندات API آن در `http://127.0.0.1:8000/api/docs` است؛
- اگر `AGENTOGAMI_SECRET_POSTGRES_DSN` تنظیم شده باشد، از همان پایگاه داده استفاده می‌کند؛ وگرنه یک کانتینر Postgres موقت (`pgvector/pgvector:pg16`) روی `127.0.0.1` راه می‌اندازد که داده‌هایش در حافظه می‌ماند و وقتی dev را متوقف کنید حذف می‌شود؛
- مهاجرت‌های پایگاه داده را اجرا می‌کند؛
- یک توکن محلی تازه در `.agentogami/dev-token` می‌نویسد که فقط خود شما می‌توانید بخوانید. این توکن فقط روی همین فرایند dev کار می‌کند: میزبانی که به شکل دیگری راه افتاده باشد آن را رد می‌کند و با شروع بعدی dev توکن تازه‌ای نوشته می‌شود. فایل `.gitignore` این پوشه را فهرست کرده است.

گزینه‌های دیگر: با `agentogami dev --port 8010` درگاه دیگری بدهید. با Ctrl+C متوقفش کنید. با تغییر یک فایل خودش دوباره بارگذاری نمی‌شود: متوقفش کنید و دوباره راه بیندازید.

## ۵. گفتگو با دستیار

در یک ترمینال دوم، در پوشهٔ پروژه (با همان محیط مجازی فعال):

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run` از مسیرهای HTTP خود میزبان و توکن `.agentogami/dev-token` استفاده می‌کند. وقتی کاری منتظر تأیید است، آن را نشان می‌دهد و از شما می‌پرسد؛ پاسخ شما مثل پاسخ یک بازبین به مسیر تأیید میزبان می‌رود. برای توقف `exit` را بنویسید. برای درگاه دیگر: `agentogami run --url http://127.0.0.1:8010`.

## اختیاری: پاسخ ساختاریافته (JSON)

وقتی برنامهٔ دیگری پاسخ دستیار را می‌خواند، شکل آن را در `agent.yaml` به‌صورت یک JSON Schema بنویسید (Draft 2020-12، با یک شیء در ریشه):

```yaml
output:
  always: true
  schema:
    type: object
    properties:
      km: { type: number }
      miles: { type: number }
    required: [km, miles]
    additionalProperties: false
```

در `prompts/system.md` به دستیار بگویید با همان شیء پاسخ دهد. dev را متوقف کنید، دوباره راه بیندازید و بپرسید:

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- پاسخی که یک شیء JSON است پیش از ذخیره با طرح‌واره سنجیده می‌شود. پاسخ نادرست همراه با فهرست ایرادها به مدل برمی‌گردد، در چارچوب سه بار تلاش دوبارهٔ خروجی برای هر اجرا.
- با `always: true`، پاسخی که شیء JSON نباشد هم دوباره خواسته می‌شود. برای دستیاری که گاهی با کلمه‌های ساده پاسخ می‌دهد این گزینه را نگذارید (`false`).
- وقتی تلاش‌ها تمام شود، اجرا شکست می‌خورد و پاسخی ذخیره نمی‌شود. `agentogami run` این را چاپ می‌کند: `the run ended failed (output_invalid)`.
- پاسخ همچنان یک رشته است: همان متن JSON. آن را در برنامهٔ خودتان تجزیه کنید.

## گام بعدی

- آن را پیش روی مردم بگذارید: [USE-YOUR-AGENT.md](USE-YOUR-AGENT.md).
- پروژه را همان‌طور که CI بررسی می‌کند بررسی کنید: `agentogami check --env dev`.
- مدل یا ارائه‌دهندهٔ دیگری انتخاب کنید: [PROVIDERS.md](PROVIDERS.md).
- ابزارها، تأییدها و سرورهای MCP: [MCP-AND-TOOLS.md](MCP-AND-TOOLS.md).
- موتور چگونه کار می‌کند و چه تضمین‌هایی می‌دهد: [ARCHITECTURE.md](ARCHITECTURE.md).
