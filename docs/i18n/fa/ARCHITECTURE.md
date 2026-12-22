---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# معماری و اصل‌های ثابت حاکمیت

این صفحه برای چه کسی است: مشارکت‌کنندگان و بازبینانی که نقشهٔ سامانه را لازم دارند — ۷ دقیقه

Agentogami **مهندسی گفتگویی دستیار** (که مغز مقیم در [`clients/brain/`](../../../clients/brain) انجام می‌دهد) را از **حاکمیت قطعی زمان اجرا** جدا می‌کند (که [`agentogami/kernel/`](../../../agentogami/kernel) و [`agentogami/hosts/`](../../../agentogami/hosts) اجرا می‌کنند).

```mermaid
flowchart TB
    subgraph Surface["User & Developer Surfaces"]
        UI["Studio Web UI (ui/)"]
        API["OpenAI-Compatible /v1 API"]
        MCP["Streamable HTTP /mcp (Claude, Cursor, VS Code)"]
        SDK["TypeScript SDK (sdk/typescript/)"]
    end

    subgraph Host["Host Layer (agentogami/hosts/)"]
        HTTP["FastAPI HTTP / SSE Host & Auth"]
        EVAL["Self-Test Runner & Calibrated Judge"]
        APP["Appliance & Go-Live Deployer"]
    end

    subgraph Clients["Agents on One Engine (Never Forked)"]
        BRAIN["The Brain (clients/brain/ — Operator Profile)"]
        AGENT["Delivered Business Agents (agent.yaml + tools/)"]
    end

    subgraph Kernel["Governed Kernel (agentogami/kernel/ on PydanticAI)"]
        COMP["Compose & Context Fitting"]
        GW["Model Gateway (Budget Hold, max_retries=0, Fallback, Cache)"]
        DISP["Tool Dispatch (Scopes, Hash-Bound Human Approvals, Durable Intents)"]
        STATE["Single-Writer State & Outbox Events"]
    end

    subgraph Infra["Backing Services & Capabilities"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["Isolated Sibling Sandbox (--network none)"]
        EXT["Providers (Anthropic, OpenAI, OpenRouter, Local, Bedrock, Foundry)"]
    end

    Surface --> Host
    Host --> Clients
    Clients --> COMP
    COMP --> GW
    COMP --> DISP
    GW --> EXT
    DISP --> SBX
    GW --> STATE
    DISP --> STATE
    STATE --> PG
```

---

## چرخهٔ تأیید نوشتن و اجرای بدون تکرار

```mermaid
sequenceDiagram
    participant U as Human Reviewer (Studio)
    participant H as HTTP Host
    participant D as Kernel Dispatch
    participant DB as PostgreSQL (Single-Writer)
    participant T as External Destination Tool

    Note over D,DB: 1. Model proposes WRITE_RECONCILABLE tool call
    D->>DB: Persist pending approval row + SHA-256 hash of exact shown args
    D-->>H: Run pauses (status = waiting_approval)
    U->>H: Clicks Approve (authenticated HTTP POST with content hash)
    H->>DB: Record verified user_confirmed event (never callable by LLM/MCP)
    D->>DB: Re-verify current auth + exact arg hash + budget hold + durable intent
    D->>T: Execute write with deterministic idempotency_key
    alt Uncertain network timeout / crash
        D->>T: Reconcile via lookup_outcome(idempotency_key) — never blind replay
    end
    D->>DB: Commit receipt & settle budget
```

---

## کمک‌کارها (واگذاری کار)

کمک‌کار یک اجرای فرزند است که اجرای والد با ابزار `delegate` راه می‌اندازد. [دستیار اینجا چگونه کار می‌کند](HOW-AN-AGENT-WORKS.md) نشان می‌دهد این کار در یک نوبت کجا قرار می‌گیرد. این بخش قاعده‌ها را می‌گوید.

**اعلام کمک‌کارها.** دستیار کمک‌کارهایش را در `agent.yaml` زیر `capabilities.delegation.helpers` فهرست می‌کند (برای هر کدام یک نام، یک شرح و دستورالعمل) و `limits.max_depth: 1` را تنظیم می‌کند. مشخصات فرزندها و سقف‌هایشان را خودش نمی‌نویسد. موتور مشخصات هر فرزند را از والد می‌سازد و با هش ثابتش می‌کند (`agentogami/hosts/designed_delegation.py`). قاعدهٔ ترکیب `designed-helpers` مشخصاتی را که `allowed_specs`، `max_concurrent`، `sublimit` یا `timeout_s` را دستی تنظیم کرده باشند رد می‌کند (`agentogami/kernel/compose/validation.py`).

**آنچه کمک‌کار دریافت می‌کند.**

