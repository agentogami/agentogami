---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# كيف يعمل الوكيل هنا

لمن هذا الدليل: المطوّرون الذين يعرفون حلقات الوكلاء في إطار عمل آخر · 16 دقيقة

يتتبع هذا الدليل دورًا واحدًا من المحادثة عبر المحرّك. ثم يجيب عن الأسئلة التي يسألها المطوّر بعد ذلك: ماذا يرى النموذج، وما المساعد، وماذا يحدث بينما ينتظر تشغيل، ومن يحق له الموافقة على كتابة.

كُتب لقارئ يعرف أصلًا كيف تعمل حلقة الوكيل في إطار عمل آخر. المسارات تبدأ من جذر المستودع. كل عبارة تسمّي الملف الذي ينفّذها، ويسمّي القسم 6 الاختبار الذي يثبت كل ضمان.

## الوكيل في هذا الدليل

الوكيل مجلد فيه نوعان من الملفات. يقول `agent.yaml` ما هو الوكيل. وأدوات Python هي ما يستطيع فعله. أصغر مثال هو `examples/assist_minimal/`:

```yaml
spec_version: 1
name: assist-minimal
version: "0.1.0"
profile: assist
models:
  main: { model: "anthropic:claude-sonnet-4-6", max_output_tokens: 1000 }
instructions: "You are a helpful assistant. When asked how long a text is, call the text.word_count tool and report the number it returns."
tools:
  modules: [tools]
limits:
  per_run: { model_requests: 10, tool_calls: 10, active_time_s: 120.0 }
budget: { mode: brake, currency: USD, per_run: 0.50 }
```

مكان تشغيل الوكيل، والمزوّدون الذين يستخدمهم، وأين تقيم مفاتيحه، كلها في `examples/assist_minimal/deploy/dev.yaml`، لا في `agent.yaml` أبدًا. والأداة دالة async واحدة معلَّمة بـ `@tool(ToolSpec(...))` (`examples/assist_minimal/tools.py`). لفحص المجلد:

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

لا تبني وكيل PydanticAI بنفسك أبدًا. يبنيه `agentogami/kernel/compose/composer.py` من المواصفة. ويثبّت `agentogami/kernel/compose/engine.py` أجزاءه: قدرة Dispatch في الخارج، وحارس النموذج في الداخل، ونموذج محكوم من Gateway. وعندما يبدأ التشغيل، يتحقق وقت التشغيل من أن الوكيل الذي بين يديه هو الذي بناه compose، ويرفض أي وكيل غيره (`agentogami/kernel/runtime/lifecycle.py`).

يبدأ العميل تشغيلًا عبر HTTP. يعيد `POST /api/sessions/{session_id}/runs` مع `input` و`request_key` معرّف تشغيل. ويعيد `GET /api/runs/{run_id}` حالته ونتيجته (`agentogami/hosts/api.py`).

## 1. دور واحد، خطوة بخطوة

```text
message
  |
  v
start: dedupe, one live run per session, run row written
  |
  v
+-> build the request: layers 1 to 8                    (section 2)
|     |
|     v
|   gateway: fit, admit and commit, send, settle        every model call
|     |
|     v
|   store the response and its tool calls               before any tool runs
|     |
|     v
|   each tool call: dispatch                            every tool call
|     validate, prepare, policy, token, run, record
|     |
|     v
|   store the results and the next request
+---+  the model called tools: go round again
    |
    v
  no tool call: the answer ends the turn
  (or a limit, a cancel, an error, or a wait: section 4)
```

**1. يبدأ التشغيل.** يكتب `Runtime.start` (`agentogami/kernel/runtime/lifecycle.py`) التشغيل في وحدة عمل واحدة. مفتاح الطلب نفسه مع المتن نفسه هو التشغيل نفسه، فالعميل الذي ضاع رده يستعيد تشغيله. وللجلسة تشغيل حي واحد على الأكثر. ويحمل سطر التشغيل نطاقه: الأدوات التي يجوز له استدعاؤها وحدوده وموعد انتهائه. ويطالب عامل (`agentogami/hosts/worker.py`) بالتشغيل بعقد إيجار (lease) ويقوده. يجدد العقد كل 10 ثوانٍ، ومدة العقد 30 ثانية (`agentogami/hosts/settings.py`).

