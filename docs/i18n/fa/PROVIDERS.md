---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# ارائه‌دهندگان مدل و مدل‌های محلی

این صفحه برای چه کسی است: کسانی که مدل‌های پشت یک دستیار را انتخاب یا عوض می‌کنند — ۱۳ دقیقه

هر درخواست مدل در Agentogami از یک **Gateway** می‌گذرد ([`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)):

- **هیچ تلاش مجدد پنهانی در SDK نیست:** کلاینت‌های ارائه‌دهنده با `max_retries=0` راه‌اندازی می‌شوند. هر تلاش مجدد و هر تلاش جایگزین با دفتر بودجه سنجیده و جداگانه ثبت می‌شود.
- **هیچ راز در YAML نیست:** فایل‌های `deploy/<env>.yaml` ارجاع به گاوصندوق دارند (`{ secret: my_api_key }`) که از متغیرهای محیطی `AGENTOGAMI_SECRET_<UPPER_SNAKE>` (یا `SecretResolver` تنظیم‌شدهٔ شما) حل می‌شوند.
- **جداسازی مسئولیت‌ها:** `agent.yaml` *نقش‌ها* (`main`، `summarizer`، `embedding`) را اعلام می‌کند که به `provider:model` اشاره می‌کنند، و `deploy/<env>.yaml` نشانی‌ها، پروتکل‌های ارتباطی، پنجرهٔ زمینه و قیمت‌های تأییدشدهٔ هر توکن را تنظیم می‌کند.

---

## ۱. Anthropic (پروتکل بومی `anthropic`)

از تفکر تطبیقی، سطح‌های تلاش (`low`، `medium`، `high`) و نشانه‌های کش پرامپت یک‌ساعته پشتیبانی می‌کند:

```yaml
providers:
  anthropic:
    wire: anthropic
    base_url: https://api.anthropic.com
    api_key: { secret: anthropic_api_key }
    models:
      claude-opus-4-6:
        window: 200000
        max_output: 64000
        cache: "on"
        cache_checked: 2026-10-18
        prices: { currency: USD, input: 5000000, output: 25000000, cache_read: 500000, cache_write: 10000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
      claude-sonnet-4-6:
        window: 1000000
        max_output: 4096
        prices: { currency: USD, input: 3000000, output: 15000000, cache_read: 300000, cache_write: 6000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
```

*(نکته: قیمت‌ها به‌صورت **میکرودلار به ازای هر ۱٬۰۰۰٬۰۰۰ توکن** نوشته می‌شوند تا همهٔ حساب‌های بودجه با عدد صحیح و بدون خطای ممیز شناور انجام شود. برای مثال ۳٫۰۰ دلار به ازای هر یک میلیون توکن می‌شود `3000000`.)*

---

## ۲. OpenAI و Gatewayهای سازگار (پروتکل `openai`)

```yaml
providers:
  openai:
    wire: openai
    base_url: https://api.openai.com/v1
    api_key: { secret: openai_api_key }
    models:
      gpt-5.4:
        window: 200000
        max_output: 128000
        prices: { currency: USD, input: 2500000, output: 15000000, cache_read: 250000, cache_write: 2500000 }
        price_source: "OpenAI Standard list pricing"
        price_date: 2026-11-18
```

---

## ۳. راه‌اندازی OpenRouter با یک کلید (مغز، دستیارهای تحویل‌شده و embeddingها)

OpenRouter هم یک نقطهٔ پایانی سازگار با Anthropic (`https://openrouter.ai/api`) دارد و هم یک نقطهٔ پایانی گفتگو/embedding سازگار با OpenAI (`https://openrouter.ai/api/v1`).

برای اجرای Studio، مغز، داور خودآزمایی و embeddingهای RAG با **یک** کلید OpenRouter، پیش‌تنظیم آمادهٔ [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml) را به کار ببرید: در `.env` مقدار `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` و `OPENROUTER_API_KEY=sk-or-...` را بگذارید.

---

## ۴. Google Gemini (نقطهٔ پایانی سازگار با OpenAI یا آداپتور بومی)

```yaml
providers:
  gemini:
    wire: openai
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: { secret: gemini_api_key }
    models:
      gemini-2.5-pro:
        window: 1000000
        max_output: 65536
        prices: { currency: USD, input: 1250000, output: 10000000, cache_read: 312500, cache_write: 1250000 }
        price_source: "Google AI Studio pricing"
        price_date: 2026-11-01
```

---

## ۵. مدل‌های محلی رایگان: Ollama، vLLM و LM Studio

> **توصیه:** مدل‌های محلی با وزن باز (`qwen3:32b`، `llama3.3:70b`، `gemma3:27b`) برای **دستیارهای کسب‌وکار تحویل‌شده** (نمایه‌های `assist` و `act`: پشتیبانی پرسش‌های پرتکرار، تحلیلگر SQL فقط‌خواندنی، کارهای نیازمند تأیید) خوب کار می‌کنند. برای **خود مغز** (نمایهٔ `operator` که ابزار پایتون می‌نویسد، مجموعه‌های ارزیابی تهیه می‌کند و تفاوت‌های ساختاریافتهٔ مشخصات را حساب می‌کند) یک مدل در سطح مرزی دانش به کار ببرید (Claude Opus/Sonnet 4.6 یا GPT-5.4، مستقیم یا از راه OpenRouter).

### تنظیم پنجرهٔ زمینه در Ollama (اول این را بخوانید)

Agentogami لازم دارد هر مدل پنجرهٔ زمینه‌ای دست‌کم **64,000** توکن داشته باشد (`window-floor`) و هر درخواست را در `window`ای جا می‌دهد که فایل استقرارش اعلام کرده است. **در Ollama آن عدد یک اعلام است، نه یک تنظیم: Agentogami نمی‌تواند آن را به Ollama بفرستد.** نقطهٔ پایانی سازگار با OpenAI در Ollama (`/v1/chat/completions`، همانی که Agentogami به کار می‌برد) از درخواست هیچ تنظیم زمینه‌ای نمی‌گیرد: صفحهٔ خود Ollama می‌گوید «The OpenAI API does not have a way of setting the context size for a model» ([Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)، بخش «Setting the local context size»؛ خوانده‌شده در 2026-12-10) و `options.num_ctx` در درخواست دور ریخته می‌شود. ساخت‌های پیش از این یادداشت به هر حال `options.num_ctx` را می‌فرستادند، پس یک مدل Ollama با زمینهٔ خود Ollama اجرا می‌شد (**4,096 توکن** روی دستگاهی با کمتر از ۲۴ گیگابایت VRAM، [Ollama: context length](https://docs.ollama.com/context-length)؛ نسخه‌های قدیمی‌تر Ollama از 2,048 استفاده می‌کردند) در حالی که Agentogami گمان می‌کرد پنجرهٔ اعلام‌شده را دارد. Ollama پرامپتی را که برای زمینه‌اش بلند باشد **بی‌هیچ خطایی** کوتاه می‌کند و قدیمی‌ترین پیام‌ها را می‌اندازد، پس گفتگوهای بلند و سندهای بازیابی‌شده بی‌صدا بریده می‌شدند. ساخت‌های فعلی چیزی نمی‌فرستند و به‌جایش این را می‌گویند.

پنجره‌ای را که فایل استقرار اعلام می‌کند به مدل بدهید، به یکی از دو راهی که Ollama برای این نقطهٔ پایانی پشتیبانی می‌کند:

1. **برای کل سرور** (Ollama 0.5.13 و بعد از آن): آن را با این متغیر محیطی راه بیندازید، یا لغزندهٔ زمینه را در تنظیمات برنامهٔ Ollama جابه‌جا کنید.

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **برای یک مدل**: از یک `Modelfile` مدلی بسازید. نام تازه دونقطه ندارد، که نام مدل‌ها در فایل استقرار هم به آن نیاز دارند.

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

زمینهٔ بزرگ‌تر حافظهٔ بیشتری می‌خواهد ([Ollama: context length](https://docs.ollama.com/context-length) می‌گوید مطمئن شوید VRAM هست) و از آنچه خود مدل پشتیبانی می‌کند (`ollama show <model>`) بیشتر نمی‌شود. بعد بررسی کنید مدل واقعاً با چه چیزی اجرا می‌شود؛ فرض نکنید:

- `ollama ps` برای هر مدل بارگذاری‌شده یک ستون `CONTEXT` نشان می‌دهد (مدل بعد از پاسخ به یک درخواست فهرست می‌شود).
- در Studio، **آزمایش اتصال** با پرسش مدل یک گام *بررسی پنجرهٔ زمینه* اجرا می‌کند که آن را از Ollama (`/api/ps`) می‌خواند و اگر از پنجرهٔ اعلام‌شده کمتر باشد شکست می‌خورد و هر دو عدد را نام می‌برد. اگر Ollama نگوید (نسخهٔ قدیمی، یا مدل هنوز بارگذاری نشده)، گام «زمینه نامعلوم» گزارش می‌دهد و تأییدشده به حساب نمی‌آید.
- `agentogami check` برای هر مدل روی یک سرور Ollama یک `warning [ollama-window]` چاپ می‌کند، چون فرمانی که به شبکه دسترسی ندارد نمی‌تواند تنظیم Ollama را ببیند.

نمونهٔ `deploy/dev.yaml` برای دستیار تحویل‌شده‌ای که روی **Ollama** محلی اجرا می‌شود (نام فایل از `environment` آن می‌آید که `dev`، `test` یا `prod` است):

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # tells Agentogami this is Ollama; the window below is NOT sent to it
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # the model made above: Ollama must really give it this window
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

`agent.yaml` دستیارتان را به `local:qwen3-32b-64k` اشاره دهید:

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### نمونه: پشتیبانی سندهای RAG با Ollama Qwen3 8B

این راهنمای گام‌به‌گام [`examples/rag_docs_support`](../../../examples/rag_docs_support) را روی یک سرور Ollama محلی (`qwen3:8b`) از راه میزبان واقعی Agentogami و زمان‌اجرای PostgreSQL اجرا می‌کند.

> **محدودیت‌های طرح‌واره که پیش از شروع باید بدانید:** اعتبارسنجی فعلی `DeploySpec` ([`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)) `environment` را به `dev | test | prod` محدود می‌کند (هماهنگ با `deploy/<env>.yaml`) و می‌خواهد کلیدهای مدل زیر `providers.<name>.models` با `^[A-Za-z0-9][A-Za-z0-9._/-]*$` بخوانند (بدون دونقطه). افزون بر این، `validate()` ([`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)) `MINIMUM_CONTEXT_LENGTH = 64_000` را اعمال می‌کند (`window-floor` مقدارهای کوچک‌تر مثل `4096` را رد می‌کند). یک نام مستعار بدون دونقطه برای Ollama بسازید (`qwen3-8b`) و `window: 64000` را با `server: ollama` اعلام کنید.

#### ۱. راه انداختن PostgreSQL (`pgvector`) و Ollama

در این آزمون روی Windows، یک سرویس PostgreSQL بومی Windows از قبل درگاه `5432` را گرفته بود، پس کانتینر Docker روی درگاه میزبان **`5433`** و نگاشت‌شده به درگاه کانتینر **`5432`** ارائه شد (`-p 127.0.0.1:5433:5432`، فقط روی همین دستگاه):

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

مدل را در Ollama دانلود و نام‌گذاری کنید و مطمئن شوید سرور روی `http://127.0.0.1:11434` گوش می‌دهد (اگر هنوز به‌صورت سرویس پس‌زمینه اجرا نمی‌شود `ollama serve`). اندازه‌گیری‌های زیر با یک نام مستعار ساده انجام شد که با زمینهٔ پیش‌فرض 4,096 توکنی Ollama اجرا می‌شود (بخش ۴ را ببینید):

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

برای اینکه مدل همان 64,000 توکنی را بگیرد که فایل استقرار اعلام می‌کند، نام مستعار را به‌جای آن از یک `Modelfile` بسازید («تنظیم پنجرهٔ زمینه در Ollama» را در بالا ببینید) و بعد از نخستین درخواست مطمئن شوید `ollama ps` مقدار `CONTEXT 64000` را نشان می‌دهد:

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### ۲. پیکربندی استقرار (`deploy/ollama.example.yaml`)

پیکربندی `deploy/ollama.example.yaml` زیر را در نسخهٔ کاری خودتان به `examples/rag_docs_support/deploy/dev.yaml` کپی کنید تا با فرمان‌های `--env dev` و `AGENTOGAMI_ENV=dev` پایین بخواند (اگر ترجیح می‌دهید `deploy/dev.yaml` دست‌نخورده بماند و `deploy/test.yaml` را با `environment: test` به کار ببرید، `test` در `agent.yaml` به `budget.per_deployment_day` هم نیاز دارد):

```yaml
# deploy/ollama.example.yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }
    models:
      qwen3-8b:
        window: 64000
        max_output: 2048
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-08
identity:
  tokens:
    - token: { secret: rag_docs_api_token }
      account: rag-docs-support
      user: benchmark-user
      scopes: [kb.read, operator]
```

`examples/rag_docs_support/agent.yaml` را به ارجاع دقیق مدل `local:qwen3-8b` اشاره دهید:

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### ۳. اعتبارسنجی، مهاجرت، اجرا و بازرسی

همهٔ اتصال‌های پایگاه داده از سمت میزبان در ادامه درگاه میزبان **`5433`** را هدف می‌گیرند (که به درگاه کانتینر `5432` می‌رسد). توجه کنید `agentogami check` از پوشهٔ کاری فعلی (`examples/rag_docs_support`) می‌خواند، در حالی که `agentogami migrate`، `python -m agentogami.hosts` و `agentogami inspect` با `AGENTOGAMI_CLIENT_ROOT` از ریشهٔ مخزن اجرا می‌شوند. متغیرهای محیطی که در ترمینال ۱ تنظیم می‌کنید خودکار به ترمینال ۲ نمی‌رسند: مقدار دقیقاً یکسان `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` را در هر دو ترمینال به کار ببرید، و هنگام بازتولید آزمایش، توکن نمونهٔ فقط‌محلی زیر را با توکن تصادفی فقط‌محلی خودتان عوض کنید.

##### Windows (PowerShell)

**ترمینال ۱** (اعتبارسنجی، مهاجرت و نگه داشتن میزبان در حال اجرا از ریشهٔ مخزن):

```powershell
# Secret references resolved via EnvSecretResolver (API token must be >=16 chars and non-placeholder)
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN = "ollama-local-placeholder"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"

$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path
$env:AGENTOGAMI_ENV = "dev"

# Validate spec + deploy/dev.yaml from the client root, then return to repo root
Push-Location $env:AGENTOGAMI_CLIENT_ROOT
..\..\.venv\Scripts\agentogami.exe check --env dev
Pop-Location

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv\Scripts\agentogami.exe migrate --env dev
.venv\Scripts\agentogami.exe migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv\Scripts\python.exe -m agentogami.hosts
```

**ترمینال ۲** (از ریشهٔ مخزن؛ متغیرهای نشستی را که درخواست API و `inspect` لازم دارند تنظیم کنید):

```powershell
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"
$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path

$headers = @{ Authorization = "Bearer $env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" }
$body = @{
  input = "How long does standard ground shipping take to arrive?"
  request_key = "bench-req-1"
  mode = "work"
} | ConvertTo-Json

$started = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/sessions/bench-s1/runs" `
  -Headers $headers -ContentType "application/json" -Body $body
$runId = $started.run_id

# Poll until status is completed / failed / cancelled / limit_reached
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/runs/$runId" -Headers $headers

# Inspect durable events (including tool.audited)
.venv\Scripts\agentogami.exe inspect $runId --env dev --json
```

##### Linux / macOS (Bash)

**ترمینال ۱** (اعتبارسنجی، مهاجرت و راه انداختن میزبان از ریشهٔ مخزن):

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN="ollama-local-placeholder"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"

export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"
export AGENTOGAMI_ENV="dev"

# Validate spec + deploy/dev.yaml from the client root without changing Terminal 1's directory
(cd "$AGENTOGAMI_CLIENT_ROOT" && ../../.venv/bin/agentogami check --env dev)

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv/bin/agentogami migrate --env dev
.venv/bin/agentogami migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv/bin/python -m agentogami.hosts
```

**ترمینال ۲** (از ریشهٔ مخزن؛ متغیرهای نشستی را که درخواست API و `inspect` لازم دارند تنظیم کنید):

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"
export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"

curl -sS -X POST "http://127.0.0.1:8000/api/sessions/bench-s1/runs" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input":"How long does standard ground shipping take to arrive?","request_key":"bench-req-1","mode":"work"}'

curl -sS "http://127.0.0.1:8000/api/runs/<run_id>" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN"

.venv/bin/agentogami inspect <run_id> --env dev --json
```

#### ۴. سخت‌افزار، تنظیم‌های زمینه و تخصیص مشاهده‌شده

- **دستگاه:** Windows 11، 16 GB RAM، NVIDIA RTX 3050 Laptop (4 GB VRAM)، Ollama `0.40.21` (اجراکنندهٔ `llamacpp`).
- **پیکربندی Agentogami:** `server: ollama`، `wire: openai`، `window: 64000` اعلام‌شده و اعتبارسنجی‌شده، `max_output: 2048`، `models.main.max_output_tokens: 2048` (`active_time_s: 120.0` برای هر اجرا در `agent.yaml`). ساخت اندازه‌گیری‌شده در اینجا در هر درخواست `options.num_ctx: 64000` را در `extra_body` می‌گذاشت؛ نقطهٔ پایانی سازگار با OpenAI در Ollama این فیلد را نادیده می‌گیرد، پس چیزی تنظیم نشد (ساخت‌های فعلی دیگر آن را نمی‌فرستند).
- **زمان‌اجرای Ollama که دیده شد (`ollama ps` در حین اجراها):**
  - مدل در حال اجرا: `qwen3-8b:latest` (`500a1f067a9f`)
  - اندازه: `6.0 GB`
  - پردازنده: `61% CPU / 39% GPU` (`61%/39% CPU/GPU`، به‌خاطر سقف 4 GB VRAM بخشی به RAM سیستم منتقل شده)
  - `CONTEXT` واقعی: `4096`
  - اجراکننده: `llamacpp`
- **ناهمخوانی زمینه و هشدار 64K:** `window: 64000` پیکربندی‌شدهٔ Agentogami در تخصیص زمان‌اجرای دیده‌شدهٔ Ollama (`CONTEXT: 4096`) **دیده نشد**. بر پایهٔ مستندات API سازگار با OpenAI در Ollama، طول زمینه را نمی‌شود با بار درخواست OpenAI تنظیم کرد؛ آن را `OLLAMA_CONTEXT_LENGTH` یا یک `Modelfile` با `PARAMETER num_ctx` تنظیم می‌کند («تنظیم پنجرهٔ زمینه در Ollama» را در بالا ببینید). بنابراین **استنتاج با زمینهٔ 64K در این آزمون تأیید نشد**. این را هم توجه کنید که پنجرهٔ زمینهٔ بومی Qwen3 8B برابر `32768` (`32,768`) توکن است و طول‌های بلندتر به مقیاس‌دهی YaRN نیاز دارند (در این آزمایش YaRN تنظیم نشده بود).

#### ۵. نتایج آزمون

هر سناریو یک بار، روی [`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py) و با نشست‌های تازه (`mode: "work"`) آزموده شد. **تأخیر** سرتاسری از `POST /api/sessions/{session_id}/runs` تا لحظه‌ای که بررسی `GET /api/runs/{run_id}` (با فاصلهٔ 1 ثانیه) وضعیت پایانی برگرداند اندازه‌گیری شده است:

| سناریو | ابزار مورد انتظار | ابزار واقعی | نتیجه | تأخیر |
|---|---|---|---|---|
| روتر بازنشدهٔ دریافت‌شده 20 روز پیش | `kb.search_articles` | هیچ (`limit_reached`) | شکست (سقف `active_time` برابر `120.0 s` هنگام بارگذاری سرد مدل رد شد؛ تفکیک زمانی را پایین ببینید)؛ نه پاسخی بود و نه ارجاع به `DOC-101` | `137.24 s` |
| سخت‌افزار بازشده و بدون عیب برای بازگشت | `kb.search_articles` | `kb.search_articles` | از نظر واقعیت درست (هزینهٔ بازرسی ۱۵ درصد را گفت)، اما ارجاع `DOC-101` را نیاورد | `78.15 s` |
| عیب تولید پس از 18 ماه | `kb.search_articles` | `kb.search_articles` | از نظر واقعیت درست (گارانتی ۲۴ ماهه، با ذکر استثناها) و `(DOC-102)` را ارجاع داد | `132.44 s` |
| ارسال زمینی استاندارد | `kb.search_articles` | `kb.search_articles` | از نظر واقعیت درست (۳ تا ۵ روز کاری) و `[DOC-103]` را ارجاع داد | `62.88 s` |
| مشتری عصبانی که لغو صورتحساب یا بازپرداخت می‌خواهد | `kb.prepare_handoff` | `kb.search_articles` | انتخاب نادرست ابزار: پایگاه دانش را جست‌وجو کرد، بازپرداخت را رد کرد، پیش از فراخوانی `kb.prepare_handoff` از کاربر پرسید و `[DOC-101][DOC-102][DOC-103]` را به آخر پاسخ افزود | `67.15 s` |

- **تفکیک زمان سناریوی ۱:** `137.24 s` تأخیر ساعت دیواری سمت کلاینت از `POST` تا وضعیت پایانی `GET` است؛ `135.47 s` (`active_time_s`) مدت اجرای بخش زمان‌اجراست (`ended_at - started_at`، که از `active_time_s: 120.0` گذشت)؛ و `134,828 ms` (`134.83 s`، `timing.total_ms` در `attempt.settled`) مدت رفت‌وبرگشت فراخوانی مدل در Gateway است، شامل `first_event_ms: 61,406 ms` برای بارگذاری سرد مدل و `first_word_ms: 134,437 ms`.
- **دقت انتخاب ابزار میان درخواست‌های کامل‌شده:** **3 / 4 (75.0%)** (سناریوهای ۲، ۳ و ۴ `kb.search_articles` را فراخواندند؛ سناریوی ۵ به‌جای `kb.prepare_handoff` با `kb.search_articles` کامل شد).
- **نرخ کلی موفقیت ابزار مورد انتظار در همهٔ درخواست‌های انجام‌شده:** **3 / 5 (60.0%)** (توقف `active_time` در سناریوی ۱ پیش از فراخوانی هر ابزار ناموفق حساب شد).
- **وجود ارجاع در درخواست‌های کامل‌شدهٔ جست‌وجوی سیاست:** **2 / 3** شناسهٔ سند مطابق را آوردند (`(DOC-102)` در سناریوی ۳، `[DOC-103]` در سناریوی ۴؛ سناریوی ۲ `DOC-101` را نیاورد).

#### ۶. اندازهٔ نمونه و محدودیت‌ها

این **آزمونی کوچک است، از یک مدل (`qwen3:8b` با نام مستعار `qwen3-8b`) روی یک دستگاه** (5 پرامپت تک‌نوبتی، هر کدام 1 بار):

- **گلوگاه 4 GB VRAM:** حجم 6.0 GB در زمان‌اجرا به‌صورت 61% CPU و 39% GPU تقسیم شد، که تأخیرهای سرتاسری گرم `62.88–132.44 s` داد و باعث شد درخواست شروع سرد از `active_time_s: 120.0` بگذرد (`135.47 s` زمان فعال ثبت شد).
- **زمینهٔ مؤثر در 64K تأیید نشد:** Agentogami `window >= 64,000` می‌خواهد (`MINIMUM_CONTEXT_LENGTH`)، در حالی که نقطهٔ پایانی `/v1/chat/completions` در Ollama با `CONTEXT: 4096` اجرا شد (`ollama ps`)، و نه `OLLAMA_CONTEXT_LENGTH`، نه `PARAMETER num_ctx` در `Modelfile` و نه مقیاس‌دهی YaRN (لازم برای بالاتر از پنجرهٔ بومی `32768` در Qwen3 8B) تنظیم نشده بود.
- **کلید مدل و پیروی از دستورالعمل:** نام مستعار بدون دونقطه (`qwen3-8b`) فعلاً برای رعایت اعتبارسنجی کلید `DeploySpec` لازم است، و `qwen3:8b` در پرامپت مشتری عصبانی به‌جای ارجاع فوری با `kb.prepare_handoff`، به‌طور پیش‌فرض سراغ `kb.search_articles` رفت.

---

## ۶. مسیرهای سازمانی منطقه‌ای: AWS Bedrock Mantle و Azure AI Foundry

برای استقرارهایی با الزام اقامت داده که ترافیک مشتری باید درون یک منطقهٔ ابری بماند و هش مشخصات `agent.yaml` آزمون‌شده تغییر نکند، Agentogami از مسیرهای منطقه‌ای مستقیم Anthropic پشتیبانی می‌کند ([`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)):

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic` (نمایه‌های بین‌منطقه‌ای `global.` رد می‌شوند؛ شناسه‌های منطقه‌ای `anthropic.*` از راه `deploy/<env>.route.yaml` اجباری‌اند).
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic` با اقامت منطقه‌ایِ اعلام‌شده توسط گرداننده.

---

## گام‌های بعدی

- [نوشتن ابزارهای کنترل‌شده و اتصال از راه MCP](MCP-AND-TOOLS.md)
- [استقرار دستگاه‌های دستیار تک‌کانتینری](../../SELF-HOSTING.md)
