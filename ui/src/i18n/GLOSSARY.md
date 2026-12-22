# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | | | | | |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | | | | | |
| Brain (the name, no article) | Brain | مغز | | | | | |
| go live (the action) | publicar | فعال کردن | | | | | |
| live (the state of a running agent) | activo / activa | فعال | | | | | |
| stopped | detenido / detenida | متوقف‌شده | | | | | |
| start (an agent again) | iniciar | | | | | | |
| build (the action) | crear | ساخت | | | | | |
| build (the stage name) | Construcción | ساخت | | | | | |
| version (a built version of an agent) | versión | نسخه | | | | | |
| self-test | autoprueba | خودآزمایی | | | | | |
| test question | pregunta de prueba | | | | | | |
| graded / not graded | evaluada / sin evaluar | | | | | | |
| checker, judge (what grades an answer) | evaluador | داور | | | | | |
| passed / failed | superada / fallida | | | | | | |
| quality (the tab) | Calidad | کیفیت | | | | | |
| knowledge | conocimiento | دانش | | | | | |
| connection | conexión | اتصال | | | | | |
| tool | herramienta | | | | | | |
| skill | habilidad | | | | | | |
| blueprint (the live panel of what the agent is) | plano | | | | | | |
| card (an approval or question card) | tarjeta | | | | | | |
| approve / approval | aprobar / aprobación | تأیید | | | | | |
| inbox | bandeja de entrada | صندوق ورودی | | | | | |
| workspace | espacio de trabajo | | | | | | |
| settings | Ajustes | تنظیمات | | | | | |
| conversation | conversación | گفتگو | | | | | |
| turn (one message and its answer) | turno | | | | | | |
| run (one execution) | ejecución | | | | | | |
| answer, reply | respuesta | | | | | | |
| key (an API or provider key) | clave | | | | | | |
| credits | créditos | اعتبار | | | | | |
| spending limit | límite de gasto | | | | | | |
| team | equipo | | | | | | |
| owner (of an account) | propietario | | | | | | |
| operator (runs a server) | operador | | | | | | |
| admin | administrador | | | | | | |
| chat page | página de chat | | | | | | |
| website widget | widget del sitio web | | | | | | |
| fallback (a model used when the first fails) | respaldo | | | | | | |
| turn on / enable (a setting, MCP) | habilitar / activar | | | | | | |
| Try again | Intentar de nuevo | | | | | | |
| Retry | Reintentar | | | | | | |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