**2. يُبنى الطلب** من المواصفة والسجل المخزَّن، في ثماني طبقات (القسم 2).

**3. تقبل Gateway الطلب وتسجّله.** تنفّذ `GovernedModel.request` (`agentogami/kernel/gateway/model.py`) هذه الخطوات بالترتيب:

- تجد التشغيل. الطلب الذي لا تشغيل له يُرفض ولا يُرسل أبدًا.
- تلائم الطلب مع نافذة النموذج. الطلب الذي لا يتسع ينهي التشغيل بالحالة `limit_reached(context)` قبل حجز أي شيء.
- تقبل الطلب. يحجز `Budget.admit` (`agentogami/kernel/budget/brake.py`) أسوأ تكلفة محتملة من صفوف ميزانية التشغيل، ويعدّ طلب النموذج، ويفحص الموعد النهائي والزمن الفعال. يُثبَّت هذا في معاملته الخاصة قبل الإرسال. ويؤدي الرفض إلى إيقاف تطلقه النواة، لا إلى خطأ مزوّد قد يعيد SDK محاولته.
- ترسل الطلب مع معرّف المحاولة في ترويسة. لا تكون أي معاملة مفتوحة أثناء الاستدعاء.
- تسوّي الحساب من الاستخدام الذي تبلّغ عنه الاستجابة، في معاملة جديدة. وعندما تكون النتيجة مجهولة، كانتهاء مهلة أو انقطاع بث، يبقى الحجز كله.

وإعادة المحاولة والمسارات الاحتياطية من شأن Gateway أيضًا. هناك 3 محاولات على الأكثر لكل نموذج، وكل إعادة محاولة أو مسار احتياطي محاولة جديدة تُقبل من جديد (`agentogami/kernel/gateway/retry.py`). ويُبنى عملاء المزوّدين بـ `max_retries=0` (`agentogami/kernel/gateway/build.py`). لا وحدة أخرى تستورد SDK مزوّد (`.importlinter`).

**4. يجيب النموذج، وتُخزَّن الإجابة أولًا.** يُبثّ النص إلى المشاهدين فور وصوله (`agentogami/kernel/runtime/execution.py`). وقبل أن تعمل أي أداة، يخزّن وقت التشغيل الاستجابة وصفًّا لكل استدعاء أداة، ويعدّ الاستدعاءات مقابل حد التشغيل ويجري فحص انعدام التقدم، كل ذلك في تثبيت (commit) واحد (`_frontier` في `agentogami/kernel/runtime/lifecycle.py`). وإذا ماتت العملية بعد هذه النقطة، فالاستجابة المخزَّنة هي ما حدث.

**5. يمر كل استدعاء أداة عبر Dispatch.** تغلّف `KernelToolCapability` (`agentogami/kernel/dispatch/capability.py`) كل استدعاء أداة. وتفعل لكل استدعاء ما يلي:

1. إذا توقف التشغيل، يُتخطى الاستدعاء مع إشعار.
2. يجب أن تكون الأداة في السجل (`agentogami/kernel/dispatch/registry.py`). الأداة التي لا إعلان لها تُرفض، ويتلقى النموذج خطأ.
3. يُتحقق من الوسائط وفق نموذج مدخلات الأداة. والفشل إعادة محاولة محسوبة للنموذج.
4. يُبحث عن الاستدعاء بمعرّف تشغيله ومعرّف استدعائه، فالاستدعاء المعاد يجد عمليته المخزَّنة.
5. يُجهَّز الاستدعاء: وسائط قانونية وملخص (digest) ومعرّف عملية (`agentogami/kernel/dispatch/prepare.py`).
6. تقرر السياسة السماح أو السؤال أو الرفض (Allow أو Ask أو Deny). تفوز القاعدة الأشد، والخطأ رفض (`agentogami/kernel/policy/evaluation.py`). الرفض هو نتيجة الاستدعاء ويُحسب ضمن حد الرفض للتشغيل.
7. تُقيَّد القراءة بالأقل من مهلة الأداة والزمن المتبقي للتشغيل. ويُصدَر رمز للاستخدام مرة واحدة لهذا الاستدعاء وهذه الوسائط بالضبط (`agentogami/kernel/dispatch/ledger.py`). ولا يعمل متن الأداة إلا إذا كان يحمل الرمز (`agentogami/kernel/dispatch/guard.py`).
8. تمر الكتابة أولًا عبر معاملة قبول واحدة (`agentogami/kernel/dispatch/admission.py`). وتصفها الأقسام 4 إلى 6.
9. تُسجَّل النتيجة قبل أن تُعرض على النموذج.

