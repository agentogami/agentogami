# Studio glossary

The words Studio uses for its own parts, one column per language. A translator reads the row for a term before writing a message that uses it, and fills their column when they pick a word. English terms come first. A blank cell is a term that language has not decided yet: decide it once, here, and use it everywhere.

Product names stay as they are in every language: Agentogami, Brain, Studio, MCP, API, Docker, GitHub, Google, OpenAI, Claude, Cursor. Names of the client's agents, pages and documents are never translated (they are shown as the client wrote them). Keep `{placeholders}` exactly as written, and never put a word of your own inside one.

| English | es | fa | ko | ja | zh-CN | fr | ar |
|---|---|---|---|---|---|---|---|
| agent | agente | دستیار | 에이전트 | エージェント | | agent | وكيل |
| designer (the assistant you talk to while an agent is made) | diseñador | طراح | 디자이너 | デザイナー | | designer | المصمِّم |
| Brain (the name, no article) | Brain | مغز | Brain | Brain | | Brain | Brain |
| go live (the action) | publicar | فعال کردن | 라이브로 전환 | 公開 | | Mettre en ligne | إطلاق / أطلِق |
| live (the state of a running agent) | activo / activa | فعال | 라이브 | 公開中 | | en ligne | قيد التشغيل |
| stopped | detenido / detenida | متوقف‌شده | 중지됨 | 停止中 | | arrêté / arrêtée | متوقف |
| start (an agent again) | iniciar | | 다시 시작 | 起動 / 再起動 | | redémarrer | تشغيل |
| build (the action) | crear | ساخت | 빌드 | ビルド | | construire | بناء |
| build (the stage name) | Construcción | ساخت | 빌드 | ビルド | | Construire | البناء |
| version (a built version of an agent) | versión | نسخه | 버전 | バージョン | | version | إصدار |
| self-test | autoprueba | خودآزمایی | 자체 테스트 | セルフテスト | | autotest | اختبار ذاتي |
| test question | pregunta de prueba | | 테스트 질문 | テスト用の質問 | | question de test | سؤال اختبار |
| graded / not graded | evaluada / sin evaluar | | 채점됨 / 채점 안 됨 | 採点済み / 未採点 | | évaluée / non évaluée | مُقيَّم / غير مُقيَّم |
| checker, judge (what grades an answer) | evaluador | داور | 채점기 | ジャッジ | | évaluateur | المُقيِّم |
| passed / failed | superada / fallida | | 통과 / 실패 | 合格 / 不合格 | | réussi / échoué | ناجح / فاشل |
| quality (the tab) | Calidad | کیفیت | 품질 | 品質 | | Qualité | الجودة |
| knowledge | conocimiento | دانش | 지식 | ナレッジ | | connaissances | المعرفة |
| connection | conexión | اتصال | 연결 | 接続 | | connexion | اتصال |
| tool | herramienta | | 도구 | ツール | | outil | أداة |
| skill | habilidad | | 스킬 | スキル | | compétence | مهارة |
| blueprint (the live panel of what the agent is) | plano | | 설계도 | ブループリント | | plan | المخطط |
| card (an approval or question card) | tarjeta | | 카드 | カード | | carte | بطاقة |
| approve / approval | aprobar / aprobación | تأیید | 승인 | 承認する / 承認 | | approuver / approbation | موافقة / يوافق |
| inbox | bandeja de entrada | صندوق ورودی | 받은 편지함 | 受信トレイ | | boîte de réception | صندوق الوارد |
| workspace | espacio de trabajo | | 워크스페이스 | ワークスペース | | espace de travail | مساحة العمل |
| settings | Ajustes | تنظیمات | 설정 | 設定 | | Paramètres | الإعدادات |
| conversation | conversación | گفتگو | 대화 | 会話 | | conversation | محادثة |
| turn (one message and its answer) | turno | | 턴 | ターン | | tour | دور |
| run (one execution) | ejecución | | 실행 | 実行 | | exécution | تشغيل |
| answer, reply | respuesta | | 답변 | 回答 | | réponse | إجابة |
| key (an API or provider key) | clave | | 키 | キー | | clé | مفتاح |
| credits | créditos | اعتبار | 크레딧 | クレジット | | crédits | رصيد |
| spending limit | límite de gasto | | 지출 한도 | 支出上限 | | plafond de dépenses | حد الإنفاق |
| team | equipo | | 팀 | チーム | | équipe | فريق |
| owner (of an account) | propietario | | 소유자 | オーナー | | propriétaire | المالك |
| operator (runs a server) | operador | | 운영자 | オペレーター | | opérateur | المشغِّل |
| admin | administrador | | 관리자 | 管理者 | | administrateur | مدير |
| chat page | página de chat | | 채팅 페이지 | チャットページ | | page de chat | صفحة المحادثة |
| website widget | widget del sitio web | | 웹사이트 위젯 | ウェブサイト用ウィジェット | | widget de site web | ودجت الموقع |
| fallback (a model used when the first fails) | respaldo | | 폴백 | フォールバック | | repli | نموذج احتياطي |
| turn on / enable (a setting, MCP) | habilitar / activar | | 켜기 / 활성화 | オンにする / 有効にする | | activer | دور |
| Try again | Intentar de nuevo | | 다시 시도 | もう一度試す | | Réessayer | حاول مرة أخرى |
| Retry | Reintentar | | 다시 시도 | 再試行 | | Réessayer | إعادة المحاولة |

## Rules for every language

- Address the reader the way the language's own products do. Spanish: `tú`, never `usted`.
- Sentence case, as in English. Short, plain sentences.
- A message with a `.one` sibling (`quality.dayLimitNote` and `quality.dayLimitNote.one`) is shown with the `.one` text when the count is 1. A language that does not inflect nouns may leave the `.one` messages out; the plain message is then used for 1 too.
- Spanish choices that are easy to mix up: `publicar` is the action (a button, "ready to go live"), `activo` is the state ("your agent is live"). `habilitar` is for turning a feature on (MCP, a setting).

How to add a language: see `README.md` in this folder.
