---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# البنية المعمارية وثوابت الحوكمة

لمن هذا الدليل: المساهمون والمراجعون الذين يحتاجون إلى خريطة النظام · 7 دقائق

تفصل Agentogami بين **هندسة الوكلاء بالمحادثة** (يتولاها Brain المقيم في [`clients/brain/`](../../../clients/brain)) و**حوكمة وقت التشغيل الحتمية** (تفرضها [`agentogami/kernel/`](../../../agentogami/kernel) و[`agentogami/hosts/`](../../../agentogami/hosts)).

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

## دورة حياة الموافقة على الكتابة والتنفيذ مع منع التكرار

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

## المساعدون (التفويض)

المساعد هو تشغيل فرعي يبدؤه الأصل بالأداة `delegate`. يوضّح [كيف يعمل الوكيل هنا](../../HOW-AN-AGENT-WORKS.md) موضع ذلك في الدور الواحد. ويعرض هذا القسم القواعد.

**إعلان المساعدين.** يسرد الوكيل مساعديه في `agent.yaml` ضمن `capabilities.delegation.helpers` (اسم ووصف وتعليمات لكل مساعد) ويضبط `limits.max_depth: 1`. ولا يكتب مواصفات الأبناء ولا حدودهم. يشتق المحرّك مواصفة كل مساعد من مواصفة الأصل ويثبّتها بالتجزئة (`agentogami/hosts/designed_delegation.py`). وترفض قاعدة التركيب `designed-helpers` أي مواصفة تضبط `allowed_specs` أو `max_concurrent` أو `sublimit` أو `timeout_s` يدويًا (`agentogami/kernel/compose/validation.py`).

**ما يتلقاه المساعد.**

- نص واحد هو الوسيط `input` في الاستدعاء، داخل جلسة جديدة بلا سجل (`agentogami/kernel/runtime/children.py`).
- نماذج الأصل وسياسته وعملة ميزانيته، مع تعليمة بأن يرد بتقرير قصير.
- قدرات البحث في المعرفة والويب والمتجر فقط، وأدوات القراءة فيها فقط. ليس للمساعد مهارات ولا خوادم MCP ولا ذاكرة ولا مهام ولا تنفيذ شيفرة، ولا مساعدون خاصون به (`limits.max_depth: 0`). والأدوات `create_schedule` و`set_auto_resume` و`memory_write` و`memory_edit` محظورة في كل تشغيل فرعي (`agentogami/capabilities/delegation/scope.py`).
- الشخص نفسه الذي يخدمه الأصل، وGateway وDispatch نفسهما. تُقبل طلبات المساعد إلى النماذج وتُسجَّل، ويُرخَّص لاستدعاءات أدواته، كما في أي تشغيل آخر.

**ما يعود.** ينتظر استدعاء `delegate` في الأصل المساعدَ ويتلقى إيصالًا: معرّف تشغيل المساعد وحالته ومخرجه وأي مخرج جزئي والحد الذي بلغه وعملياته غير المحسومة (`child_outcome` في `agentogami/kernel/runtime/children.py`). يُقتطع الرد عند 2,000 رمز (token). والإيصال نص غير موثوق: يصل إلى طلب الأصل التالي داخل كتلة `<untrusted_tool_result>`، كما تصل صفحة ويب (`agentogami/kernel/dispatch/children.py` و`agentogami/kernel/context/tail.py`). المساعد يقرأ فقط، فأي تغيير يقترحه هو استدعاء جديد من الأصل، ويمر هذا الاستدعاء عبر Dispatch والسياسة كأي استدعاء آخر.

**العمق والحدود.**

- العمق 1. يجوز للأصل عند العمق 0 أن يبدأ مساعدًا. ولا يجوز للمساعد أن يبدأ مساعدًا (`agentogami/kernel/dispatch/children.py` و`agentogami/capabilities/delegation/scope.py`).
- يُفتح حتى 3 مخصصات مساعدين للأصل الواحد (`allocate_child` في `agentogami/kernel/budget/children.py`). والأداة `delegate` تتابعية، فعمليًا يكون للأصل مساعد واحد في كل مرة.
- يحصل كل مساعد على 30 بالمئة كحد أقصى من حدود تشغيل الأصل: طلبات النموذج واستدعاءات الأدوات والزمن الفعلي وحالات الرفض والإنفاق. والحد الأدنى 3 طلبات نموذج واستدعاء أداة واحد. ويُقيَّد ذلك بما بقي في شجرة التشغيل، ويُحتفظ بطلب نموذج واحد لإجابة الأصل نفسه. ولا يأخذ المساعد أكثر مما تسمح به مواصفته.
- يحتفظ الأصل باحتياطي قدره 10 بالمئة من ميزانيته. يُحجز إنفاق المساعد من مخصص الأصل عند بدء المساعد. وإذا كان الحجز سيخترق الاحتياطي، يتوقف الاستدعاء بالحالة `limit_reached(budget)` (`agentogami/kernel/budget/children.py`).
- لا يتجاوز موعد انتهاء المساعد موعد الأصل أبدًا.
- يؤدي إلغاء تشغيل إلى إلغاء شجرته كلها، بما فيها المساعدون (`cancel` في `agentogami/kernel/runtime/lifecycle.py`).
- الأرقام صفوف في [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md).