**6. تعود النتيجة.** النتيجة التي تتجاوز حد حجم الأداة تُخزَّن، ويتلقى النموذج كتلة `<persisted-output>` تسمّيها (`agentogami/kernel/dispatch/spill.py`). وقبل الطلب التالي، يثبّت وقت التشغيل نقطة حفظ: نتائج الأدوات والطلب التالي والزمن المستخدم وعدّادات الرفض (`_checkpoint` في `agentogami/kernel/runtime/lifecycle.py`). ثم تدور الحلقة من جديد من الخطوة 2.

**7. تنتهي الحلقة.** يصبح التشغيل `completed` عندما يجيب النموذج دون استدعاء أداة. وينتهي أيضًا عندما يبلغ حدًا (`LimitReason` في `agentogami/contracts.py`: `budget` و`model_requests` و`tool_calls` و`active_time` و`deadline` و`context` و`denials` و`no_progress`)، أو عندما يُلغى، أو عندما يفشله خطأ، أو عندما ينتظر (القسم 4). وعند حدَّي طلبات النموذج واستدعاءات الأدوات يرسل المحرّك طلبًا أخيرًا بلا أدوات، ليستطيع النموذج كتابة ملخص (`agentogami/kernel/budget/summary.py`). أما التوقفات الأخرى (المال والزمن والرفض وانعدام التقدم) فلا طلب أخير معها.

## 2. طبقات السياق، وما الذي يُخزَّن مؤقتًا

يُجمَّع كل طلب بهذا الترتيب، والجزء الثابت أولًا (`agentogami/kernel/context/layers.py`):

| الطبقة | ما تحتويه | أين |
|---|---|---|
| 1 | تعليمات المنصة: من هو الوكيل، وقواعد استخدام الأدوات، وقاعدة المحتوى غير الموثوق، والصدق في ذكر الحدود. ثابت في الإصدار. | `agentogami/kernel/context/layers.py` |
| 2 | تعليمات ملف التعريف: نص واحد لكل ملف تعريف. | `agentogami/kernel/context/layers.py` |
| 3 | حقل `instructions` في `agent.yaml` كما هو. وبعده كتلة إرشاد لكل قدرة مفعّلة وكتلة MCP عندما تسرد المواصفة خادمًا. | `agentogami/capabilities/guidance.py`، `agentogami/kernel/compose/mcp.py` |
| 4 | أسماء المهارات وأوصافها. | `agentogami/capabilities/skills/loader.py` |
| 5 | تعريفات الأدوات: الأدوات التي يسمح بها نطاق التشغيل، مرتبة بالاسم. | `agentogami/kernel/context/tools.py` |
| 6 | السجل، يملكه الخادم. | `agentogami/kernel/context/pairs.py` |
| 7 | نتائج الأدوات الموسومة بغير موثوقة، مغلَّفة بوصفها بيانات، والحالة المتقلبة الخاصة بالعميل. | `agentogami/kernel/context/tail.py`، `agentogami/kernel/context/volatile.py` |
| 8 | إشعار انعدام التقدم ما دامت السلسلة قائمة، وكتلة حالة بما بقي من حدود التشغيل حيث تكون مفعّلة. | `agentogami/kernel/context/tail.py` |

لا تخفي الطبقة 5 إلا الأدوات عن النموذج. أما استدعاء أداة مخفية فيصل إلى Dispatch، الذي يرفضه ويحسبه.

في الطبقة 6 تُحفظ استدعاءات الأدوات ونتائجها أزواجًا كاملة: لا يغادر طلب باستدعاء ينقص نتيجته (`agentogami/kernel/context/pairs.py`). وتُقصَّر نتائج الأدوات القديمة، وتبقى الأصول المخزَّنة سليمة (`agentogami/kernel/context/shortening.py`). والوكيل الذي يعلن دور نموذج `summarizer` تُلخَّص أدواره الأقدم أيضًا عندما يتجاوز الطلب 75 بالمئة من نافذة النموذج، أو 50 بالمئة للنوافذ التي تبلغ 512,000 رمز أو أكثر (`agentogami/kernel/context/planning.py`، `agentogami/kernel/compose/compaction.py`).

