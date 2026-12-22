# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | | | | | وكيل |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | | | | | المصمِّم |
| Brain (the name, no article) | Brain | مغز | | | | | Brain |
| go live (the action) | publicar | فعال کردن | | | | | إطلاق / أطلِق |
| live (the state of a running agent) | activo / activa | فعال | | | | | قيد التشغيل |
| stopped | detenido / detenida | متوقف‌شده | | | | | متوقف |
| start (an agent again) | iniciar | | | | | | تشغيل |
| build (the action) | crear | ساخت | | | | | بناء |
| build (the stage name) | Construcción | ساخت | | | | | البناء |
| version (a built version of an agent) | versión | نسخه | | | | | إصدار |
| self-test | autoprueba | خودآزمایی | | | | | اختبار ذاتي |
| test question | pregunta de prueba | | | | | | سؤال اختبار |
| graded / not graded | evaluada / sin evaluar | | | | | | مُقيَّم / غير مُقيَّم |
| checker, judge (what grades an answer) | evaluador | داور | | | | | المُقيِّم |
| passed / failed | superada / fallida | | | | | | ناجح / فاشل |
| quality (the tab) | Calidad | کیفیت | | | | | الجودة |
| knowledge | conocimiento | دانش | | | | | المعرفة |
| connection | conexión | اتصال | | | | | اتصال |
| tool | herramienta | | | | | | أداة |
| skill | habilidad | | | | | | مهارة |
| blueprint (the live panel of what the agent is) | plano | | | | | | المخطط |
| card (an approval or question card) | tarjeta | | | | | | بطاقة |
| approve / approval | aprobar / aprobación | تأیید | | | | | موافقة / يوافق |
| inbox | bandeja de entrada | صندوق ورودی | | | | | صندوق الوارد |
| workspace | espacio de trabajo | | | | | | مساحة العمل |
| settings | Ajustes | تنظیمات | | | | | الإعدادات |
| conversation | conversación | گفتگو | | | | | محادثة |
| turn (one message and its answer) | turno | | | | | | دور |
| run (one execution) | ejecución | | | | | | تشغيل |
| answer, reply | respuesta | | | | | | إجابة |
| key (an API or provider key) | clave | | | | | | مفتاح |
| credits | créditos | اعتبار | | | | | رصيد |
| spending limit | límite de gasto | | | | | | حد الإنفاق |
| team | equipo | | | | | | فريق |
| owner (of an account) | propietario | | | | | | المالك |
| operator (runs a server) | operador | | | | | | المشغِّل |
| admin | administrador | | | | | | مدير |
| chat page | página de chat | | | | | | صفحة المحادثة |
| website widget | widget del sitio web | | | | | | ودجت الموقع |
| fallback (a model used when the first fails) | respaldo | | | | | | نموذج احتياطي |
| turn on / enable (a setting, MCP) | habilitar / activar | | | | | | دور |
| Try again | Intentar de nuevo | | | | | | حاول مرة أخرى |
| Retry | Reintentar | | | | | | إعادة المحاولة |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
