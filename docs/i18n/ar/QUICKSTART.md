---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# البدء السريع

لمن هذا الدليل: كل من يريد تشغيل Agentogami على جهازه · 3 دقائق للقراءة، ونحو دقيقتين للتشغيل

شغّل على جهازك **Agentogami Studio** وBrain المقيم و**PostgreSQL (`pgvector`)** و**OCR** و**مُطلِق الوكلاء** (Go live deployer) في أقل من دقيقتين، أو جهّز مساحة تطوير بلغتي Python وTypeScript تعمل دون اتصال بالإنترنت.

---

## الخيار 1: مفتاح واحد عبر OpenRouter (الأسرع)

إذا كان لديك مفتاح API من [OpenRouter](https://openrouter.ai)، فبإمكانك تشغيل المنصة كلها (Claude Opus وSonnet لـ Brain، وGPT-5.4 نموذجًا احتياطيًا، وتضمينات المعرفة `baai/bge-m3` بأبعاد 1024) **بمفتاح واحد**:

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

عدّل `.env` واضبط فيه:

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

شغّل الحزمة:

```bash
docker compose up -d --wait
```

يسحب Compose الصورة الجاهزة (`ghcr.io/agentogami/agentogami`)، ويبنيها من نسختك إذا تعذّر سحبها. لا يعود الأمر `--wait` إلا بعد أن يجيب Studio.

افتح **http://127.0.0.1:8080** وسجّل الدخول بالقيمة `STUDIO_ACCESS_TOKEN` من ملف `.env` (القيمة الافتراضية `agm-local-dev-token`).

- **المنفذ 8080 مستخدم؟** اضبط `STUDIO_PORT` في `.env` (مثل `STUDIO_PORT=8090`)، وأعد تشغيل `docker compose up -d --wait`، ثم افتح ذلك المنفذ.
- **غيّرت الشيفرة؟** أضف `--build`: الأمر `docker compose up --build -d --wait` يبني نسختك بدل استخدام الصورة المنشورة.
- **إصدار ثابت:** اضبط `AGENTOGAMI_VERSION` في `.env` على رقم إصدار (مثل `0.2.0` للإصدار الموسوم `v0.2.0`). وإذا تركته بلا قيمة، تشغّل الحزمة `latest`، أي أحدث `main`. وللتحديث شغّل `docker compose pull` ثم `docker compose up -d --wait`.

### إطلاق الوكيل (Go live)

تتضمن الحزمة مُطلِق الوكلاء (خدمة `golive`). عندما تضغط **إطلاق** على وكيل مبني، يشغّل المُطلِق ذلك الوكيل في حاويات خاصة به على هذا الجهاز، ويعرض Studio صفحة المحادثة الخاصة به، مثل `http://127.0.0.1:8100/chat`. يحصل كل وكيل قيد التشغيل على أول منفذ حر من 8100 إلى 8199 (`AGENTOGAMI_GOLIVE_PORTS`)، على 127.0.0.1 فقط. يستخدم الوكيل قيد التشغيل مفاتيح النماذج الخاصة بهذا الخادم (من `.env`، أو التي تضبطها في منطقة المشغِّل في Studio)، ويبقى يعمل عند إيقاف الحزمة (`docker compose down`). أوقفه بالزر **إيقاف** في Studio.

للمُطلِق حق الوصول إلى مقبس Docker، فهو يستطيع تشغيل الحاويات وإيقافها على هذا الجهاز. يشرح [الاستضافة الذاتية](../../SELF-HOSTING.md) ماذا يفعل به، وأين يحفظ ماذا، وكيف تعمل بدونه.

---

## الخيار 2: مفاتيح Anthropic وOpenAI المباشرة (الإعداد المسبق `prod` الافتراضي)

أبقِ `AGENTOGAMI_ENV=prod` في `.env` وأضف مفاتيح المزوِّدين المباشرة:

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

## الخيار 3: بيئة معزولة لتشغيل الشيفرة

افتراضيًا، يشغّل [`docker-compose.yml`](../../../docker-compose.yml) الخدمة `app` بمستخدم بلا امتيازات (`uid 10001`) **دون** تركيب `/var/run/docker.sock`.

عندما تريد أن ينفّذ Brain شيفرة Python غير موثوقة، أو أن يتحقق من الأدوات المخصصة التي ولّدها حديثًا داخل حاويات شقيقة معزولة (`--network none` و`--read-only` و`--cap-drop ALL` و`--pull=never`)، أضف الملف [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml) فوق الملف الأول:

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## الخيار 4: إعداد المطوّر ومجموعة الاختبارات دون اتصال

تحجب مجموعة اختبارات Agentogami كل حركة شبكة خارج الجهاز المحلي (`tests/conftest.py`) وتستخدم نماذج وهمية مبرمجة وحتمية، فيمكنك التطوير وتشغيل الاختبارات **دون اتصال تمامًا وبإنفاق 0 دولار على API**.

### المتطلبات
- **Python 3.12 أو أحدث**
- **Node.js 20 أو أحدث / 22 أو أحدث** (لواجهة Studio في `ui/`)
- **PostgreSQL 16 مع `pgvector`** (مطلوب لاختبارات الحالة وRAG ذات الوسم `@pytest.mark.postgres`)

### التثبيت والتحقق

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

### التحقق من وكيل نموذجي من سطر الأوامر

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## بعد ذلك

- [وكيلك الأول: من نسخة المستودع إلى إجابة](../../FIRST-AGENT.md): الأوامر `agentogami new` و`dev` و`run`.
- [استخدام وكيلك](../../USE-YOUR-AGENT.md): صفحة المحادثة والودجت وواجهة API وMCP.
- [مزوّدو النماذج والنماذج المحلية](../../PROVIDERS.md): نماذج أخرى، ونماذج محلية عبر Ollama.
- [الاستضافة الذاتية](../../SELF-HOSTING.md): إعدادات الإنتاج وأجهزة الوكيل ذات الحاوية الواحدة.
- [البنية المعمارية](../../ARCHITECTURE.md): القواعد التي يلتزم بها التصميم.