تغلّف الطبقة 7 كل نتيجة لأداة غير موثوقة بكتلة `<untrusted_tool_result>` تخبر النموذج أنها بيانات لا تعليمات. تُوضع الوسمة على نسخة الطلب. أما النتيجة المخزَّنة فلا تتغير.

ما الذي يُخزَّن مؤقتًا:

- الطبقات 1 إلى 5 لا تحمل وقتًا ولا معرّفًا ولا حالة لكل خطوة. تعطي مواصفة واحدة البايتات نفسها في كل طلب (`agentogami/kernel/context/layers.py`).
- على صيغة Anthropic، تضع Gateway علامة تخزين مؤقت على موجّه النظام، وهو يغطي أيضًا تعريفات الأدوات، وعلى أحدث ثلاث رسائل مستخدم. أربع علامات هي حد المزوّد (`agentogami/kernel/gateway/cache.py`). وإعداد `cache` لكل نموذج في ملف النشر هو `auto` أو `on` أو `off`. يعلّم `auto` الطلبات إلى واجهة المورّد نفسه فقط. وليس في صيغة OpenAI علامات، فترسل Gateway بدلًا منها `prompt_cache_key` لكل محادثة.
- للنشر عمر علامة واحد، `5m` افتراضيًا أو `1h`. التشغيل الذي لا ينتظره شخص، مثل مساعد أو مشغِّل (trigger) أو مهمة، يستخدم `5m` دائمًا. والدور ذو الاستخدام الواحد مثل المقيِّم أو الملخِّص لا يرسل علامات (`agentogami/kernel/gateway/cache.py`).
- النص الذي تنص عليه الطبقتان 7 و8 يُخزَّن مع الطلب الذي نصّ عليه، ويرسله كل طلب لاحق من جديد في المكان نفسه. ولا يُنصّ عليه من جديد إلا عندما يتغير (`agentogami/kernel/context/tail.py`، `agentogami/kernel/events/stated.py`). وبذلك لا تتغير بايتات السجل من خطوة إلى أخرى.
- بعض تغييرات البادئة مقصودة: ملخص، أو نتيجة قديمة مقصَّرة، أو قائمة أدوات جديدة. ولا ترسل Gateway أبدًا كتلة تفكير كُتبت تحت بادئة أخرى (`agentogami/kernel/gateway/thinking.py`).

## 3. المساعد

المساعد تشغيل ثانٍ يبدؤه استدعاء أداة في التشغيل الأول. الأداة هي `delegate` (`agentogami/kernel/dispatch/children.py`). يسرد الوكيل مساعديه في `agent.yaml` ضمن `capabilities.delegation.helpers`، لكل منهم اسم ووصف وتعليمات، ويضبط `limits.max_depth: 1`. يستدعي الأصل `delegate` باسم مساعد واحد ونص واحد هو `input`.

**ما يتلقاه.** ذلك النص فقط. يبدأ المساعد في جلسة جديدة بلا سجل (`agentogami/kernel/runtime/children.py`). ويشتق المحرّك مواصفته من مواصفة الأصل: النماذج والسياسة وعملة الميزانية نفسها، وقدرات البحث في المعرفة وقراءة الويب والمتجر فقط، وتعليمة بأن يرد بتقرير قصير (`agentogami/hosts/designed_delegation.py`). ويعمل بصفة الشخص نفسه، بنطاق أضيق: أدوات قراءة فقط، وحصة من حدود الأصل، وموعد انتهاء لا يتجاوز موعد الأصل. وتمر استدعاءات نماذجه وأدواته عبر Gateway وDispatch نفسيهما. والحدود في `docs/ARCHITECTURE.md`.

**ما يعود.** النص النهائي للمساعد، في إيصال فيه معرّف تشغيله وحالته ومخرجه وأي مخرج جزئي والحد الذي بلغه إن وُجد (`child_outcome` في `agentogami/kernel/runtime/children.py`). ينتظره استدعاء أداة الأصل.

