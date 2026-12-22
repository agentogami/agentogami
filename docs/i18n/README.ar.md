<div dir="rtl">

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

<p align="center"><sub>هذه الترجمة مسودة؛ لم يراجعها بعدُ متحدث أصلي للعربية. النسخة الإنجليزية هي المرجع.</sub></p>
<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->

<h3 align="center">صِف المهمة. تبني Agentogami وكيل الذكاء الاصطناعي لعملك وتختبره وتشغّله.</h3>

<p align="center">
  يحاورك مصمِّم ذكاء اصطناعي، ثم يبني الوكيل ويختبره ويطلقه على شكل صفحة محادثة وودجت لموقعك وواجهة API وخادم MCP.<br>
  الموافقات وحدود الإنفاق والأسرار يفرضها المحرّك، ولا تُترك للنموذج.
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>جرّب Agentogami Cloud</b></a> ·
  <a href="#البدء-السريع"><b>استضِف ذاتيًا بـ Docker</b></a> ·
  <a href="https://agentogami.github.io/agentogami/"><b>التوثيق</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="الترخيص: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="حالة CI"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- owner: replace DISCORD_INVITE_URL with the server's invite link -->
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center" dir="ltr"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <b>العربية</b>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio: بنى المصمِّم وكيل مساعدة لمتجر زهور، واجتاز 16 من 17 سؤال اختبار، وهو جاهز للإطلاق" width="100%">
  <br><sub>تتحدث إلى المصمِّم على اليسار. يبني الوكيل ويجري اختبارًا ذاتيًا ويعرض التقرير على اليمين. وأنت من يقرر متى يُطلَق.</sub>
</p>

## البدء السريع