- یک متن، یعنی آرگومان `input` فراخوانی، در یک نشست تازه و بدون تاریخچه (`agentogami/kernel/runtime/children.py`).
- مدل‌ها، سیاست و واحد پول بودجهٔ والد، و دستور پاسخ دادن با یک گزارش کوتاه.
- فقط قابلیت‌های جست‌وجوی دانش، وب و فروشگاه، و فقط ابزارهای خواندنی آن‌ها. کمک‌کار مهارت، سرور MCP، حافظه، وظیفه یا اجرای کد ندارد و کمک‌کار خودش را هم ندارد (`limits.max_depth: 0`). `create_schedule`، `set_auto_resume`، `memory_write` و `memory_edit` در هر فرزندی بسته‌اند (`agentogami/capabilities/delegation/scope.py`).
- همان شخصِ والد، و همان Gateway و Dispatch. فراخوانی‌های مدلِ کمک‌کار پذیرفته و ثبت می‌شوند و فراخوانی‌های ابزارش مثل هر اجرای دیگری مجاز می‌شوند.

**آنچه برمی‌گردد.** فراخوانی `delegate` در اجرای والد منتظر کمک‌کار می‌ماند و یک رسید می‌گیرد: شناسهٔ اجرای کمک‌کار، وضعیتش، خروجی‌اش، هر خروجی ناقص، سقفی که به آن رسیده و عملیات حل‌نشده‌اش (`child_outcome` در `agentogami/kernel/runtime/children.py`). پاسخ در ۲٬۰۰۰ توکن بریده می‌شود. رسید متنی غیرقابل‌اعتماد است. مثل یک صفحهٔ وب، در یک بلوک `<untrusted_tool_result>` به درخواست بعدیِ والد می‌رسد (`agentogami/kernel/dispatch/children.py`، `agentogami/kernel/context/tail.py`). کمک‌کار فقط می‌خواند، پس هر تغییری که پیشنهاد کند یک فراخوانی تازه از سوی والد است و آن فراخوانی مثل هر فراخوانی دیگر از Dispatch و سیاست می‌گذرد.

**عمق و سقف‌ها.**

- عمق ۱ است. والدی که در عمق ۰ است می‌تواند کمک‌کار راه بیندازد. کمک‌کار نمی‌تواند (`agentogami/kernel/dispatch/children.py`، `agentogami/capabilities/delegation/scope.py`).
- برای یک والد حداکثر ۳ سهمیهٔ کمک‌کار همزمان باز است (`allocate_child` در `agentogami/kernel/budget/children.py`). ابزار `delegate` ترتیبی است، پس در عمل والد هر بار یک کمک‌کار دارد.
- هر کمک‌کار حداکثر ۳۰ درصد از سقف‌های اجرای والد را می‌گیرد: درخواست‌های مدل، فراخوانی‌های ابزار، زمان فعال، ردشدن‌ها و هزینه. حداقل‌ها ۳ درخواست مدل و ۱ فراخوانی ابزار است. این مقدارها به آنچه از درخت اجرا باقی مانده محدود می‌شوند و یک درخواست مدل برای پاسخ خود والد نگه داشته می‌شود. کمک‌کار هرگز بیشتر از آنچه مشخصات خودش اجازه می‌دهد نمی‌گیرد.
- والد ذخیره‌ای معادل ۱۰ درصد بودجه‌اش نگه می‌دارد. هزینهٔ کمک‌کار هنگام شروع او از سهم والد کنار گذاشته می‌شود. اگر این کنار گذاشتن ذخیره را بشکند، فراخوانی با `limit_reached(budget)` متوقف می‌شود (`agentogami/kernel/budget/children.py`).
- مهلت کمک‌کار هرگز دیرتر از مهلت والد نیست.
- لغو یک اجرا کل درخت آن، از جمله کمک‌کارها، را لغو می‌کند (`cancel` در `agentogami/kernel/runtime/lifecycle.py`).
- این عددها ردیف‌هایی در [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md) هستند.

**جست‌وجوی عمیق.** ابزار `deep_search` یک کمک‌کار ثابت است که فقط ابزارهای وب دارد. فقط روی نمایهٔ `research` در یک استقرار `dev` در دسترس است (`agentogami/hosts/deep_search.py`). یک گزارش منبع‌دار برمی‌گرداند و موتور گزارش را فقط وقتی می‌پذیرد که منبع‌هایش همان‌هایی باشند که اجرای کمک‌کار واقعاً به آن‌ها ارجاع داده است. نتیجهٔ آن هم متنی غیرقابل‌اعتماد است.

---

## مرزهای اجباریِ بسته‌ها (`.importlinter`)

[`.importlinter`](../../../.importlinter) در هر اجرای CI، ۲۲ قرارداد معماری را بررسی می‌کند:

1. **`agentogami.contracts` و `agentogami.api`:** قراردادهای برگِ نسخه‌دار (نمونه‌های طلایی و بررسی‌های semver در `tests/contracts/`). هیچ بخش داخلی زمان اجرا، هیچ چارچوب وب و هیچ SDK ارائه‌دهنده‌ای را وارد نمی‌کند.
2. **`agentogami.kernel`:** `AgentSpec` و `DeploySpec` را روی PydanticAI می‌سازد (`compose`)، زمینه را جا می‌دهد (`context`)، درخواست‌های مدل را می‌پذیرد و مسیریابی می‌کند (`gateway`)، ابزارها را طبقه‌بندی و مجاز می‌کند (`dispatch`، `policy`، `budget`) و وضعیت را ذخیره می‌کند (`state`، `events`). **فقط `agentogami.kernel.gateway` اجازه دارد SDK ارائه‌دهندگان (`anthropic`، `openai`، `google`) را وارد کند.**
3. **`agentogami.capabilities` و `agentogami.adapters`:** بازیابی ترکیبی pgvector و BM25 (با یکسان‌سازی متن فارسی و عربی و OCR اختیاری با Tesseract/PDFium)، محیط امن کد در Docker و جدا از بقیه، آداپتورهای HTTP/SQL/MCP با خروج نگهبانی‌شده، و حل‌کننده‌های رازهای گاوصندوق.
4. **`agentogami.hosts`:** یک میزبان ASGI، کارگر پس‌زمینه، اجراکنندهٔ خودآزمایی کیفیت، ناظر دستگاهِ تک‌کانتینری، و مسیرهای تحویل `/v1` و `/mcp` و ابزارک.
5. **`clients/brain`:** بستهٔ مهندس هوش مصنوعیِ مقیم، که کاملاً روی `agentogami.api` ساخته شده است. **بستهٔ اصلی `agentogami` هرگز `brain` را وارد نمی‌کند.**

---

## ۱۲ اصل ثابت مهندسی

1. **دروازه‌ها فقط با رویدادهای HTTP تأییدشدهٔ انسانی باز می‌شوند:** نه مدل، نه ابزار، نه کلاینت MCP و نه کمک‌کار نمی‌تواند کار خودش را تأییدشده یا مجاز اعلام کند.
2. **مغز هرگز حقیقت ماشینی را نمی‌نویسد:** وضعیت ساخت، نرخ قبولی خودآزمایی، وضعیت فعال بودن و هزینهٔ توکن را موتور از روی آنچه واقعاً اجرا شده ثبت می‌کند.
3. **تأییدها به هش محتوای SHA-256 بسته می‌شوند:** اگر یک پیشنهاد یا آرگومان ابزار حتی یک بایت تغییر کند، تأیید قبلی باطل است.
4. **رازها ارجاع به گاوصندوق هستند:** پرامپت‌ها، مشخصات، لاگ‌ها، رویدادها و خروجی‌ها `{secret: name}` را حمل می‌کنند، نه اعتبارنامهٔ خام را.
5. **گلوگاه‌های یگانه:** هر فراخوانی مدل از **Gateway** می‌گذرد؛ هر فراخوانی ابزار از **Dispatch**.
6. **پذیرش اتمی نوشتن و بدون تکرار کورکورانه:** یک نوشتن فقط با مجوز جاری، تأیید معتبر برای همان آرگومان‌های دقیق، بودجهٔ کنار گذاشته‌شده و قصد پایدارِ ثبت‌شده اجرا می‌شود. نتیجهٔ نامعلوم اجرا را متوقف می‌کند، نه اینکه کورکورانه تکرارش کند.
7. **یک جدول، یک نویسنده:** هر جدول پایگاه داده یک ماژول نویسندهٔ مالک دارد که با پین‌های هش AST در `tests/kernel/state/` اجرا می‌شود.
8. **ویژگی‌های خاص هر ارائه‌دهنده درون Gateway می‌ماند:** خطاها بر اساس ساختار طبقه‌بندی می‌شوند، هرگز با تطبیق شکنندهٔ بخشی از رشته بیرون از Gateway.
9. **دستیارها پیکربندی هستند به‌علاوهٔ ابزارهای حوزه:** موتور را هرگز برای یک کاربرد شاخه نکنید؛ رفتار را پیش‌تنظیم‌ها و `agent.yaml` تعیین می‌کنند.
10. **قراردادهای عمومی نسخه‌دار:** فیلدهای افزوده مقدار پیش‌فرض دارند؛ تغییرهای شکننده در قرارداد یا پروتکل `tests/test_contract_semver.py` را رد می‌کنند.
11. **هر مقدار پیش‌فرض به [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md) برمی‌گردد:** با برچسب `OBSERVED`، `PROPOSED` یا `NET-NEW` و با `tests/test_config_conformance.py` سنجیده می‌شود.
12. **مهاجرت‌های فقط‌به‌جلو:** یک سر خطی Alembic (با `alembic heads` بررسی کنید)، بدون اسکریپت `downgrade`، و DDL افزایشیِ سازگار با نسخهٔ قبل برای بازگشت بدون توقف.

## گام بعدی

- [دستیار اینجا چگونه کار می‌کند](HOW-AN-AGENT-WORKS.md): یک نوبت، گام به گام.
- [پارامترهای مرجع](../../REFERENCE-PARAMETERS.md): هر مقدار پیش‌فرض و هر سقف.
- [CONTRIBUTING.md](../../../CONTRIBUTING.md): چگونه کد را با این قاعده‌ها تغییر دهید.