**لماذا التقرير نص غير موثوق.** يقرأ المساعد مواد لا يراها الأصل أبدًا، مثل صفحات الويب والمستندات. وقد تحتوي هذه المواد على نص يحاول إعطاء أوامر. والتقرير بيانات. تعلن أداتا الأبناء كلتاهما، `delegate` و`deep_search`، نتيجتهما `untrusted` (`agentogami/kernel/dispatch/children.py`). ويغلّف طلب الأصل التالي التقرير بكتلة `<untrusted_tool_result>` نفسها التي يغلّف بها أي نص مسترجَع (`agentogami/kernel/context/tail.py`). ويخبر وصفُ الأداة `delegate` نفسُه الأصلَ بأن التقرير رواية المساعد، ويجب فحصه قبل تمريره (`agentogami/hosts/designed_delegation.py`). والاختبار هو `tests/kernel/runtime/test_child_tool.py`.

البحث المعمّق مسار للتطوير فقط اليوم. هو مساعد ثابت واحد بأدوات ويب فقط، على ملف التعريف `research` في نشر `dev`. ولا يُقبل تقريره إلا إذا كانت مصادره مما استشهد به تشغيل المساعد فعلًا (`agentogami/hosts/deep_search.py`).

## 4. ماذا يحدث بينما ينتظر تشغيل

**انتظار موافقة.** عندما تقول السياسة Ask، يثبّت Dispatch صف عملية وصف موافقة، ثم يرفع `ApprovalRequired` من SDK (`agentogami/kernel/dispatch/capability.py`، `agentogami/kernel/policy/requests.py`). ينهي التشغيل مقطعه بالحالة `waiting_approval` ويتخلى عن عامله (`agentogami/kernel/runtime/lifecycle.py`). لا شيء ينتظر في الذاكرة. يسرد شخص البطاقات بـ `GET /api/approvals` ويبتّ في واحدة بـ `POST /api/approvals/{approval_id}` (`agentogami/hosts/approval_routes.py`). وعندما يُبتّ في آخر موافقة معلّقة للتشغيل، يُعلَّم التشغيل للاستئناف ويطالب به عامل (`approvals_decided` في `agentogami/kernel/runtime/lifecycle.py`). وتعود القرارات من صفوف مخزَّنة، لا من نص النموذج أبدًا (`agentogami/kernel/runtime/approval_resume.py`). ثم يمر كل استدعاء موافَق عليه عبر القبول. والموافقة التي لا يبتّ فيها أحد تنتهي صلاحيتها، والتشغيل الذي يتجاوز موعده ينتهي بالحالة `limit_reached(deadline)` (`sweep_approvals` و`sweep_deadlines` في الملف نفسه).

**انتظار شخص.** الوكيل الذي يحتاج إلى إجابة ينهي دوره بسؤال بوصفه مخرجه: حتى خمسة أسئلة، وحتى أربعة خيارات لكل سؤال (`agentogami/kernel/compose/questions.py`). يكتمل الدور. ويبدأ رد الشخص تشغيلًا جديدًا في الجلسة نفسها. والتسليم إلى الموظفين (`agentogami/capabilities/handoff/descriptor.py`) يعمل كالموافقة: ينتظر التشغيل حتى يتولى الموظفون الحالة أو يغلقوها.

**بعد انهيار.** يُبقي العامل عقده حيًا ما دام يعمل. وعندما تموت العملية ينتهي العقد ويستعيد الماسح التشغيل: يزيد الجيل بواحد، فتُرفض كتابات العامل القديم اللاحقة، وتصبح الحالة `interrupted` (`recover` في `agentogami/kernel/runtime/lifecycle.py`، `agentogami/kernel/runtime/lease.py`).

ثم ينظر الماسح في كل كتابة قُبلت ولا نتيجة مسجَّلة لها (`agentogami/kernel/dispatch/reconciliation.py`). ولا يعيد إرسال كتابة كهذه عمياء أبدًا. ويعتمد ما يفعله على صنف أثر الأداة (`EffectClass` في `agentogami/contracts.py`، `agentogami/kernel/dispatch/followup.py`):

