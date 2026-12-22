---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# إضافة اتصال جاهز

لمن هذا الدليل: المساهمون الذين يضيفون نظامًا يستطيع المصمِّم الاتصال به · 13 دقيقة للقراءة، ووقت أطول للاختبار

يقول شخص يبني وكيلًا: "أريده أن يحجز في Calendly عندي". إذا كانت Agentogami تعرف هذا النظام أصلًا، يبحث المصمِّم عنه
ويفتح بطاقة واحدة فيها زر **تسجيل الدخول** (Sign in) (أو حقل لمفتاح واحد)، ولا يكتب الشخص عنوانًا ولا يقرأ
وثيقة API. هذه المعرفة هي **اتصال جاهز**: ملف YAML صغير واحد لكل نظام في
`agentogami/data/connections/`. تضيف نظامًا بطلب سحب (pull request) فيه هذا الملف ولا شيء غيره. لا توجد
شيفرة محرّك لكل نظام، وكل مُدخَل يُكتب بالطريقة نفسها.

يشرح هذا الدليل الصيغة حقلًا حقلًا، والقواعد التي يلتزم بها كل مُدخَل، والفحوص دون اتصال، والفحص المباشر، وما يوضع في
طلب السحب.

## ما الذي يفعله الاتصال الجاهز اليوم

- تجد أداة المصمِّم `find_connection` المُدخَل باسمه أو بأسمائه الأخرى، وتخبر المصمِّم بما يقدّمه،
  وكيف يصله الشخص به، وأي أدواته تقرأ وأيها تغيّر البيانات.
- تفتح `record_connection_need` مع `catalog: <slug>` البطاقة. تأخذ المنصة العنوان وطريقة تسجيل الدخول
  والنطاقات (scopes) من مُدخَلك، لا من النموذج أبدًا.
- عند سرد الأدوات، تعمل الأدوات التي يعلّمها مُدخَلك على أنها قراءة دون سؤال، ما دام الخادم لا يزال يقدّمها
  كما راجعتها بالضبط (انظر "الملخص المراجَع"). وكل أداة أخرى كتابة، وتسأل كل كتابة
  الشخص أولًا.

في هذا الإصدار لا تُفتح من الفهرس ولا تُفحص مباشرة إلا مُدخلات `kind: mcp` (خادم MCP بعيد يملكه المورّد نفسه، بتسجيل دخول أو مفتاح). أما الأنواع
الأخرى فتقبلها الصيغة ويعرضها البحث، ليستطيع المصمِّم أن يخبر
الشخص بما يفعل، وتتصل كما كانت ستتصل دون الفهرس.

## الصيغة، حقلًا حقلًا

مخطط JSON هو `agentogami/schemas/connection-entry.schema.json`. مُدخَل كامل:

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

| الحقل | ما يحتويه |
|---|---|
| `catalog_version` | دائمًا `1`. |
| `slug` | اسم الملف بدون `.yaml`: أحرف صغيرة وأرقام و`_`، يبدأ بحرف، و32 حرفًا على الأكثر. وهو يصبح أيضًا اسم الخادم المتصل. |
| `name` | اسم النظام كما يكتبه الناس. |
| `also_called` | أسماء أخرى قد يستخدمها الشخص: نطاق المورّد، اسم منتج، كلمات عادية ("booking page"). 12 اسمًا على الأكثر. |
| `what_it_gives` | سطر واحد: ما يستطيع الوكيل قراءته أو فعله به. |
| `kind` | `mcp` (خادم MCP البعيد للمورّد نفسه) أو `http` (واجهة ويب API) أو `database` أو `email`. |
| `reach.url` | عنوان خادم المورّد نفسه. وفي `mcp` هو نقطة نهاية MCP البعيدة. https، واسم مضيف عام، وبلا سلسلة استعلام. |
| `auth.type` | `oauth`: يسجّل الشخص دخوله في البطاقة؛ ويجب أن يسمح الخادم للعملاء بتسجيل أنفسهم. `key`: يلصق الشخص مفتاحًا واحدًا في البطاقة. `oauth_registered`: يحتاج الخادم إلى تطبيق مسجَّل يدويًا؛ غير متاح بعد. |
| `auth.header` | لـ `key` فقط: الترويسة التي يوضع فيها المفتاح (مثل `X-Api-Key`). احذفه ليُرسل المفتاح بصفته bearer token. |
| `scopes.read` و`scopes.write` | نطاقات تسجيل الدخول. اليوم تطلب البطاقة نطاقات القراءة فقط؛ اطلب أصغر ما يكفي. |
| `tools.reviewed_digest` | الملخص الذي يطبعه الفحص المباشر. مطلوب لـ `mcp`. |
| `tools.read` | الأدوات التي تقرأ فقط. يجب أن تقرأ كل واحدة منها فعلًا فقط: فأنت تكفلها. |
| `tools.write` | الأدوات التي تغيّر شيئًا. |
| `tools.personal_data` | الأدوات التي تعرض بيانات أشخاص آخرين أو تمسّها (وتُدرج كل واحدة منها أيضًا في `read` أو `write`). |
| `steps` | لـ `key`: خمس خطوات بسيطة على الأكثر تخبر الشخص أين يجد المفتاح. |
| `probe` | قراءة واحدة غير ضارة لا تأخذ وسيطًا وتثبت أن الاتصال يعمل. يجب أن تكون في `tools.read`. |
| `note` | نحو خمسة أسطر للوكيل: لماذا هذا النظام وكيف تتكامل أدواته. 600 حرف على الأكثر. |
| `source` | صفحة وثائق المورّد للخادم أو لـ API. |
| `reviewed` | تاريخ فحصك المباشر. |

