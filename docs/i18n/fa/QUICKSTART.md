---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# شروع سریع

این صفحه برای چه کسی است: هر کسی که می‌خواهد Agentogami را روی رایانهٔ خودش داشته باشد — ۳ دقیقه خواندن، حدود ۲ دقیقه اجرا

در کمتر از دو دقیقه **Agentogami Studio**، **مغز** مقیم، **PostgreSQL (`pgvector`)**، **OCR** و **استقرارکنندهٔ فعال‌سازی** را روی رایانهٔ خودتان راه بیندازید، یا یک فضای توسعهٔ آفلاین با Python و TypeScript بسازید.

---

## گزینهٔ ۱: یک کلید از راه OpenRouter (سریع‌ترین)

اگر یک کلید API از [OpenRouter](https://openrouter.ai) دارید، با **یک کلید** کل سکو را اجرا می‌کنید: Claude Opus / Sonnet برای مغز، GPT-5.4 به‌عنوان مدل پشتیبان، و `baai/bge-m3` با بُعد ۱۰۲۴ برای نمایه‌های دانش.

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

فایل `.env` را باز کنید و این‌ها را بگذارید:

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

مجموعه را راه بیندازید:

```bash
docker compose up -d --wait
```

Compose ایمیج آمادهٔ `ghcr.io/agentogami/agentogami` را می‌گیرد و اگر نتواند بگیرد، آن را از نسخهٔ خودتان می‌سازد. `--wait` وقتی برمی‌گردد که Studio پاسخ بدهد، نه زودتر.

**http://127.0.0.1:8080** را باز کنید و با `STUDIO_ACCESS_TOKEN` از `.env` وارد شوید (مقدار پیش‌فرض `agm-local-dev-token` است).

- **پورت ۸۰۸۰ اشغال است؟** در `.env` مقدار `STUDIO_PORT` را بگذارید (مثلاً `STUDIO_PORT=8090`)، دوباره `docker compose up -d --wait` را اجرا کنید و همان پورت را باز کنید.
- **کد را تغییر داده‌اید؟** `--build` را اضافه کنید: `docker compose up --build -d --wait` به‌جای ایمیج منتشرشده، نسخهٔ خودتان را می‌سازد.
- **یک انتشار ثابت:** در `.env` مقدار `AGENTOGAMI_VERSION` را روی شمارهٔ یک انتشار بگذارید (مثلاً `0.2.0` برای انتشاری که با `v0.2.0` برچسب خورده). اگر تنظیم نشود، مجموعه `latest` را اجرا می‌کند، یعنی تازه‌ترین `main`. برای به‌روز کردن، `docker compose pull` و بعد `docker compose up -d --wait` را اجرا کنید.

### فعال کردن

این مجموعه استقرارکنندهٔ فعال‌سازی (سرویس `golive`) را هم دارد. وقتی روی یک دستیار ساخته‌شده **فعال کردن** را می‌زنید، استقرارکننده آن دستیار را به‌صورت مجموعه‌ای از کانتینرهای جداگانه روی همین رایانه راه می‌اندازد و Studio صفحهٔ گفتگوی آن را نشان می‌دهد، مثلاً `http://127.0.0.1:8100/chat`. هر دستیار فعال نخستین پورت آزاد از ۸۱۰۰ تا ۸۱۹۹ را می‌گیرد (`AGENTOGAMI_GOLIVE_PORTS`)، و فقط روی 127.0.0.1. دستیار فعال از کلیدهای مدل همین سرور استفاده می‌کند (از `.env`، یا کلیدهایی که در بخش اپراتور Studio گذاشته‌اید) و وقتی مجموعه را خاموش می‌کنید (`docker compose down`) به کارش ادامه می‌دهد. برای متوقف کردنش در Studio **توقف دستیار** را بزنید.

استقرارکننده به سوکت Docker دسترسی دارد، پس می‌تواند روی همین رایانه کانتینر راه بیندازد و متوقف کند. [میزبانی روی سرور خودتان](SELF-HOSTING.md#فعال-کردن-در-docker-compose) می‌گوید با این دسترسی چه می‌کند، چه چیزی را کجا نگه می‌دارد و چطور بدون آن اجرا کنید.

---

## گزینهٔ ۲: کلیدهای مستقیم Anthropic و OpenAI (پیش‌تنظیم پیش‌فرض `prod`)

در `.env` مقدار `AGENTOGAMI_ENV=prod` را نگه دارید و کلیدهای مستقیم ارائه‌دهندگان را اضافه کنید:

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up -d --wait
```

---

## گزینهٔ ۳: محیط امن جداشده برای اجرای کد

به‌طور پیش‌فرض [`docker-compose.yml`](../../../docker-compose.yml) سرویس `app` را با یک کاربر بدون امتیاز (`uid 10001`) اجرا می‌کند و `/var/run/docker.sock` را به آن **وصل نمی‌کند**.

وقتی می‌خواهید مغز کد Python نامطمئن را اجرا کند یا ابزارهای سفارشی تازه‌ساخته را داخل کانتینرهای هم‌سطح و جداشده بیازماید (`--network none`، `--read-only`، `--cap-drop ALL`، `--pull=never`)، فایل [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) را روی آن بگذارید:

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## گزینهٔ ۴: فضای توسعه و مجموعهٔ آزمون آفلاین

مجموعهٔ آزمون Agentogami هر ترافیک شبکه‌ای را که از رایانهٔ خودتان بیرون برود می‌بندد (`tests/conftest.py`) و از مدل‌های ساختگیِ از پیش نوشته‌شده استفاده می‌کند. پس می‌توانید **کاملاً آفلاین و بدون هیچ هزینهٔ API** توسعه بدهید و آزمون‌ها را اجرا کنید.

### پیش‌نیازها
- **Python 3.12 یا بالاتر**
- **Node.js 20 یا بالاتر / 22 یا بالاتر** (برای `ui/` در Studio)
- **PostgreSQL 16 با `pgvector`** (برای آزمون‌های وضعیت و RAG که `@pytest.mark.postgres` دارند)

### نصب و بررسی

```bash
# 1. Start a disposable local pgvector test database (optional if you already run Postgres 16 + pgvector)
docker run -d --name agentogami-pg-test \
  -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami \
  -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test \
  pgvector/pgvector:pg16

# 2. Create virtualenv and install exact pinned dependencies
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# 3. Verify architecture boundaries, single Alembic head, and generated wire schemas
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check
.venv/bin/python scripts/gen_agentspec_schema.py --check

# 4. Run offline tests (database name must end in `_test`)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests/conformance tests/contracts -q

# 5. Build Studio and run the design-system & WCAG contrast checks
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

### بررسی یک دستیار نمونه از خط فرمان

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## گام بعدی

- [نخستین دستیار شما](FIRST-AGENT.md): `agentogami new`، `dev` و `run`.
- [استفاده از دستیارتان](USE-YOUR-AGENT.md): صفحهٔ گفتگو، ابزارک، API و MCP.
- [ارائه‌دهندگان مدل](PROVIDERS.md): مدل‌های دیگر، و مدل‌های محلی با Ollama.
- [میزبانی روی سرور خودتان](SELF-HOSTING.md): تنظیمات تولید و دستگاه‌های تک‌کانتینری.
- [معماری](ARCHITECTURE.md): قاعده‌هایی که طراحی همیشه نگه می‌دارد.