| صنف الأثر | كتابة نتيجتها مجهولة |
|---|---|
| `WRITE_IDEMPOTENT` | يُعاد إرسال الاستدعاء نفسه بمفتاح منع التكرار (idempotency key) نفسه، ضمن النافذة التي تعلنها الأداة فقط. |
| `WRITE_RECONCILABLE` | يعمل `lookup_outcome` الخاص بالأداة أولًا. ولا يتبعه إرسال إلا إذا أظهر البحث أن الكتابة لم تحدث. |
| `WRITE_UNSAFE` | تصبح العملية `unknown`. ولا يُعاد إرسال شيء. |

الكتابة التي تبقى مجهولة تضع التشغيل في `needs_reconciliation`، ولا يمضي من تلقاء نفسه. يسجّل شخص يحق له التصرف في مساحة عمل التشغيل القيمة `applied` أو `not_applied` (`POST /api/operations/{op_id}/resolve`، `agentogami/hosts/unknown_routes.py`). ويستطيع المشغِّل فعل الشيء نفسه بـ `agentogami reconcile`. والتسجيل دليل فقط: لا يُرسَل شيء.

الاستئناف طلب صريح، `POST /api/runs/{run_id}/resume` (`agentogami/hosts/api.py`). يحمّل الطلب التالي رسائل التشغيل المخزَّنة ويواصل. والاستدعاء الذي أجراه النموذج ولم يجب عنه Dispatch يمر عبر Dispatch من جديد بوصفه استدعاءً جديدًا. تعمل القراءة من جديد. وتُقيَّم الكتابة بوصفها استدعاءً جديدًا. والعملية التي ثُبّتت أصلًا تعيد نتيجتها المخزَّنة. ولا تُختلق نتيجة أبدًا.

## 5. الموافقات: أين تقع، وبماذا ترتبط، ومن يمنحها

**أين تقع.** الموافقة ليست علَمًا على حلقة النموذج ولا شيفرة داخل أداة. هي تقع في Dispatch والسياسة، بين استدعاء النموذج ومتن الأداة. ولا يرى متن الأداة أبدًا استدعاءً لم يُقبل. ولا يستخدم المحرّك مفاتيح الموافقة الخاصة بـ SDK، لأنها كانت ستؤجل الاستدعاء قبل أن يتمكن Dispatch من النظر فيه (`AGENTS.md`). وهناك ثلاثة أجزاء:

1. القرار. يعيد `evaluate` القيمة Ask عندما تسأل قاعدة `approval` في الأداة (`ApprovalAlways`، أو `ApprovalWhen` مع شرط على الوسائط)، أو عندما يكون صنف أثر الأداة مجهولًا (`agentogami/kernel/policy/evaluation.py`).
2. البطاقة. يُثبَّت صف العملية (يكتبه Dispatch وحده) وصف الموافقة (تكتبه السياسة وحدها) قبل أن يتوقف التشغيل.
3. الاستخدام. تُستهلك الموافقة داخل معاملة القبول، مع الحجز من الميزانية والنية المثبتة (`agentogami/kernel/dispatch/admission.py`، `agentogami/kernel/policy/consume.py`).

**بماذا ترتبط.** يحمل صف الموافقة معرّف العملية وإصدار الأداة وصاحب الطلب وقاعدة المراجِع وموعد انتهاء لا يتجاوز موعد التشغيل وملخصًا (digest). والملخص تجزئة SHA-256 للعميل والجهة والأداة وإصدارها والوسائط القانونية والمورد والشروط المسبقة (`action_digest` في `agentogami/kernel/dispatch/prepare.py`). عند القبول، يقارن `consume` كلًّا من هذه بالاستدعاء الموشك على العمل. وأي عدم تطابق يُرفض. وتُستخدم الموافقة مرة واحدة. وترسل شاشة المراجِع ملخص ما عرضته، والملخص المختلف تعارض لا يغيّر شيئًا (`agentogami/kernel/policy/decisions.py`). والإصدار الجديد من الأداة يحلّ محل الموافقات المعلّقة للإصدار القديم (`agentogami/kernel/policy/approval_lifecycle.py`).

**من يحق له منحها.** شخص له هوية مستخدم فقط. لا يستطيع نموذج ولا أداة ولا مساعد ولا خدمة، لأن مسار القرار يحتاج إلى bearer token لشخص ولا أداة تصل إليه (`agentogami/hosts/approval_routes.py`). وتُقرأ السلطة الحالية للنشر وقت القرار ومرة أخرى عند القبول (`agentogami/kernel/policy/decisions.py`، `agentogami/kernel/policy/consume.py`):