## القواعد التي يلتزم بها كل مُدخَل

1. **خادم المورّد نفسه أو API الخاصة به.** لا وسيط من طرف ثالث ولا خدمة "كل التطبيقات في واحدة".
2. **لا أسرار.** لا مفتاح ولا رمز ولا كلمة مرور ولا سر عميل في أي موضع من الملف. يرفض اختبار القيم التي تشبه الأسرار.
3. **الأداة غير الموسومة بالقراءة فقط كتابة، والكتابة تسأل الشخص دائمًا.** لا تُدرج أداة تحت `read` إلا
   بعد أن تتحقق من أنها تقرأ فقط، ولا تبقى كذلك إلا ما دامت أدوات الخادم لا تزال تطابق مراجعتك (القسم التالي).
4. **أصغر نطاق.** نطاقات القراءة أولًا؛ ولا نطاقات كتابة إلا عندما يحتاج الوكيل إلى تغيير شيء.
5. **بيانات الآخرين تُسمّى.** الأداة التي تعرض سجلات أشخاص آخرين أو تغيّرها تُدرج تحت `personal_data`.
6. **نص الخادم غير موثوق.** تقتطع المنصة وصف كل أداة عند 1,200 حرف وتزيل العبارات الشبيهة بالتعليمات
   قبل أن يقرأه النموذج. لا تنسخ أوصاف الخادم إلى `note`؛ اكتب بكلماتك.

كل أداة في `tools` تقع في صنف واحد بالضبط من `read` و`write`. وكل عنوان https وعام: لا عنوان IP ولا
`localhost` ولا اسم مضيف خاص أو داخلي.

## الملخص المراجَع

قد يغيّر الخادم أداة بعد مراجعتك لها: وسيطًا جديدًا، أو وصفًا جديدًا، أو سلوكًا مختلفًا خلف الاسم
نفسه. ولذلك لا تصحّ قائمة `read` عندك إلا للأدوات كما رأيتها. يجزّئ الفحص المباشر اسم كل أداة قراءة ووصفها
ومخطط مدخلاتها كما يقدّمها الخادم بالضبط، ويطبع ملخصًا واحدًا لها كلها. تلصقه في
`tools.reviewed_digest`.

في كل مرة يسرد فيها وكيلُ شخصٍ أدوات الخادم، تجزّئ المنصة أدوات القراءة من جديد. إذا بقي الملخص ملخصك،
فقراءاتك قراءات. وإذا تغيّرت أداة قراءة أو اختفت، عادت كل أداة في المُدخَل تُعدّ كتابة (ما لم يعلّمها
الخادم نفسه بأنها للقراءة فقط)، فيسأل كل استدعاء الشخص، ويُخبَر المصمِّم بأن الخادم تغيّر منذ
مراجعته. والأداة الجديدة غير الموجودة في مُدخَلك كتابة دائمًا. وإضافة أدوات كتابة على الخادم لا تُبطل مراجعتك.

