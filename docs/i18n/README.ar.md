<div dir="rtl">

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>اطوِ فكرتك إلى وكيل ذكاء اصطناعي محكوم وموثوق.</strong><br>
  مهندس ذكاء اصطناعي مقيم (<em>The Brain</em>) يصمّم وكيلك ويختبره ويطلقه عبر المحادثة — فوق نواة حتمية تضبط كل استدعاء للنموذج، وكل أداة، وكل سر، وكل موافقة بشرية من جذور البنية المعمارية.
</p>

<p align="center" dir="ltr">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.de.md">Deutsch</a> ·
  <strong>العربية</strong>
</p>

---

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/studio-design-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/studio-design-light.png">
    <img alt="Agentogami Studio" src="../assets/studio-design-dark.png" width="100%">
  </picture>
</p>

## لماذا Agentogami؟

1. **بناء بالمحادثة بدل مخططات العُقد الهشّة:** اشرح حاجة عملك وارفع مستنداتك في **Studio**؛ يقوم **The Brain** بمحاورتك وكتابة أدوات Python مفحوصة الأنواع وتشغيل اختبارات الجودة وإنتاج ملف `agent.yaml`.
2. **اختبار ذاتي وبوابة جودة قبل الإطلاق:** لا يُنشر أي وكيل قبل اجتياز حالات الاختبار الذهبية وفحوص الأمان بنسبة 100%.
3. **موافقات بشرية مرتبطة ببصمة SHA-256:** أي عملية كتابة خارجية تتطلب موافقة بشرية حقيقية مرتبطة بتجزئة SHA-256 الدقيقة للمعطيات المعروضة؛ لا يمكن للنموذج أو عميل MCP الموافقة لنفسه أبدًا.
4. **بوابة موحّدة للنماذج (Gateway) والأدوات (Dispatch):** حجز الميزانية مسبقًا، إيقاف المحاولات الخفية في حزم SDK، وحفظ الأسرار كمراجع `{secret: name}` فقط دون كشف القيم النصية.
5. **قنوات جاهزة للإنتاج (بما فيها دعم RTL الكامل):** واجهة متوافقة مع OpenAI (`/v1`)، وخادم **Streamable HTTP `/mcp`** للربط المباشر مع Claude Code وClaude Desktop وCursor، وصفحة محادثة وأداة تضمين للمواقع، وحاوية مستقلة واحدة.

</div>

---

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
# Single-key mode: set AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter and OPENROUTER_API_KEY=sk-or-...
docker compose up --build -d
```

<div dir="rtl">

افتح **http://127.0.0.1:8080** وسجّل الدخول باستخدام `STUDIO_ACCESS_TOKEN` (القيمة الافتراضية `agm-local-dev-token`).

## الوثائق

- [دليل البدء السريع وحزمة الاختبارات دون اتصال (25,700+ اختبار)](../QUICKSTART.md)
- [مزوّدو النماذج وتشغيل Ollama محليًا](../PROVIDERS.md)
- [كتابة الأدوات المحكومة والربط عبر MCP](../MCP-AND-TOOLS.md)
- [الاستضافة الذاتية والحاوية المستقلة](../SELF-HOSTING.md)
- [البنية المعمارية و12 قاعدة أمان صارمة](../ARCHITECTURE.md)

## الترخيص

مرخّص بموجب [Apache License 2.0](../../LICENSE). نرحّب بمساهماتكم في الموصّلات والأمثلة وترجمة واجهة Studio إلى العربية (دعم RTL مدمج بالكامل)!

</div>