تحتاج إلى Docker ومفتاح نموذج واحد، مثلًا من [OpenRouter](https://openrouter.ai).

**1. احصل على الشيفرة**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. شغّله**

```bash
docker compose up -d --wait
```

يشغّل هذا الأمر Studio والمصمِّم وPostgreSQL وخدمة الإطلاق (Go live)، ولا يعود إلا بعد أن يجيب Studio. يستخدم الصورة الجاهزة، أو يبنيها من نسختك إذا تعذّر سحبها. غيّرت الشيفرة؟ شغّل `docker compose up --build -d --wait`.

**3. افتح Studio وأضف مفتاحك**

افتح <http://127.0.0.1:8080> وسجّل الدخول بالرمز `agm-local-dev-token`. افتح **منطقة المشغِّل ← النماذج والمفاتيح** وأضف مفتاح نموذجك: يستخدمه المصمِّم فورًا ودون إعادة تشغيل. ثم صِف في المربع الوكيل الذي تريده، وسيتولى المصمِّم الباقي. وعندما يُبنى الوكيل اضغط **إطلاق**، فيعرض Studio صفحة محادثته، مثل <http://127.0.0.1:8100/chat>.

المنفذ 8080 مشغول؟ اضبط `STUDIO_PORT=8090` في ملف `.env` (انسخ [`.env.example`](../../.env.example)) وافتح المنفذ 8090. وقبل أن تشارك الخادم مع غيرك، اضبط هناك أيضًا `STUDIO_ACCESS_TOKEN` الخاص بك. مفاتيح النماذج وحد الإنفاق في اليوم الأول والإطلاق مشروحة في [الاستضافة الذاتية](https://agentogami.github.io/agentogami/ar/self-hosting/)؛ أما إعدادات النماذج الأخرى ومساحة عمل المطوّر ففي [دليل البدء السريع](https://agentogami.github.io/agentogami/ar/quickstart/).

## ما الذي تحصل عليه

| | | |
|---|---|---|
| **مصمِّم يبني لك**<br>يسألك عن عملك، ثم يكتب الوكيل ومعرفته وأسئلة اختباره. اطلب منه التغييرات بكلمات بسيطة. | **اختبار ذاتي قبل الإطلاق**<br>يشغّل المصمِّم الوكيل على أسئلة اختباره ويعرض عليك التقرير. والإطلاق نقرة منك. | **أربع طرق للوصول إلى وكيل قيد التشغيل**<br>صفحة محادثة تشاركها، وودجت لموقعك، وواجهة API بصيغة OpenAI، وخادم MCP لـ Claude أو Cursor أو VS Code. |
| **موافقات على الإجراءات**<br>الإجراء الذي يغيّر شيئًا ينتظر حتى يوافق شخص على معطياته بالضبط. وأي معطى يتغيّر يحتاج إلى موافقة جديدة. | **حدود الإنفاق**<br>يُفحص كل استدعاء للنموذج مقابل ميزانية قبل إرساله. لكل وكيل حد يومي وحد لكل إجابة. | **معرفة من موقعك وملفاتك**<br>تصبح صفحات الموقع والمستندات (PDF وWord ونص) معرفة قابلة للبحث، وتذكر الإجابات مصادرها. |
| **مهارات بالصيغة المفتوحة**<br>علّم الوكيل مهمة بمجلد نصوص بصيغة Agent Skills. تُفحص المهارة وتُثبَّت بتجزئتها، ولا تمنح أداة أبدًا. | **أي مزوِّد نماذج**<br>Anthropic وOpenAI وOpenRouter وGemini، أو نموذج محلي عبر Ollama أو vLLM أو LM Studio. بوابة واحدة (Gateway) تتولى إعادة المحاولات والنماذج الاحتياطية. | **الأسرار تبقى سرية**<br>تُخزَّن المفاتيح مشفّرة. تحمل الموجِّهات (prompts) والسجلات والتصديرات إشارةً إلى المفتاح لا قيمته أبدًا. |

## شاهده

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: صفحة المحادثة وودجت الموقع وواجهة API وMCP لوكيل قيد التشغيل، لكلٍّ منها عنوانه وحدوده"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="صفحة المحادثة العامة لوكيل قيد التشغيل وهو يجيب عن سؤال أحد العملاء"></td>
  </tr>
  <tr>
    <td><sub><b>استخدم وكيلك.</b> كل طرق الوصول إلى وكيل قيد التشغيل، مع عنوانها وحدودها، في صفحة واحدة.</sub></td>
    <td><sub><b>صفحة المحادثة.</b> ما يراه عملاؤك. لا يحتاجون إلى حساب.</sub></td>
  </tr>
</table>

## كيف تقارن بغيرها

لكل نهج مهمة يناسبها. وهذا موضع Agentogami بينها.

| | ما الذي تفعله | متى يناسب |
|---|---|---|
| **البناء يدويًا** (إطار عمل للوكلاء وشيفرتك الخاصة) | تكتب بنفسك حلقة الوكيل والأدوات والاختبارات والاستضافة وضوابط الأمان. | تريد تحكمًا كاملًا ولديك مهندسون لذلك. تعمل Agentogami فوق [PydanticAI](https://ai.pydantic.dev/)، ويمكنك أيضًا [كتابة أدواتك](https://agentogami.github.io/agentogami/ar/mcp-and-tools/) بلغة Python. |
| **أدوات سير العمل** (على طريقة n8n) | ترسم العملية على لوحة، عقدةً بعد عقدة، وتربط تطبيقات كثيرة. | الخطوات معروفة سلفًا، والمهمة نقل البيانات بين الأنظمة. |
| **منشئو التطبيقات** (على طريقة Dify) | تجمع الموجِّهات والمعرفة والتدفقات في منشئ مرئي، ثم تختبر وتنشر. | تريد أن تشكّل كل جزء من التطبيق بنفسك. |
| **Agentogami** | تصف المهمة في محادثة. يبني المصمِّم الوكيل ويختبره، ويفرض المحرّك الموافقات وحدود الإنفاق والأسرار. | تريد وكيلًا يعمل ومحكومًا لمهمة عمل واحدة دون أن تصمّمه بنفسك. |

## كيف يعمل

```mermaid
flowchart LR
    you(["You"]) --> brain["The designer<br/>interviews you"]
    brain --> build["Build"]
    build --> test["Self-test"]
    test --> live["Go live<br/>(your click)"]
    live --> chat["Chat page"]
    live --> widget["Website widget"]
    live --> api["OpenAI-style API"]
    live --> mcp["MCP"]

    subgraph kernel["Governed engine"]
        direction LR
        gw["Gateway<br/>models, budgets, retries"]
        dp["Dispatch<br/>tools, permissions, approvals"]
        db[("PostgreSQL<br/>one writer per table")]
    end
    brain -.-> kernel
    live -.-> kernel

    classDef action fill:#EEF2FF,stroke:#4F46E5,color:#1E1B4B
    classDef brainNode fill:#FDF4FF,stroke:#C026D3,color:#4A044E
    classDef core fill:#F8FAFC,stroke:#94A3B8,color:#0F172A
    class build,test,live,chat,widget,api,mcp,you action
    class brain brainNode
    class gw,dp,db core
```

يمر كل استدعاء للنموذج عبر بوابة واحدة (Gateway)، وكل استدعاء لأداة عبر Dispatch، الذي يفحص الصلاحيات والميزانيات والموافقات ويسجّل الاستدعاء. يستطيع المصمِّم أن يبني وكيلًا، لكنه لا يستطيع الموافقة على عمله بنفسه. المزيد في [كيف يعمل الوكيل هنا](https://agentogami.github.io/agentogami/ar/how-an-agent-works/) و[البنية المعمارية](https://agentogami.github.io/agentogami/ar/architecture/). (تبقى تسميات المخطط بالإنجليزية.)

## استخدم وكيلك من الشيفرة

يتكلم الوكيل قيد التشغيل بصيغة المحادثة في OpenAI، فيصلح معه أي عميل OpenAI:

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

يعرض Studio العنوان بالضبط وينشئ المفتاح. والودجت وMCP والحدود والأخطاء في [استخدام وكيلك](https://agentogami.github.io/agentogami/ar/use-your-agent/).

## طرق التشغيل

- **Agentogami Cloud.** الخدمة المستضافة على [app.agentogami.com](https://app.agentogami.com). لا شيء لتثبّته.
- **الاستضافة الذاتية بـ Docker Compose.** Studio والمصمِّم وPostgreSQL على جهازك أو خادمك، كما في [البدء السريع](#البدء-السريع). وإعدادات الإنتاج وتسجيل دخول الفريق في [الاستضافة الذاتية](https://agentogami.github.io/agentogami/ar/self-hosting/).
- **وكيل واحد في حاوية واحدة.** عبّئ وكيلًا مبنيًا مع صفحة محادثته وواجهة API وخادم MCP في [حاوية واحدة](https://agentogami.github.io/agentogami/ar/self-hosting/) (القسم 2 من الصفحة).
- **من الشيفرة.** يبني [وكيلك الأول](https://agentogami.github.io/agentogami/ar/first-agent/) وكيلًا من سطر الأوامر في خمس خطوات، وفي [`examples/`](../../examples) خمسة وكلاء صغار للقراءة والتشغيل.

## التوثيق

في [موقع التوثيق](https://agentogami.github.io/agentogami/) كل الأدلة. والصفحات نفسها في [`docs/`](../README.md).

| ابدأ من هنا | شغّله | وسّعه | افهمه |
|---|---|---|---|
| [البدء السريع](https://agentogami.github.io/agentogami/ar/quickstart/) | [الاستضافة الذاتية](https://agentogami.github.io/agentogami/ar/self-hosting/) | [الأدوات وMCP](https://agentogami.github.io/agentogami/ar/mcp-and-tools/) | [كيف يعمل الوكيل هنا](https://agentogami.github.io/agentogami/ar/how-an-agent-works/) |
| [وكيلك الأول](https://agentogami.github.io/agentogami/ar/first-agent/) | [مزوّدو النماذج](https://agentogami.github.io/agentogami/ar/providers/) | [إضافة اتصال](https://agentogami.github.io/agentogami/ar/adding-a-connection/) | [البنية المعمارية](https://agentogami.github.io/agentogami/ar/architecture/) |
| [استخدام وكيلك](https://agentogami.github.io/agentogami/ar/use-your-agent/) | | [إضافة مهارة](https://agentogami.github.io/agentogami/ar/adding-a-skill/) | [المعاملات المرجعية](../REFERENCE-PARAMETERS.md) (بالإنجليزية) |

## المجتمع

- **[GitHub Discussions](https://github.com/agentogami/agentogami/discussions)**: اسأل في [Q&A](https://github.com/agentogami/agentogami/discussions/categories/q-a)، واقترح في [Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas)، وشارك الوكيل الذي بنيته في [Show and tell](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell).
- **[Discord](DISCORD_INVITE_URL)**: تحدّث مع بنّائين آخرين ومع المشرفين على المشروع. <!-- owner: replace DISCORD_INVITE_URL -->
- **[Issues](https://github.com/agentogami/agentogami/issues)**: خطأ تستطيع إعادة إنتاجه، مع الخطوات.
- **الأمان**: أبلغ عن الثغرة سرًّا، ولا تذكرها أبدًا في issue عامة. راجع [SECURITY.md](../../SECURITY.md).

كيف تسأل سؤالًا جيدًا وكيف تشارك عملك: [COMMUNITY.md](../../COMMUNITY.md). ويلتزم كل المشاركين بـ[مدونة السلوك](../../CODE_OF_CONDUCT.md).

## المساهمة

المساهمات مرحَّب بها، ومعظمها لا يتطلب معرفة بالمحرّك:

- **أول مساهمة.** اختر [good first issue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) وقل في تعليق إنك تعمل عليها.
- **مهارة.** مجلد نصوص يعلّم الوكيل مهمة واحدة. راجع [إضافة مهارة](https://agentogami.github.io/agentogami/ar/adding-a-skill/).
- **اتصال.** ملف YAML صغير واحد يعلّم المصمِّم نظامًا خارجيًا. راجع [إضافة اتصال](https://agentogami.github.io/agentogami/ar/adding-a-connection/).
- **ترجمة.** القضايا التي تحمل الوسم [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n).

يأخذك [CONTRIBUTING.md](../../CONTRIBUTING.md) من نسخة المستودع إلى طلب السحب (pull request) في خمس خطوات، ويضم [AGENTS.md](../../AGENTS.md) القواعد التي يتبعها كل تغيير.

## الترخيص

[Apache License 2.0](../../LICENSE). راجع أيضًا [NOTICE](../../NOTICE) و[THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
"Agentogami" وشعارات Agentogami الأوريغامية علامات تجارية لـ Alex Mofidi ولا يمنحها ترخيص Apache-2.0.

</div>