**البحث المعمّق.** الأداة `deep_search` مساعد ثابت لا يملك إلا أدوات الويب. وهي متاحة فقط في ملف التعريف `research` ضمن نشر `dev` (`agentogami/hosts/deep_search.py`). تعيد تقريرًا موثّق المصادر، ولا يقبل المحرّك التقرير إلا إذا كانت مصادره مما استشهد به تشغيل المساعد فعلًا. ونتيجتها نص غير موثوق أيضًا.

---

## حدود الحزم المفروضة (`.importlinter`)

يفحص [`.importlinter`](../../../.importlinter) 22 عقدًا معماريًا في كل تشغيل لـ CI:

1. **`agentogami.contracts` و`agentogami.api`:** عقود ورقية بإصدارات (ملفات golden وفحوص semver في `tests/contracts/`). لا تستورد أي مكوّن داخلي من وقت التشغيل، ولا أي إطار ويب، ولا أي SDK لمزوّد.
2. **`agentogami.kernel`:** يركّب `AgentSpec` و`DeploySpec` على PydanticAI (`compose`)، ويلائم السياق (`context`)، ويقبل طلبات النموذج ويوجّهها (`gateway`)، ويصنّف الأدوات ويرخّص لها (`dispatch` و`policy` و`budget`)، ويحفظ الحالة (`state` و`events`). **وحدها `agentogami.kernel.gateway` يجوز لها استيراد SDK المزوّدين (`anthropic` و`openai` و`google`).**
3. **`agentogami.capabilities` و`agentogami.adapters`:** استرجاع هجين يجمع pgvector وBM25 المعجمي (مع تطبيع الفارسية والعربية، وOCR اختياري عبر Tesseract/PDFium)، وبيئة معزولة لتنفيذ الشيفرة في Docker، ومحوّلات HTTP/SQL/MCP محروسة للخروج، ومحلّلات أسرار الخزنة.
4. **`agentogami.hosts`:** مضيف ASGI واحد، وعامل في الخلفية، ومشغّل الاختبار الذاتي للجودة، ومشرف الحاوية المستقلة الواحدة، وقنوات التسليم `/v1` و`/mcp` والودجت.
5. **`clients/brain`:** حزمة مهندس الذكاء الاصطناعي المقيم، مبنية فقط فوق `agentogami.api`. **لا تستورد الحزمة الجذرية `agentogami` الحزمة `brain` أبدًا.**

---

## ثوابت الهندسة الاثنا عشر

1. **لا تُضبط البوابات إلا بأحداث HTTP بشرية متحقَّق منها:** لا يستطيع نموذج ولا أداة ولا عميل MCP ولا مساعد أن يعلّم عمله بأنه مؤكَّد أو موافَق عليه.
2. **لا يكتب Brain حقيقة الآلة أبدًا:** يسجّل المحرّك حالة البناء ونسب نجاح الاختبار الذاتي وحالة التشغيل وإنفاق الرموز مما جرى تشغيله فعلًا.
3. **ترتبط التأكيدات بتجزئة SHA-256 للمحتوى:** إذا تغيّر اقتراح أو وسيط أداة ولو بمقدار بايت واحد، بطلت الموافقة السابقة.
4. **الأسرار مراجع في الخزنة:** تحمل الموجّهات والمواصفات والسجلات والأحداث والتصديرات `{secret: name}`، لا بيانات اعتماد خامًا أبدًا.
5. **نقاط اختناق وحيدة:** كل استدعاء نموذج يمر عبر **Gateway**، وكل استدعاء أداة يمر عبر **Dispatch**.
6. **قبول الكتابة ذريًا وبلا إعادة عمياء:** لا تُنفَّذ الكتابة إلا بترخيص ساري وموافقة غير منتهية على الوسائط نفسها وحجز من الميزانية ونيّة دائمة مثبتة. وإذا كانت النتيجة مجهولة، يتوقف التشغيل بدل أن يعيد المحاولة عمياء.
7. **جدول واحد، كاتب واحد:** لكل جدول في قاعدة البيانات وحدة كاتبة واحدة مالكة له، تفرضها تثبيتات AST digest في `tests/kernel/state/`.
8. **تبقى خصوصيات المزوّدين داخل Gateway:** تُصنَّف الأخطاء بنيويًا، لا بمطابقة نصوص هشّة خارج Gateway.
9. **الوكلاء إعدادات وأدوات مجال:** لا تُنشئ فرعًا من المحرّك لحالة استخدام؛ الإعدادات المسبقة و`agent.yaml` هي التي تحدد السلوك.
10. **عقود عامة بإصدارات:** تحمل الحقول المضافة قيمًا افتراضية؛ وتُفشل التغييرات الكاسرة في الصيغة أو العقد الاختبارَ `tests/test_contract_semver.py`.
11. **كل قيمة افتراضية تعود إلى [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md):** موسومة بـ `OBSERVED` أو `PROPOSED` أو `NET-NEW` ومتحقَّق منها بـ `tests/test_config_conformance.py`.
12. **ترحيلات إلى الأمام فقط:** رأس Alembic واحد خطي (تحقق منه بـ `alembic heads`)، وبلا سكربتات `downgrade`، وتغييرات DDL إضافية متوافقة مع الإصدارات الأقدم لتمكين التراجع بلا انقطاع.

## بعد ذلك

- [كيف يعمل الوكيل هنا](../../HOW-AN-AGENT-WORKS.md): دور واحد، خطوة بخطوة.
- [المعاملات المرجعية](../../REFERENCE-PARAMETERS.md): كل قيمة افتراضية وكل حد.
- [CONTRIBUTING.md](../../../CONTRIBUTING.md): كيف تغيّر الشيفرة وفق هذه القواعد.
