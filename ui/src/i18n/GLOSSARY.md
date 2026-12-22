# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | | | 智能体 | | |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | | | 设计助手 | | |
| Brain (the name, no article) | Brain | مغز | | | Brain | | |
| go live (the action) | publicar | فعال کردن | | | 上线 | | |
| live (the state of a running agent) | activo / activa | فعال | | | 已上线 | | |
| stopped | detenido / detenida | متوقف‌شده | | | 已停止 | | |
| start (an agent again) | iniciar | | | | 启动 / 重新启动 | | |
| build (the action) | crear | ساخت | | | 构建 | | |
| build (the stage name) | Construcción | ساخت | | | 构建 | | |
| version (a built version of an agent) | versión | نسخه | | | 版本 | | |
| self-test | autoprueba | خودآزمایی | | | 自测 | | |
| test question | pregunta de prueba | | | | 测试问题 | | |
| graded / not graded | evaluada / sin evaluar | | | | 已评分 / 未评分 | | |
| checker, judge (what grades an answer) | evaluador | داور | | | 评审模型 | | |
| passed / failed | superada / fallida | | | | 通过 / 失败 | | |
| quality (the tab) | Calidad | کیفیت | | | 质量 | | |
| knowledge | conocimiento | دانش | | | 知识库 | | |
| connection | conexión | اتصال | | | 连接 | | |
| tool | herramienta | | | | 工具 | | |
| skill | habilidad | | | | 技能 | | |
| blueprint (the live panel of what the agent is) | plano | | | | 蓝图 | | |
| card (an approval or question card) | tarjeta | | | | 卡片 | | |
| approve / approval | aprobar / aprobación | تأیید | | | 批准 / 审批 | | |
| inbox | bandeja de entrada | صندوق ورودی | | | 收件箱 | | |
| workspace | espacio de trabajo | | | | 工作区 | | |
| settings | Ajustes | تنظیمات | | | 设置 | | |
| conversation | conversación | گفتگو | | | 对话 | | |
| turn (one message and its answer) | turno | | | | 轮 | | |
| run (one execution) | ejecución | | | | 运行 | | |
| answer, reply | respuesta | | | | 回答（模型的回复：回复） | | |
| key (an API or provider key) | clave | | | | 密钥 | | |
| credits | créditos | اعتبار | | | 额度 | | |
| spending limit | límite de gasto | | | | 支出上限 | | |
| team | equipo | | | | 团队 | | |
| owner (of an account) | propietario | | | | 所有者 | | |
| operator (runs a server) | operador | | | | 运营者 | | |
| admin | administrador | | | | 管理员 | | |
| chat page | página de chat | | | | 聊天页面 | | |
| website widget | widget del sitio web | | | | 网站组件 | | |
| fallback (a model used when the first fails) | respaldo | | | | 回退 | | |
| turn on / enable (a setting, MCP) | habilitar / activar | | | | 打开 / 启用 | | |
| Try again | Intentar de nuevo | | | | 再试一次 | | |
| Retry | Reintentar | | | | 重试 | | |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
