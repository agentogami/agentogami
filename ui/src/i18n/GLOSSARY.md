# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | | エージェント | | | |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | | デザイナー | | | |
| Brain (the name, no article) | Brain | مغز | | Brain | | | |
| go live (the action) | publicar | فعال کردن | | 公開 | | | |
| live (the state of a running agent) | activo / activa | فعال | | 公開中 | | | |
| stopped | detenido / detenida | متوقف‌شده | | 停止中 | | | |
| start (an agent again) | iniciar | | | 起動 / 再起動 | | | |
| build (the action) | crear | ساخت | | ビルド | | | |
| build (the stage name) | Construcción | ساخت | | ビルド | | | |
| version (a built version of an agent) | versión | نسخه | | バージョン | | | |
| self-test | autoprueba | خودآزمایی | | セルフテスト | | | |
| test question | pregunta de prueba | | | テスト用の質問 | | | |
| graded / not graded | evaluada / sin evaluar | | | 採点済み / 未採点 | | | |
| checker, judge (what grades an answer) | evaluador | داور | | ジャッジ | | | |
| passed / failed | superada / fallida | | | 合格 / 不合格 | | | |
| quality (the tab) | Calidad | کیفیت | | 品質 | | | |
| knowledge | conocimiento | دانش | | ナレッジ | | | |
| connection | conexión | اتصال | | 接続 | | | |
| tool | herramienta | | | ツール | | | |
| skill | habilidad | | | スキル | | | |
| blueprint (the live panel of what the agent is) | plano | | | ブループリント | | | |
| card (an approval or question card) | tarjeta | | | カード | | | |
| approve / approval | aprobar / aprobación | تأیید | | 承認する / 承認 | | | |
| inbox | bandeja de entrada | صندوق ورودی | | 受信トレイ | | | |
| workspace | espacio de trabajo | | | ワークスペース | | | |
| settings | Ajustes | تنظیمات | | 設定 | | | |
| conversation | conversación | گفتگو | | 会話 | | | |
| turn (one message and its answer) | turno | | | ターン | | | |
| run (one execution) | ejecución | | | 実行 | | | |
| answer, reply | respuesta | | | 回答 | | | |
| key (an API or provider key) | clave | | | キー | | | |
| credits | créditos | اعتبار | | クレジット | | | |
| spending limit | límite de gasto | | | 支出上限 | | | |
| team | equipo | | | チーム | | | |
| owner (of an account) | propietario | | | オーナー | | | |
| operator (runs a server) | operador | | | オペレーター | | | |
| admin | administrador | | | 管理者 | | | |
| chat page | página de chat | | | チャットページ | | | |
| website widget | widget del sitio web | | | ウェブサイト用ウィジェット | | | |
| fallback (a model used when the first fails) | respaldo | | | フォールバック | | | |
| turn on / enable (a setting, MCP) | habilitar / activar | | | オンにする / 有効にする | | | |
| Try again | Intentar de nuevo | | | もう一度試す | | | |
| Retry | Reintentar | | | 再試行 | | | |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
