# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | | | | agent | |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | | | | designer | |
| Brain (the name, no article) | Brain | مغز | | | | Brain | |
| go live (the action) | publicar | فعال کردن | | | | Mettre en ligne | |
| live (the state of a running agent) | activo / activa | فعال | | | | en ligne | |
| stopped | detenido / detenida | متوقف‌شده | | | | arrêté / arrêtée | |
| start (an agent again) | iniciar | | | | | redémarrer | |
| build (the action) | crear | ساخت | | | | construire | |
| build (the stage name) | Construcción | ساخت | | | | Construire | |
| version (a built version of an agent) | versión | نسخه | | | | version | |
| self-test | autoprueba | خودآزمایی | | | | autotest | |
| test question | pregunta de prueba | | | | | question de test | |
| graded / not graded | evaluada / sin evaluar | | | | | évaluée / non évaluée | |
| checker, judge (what grades an answer) | evaluador | داور | | | | évaluateur | |
| passed / failed | superada / fallida | | | | | réussi / échoué | |
| quality (the tab) | Calidad | کیفیت | | | | Qualité | |
| knowledge | conocimiento | دانش | | | | connaissances | |
| connection | conexión | اتصال | | | | connexion | |
| tool | herramienta | | | | | outil | |
| skill | habilidad | | | | | compétence | |
| blueprint (the live panel of what the agent is) | plano | | | | | plan | |
| card (an approval or question card) | tarjeta | | | | | carte | |
| approve / approval | aprobar / aprobación | تأیید | | | | approuver / approbation | |
| inbox | bandeja de entrada | صندوق ورودی | | | | boîte de réception | |
| workspace | espacio de trabajo | | | | | espace de travail | |
| settings | Ajustes | تنظیمات | | | | Paramètres | |
| conversation | conversación | گفتگو | | | | conversation | |
| turn (one message and its answer) | turno | | | | | tour | |
| run (one execution) | ejecución | | | | | exécution | |
| answer, reply | respuesta | | | | | réponse | |
| key (an API or provider key) | clave | | | | | clé | |
| credits | créditos | اعتبار | | | | crédits | |
| spending limit | límite de gasto | | | | | plafond de dépenses | |
| team | equipo | | | | | équipe | |
| owner (of an account) | propietario | | | | | propriétaire | |
| operator (runs a server) | operador | | | | | opérateur | |
| admin | administrador | | | | | administrateur | |
| chat page | página de chat | | | | | page de chat | |
| website widget | widget del sitio web | | | | | widget de site web | |
| fallback (a model used when the first fails) | respaldo | | | | | repli | |
| turn on / enable (a setting, MCP) | habilitar / activar | | | | | activer | |
| Try again | Intentar de nuevo | | | | | Réessayer | |
| Retry | Reintentar | | | | | Réessayer | |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