عندما يحدث ذلك، شغّل الفحص المباشر من جديد، وانظر ما الذي تغيّر، وأرسل طلب سحب بالملخص الجديد.

## شغّل الفحوص دون اتصال

تُشغَّل هذه في مجموعة الاختبارات على كل مُدخَل، بلا شبكة:

```bash
.venv/bin/python -m pytest tests/connections -q
```

تفحص أن كل مُدخَل يُحلَّل وفق الصيغة، ولا يحمل قيمة تشبه الأسرار، ولا يسمّي إلا عناوين https عامة،
ويُدرج كل أداة في صنف واحد بالضبط، وأن أداة الفحص (probe) بين القراءات. إعداد مجموعة الاختبارات في
`CONTRIBUTING.md`.

إذا غيّرت الصيغة نفسها (`agentogami/connections.py`)، فاكتب المخطط من جديد وأرسله في commit:

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## شغّل الفحص المباشر

يتحدث الفحص المباشر إلى خادم المورّد بحساب الاختبار الخاص بك. هو سكربت وليس اختبارًا لأن مجموعة
الاختبارات تبقى دون اتصال.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

يشغّل الفحوص دون اتصال، ويسجّل الدخول بشيفرة تسجيل الدخول الخاصة بالمنصة (أو بمفتاحك)، ويسرد أدوات الخادم، ويستدعي
أداة الفحص، ثم يطبع:

- كل أداة يسردها الخادم، والصنف الذي يعطيه لها مُدخَلك، وهل يعلّمها الخادم بأنها للقراءة فقط؛
- هل أجابت أداة الفحص؛
- `reviewed_digest` لأدوات القراءة عندك. في أول تشغيل، تحقق من أن كل أداة قراءة تقرأ فقط، والصق الملخص في
  المُدخَل، ثم شغّل الفحص مرة أخرى. ينجح عندما تُقدَّم كل أداة مسرودة، وتجيب أداة الفحص، ويطابق الملخص.

عند تسجيل الدخول، يعود المتصفح إلى عنوان لمرة واحدة على جهازك (127.0.0.1، على منفذ يختاره النظام).
يبقى الرمز في ذاكرة السكربت ولا يُكتب ولا يُطبع. استخدم حساب اختبار لا يحمل بيانات عملاء حقيقيين.

## ما الذي تضعه في طلب السحب

- ملف المُدخَل فقط `agentogami/data/connections/<slug>.yaml`.
- مخرجات الفحص المباشر (لا تُظهر مفتاحًا ولا رمزًا)، وتاريخ تشغيله.
- سطر لكل أداة قراءة يقول لماذا تقرأ فقط، وسطر لكل أداة `personal_data` يقول بيانات من تمسّ.
- صفحة وثائق المورّد للخادم (هي نفسها `source`).

يشغّل مسؤول الصيانة الفحص المباشر من جديد قبل الدمج.

ينتهي المثال العملي أدناه بهذا النص بعد ملئه.

## مثال عملي

يمرّ هذا بمُدخَل واحد من أوله إلى آخره. "Example Bookings" مختلَق: غير موجود، وعناوينه تحت
`example.com` (المحجوز للأمثلة)، وملفه يعيش مع الاختبارات، في
`tests/connections/example_bookings.yaml`، لا في `agentogami/data/connections/` أبدًا. تقدّم مجموعة الاختبارات أدواته الثلاث
من خادم بديل صغير على جهازك، فما تراه أدناه هو ما تطبعه الفحوص فعلًا له. أما مُدخَلك أنت
فيوضع في `agentogami/data/connections/<slug>.yaml` ويُفحص مقابل خادم المورّد الحقيقي.

### ما الذي يمكن إضافته اليوم