- يجب أن يملك الشخص دورًا تسمّيه قاعدة المراجِع في البطاقة، ولا يجوز أن يكون صاحب الطلب عندما تقول القاعدة `not_requester`.
- البطاقة لأداة من صنف التنفيذ، أو لأداة تحتاج إلى موظفي العميل، تحتاج إلى عضو من موظفي العميل.
- البطاقة التي أنشأها إيقاف انعدام التقدم لا يبتّ فيها إلا من طلب.
- في بعض الأدوات لا يبتّ في البطاقة إلا صاحب الطلب أو مسؤول.
- مراجِع واحد يقرر. والقاعدة التي تحتاج إلى عدة مراجعين تُرفض.

ويستطيع الموظفون أيضًا حفظ قاعدة توافق على الاستدعاءات المطابقة بالشيفرة، داخل معاملة القبول، حتى حد يومي. وهي تسري فقط على كتابات موصّلات الوكلاء المبنية والأدوات المخصصة والبريد الإلكتروني. والموافقة التي تكتبها تسمّي القاعدة لا شخصًا (`agentogami/kernel/policy/by_rule.py`).

## 6. ما الذي يضمنه المحرّك، والاختبار لكل ضمان

| الضمان | منفَّذ في | يثبته |
|---|---|---|
| كل استدعاء نموذج يُقبل ويُسجَّل قبل أن يُرسل. والقبول المرفوض لا يرسل شيئًا. وللإعادة والمسارات الاحتياطية والبث سجل محاولة خاص بكل منها. | `agentogami/kernel/gateway/model.py`، `agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py` (السجل موجود عند الإرسال؛ ولا إرسال عند الرفض)، `tests/conformance/test_a1_model_census.py` (كل طلب إلى مزوّد يطابق محاولة واحدة بالضبط) |
| لا يصل إلى المزوّد إلا Gateway. | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`، `tests/test_import_contracts.py` |
| كل استدعاء أداة يمر عبر Dispatch ويحمل رمزًا. والأداة التي لا إعلان لها لا تعمل أبدًا. | `agentogami/kernel/dispatch/capability.py`، `agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| كل كتابة تعمل بموافقة على وسائطها بالضبط وإصدار الأداة وصاحب الطلب. والوسيط المتغيّر أو الإصدار المتغيّر أو الموافقة المنتهية أو الاستخدام الثاني يُرفض، ويحدث الأثر مرة واحدة. | `agentogami/kernel/dispatch/admission.py`، `agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`، `tests/conformance/test_b1_durable_approval.py` (توقف، وقتل العملية، وإعادة تشغيل، وموافقة: تنفيذ واحد)، `tests/kernel/runtime/test_dispatch_admission.py` |
| لا يوافق إلا شخص يعرفه النشر حاليًا، بدور تسمّيه البطاقة. | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py` (`test_decision_uses_current_exact_authority`) |
| لا تُرسل كتابة غير مؤكدة من جديد عمياء أبدًا. وبعد رد ضائع أو انهيار تُحسم بالمفتاح نفسه أو ببحث أو بشخص، بحسب صنف الأثر. | `agentogami/kernel/dispatch/followup.py`، `agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`، `tests/conformance/test_b4_crash_points.py` |
| كاتب واحد لكل جدول. لا تكتب شيفرة النواة جدولًا إلا من الحزمة التي تملكه. | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`، `tests/kernel/state/test_state_writer_map_lint.py` |

يستطيع وكيل المطوّر نفسه تشغيل مجموعة الاختبارات المطابقة المرفقة في الحزمة على تركيبه الخاص بـ `agentogami test` (`agentogami/hosts/test.py`). ويشرح `CONTRIBUTING.md` الطريقة.

## بعد ذلك

- [البنية المعمارية](../../ARCHITECTURE.md): الحزم ونقاط الاختناق والقواعد الاثنتا عشرة.
- [الأدوات المحكومة وMCP](../../MCP-AND-TOOLS.md): اكتب أداة وموافقة.
- [المعاملات المرجعية](../../REFERENCE-PARAMETERS.md): كل قيمة افتراضية وكل حد.
