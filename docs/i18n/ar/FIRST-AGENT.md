---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# وكيلك الأول: من نسخة المستودع إلى إجابة

لمن هذا الدليل: مطوّرو Python الذين يريدون رؤية المحرّك يشغّل أداتهم الخاصة · 5 دقائق للقراءة، ونحو 10 دقائق لتنفيذ الخطوات

خمس خطوات: التثبيت، وإنشاء مشروع، وكتابة أداة واحدة، وتشغيلها كخدمة، ثم محادثة الوكيل. تحتاج إلى Python 3.12 ومفتاح API من Anthropic وDocker (أو قاعدة Postgres 16 مع pgvector تملكها أنت).

## 1. التثبيت

من نسخة (clone) من هذا المستودع:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. إنشاء مشروع

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

يحتوي المشروع على وكيل (`agent.yaml`) وموجّهه (`prompts/system.md`) وأداة واحدة (`text.word_count`، في
`src/my_agent/tools/words.py`) وملفات النشر. يشرح ملف `README.md` في المشروع كل ملف.

## 3. كتابة أداة واحدة

أنشئ الملف `src/my_agent/tools/units.py`:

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

أضف سطرًا واحدًا إلى `src/my_agent/tools/__init__.py` ليجد الوكيل الأداة في وحدة أدواته:

```python
from my_agent.tools.units import km_to_miles
```

وسطرًا واحدًا إلى `prompts/system.md` ليعرف الوكيل متى يستخدمها:

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

تتلقى الأداة كائن `AuthorizedAction`: وسائط جرى التحقق منها والترخيص لها، ولا تتلقى أبدًا النص الخام الذي كتبه النموذج. أما الأداة التي تغيّر شيئًا في الخارج (كتابة) فتعلن كيف تتم الموافقة عليها؛ راجع
[MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md) ومثال `write_tools.py` في المشروع.

## 4. التشغيل كخدمة

ضع قيمة مفتاح النموذج في بيئتك (لا تضعها في ملف أبدًا)، ثم شغّل مضيف التطوير:

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

ما يفعله `agentogami dev`:

- يخدم الوكيل على `http://127.0.0.1:8000`، على هذا الجهاز فقط (يُرفض أي عنوان عام)، ويعرض مرجع الـ API على
  `http://127.0.0.1:8000/api/docs`؛
- يستخدم القاعدة التي يحدّدها `AGENTOGAMI_SECRET_POSTGRES_DSN` إن كان معرّفًا؛ وإلا يشغّل حاوية Postgres مؤقتة
  (`pgvector/pgvector:pg16`) على `127.0.0.1` وبياناتها في الذاكرة، ويزيلها عند إيقاف dev؛
- ينفّذ ترحيلات قاعدة البيانات؛
- يكتب رمزًا محليًا جديدًا في `.agentogami/dev-token`، ولا يقرأه غيرك. يعمل الرمز مع عملية dev هذه فقط:
  أي مضيف يبدأ بطريقة أخرى يرفضه، وكل تشغيل جديد لـ dev يكتب رمزًا جديدًا. يدرج `.gitignore` هذا المجلد.

خيارات أخرى: `agentogami dev --port 8010` لاستخدام منفذ آخر. أوقفه بالضغط على Ctrl+C. لا يعيد التحميل عند تغيير ملف: أوقفه ثم شغّله من جديد.

## 5. محادثة الوكيل

في نافذة طرفية ثانية، داخل مجلد المشروع (والبيئة الافتراضية نفسها مفعّلة):

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

يستخدم `agentogami run` مسارات HTTP الخاصة بالمضيف مع الرمز الموجود في `.agentogami/dev-token`. عندما يتوقف إجراء بانتظار الموافقة، يعرض الإجراء ويسألك؛ وتذهب إجابتك إلى مسار الموافقة في المضيف، تمامًا كما تفعل إجابة المراجِع. اكتب
`exit` للإيقاف. لاستخدام منفذ آخر: `agentogami run --url http://127.0.0.1:8010`.

## اختياري: إجابة مُنمَّطة (JSON)

عندما يقرأ برنامج آخر إجابة الوكيل، حدّد شكلها في `agent.yaml` بوصفها JSON Schema (Draft 2020-12، وجذرها كائن):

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

اطلب من الوكيل في `prompts/system.md` أن يجيب بهذا الكائن. أوقف dev وشغّله من جديد، ثم اسأل:

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- تُفحص الإجابة التي هي كائن JSON وفق المخطط قبل تخزينها. وتعود الإجابة الخاطئة إلى النموذج مع قائمة المشكلات، ضمن محاولات الإخراج الثلاث المتاحة للتشغيل.
- مع `always: true`، تُطلب الإجابة من جديد أيضًا إذا لم تكن كائن JSON. احذف هذا الإعداد (`false`) للوكيل الذي يجيب أحيانًا بكلمات عادية.
- عندما تُستنفد المحاولات، يفشل التشغيل ولا تُخزَّن أي إجابة. يطبع `agentogami run` العبارة
  `the run ended failed (output_invalid)`.
- تبقى الإجابة نصًا: هي نص JSON. حلِّله في برنامجك.

## بعد ذلك

- اعرضه على الناس: [USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md).
- افحص المشروع كما يفعل CI: `agentogami check --env dev`.
- اختر نموذجًا أو مزوِّدًا آخر: [PROVIDERS.md](../../PROVIDERS.md).
- الأدوات والموافقات وخوادم MCP: [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md).
- كيف يعمل المحرّك وما الذي يضمنه: [ARCHITECTURE.md](../../ARCHITECTURE.md).