اليوم يستطيع المُدخَل وصف خادم MCP بعيد يسجّل الشخص الدخول إليه (`auth.type: oauth`) أو يأخذ مفتاحًا
يلصقه الشخص (`auth.type: key`). يستطيع المصمِّم العثور على هذه المُدخلات وفتح بطاقة اتصالها، ويعمل الفحص المباشر
عليها. أما الأنواع الأخرى من الاتصال (واجهة ويب API عادية، وخادم يحتاج إلى عميل مسجَّل لدى المورّد
أولًا، وغيرها) فمتابَعة في القضايا العامة للمشروع. تقبل الصيغةُ المُدخَلَ من نوع آخر ويعرضه
بحث المصمِّم، لكن بطاقته لا تُفتح من الفهرس ولا يعمل الفحص المباشر عليه.

### 1. اكتب المُدخَل

اقرأ صفحة وثائق المورّد لخادم MCP عنده: عنوانه، وكيف يسجّل الشخص الدخول، والنطاقات التي يطلبها.
ثم اكتب الملف. اترك `reviewed_digest` الآن (يعطيك إياه الفحص المباشر في الخطوة 4)؛ والملف الكامل، كما يصير
بعد الخطوة 4، هو:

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

### 2. قرّر القراءة أو الكتابة لكل أداة

اقرأ وصف كل أداة ووسائطها كما يقدّمها الخادم (يسردها الفحص المباشر). لا تكون الأداة قراءةً إلا
إذا كان استدعاؤها لا يغيّر شيئًا في أي مكان: فلا تنشئ ولا تعدّل ولا ترسل ولا تحجز ولا تدفع ولا تحذف، ولا تبدأ
شيئًا يفعل ذلك. وإذا لم تكن متأكدًا فهي كتابة؛ والكتابة لا تسأل الشخص إلا قبل كل استدعاء، فخطؤك
يكلّف نقرة، بينما تكلّف القراءة الخاطئة تغييرًا لم يوافق عليه أحد.

في Example Bookings:

- `list_event_types` قراءة: تعيد أنواع الاجتماعات التي يمكن حجزها ولا تأخذ وسائط.
- `get_availability` قراءة: تعيد المواعيد الحرة لنوع اجتماع واحد؛ ووسيطها الوحيد يختار النوع فقط.
- `create_booking` كتابة: تحجز موعدًا، فتغيّر التقويم وتُعلم الشخص المحجوز له. وهي تأخذ اسمًا
  وعنوان بريد إلكتروني، فهي أيضًا في `personal_data`.

أداة الفحص قراءة لا تحتاج إلى وسائط، فيستطيع الفحص استدعاءها بلا شيء: هنا `list_event_types`.

### 3. شغّل الفحوص دون اتصال

```bash
.venv/bin/python -m pytest tests/connections -q
```

تنجح عندما يتبع كل مُدخَل، ومنه مُدخَلك، الصيغة والقواعد:

```text
............................................                            [100%]
44 passed in 4.71s
```

(يزيد العدد كلما أُضيفت مُدخلات وفحوص.) يسمّي الفشل المُدخَلَ والمشكلة، مثل
`reach.url is not an https address`.

### 4. شغّل الفحص المباشر والصق الملخص

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

في أول تشغيل لا يوجد ملخص يطابق بعد، فيطبع الفحص الملخص الذي ينبغي لصقه ولا ينجح:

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

تحقق من أن القائمة تطابق مُدخَلك وأن كل أداة وُسمت `read` تقرأ فعلًا فقط (الخطوة 2). ثم انسخ القيمة
الموجودة في سطر `reviewed_digest:`، مع `sha256:`، إلى `tools.reviewed_digest`، وشغّل الفحص من جديد:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

الملخص نفسه على كل جهاز للأدوات نفسها، فيحصل مسؤول الصيانة الذي يشغّل الفحص على السطر نفسه. وإذا غيّر
المورّد لاحقًا أداة قراءة، توقف الملخص عن المطابقة وصارت تلك الأدوات تسأل الشخص من جديد إلى أن يراجعها أحد
ويرسل الملخص الجديد.

### 5. افتح طلب السحب

يحتوي طلب السحب على ملف المُدخَل فقط. نصه بعد ملئه لـ Example Bookings:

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

## بعد ذلك

- هل أنت مستعد لإرساله؟ اقرأ [CONTRIBUTING.md](../../../CONTRIBUTING.md) لخطوات طلب السحب.
- شاهد كيف يستخدم الوكيل أدواته: [الأدوات المحكومة وMCP](../../MCP-AND-TOOLS.md).
