---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# مزوّدو النماذج والنماذج المحلية

لمن هذا الدليل: من يختار النماذج التي يعمل بها وكيل أو يغيّرها · 13 دقيقة

يمر كل طلب إلى نموذج في Agentogami عبر **Gateway** واحدة ([`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)):

- **لا محاولات خفية في حزم SDK:** يُهيَّأ عملاء المزوّدين بـ `max_retries=0`. وتُقبل كل محاولة إعادة وكل محاولة احتياطية مقابل دفتر الميزانية وتُسجَّل على حدة.
- **لا أسرار في YAML:** تحمل ملفات `deploy/<env>.yaml` مراجع إلى الخزنة (`{ secret: my_api_key }`)، تُحلّ من متغيرات البيئة `AGENTOGAMI_SECRET_<UPPER_SNAKE>` (أو من `SecretResolver` الذي تضبطه).
- **فصل المسؤوليات:** يعلن `agent.yaml` *الأدوار* (`main` و`summarizer` و`embedding`) مشيرةً إلى `provider:model`، بينما يضبط `deploy/<env>.yaml` نقاط النهاية وبروتوكولات الاتصال (wire) ونوافذ السياق وأسعار الرموز (tokens) المتحقَّق منها.

---

## 1. Anthropic (صيغة `anthropic` الأصلية)

تدعم التفكير التكيّفي ومستويات الجهد (`low` و`medium` و`high`) وعلامات التخزين المؤقت للموجّه (prompt cache) لمدة ساعة:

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

*(ملاحظة: تُكتب الأسعار بـ **ميكرو دولار لكل 1,000,000 رمز** ليستخدم كل حساب في الميزانية أعدادًا صحيحة دقيقة بلا انجراف في الفاصلة العائمة، فمثلًا 3.00 دولارات لكل مليون رمز = `3000000`.)*

---

## 2. OpenAI والبوابات المتوافقة (صيغة `openai`)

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

## 3. إعداد OpenRouter بمفتاح واحد (Brain والوكلاء المُسلَّمون والتضمينات)

يعرض OpenRouter نقطة نهاية متوافقة مع Anthropic (`https://openrouter.ai/api`) ونقطة نهاية متوافقة مع OpenAI للمحادثة والتضمينات (`https://openrouter.ai/api/v1`).

لتشغيل Studio وBrain ومقيِّم الاختبار الذاتي وتضمينات RAG بمفتاح OpenRouter **واحد**، استخدم الإعداد المسبق المرفق [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml) بضبط `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` و`OPENROUTER_API_KEY=sk-or-...` في `.env`.

---

## 4. Google Gemini (نقطة نهاية متوافقة مع OpenAI أو محوّل أصلي)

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

## 5. نماذج محلية مجانية: Ollama وvLLM وLM Studio

> **توصية:** تعمل النماذج المحلية مفتوحة الأوزان (`qwen3:32b` و`llama3.3:70b` و`gemma3:27b`) جيدًا مع **الوكلاء المُسلَّمين للأعمال** (ملفَّا التعريف `assist` و`act`: دعم الأسئلة الشائعة، ومحللو SQL للقراءة فقط، وإجراءات تحتاج إلى موافقة). أما **Brain** نفسه (ملف التعريف `operator`، الذي يكتب أدوات Python ويؤلّف مجموعات التقييم ويحسب فروق المواصفات المنظَّمة) فاستخدم له نموذجًا رائدًا (Claude Opus/Sonnet 4.6 أو GPT-5.4 مباشرة أو عبر OpenRouter).

### ضبط نافذة السياق في Ollama (اقرأ هذا أولًا)

تحتاج Agentogami إلى أن تكون نافذة السياق لكل نموذج **64,000** رمز على الأقل (`window-floor`)، وتلائم كل طلب مع `window` الذي يعلنه ملف النشر. **في Ollama هذا الرقم إعلان وليس إعدادًا: لا تستطيع Agentogami إرساله إلى Ollama.** نقطة النهاية المتوافقة مع OpenAI في Ollama (`/v1/chat/completions`، وهي التي تستخدمها Agentogami) لا تأخذ أي إعداد للسياق من الطلب: تقول صفحتها نفسها "The OpenAI API does not have a way of setting the context size for a model" ([Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)، "Setting the local context size"؛ قُرئت في 2026-12-10)، ويُهمَل `options.num_ctx` في الطلب. أما الإصدارات السابقة لهذه الملاحظة فكانت ترسل `options.num_ctx` رغم ذلك، فكان نموذج Ollama يعمل بسياق Ollama نفسه (**4,096 رمزًا** على جهاز ذاكرة VRAM فيه أقل من 24 GiB، [Ollama: context length](https://docs.ollama.com/context-length)؛ وكانت إصدارات Ollama الأقدم تستخدم 2,048) بينما تظن Agentogami أن له النافذة المعلنة. ثم يقصّر Ollama الموجّه الأطول من سياقه **دون خطأ**، فيحذف أقدم الرسائل، وهكذا كانت المحادثات الطويلة والمستندات المسترجعة تُقطع بصمت. لا ترسل الإصدارات الحالية شيئًا، وتقول ذلك صراحة بدل أن تدّعي عكسه.

أعطِ النموذج النافذة التي يعلنها ملف النشر، بإحدى الطريقتين اللتين يدعمهما Ollama لنقطة النهاية هذه:

1. **للخادم كله** (Ollama 0.5.13 وما بعده): شغّله مع متغير البيئة، أو حرّك مؤشر السياق في إعدادات تطبيق Ollama.

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **لنموذج واحد**: اصنع نموذجًا من `Modelfile`. الاسم الجديد بلا نقطتين رأسيتين، وهذا ما تحتاجه أسماء النماذج في ملف النشر على أي حال.

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

يحتاج السياق الأكبر إلى ذاكرة أكثر ([Ollama: context length](https://docs.ollama.com/context-length) تطلب التأكد من توفر VRAM)، ولا يمكن أن يتجاوز ما يدعمه النموذج نفسه (`ollama show <model>`). ثم تحقق مما يعمل به النموذج فعلًا؛ ولا تفترضه:

- يعرض `ollama ps` عمودًا اسمه `CONTEXT` لكل نموذج محمَّل (يُدرج النموذج بعد أن يجيب عن طلب).
- في Studio، يشغّل **اختبار الاتصال** (Test connection) مع سؤال النموذج خطوة *Check the context window* تقرأ النافذة من Ollama (`/api/ps`) وتفشل، مع ذكر الرقمين، عندما تكون أقل من النافذة المعلنة. وإذا لم يقل Ollama (إصدار قديم، أو لم يُحمَّل النموذج بعد) تبلّغ الخطوة بأن "context unknown" ولا تُحسب متحقَّقًا منها.
- يطبع `agentogami check` تحذير `warning [ollama-window]` لكل نموذج على خادم Ollama، لأن أمرًا بلا وصول إلى الشبكة لا يستطيع رؤية إعداد Ollama.

مثال على `deploy/dev.yaml` لوكيل مُسلَّم يعمل على **Ollama** محلي (يُسمّى الملف باسم `environment` الخاص به، وهو `dev` أو `test` أو `prod`):

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # يخبر Agentogami أن هذا Ollama؛ النافذة أدناه لا تُرسل إليه
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # اضبط AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # النموذج الذي صُنع أعلاه: يجب أن يعطيه Ollama هذه النافذة فعلًا
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

وجّه `agent.yaml` الخاص بوكيلك إلى `local:qwen3-32b-64k`:

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### مثال: دعم المستندات بـ RAG مع Ollama وQwen3 8B

يشغّل هذا الشرح [`examples/rag_docs_support`](../../../examples/rag_docs_support) على خادم Ollama محلي (`qwen3:8b`) عبر مضيف Agentogami الحقيقي ووقت تشغيل PostgreSQL.

> **قيود المخطط التي ينبغي معرفتها قبل البدء:** يقصر التحقق الحالي من `DeploySpec` ([`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)) قيمة `environment` على `dev | test | prod` (تطابق `deploy/<env>.yaml`) ويشترط أن تطابق مفاتيح النماذج تحت `providers.<name>.models` النمط `^[A-Za-z0-9][A-Za-z0-9._/-]*$` (بلا نقطتين رأسيتين). وإضافةً إلى ذلك تفرض `validate()` ([`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)) القيمة `MINIMUM_CONTEXT_LENGTH = 64_000` (يرفض `window-floor` القيم الأصغر مثل `4096`). أنشئ اسمًا مستعارًا لـ Ollama بلا نقطتين رأسيتين (`qwen3-8b`) وأعلن `window: 64000` مع `server: ollama`.

#### 1. شغّل PostgreSQL (`pgvector`) وOllama

في هذا القياس على Windows كانت خدمة PostgreSQL الأصلية في Windows تشغل المنفذ `5432` أصلًا، فعُرضت حاوية Docker على منفذ المضيف **`5433`** مربوطًا بمنفذ الحاوية **`5432`** (`-p 127.0.0.1:5433:5432`، مقيّدًا بهذا الجهاز فقط):

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

نزّل النموذج وسمِّه باسم مستعار في Ollama، وتحقق من أن الخادم يستمع على `http://127.0.0.1:11434` (`ollama serve` إن لم يكن يعمل خدمةً في الخلفية). أُخذت القياسات أدناه باسم مستعار عادي يعمل بسياق Ollama الافتراضي البالغ 4,096 رمز (انظر القسم 4):

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

ولإعطاء النموذج الـ 64,000 رمز التي يعلنها ملف النشر، اصنع الاسم المستعار من `Modelfile` بدلًا من ذلك (انظر "ضبط نافذة السياق في Ollama" أعلاه)، وتأكد أن `ollama ps` يعرض `CONTEXT 64000` بعد أول طلب:

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. إعداد النشر (`deploy/ollama.example.yaml`)

انسخ إعداد `deploy/ollama.example.yaml` أدناه إلى `examples/rag_docs_support/deploy/dev.yaml` في نسختك العاملة ليطابق الأمرين `--env dev` و`AGENTOGAMI_ENV=dev` أدناه (وإن فضّلت `deploy/test.yaml` مع `environment: test` حتى لا تمس `deploy/dev.yaml`، فإن `test` يتطلب أيضًا `budget.per_deployment_day` في `agent.yaml`):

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

وجّه `examples/rag_docs_support/agent.yaml` إلى مرجع النموذج بالضبط `local:qwen3-8b`:

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. التحقق والترحيل والتشغيل والفحص

كل اتصالات قاعدة البيانات من جهة المضيف أدناه تستهدف المنفذ **`5433`** في Windows/المضيف (يُحوَّل إلى منفذ الحاوية `5432`). لاحظ أن `agentogami check` يقرأ من مجلد العمل الحالي (`examples/rag_docs_support`)، بينما يمكن تشغيل `agentogami migrate` و`python -m agentogami.hosts` و`agentogami inspect` من جذر المستودع باستخدام `AGENTOGAMI_CLIENT_ROOT`. لا تنتقل متغيرات البيئة المضبوطة في الطرفية 1 تلقائيًا إلى الطرفية 2: استخدم قيمة `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` نفسها تمامًا في الطرفيتين، واستبدل الرمز المحلي المستخدم مثالًا أدناه برمز عشوائي محلي خاص بك عند إعادة التجربة.

##### Windows (PowerShell)

**الطرفية 1** (تحقق وانقل وأبقِ المضيف يعمل من جذر المستودع):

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

**الطرفية 2** (من جذر المستودع؛ اضبط متغيرات الجلسة اللازمة لطلب API ولـ `inspect`):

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

**الطرفية 1** (تحقق وانقل وشغّل المضيف من جذر المستودع):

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

**الطرفية 2** (من جذر المستودع؛ اضبط متغيرات الجلسة اللازمة لطلب API ولـ `inspect`):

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

#### 4. العتاد وإعدادات السياق والتخصيص الملاحَظ

- **الجهاز:** Windows 11 وذاكرة 16 GB وNVIDIA RTX 3050 Laptop (ذاكرة VRAM بحجم 4 GB) وOllama `0.40.21` (مشغّل `llamacpp`).
- **إعداد Agentogami:** `server: ollama` و`wire: openai` و`window: 64000` المعلنة والمتحقَّق منها و`max_output: 2048` و`models.main.max_output_tokens: 2048` (مع `active_time_s: 120.0` لكل تشغيل في `agent.yaml`). أرفق الإصدار الذي قِيس هنا `options.num_ctx: 64000` في `extra_body` مع كل طلب؛ ونقطة النهاية المتوافقة مع OpenAI في Ollama تتجاهل هذا الحقل، فلم يضبط شيئًا (لم تعد الإصدارات الحالية ترسله).
- **ما لوحظ في وقت تشغيل Ollama (`ollama ps` أثناء التشغيلات):**
  - النموذج في التشغيل: `qwen3-8b:latest` (`500a1f067a9f`)
  - الحجم: `6.0 GB`
  - المعالج: `61% CPU / 39% GPU` (`61%/39% CPU/GPU`، محمَّل جزئيًا في ذاكرة النظام بسبب سقف VRAM البالغ 4 GB)
  - قيمة `CONTEXT` الفعلية: `4096`
  - المشغّل: `llamacpp`
- **تباين السياق وإخلاء مسؤولية 64K:** لم تنعكس قيمة `window: 64000` المضبوطة في Agentogami على التخصيص الذي لوحظ في وقت تشغيل Ollama (`CONTEXT: 4096`). وبحسب وثائق واجهة Ollama المتوافقة مع OpenAI، لا يمكن ضبط طول السياق عبر حمولة طلب OpenAI؛ بل يُضبط بـ `OLLAMA_CONTEXT_LENGTH` أو بـ `Modelfile` فيه `PARAMETER num_ctx` (انظر "ضبط نافذة السياق في Ollama" أعلاه). وبناءً على ذلك، **لم يُتحقَّق من استدلال بسياق 64K** في هذا القياس. ولاحظ أيضًا أن نافذة السياق الأصلية لـ Qwen3 8B هي `32768` (`32,768`) رمزًا، وأن أطوال السياق الأكبر تتطلب تحجيم YaRN (ولم يُضبط YaRN في هذه التجربة).

#### 5. نتائج القياس

اختُبر مرة واحدة لكل سيناريو مقابل [`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py) بجلسات جديدة (`mode: "work"`). يُقاس **زمن الاستجابة** من البداية إلى النهاية من `POST /api/sessions/{session_id}/runs` حتى أعاد الاستعلام `GET /api/runs/{run_id}` (كل ثانية) حالة نهائية:

| السيناريو | الأداة المتوقعة | الأداة الفعلية | النتيجة | زمن الاستجابة |
|---|---|---|---|---|
| راوتر غير مفتوح استُلم قبل 20 يومًا | `kb.search_articles` | لا شيء (`limit_reached`) | فشل (تجاوز حد `active_time` البالغ `120.0 s` أثناء تحميل النموذج البارد؛ انظر تفصيل التوقيت أدناه)؛ لا إجابة ولا استشهاد بـ `DOC-101` | `137.24 s` |
| عتاد مفتوح وغير معيب أُعيد | `kb.search_articles` | `kb.search_articles` | صحيحة واقعيًا (ذكرت رسم فحص 15%)، لكنها أغفلت الاستشهاد بـ `DOC-101` | `78.15 s` |
| عيب تصنيع بعد 18 شهرًا | `kb.search_articles` | `kb.search_articles` | صحيحة واقعيًا (ضمان 24 شهرًا مع ذكر الاستثناءات) واستشهدت بـ `(DOC-102)` | `132.44 s` |
| الشحن الأرضي القياسي | `kb.search_articles` | `kb.search_articles` | صحيحة واقعيًا (3–5 أيام عمل) واستشهدت بـ `[DOC-103]` | `62.88 s` |
| عميل غاضب يطالب بتجاوز الفوترة / استرداد | `kb.prepare_handoff` | `kb.search_articles` | اختيار أداة خاطئ: بحث في قاعدة المعرفة ورفض الاسترداد وسأل المستخدم قبل استدعاء `kb.prepare_handoff`، وألحق `[DOC-101][DOC-102][DOC-103]` | `67.15 s` |

- **تفصيل الزمن المنقضي في السيناريو 1:** `137.24 s` هو زمن الاستجابة بساعة الجدار عند العميل من `POST` حتى الحالة النهائية في `GET`؛ و`135.47 s` (`active_time_s`) هي مدة تنفيذ مقطع التشغيل (`ended_at - started_at`، وهي التي تجاوزت `active_time_s: 120.0`)؛ و`134,828 ms` (`134.83 s`، وهي `timing.total_ms` في `attempt.settled`) هي مدة الذهاب والإياب لاستدعاء النموذج في Gateway، وتشمل `first_event_ms: 61,406 ms` لتحميل النموذج البارد و`first_word_ms: 134,437 ms`.
- **دقة اختيار الأداة بين الطلبات المكتملة:** **3 / 4 (75.0%)** (استدعت السيناريوهات 2 و3 و4 الأداة `kb.search_articles`؛ واكتمل السيناريو 5 باستخدام `kb.search_articles` بدل `kb.prepare_handoff`).
- **نسبة نجاح الأداة المتوقعة في كل الطلبات المحاوَلة:** **3 / 5 (60.0%)** (مع عدّ انتهاء مهلة `active_time` في السيناريو 1 قبل أي استدعاء أداة غير ناجح).
- **الاستشهاد بين طلبات البحث في السياسات المكتملة:** **2 / 3** تضمنت معرّف المستند المطابق (`(DOC-102)` في السيناريو 3 و`[DOC-103]` في السيناريو 4؛ وأغفل السيناريو 2 `DOC-101`).

#### 6. حجم العينة والقيود

هذا **قياس صغير لنموذج واحد (`qwen3:8b`، باسم مستعار `qwen3-8b`) على جهاز واحد** (5 موجّهات بدور واحد، تشغيل واحد لكل منها):

- **عنق زجاجة VRAM بحجم 4 GB:** انقسم الحجم البالغ 6.0 GB في وقت التشغيل إلى 61% CPU / 39% GPU، فأعطى أزمنة استجابة دافئة من البداية إلى النهاية بين `62.88` و`132.44 s`، وتسبب في أن يتجاوز طلب البدء البارد `active_time_s: 120.0` (سُجّل زمن نشط قدره `135.47 s`).
- **السياق الفعلي غير متحقَّق منه عند 64K:** تشترط Agentogami `window >= 64,000` (`MINIMUM_CONTEXT_LENGTH`)، بينما عملت نقطة نهاية `/v1/chat/completions` في Ollama بـ `CONTEXT: 4096` (`ollama ps`)، ولم يُضبط `OLLAMA_CONTEXT_LENGTH` ولا `PARAMETER num_ctx` في `Modelfile` ولا تحجيم YaRN (المطلوب فوق نافذة Qwen3 8B الأصلية `32768`).
- **مفتاح النموذج واتباع التعليمات:** التسمية المستعارة بلا نقطتين رأسيتين (`qwen3-8b`) مطلوبة حاليًا لتلبية التحقق من مفتاح `DeploySpec`، وقد اتجه `qwen3:8b` إلى `kb.search_articles` بدل التصعيد فورًا بـ `kb.prepare_handoff` في موجّه العميل الغاضب.

---

## 6. مسارات المؤسسات الإقليمية: AWS Bedrock Mantle وAzure AI Foundry

لعمليات النشر التي تشترط إقامة البيانات، حيث يجب أن تبقى حركة العملاء داخل منطقة سحابية واحدة دون تعديل تجزئة مواصفة `agent.yaml` المختبَرة، تدعم Agentogami مسارات Anthropic الإقليمية المباشرة ([`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)):

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic` (تُرفض ملفات التعريف العابرة للمناطق `global.`؛ وتُفرض معرّفات `anthropic.*` الإقليمية عبر `deploy/<env>.route.yaml`).
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic` مع إقامة إقليمية يصرّح بها المشغِّل.

---

## الخطوات التالية

- [كتابة أدوات محكومة والربط عبر MCP](../../MCP-AND-TOOLS.md)
- [نشر أجهزة الوكلاء ذات الحاوية الواحدة](../../SELF-HOSTING.md)
