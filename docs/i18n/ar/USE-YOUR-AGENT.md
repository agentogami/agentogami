---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# استخدام وكيلك

لمن هذا الدليل: كل من وكيله قيد التشغيل ويريد أن يتحدث إليه الناس أو البرامج · 10 دقائق

للوكيل قيد التشغيل أربعة أبواب. تفعّل كل باب بنفسك، ويشغّل كلٌّ منها الوكيل المحكوم نفسه: الأدوات والموافقات والميزانيات والحدود نفسها.

| الباب | من يستخدمه | ما الذي تشاركه |
|---|---|---|
| [صفحة المحادثة](#1-صفحة-المحادثة) | العملاء والزملاء | رابط |
| [ودجت الموقع](#2-ودجت-الموقع) | زوّار موقعك | سطر واحد من HTML |
| [واجهة API](#3-واجهة-api-بصيغة-openai) | برامجك أنت | عنوان أساسي ومفتاح |
| [MCP](#4-mcp) | تطبيقات الذكاء الاصطناعي مثل Claude وCursor وVS Code | عنوان MCP ومفتاح |

يعتمد مكان كل عنوان على المكان الذي يعمل فيه الوكيل. راجع [العناوين: خادمك الخاص أو منصة مستضافة](#العناوين-خادمك-الخاص-أو-منصة-مستضافة) في الآخر.

## قبل أن تبدأ

- الوكيل **قيد التشغيل**. الإطلاق (Go live) هو البطاقة التي تظهر في نهاية البناء في Studio.
- هو **وكيل عملاء**. الوكيل الداخلي لموظفيك أنت: ليست له صفحة محادثة عامة ولا ودجت ولا مفاتيح للمطوّرين.
- يخدم الخادم الوكلاء على عنوان عام. فإن لم يفعل، يعرض Studio العبارة `Not switched on here` (غير مفعّل هنا). راجع [SELF-HOSTING.md](../../SELF-HOSTING.md).

## 1. صفحة المحادثة

صفحة المحادثة هي صفحة ويب لوكيلك. لا يحتاج الزوّار إلى حساب.

1. في Studio، افتح الوكيل وانتقل إلى **الإعدادات ← حيث يصل الناس إليه** (Settings → Where people reach it).
2. فعّل **الرابط العام** (public link). يطلب Studio منك التأكيد، لأن كل من يملك الرابط يستطيع حينها استخدام الوكيل، وتُحسب محادثاته على ميزانيتك.
3. اضغط **نسخ الرابط** (Copy link) وشاركه.

ينتهي الرابط بـ `/chat`. مثلًا `https://<your-host>/agents/<agent-slug>/chat` على منصة مستضافة، أو `http://<your-host>:8080/chat` على جهاز وكيل (agent appliance).

لا يوجد Studio على جهاز الوكيل. تكون صفحة المحادثة مفعّلة عندما يعلن ملف النشر الخاص بالوكيل `public_widget`، وتُخدَم على العنوان الذي تضبطه في `APPLIANCE_PUBLIC_URL`.

يُحدَّد عدد طلبات الزائر لكل عنوان، فلا يستطيع زائر واحد أن يستنفد ميزانيتك. يسمح جهاز الوكيل بـ 10 جلسات جديدة و20 رسالة و30 إكمالًا في الدقيقة من عنوان واحد. وتسمح المنصة المستضافة بـ 120 استدعاء للودجت في الدقيقة. وعند تجاوز الحد تكون الإجابة `429` مع ترويسة `Retry-After`.

## 2. ودجت الموقع

الودجت زر محادثة يُفتح على موقعك أنت. يرسم نفسه داخل shadow root خاص به، فلا تتداخل أنماط موقعك مع أنماط الودجت.

1. فعّل الرابط العام كما سبق. يستخدمه الودجت.
2. في **الإعدادات ← حيث يصل الناس إليه**، أضف موقعك إلى **المواقع المسموح بها**، مثل `https://www.example.com`. اضغط **سماح وإعادة تشغيل** (Allow and restart). الموقع غير المدرج في القائمة لا يعرض المحادثة، وتذكر وحدة تحكم المتصفح السبب. وعلى جهاز الوكيل، اسرد مواقعك في `APPLIANCE_WIDGET_ORIGINS`، مفصولة بفواصل.
3. انسخ المقطع الذي يعرضه Studio والصقه في صفحاتك. شكله كما يلي:

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

انسخ دائمًا السطر الحقيقي من Studio: فهو يحمل `data-key` الخاص بوكيلك. المفتاح `data-key` مفتاح عام صُنع للودجت. وليس مفتاح API، ولا بأس بوضعه في صفحة. ويظهر الوسم `data-host` عندما يُخدَم الوكيل تحت مسار، كما هو الحال على منصة مستضافة.

إذا كان موقعك يسجّل دخول مستخدميه، فبإمكان **خادم** الموقع أيضًا أن يمرر هوية المستخدم ليتعرّف عليه الودجت. يرسل `data-user-id` و`data-user-ts` و`data-user-hmac`، موقَّعة بسر هوية يبقى على خادمك. لا تحسب هذه القيم في المتصفح أبدًا. دالة التوقيع هي `sign_identity` في [`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py).

## 3. واجهة API (بصيغة OpenAI)

يستطيع برنامجك أن يتحدث إلى الوكيل بأي عميل OpenAI. يجيب الوكيل على `POST /v1/chat/completions` ويُدرج نفسه في `GET /v1/models`.

### احصل على مفتاح

1. في Studio، افتح **اربط برنامجك** (Connect your software). يسرد وكلاءك قيد التشغيل.
2. اختر الوكيل واضغط **إنشاء مفتاح** (Create key). أعطه اسمًا، مثل "نظام الطلبات".
3. انسخ المفتاح. يُعرض **مرة واحدة**. احتفظ به على خادمك، لا في متصفح ولا في تطبيق.

يبدأ مفتاح المنصة بـ `alk_`. المفتاح يخص وكيلًا واحدًا. يمكنك امتلاك حتى 50 مفتاحًا فعالًا لكل وكيل، و**إلغاء** (Revoke) يوقف المفتاح فورًا.

تعرض اللوحة نفسها العنوان الأساسي بالضبط وأمثلة جاهزة للنسخ وزر **اختبار الاتصال** (Test connection).

### curl

```bash
curl "https://<your-host>/agents/<agent-slug>/v1/chat/completions" \
  -H "Authorization: Bearer $AGENTOGAMI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "agent", "user": "customer-1042",
       "messages": [{"role": "user", "content": "Where is my order 4417?"}]}'
```

### Python

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://<your-host>/agents/<agent-slug>/v1",
    api_key=os.environ["AGENTOGAMI_API_KEY"],
)

answer = client.chat.completions.create(
    model="agent",
    user="customer-1042",  # one id per customer
    messages=[{"role": "user", "content": "Where is my order 4417?"}],
)
print(answer.choices[0].message.content)
```

### JavaScript

```javascript
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://<your-host>/agents/<agent-slug>/v1",
  apiKey: process.env.AGENTOGAMI_API_KEY,
});

const answer = await client.chat.completions.create({
  model: "agent",
  user: "customer-1042", // one id per customer
  messages: [{ role: "user", content: "Where is my order 4417?" }],
});
console.log(answer.choices[0].message.content);
```

### كيف يقرأ الوكيل طلبك

- **الوكيل يحتفظ بالمحادثة.** أرسل الرسالة الجديدة فقط. يحمل الوكيل الأدوار السابقة أصلًا، ولذلك يستخدم آخر رسالة `user` فقط في كل طلب.
- **أرسل `user` لكل عميل من عملائك.** المفتاح يمثل نظامك كله. وتُسمّى المحادثة بالمفتاح وحقل `user` (أو الترويسة `X-Agentogami-Session`). بدونه، يشترك عميلان بدآ كلاهما بـ "مرحبا" في محادثة واحدة.
- **اسم `model` يُتجاهل.** يجيب الوكيل بصفته نفسه. ويسرد `GET /v1/models` اسمه.
- **يُرفض `tools` و`functions` و`n` غير 1** برمز `400`. أدوات الوكيل جزء من الوكيل، لا من الطلب.
- **البث يعمل.** اضبط `stream: true`.
- **المصادر.** تحمل كل إجابة `x_agentogami.citations`، وهي قائمة من `{title, url}`.

### الإجابات البطيئة والموافقات

لا تضيع إجابة أبدًا، ولا تردّ الواجهة برمز 5xx لمجرد أن الإجابة بطيئة.

- **الإجابة البطيئة** تعيد `202` مع جملة ثابتة تقول إن العمل لا يزال جاريًا و`x_agentogami: {run_id, status: "working"}`. يستمر التشغيل. اقرأ النتيجة لاحقًا بـ `GET /agents/<agent-slug>/v1/runs/<run_id>` والمفتاح نفسه.
- **الكتابة التي تحتاج إلى موافقة** تعيد `200` مع `x_agentogami: {run_id, status: "waiting_approval"}`. يوافق عليها شخص في Studio. ولا يستطيع المتصل ولا النموذج الموافقة عليها أبدًا. بعد ذلك اقرأ التشغيل بمعرّفه.

### الحدود

هذه حدود المنصة المستضافة. كلها لكل مفتاح، وتُحسب على دقيقة منزلقة. راجع [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)، "Developer platform".

| الحد | القيمة |
|---|---|
| الأسئلة التي تبدأ تشغيلًا | 30 في الدقيقة |
| الطلبات من أي نوع | 120 في الدقيقة |
| الإجابات التي تُكتب في وقت واحد | 4 |
| المفاتيح الفعالة لكل وكيل | 50 |
| المفاتيح الخاطئة لكل عنوان | 10 في الدقيقة، ثم `429` |

### الأخطاء

تستخدم الأخطاء صيغة الأخطاء في OpenAI: `{"error": {"message", "type", "code"}}`.

| الحالة | الرمز | ما العمل |
|---|---|---|
| `401` | `invalid_api_key` | المفتاح خاطئ أو ملغى أو يخص وكيلًا آخر. لا تقول الإجابة أيها أبدًا. |
| `400` | `unsupported_parameter` | احذف `tools` أو `functions` أو `n`. |
| `403` | `internal_agent` | الوكيل الداخلي لا يقبل مفاتيح المطوّرين. |
| `409` | `session_busy` | لا يزال الوكيل يكتب الإجابة على هذه المحادثة. انتظر التشغيل المذكور في `x_agentogami.run_id`. |
| `429` | `rate_limit_exceeded` و`too_many_concurrent_runs` و`agent_busy` | انتظر عدد الثواني في ترويسة `Retry-After`، ثم حاول مرة أخرى. |
| `503` | `agent_unavailable` | الوكيل لا يخدم الآن، مثلًا أثناء إعادة تشغيله. تقول `Retry-After` متى تحاول مرة أخرى. |

يحمل رمز `429` من منصة مستضافة أيضًا `X-RateLimit-Limit` و`X-RateLimit-Remaining` و`X-RateLimit-Reset`.

## 4. MCP

يتيح MCP لتطبيق ذكاء اصطناعي مثل Claude أو Cursor أو VS Code أن يسأل وكيلك أسئلة. يخدم الوكيل خادم MCP عبر **Streamable HTTP** بلا حالة.

- **العنوان:** `https://<your-host>/agents/<agent-slug>/mcp` على منصة مستضافة، أو `/mcp` على وكيل واحد.
- **المفتاح:** المفتاح نفسه المستخدم مع API، يُرسل بصيغة `Authorization: Bearer <key>`.
- **الأدوات:** `ask(message, conversation_id?)` يرسل رسالة واحدة ويعيد الإجابة مع مصادرها. و`get_run(run_id, wait_s?)` يفحص تشغيلًا كان لا يزال جاريًا.
- **المورد:** `agent://card` يصف الوكيل.
- **محكوم:** لا يستطيع عميل MCP أبدًا الموافقة على كتابة. تنتظر الكتابة شخصًا في Studio.

تعرض لوحة الاتصال (Connect) عنوان MCP ومثالًا جاهزًا لكل تطبيق. وإن لم يكن MCP مفعّلًا بعد لوكيل، فأوقف الوكيل وشغّله مرة واحدة.

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

علامات الاقتباس المفردة مهمة: يحفظ Claude Code اسم المتغيّر في `.mcp.json`، لا المفتاح.

### Cursor

احفظ هذا باسم `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "my-agent": {
      "url": "https://<your-host>/agents/<agent-slug>/mcp",
      "headers": { "Authorization": "Bearer ${env:AGENTOGAMI_API_KEY}" }
    }
  }
}
```

وفي لوحة الاتصال أيضًا أمثلة لـ Claude Desktop وVS Code وWindsurf وPython.

### حدود MCP

- يبدأ `ask` تشغيلًا، فيُحسب ضمن حد 30 تشغيلًا في الدقيقة للمفتاح.
- ينتظر `ask` حتى 50 ثانية للحصول على الإجابة. بعد ذلك يعيد `status: working` مع `run_id`. استخدم `get_run` مع `wait_s` (من 0 إلى 60 ثانية) لانتظارها.
- يُرفض الطلب القادم من متصفح من موقع آخر برمز `403`.

## العناوين: خادمك الخاص أو منصة مستضافة

| أين يعمل الوكيل | صفحة المحادثة | الودجت | API وMCP | المفاتيح |
|---|---|---|---|---|
| **منصة فيها Studio** (مستضافة، أو منصتك أنت مع إعداد الإطلاق) | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1` و`/mcp` | `alk_...`، تُنشأ في **اربط برنامجك** |
| **جهاز وكيل** (وكيل واحد، حاوية واحدة) | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1` و`/mcp` | `ak_...`، ينشئها المالك في وحدة التحكم على `/console` |

- **`<slug>` كلمة العنوان العام للوكيل.** هي اسم الوكيل مضافًا إليه ستة أحرف عشوائية. يعرضها Studio. وهي ليست سرًا ولا تمنح وصولًا: كل استدعاء إلى API يحتاج إلى مفتاح.
- **شغّله بنفسك.** تشغّل حزمة Docker Compose الافتراضية Studio والمصمِّم. ويقول Studio حينها `Not switched on here` للمفاتيح إلى أن يضبط المشغِّل `AGENTOGAMI_SECRET_DEVELOPER_GATEWAY` و`AGENTOGAMI_PUBLIC_URL` ويشغّل مُطلِق الوكلاء (Go live deployer). راجع [SELF-HOSTING.md](../../SELF-HOSTING.md). ولخدمة وكيل واحد دون ذلك كله، عبّئه كجهاز وكيل: [`deploy/appliance/README.md`](../../../deploy/appliance/README.md).
- **استخدم منصة مستضافة.** يعرض Studio العناوين بالضبط في لوحة الاتصال للوكيل.
- **خلف وكيل عكسي (reverse proxy).** اضبط `AGENTOGAMI_TRUST_PROXY=1` فقط عندما يستبدل الوكيل العكسي `X-Forwarded-For`. وبدون ذلك لا تستطيع حدود الزوّار التمييز بينهم، ويبقى باب المحادثة العام للمنصة مغلقًا.

## إغلاق باب

| الباب | كيف تغلقه |
|---|---|
| صفحة المحادثة والودجت | **الإعدادات ← حيث يصل الناس إليه ← إيقاف الرابط العام.** يتوقف كلاهما معًا. وعلى جهاز الوكيل تأتي قناة المحادثة من ملف نشر الوكيل (`public_widget`): راجع "The chat channel" في [`deploy/appliance/README.md`](../../../deploy/appliance/README.md). |
| الودجت على موقع واحد | أزل الموقع من المواقع المسموح بها. |
| API وMCP | **ألغِ** المفتاح في **اربط برنامجك**. الإلغاء فوري. وعلى جهاز الوكيل يلغيه المالك في وحدة التحكم. |
| كل شيء | **أوقف** الوكيل في Studio. تُحفظ بياناته. |

## بعد ذلك

- [الاستضافة الذاتية](../../SELF-HOSTING.md): إعدادات الإنتاج وتسجيل دخول الفريق وجهاز الوكيل.
- [كتابة أدوات محكومة وMCP](../../MCP-AND-TOOLS.md): ما يستطيع الوكيل فعله عندما يصل الناس إليه.
- [المعاملات المرجعية](../../REFERENCE-PARAMETERS.md): كل حد ومن أين يأتي.
