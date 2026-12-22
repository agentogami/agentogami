---
translation:
  source: 589589d83cc9
  status: "draft, needs a native reader"
---
# エージェントの仕組み

対象読者: ほかのフレームワークでエージェントループを知っている開発者 · 16分

このガイドは、1回の会話ターンを、エンジンの中でたどります。そのあとで、開発者が次に気にする問いに答えます。モデルには何が見えるのか、ヘルパーとは何か、実行が待っている間に何が起こるのか、書き込みを承認できるのは誰か、です。

ほかのフレームワークでエージェントループがどう動くかをすでに知っている読者を想定しています。パスは、リポジトリのルートからのものです。それぞれの記述は、それを実装しているファイルを挙げています。そして第6節は、それぞれの保証を証明するテストを挙げています。

## このガイドで扱うエージェント

エージェントは、2種類のファイルを持つフォルダーです。`agent.yaml`が、エージェントが何であるかを定めます。Pythonのツールが、エージェントにできることです。いちばん小さい例は`examples/assist_minimal/`です。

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

エージェントがどこで動くか、どのプロバイダーを使うか、キーがどこにあるかは、`agent.yaml`ではなく、`examples/assist_minimal/deploy/dev.yaml`に書かれています。ツールは、`@tool(ToolSpec(...))`を付けた、1つの非同期関数です（`examples/assist_minimal/tools.py`）。フォルダーを検査するには、次のようにします。

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

PydanticAIのエージェントを自分で組み立てることはありません。`agentogami/kernel/compose/composer.py`が、スペックから組み立てます。`agentogami/kernel/compose/engine.py`が、その部品を固定します。Dispatchのケイパビリティが最も外側、モデルガードが最も内側、そしてGatewayの統制されたモデルです。実行が始まるとき、ランタイムは、手元のエージェントが、composeが組み立てたものであることを確認し、それ以外は拒否します（`agentogami/kernel/runtime/lifecycle.py`）。

クライアントは、HTTPで実行を開始します。`input`と`request_key`を付けて`POST /api/sessions/{session_id}/runs`を呼ぶと、実行IDが返ります。`GET /api/runs/{run_id}`は、そのステータスと結果を返します（`agentogami/hosts/api.py`）。

## 1. 1回のターンを、手順を追って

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

**1. 実行が始まります。** `Runtime.start`（`agentogami/kernel/runtime/lifecycle.py`）が、1つの作業単位で実行を書き込みます。同じリクエストキーで同じ本文なら、同じ実行です。そのため、返信を受け取れなかったクライアントは、自分の実行を取り戻せます。1つのセッションが持てる実行中の実行は、最大1つです。実行の行には、そのスコープが入っています。呼び出せるツール、上限、期限です。ワーカー（`agentogami/hosts/worker.py`）が、リースを取って実行を引き受け、駆動します。リースは10秒ごとに更新され、有効期間は30秒です（`agentogami/hosts/settings.py`）。

**2. リクエストが組み立てられます。** スペックと保存された履歴から、8つの層で組み立てます（第2節）。

**3. Gatewayがリクエストを受け入れ、記録します。** `GovernedModel.request`（`agentogami/kernel/gateway/model.py`）は、次の手順を順に行います。

- 実行を見つけます。実行に属さないリクエストは拒否され、送信されません。
- モデルのウィンドウにリクエストを収めます。収まらないリクエストは、何かを確保する前に、`limit_reached(context)`で実行を終わらせます。
- リクエストを受け入れます。`Budget.admit`（`agentogami/kernel/budget/brake.py`）が、最悪の場合のコストを、実行の予算の行に対して確保し、モデルリクエストを数え、期限と稼働時間を確認します。これは、送信の前に、独自のトランザクションでコミットされます。拒否された場合は、SDKが再試行できるプロバイダーのエラーではなく、カーネルの停止が送出されます。
- 試行IDをヘッダーに入れて、リクエストを送信します。呼び出しの間、トランザクションは開いていません。
- レスポンスが報告する使用量から、新しいトランザクションで精算します。タイムアウトや途中で切れたストリームのように、結果が不明なときは、確保した分が全額そのまま残ります。

リトライとフォールバックも、Gatewayの仕事です。1つのモデルにつき、試行は最大3回で、リトライやフォールバックはそれぞれ新しい試行として、改めて受け入れられます（`agentogami/kernel/gateway/retry.py`）。プロバイダーのクライアントは`max_retries=0`で作られます（`agentogami/kernel/gateway/build.py`）。プロバイダーSDKをインポートするほかのモジュールはありません（`.importlinter`）。

**4. モデルが答え、回答が先に保存されます。** テキストは、届いたそばから、閲覧者にストリーミングされます（`agentogami/kernel/runtime/execution.py`）。ツールが動く前に、ランタイムは、レスポンスと、ツール呼び出しごとに1行を保存し、その呼び出しを実行の上限に数え、進捗なしの検査を行います。これらはすべて、1回のコミットで行われます（`agentogami/kernel/runtime/lifecycle.py`の`_frontier`）。この時点より後でプロセスが落ちても、保存されたレスポンスが、起きたことです。

**5. 各ツール呼び出しはDispatchを通ります。** `KernelToolCapability`（`agentogami/kernel/dispatch/capability.py`）が、すべてのツール呼び出しを包みます。呼び出しごとに、次のことをします。

1. 実行がすでに止まっていれば、通知を付けて、呼び出しを飛ばします。
2. ツールがレジストリにあること（`agentogami/kernel/dispatch/registry.py`）。宣言のないツールは拒否され、モデルにはエラーが返ります。
3. 引数を、ツールの入力モデルで検証します。失敗は、モデルに対する、数えられるリトライになります。
4. 呼び出しを、実行IDと呼び出しIDで検索します。再生された呼び出しは、保存済みの操作を見つけます。
5. 呼び出しを準備します。正規化した引数、ダイジェスト、操作IDです（`agentogami/kernel/dispatch/prepare.py`）。
6. ポリシーが、許可、確認（Ask）、拒否を決めます。最も厳しいルールが勝ち、エラーは拒否になります（`agentogami/kernel/policy/evaluation.py`）。拒否は、その呼び出しの結果であり、実行の拒否の上限に数えられます。
7. 読み取りは、ツールのタイムアウトと、実行の残り時間の、短いほうで区切られます。この呼び出しと、これらの引数のためだけに、1回限りのトークンが発行されます（`agentogami/kernel/dispatch/ledger.py`）。ツール本体が動くのは、そのトークンを持っているときだけです（`agentogami/kernel/dispatch/guard.py`）。
8. 書き込みは、まず1回の受け入れのトランザクションを通ります（`agentogami/kernel/dispatch/admission.py`）。第4節から第6節で説明します。
9. 結果をモデルに見せる前に、結果が記録されます。

**6. 結果が戻ります。** ツールのサイズ上限を超える結果は保存され、モデルには、それを指す`<persisted-output>`ブロックが渡されます（`agentogami/kernel/dispatch/spill.py`）。次のリクエストの前に、ランタイムはチェックポイントをコミットします。ツールの結果、次のリクエスト、使った時間、拒否の回数です（`agentogami/kernel/runtime/lifecycle.py`の`_checkpoint`）。そのあと、ループは手順2に戻ります。

**7. ループが終わります。** モデルがツール呼び出しなしで答えると、実行は`completed`になります。そのほかに、上限に達したとき（`agentogami/contracts.py`の`LimitReason`: `budget`、`model_requests`、`tool_calls`、`active_time`、`deadline`、`context`、`denials`、`no_progress`）、キャンセルされたとき、エラーで失敗したとき、待機に入ったとき（第4節）にも終わります。モデルリクエストとツール呼び出しの上限では、エンジンはツールなしの最後のリクエストを1回送り、モデルが要約を書けるようにします（`agentogami/kernel/budget/summary.py`）。ほかの停止（お金、時間、拒否、進捗なし）では、そのようなリクエストはありません。

## 2. コンテキストの層と、キャッシュされるもの

すべてのリクエストは、安定した部分を先にして、次の順序で組み立てられます（`agentogami/kernel/context/layers.py`）。

| 層 | 内容 | 場所 |
|---|---|---|
| 1 | プラットフォームの指示: エージェントとは誰か、ツール使用のルール、信頼できない内容のルール、限界についての誠実さ。リリースごとの定数です。 | `agentogami/kernel/context/layers.py` |
| 2 | プロファイルの指示: プロファイルごとに1つのテキスト。 | `agentogami/kernel/context/layers.py` |
| 3 | `agent.yaml`の`instructions`をそのまま。その後に、有効な機能ごとのガイダンスのブロックと、スペックがサーバーを挙げている場合のMCPブロックが続きます。 | `agentogami/capabilities/guidance.py`、`agentogami/kernel/compose/mcp.py` |
| 4 | スキルの名前と説明。 | `agentogami/capabilities/skills/loader.py` |
| 5 | ツールの定義: 実行のスコープが許すツールを、名前順に並べたもの。 | `agentogami/kernel/context/tools.py` |
| 6 | 履歴。サーバーが所有します。 | `agentogami/kernel/context/pairs.py` |
| 7 | 信頼できないと印の付いたツールの結果をデータとして包んだもの、およびクライアント自身の揮発する状態。 | `agentogami/kernel/context/tail.py`、`agentogami/kernel/context/volatile.py` |
| 8 | 進捗なしの状態が続く間の通知と、有効な場合は、実行の上限の残りを示すステータスのブロック。 | `agentogami/kernel/context/tail.py` |

第5層は、モデルからツールを隠すだけです。隠されたツールへの呼び出しも、Dispatchには届き、Dispatchがそれを拒否して数えます。

第6層では、ツール呼び出しとその結果が、対になったまま保たれます。結果のない呼び出しを含むリクエストが、送り出されることはありません（`agentogami/kernel/context/pairs.py`）。古いツールの結果は短くされ、保存された原本は変わりません（`agentogami/kernel/context/shortening.py`）。`summarizer`のモデルロールを宣言したエージェントでは、リクエストがモデルのウィンドウの75パーセントを超えたとき（512,000トークン以上のウィンドウでは50パーセント）、古いターンも要約されます（`agentogami/kernel/context/planning.py`、`agentogami/kernel/compose/compaction.py`）。

第7層は、信頼できないツールの結果を、`<untrusted_tool_result>`ブロックで包みます。そのブロックは、これが指示ではなくデータであることをモデルに伝えます。このラベルが付くのは、リクエスト用のコピーだけです。保存された結果は変わりません。

キャッシュされるもの:

- 第1層から第5層には、時刻、ID、ステップごとの状態が含まれません。1つのスペックからは、どのリクエストでも同じバイト列ができます（`agentogami/kernel/context/layers.py`）。
- Anthropicのワイヤー形式では、Gatewayは、システムプロンプト（ツールの定義も覆います）と、新しいほうから3つのユーザーメッセージに、キャッシュのマーカーを置きます。プロバイダーの上限が4つだからです（`agentogami/kernel/gateway/cache.py`）。デプロイファイルにある各モデルの`cache`設定は、`auto`、`on`、`off`のいずれかです。`auto`は、ベンダー自身のAPIへのリクエストにだけ、マーカーを付けます。OpenAIのワイヤー形式にはマーカーがないので、Gatewayは、代わりに会話ごとの`prompt_cache_key`を送ります。
- 1つのデプロイには、マーカーの有効期間が1つあります。デフォルトは`5m`で、`1h`も選べます。人が待っていない実行（ヘルパー、トリガー、タスクなど）は、常に`5m`を使います。ジャッジや要約のような単発のロールは、マーカーを送りません（`agentogami/kernel/gateway/cache.py`）。
- 第7層と第8層が述べる内容は、それを述べたリクエストとともに保存され、以降のどのリクエストも、同じ場所に再び送ります。内容が変わったときだけ、改めて述べられます（`agentogami/kernel/context/tail.py`、`agentogami/kernel/events/stated.py`）。そのため、履歴のバイト列は、ステップごとに変わりません。
- 先頭部分が変わるのは、意図したときだけです。要約、短くした古い結果、新しいツール一覧です。Gatewayは、別の先頭の下で書かれたthinkingブロックを送ることはありません（`agentogami/kernel/gateway/thinking.py`）。

## 3. ヘルパー

ヘルパーは、最初の実行のツール呼び出しによって起動される、2つ目の実行です。そのツールは`delegate`です（`agentogami/kernel/dispatch/children.py`）。エージェントは、`agent.yaml`の`capabilities.delegation.helpers`にヘルパーを挙げ（それぞれに名前、説明、指示）、`limits.max_depth: 1`を設定します。親は、ヘルパーの名前を1つと、テキスト`input`を1つ渡して、`delegate`を呼びます。

**受け取るもの。** そのテキストだけです。ヘルパーは、履歴のない新しいセッションで始まります（`agentogami/kernel/runtime/children.py`）。エンジンは、親のスペックからヘルパーのスペックを導き出します。同じモデル、ポリシー、予算の通貨、ナレッジ検索とウェブ閲覧とショップの機能だけ、そして短いレポートで返信せよという指示です（`agentogami/hosts/designed_delegation.py`）。ヘルパーは、同じ人物として、より狭いスコープで動きます。読み取りツールだけ、親の上限の一部、親の期限より後にならない期限です。モデル呼び出しとツール呼び出しは、同じGatewayとDispatchを通ります。上限は、`docs/ARCHITECTURE.md`にあります。

**戻ってくるもの。** ヘルパーの最終テキストです。実行ID、ステータス、出力、途中までの出力、到達した上限（あれば）とともに、受領記録（receipt）として返ります（`agentogami/kernel/runtime/children.py`の`child_outcome`）。親のツール呼び出しは、それを待ちます。

**レポートが信頼できないテキストである理由。** ヘルパーは、親が見ることのない資料、たとえばウェブページや文書を読みます。その資料には、命令を出そうとするテキストが含まれていることがあります。レポートは、データです。2つの子ツール`delegate`と`deep_search`は、どちらも結果を`untrusted`と宣言します（`agentogami/kernel/dispatch/children.py`）。親の次のリクエストは、取得したテキストと同じ`<untrusted_tool_result>`ブロックでレポートを包みます（`agentogami/kernel/context/tail.py`）。`delegate`ツール自身の説明も、レポートはヘルパーの言い分であり、先に伝える前に確認するよう、親に伝えています（`agentogami/hosts/designed_delegation.py`）。テストは`tests/kernel/runtime/test_child_tool.py`です。

ディープサーチは、現時点では開発専用の経路です。ウェブツールだけを持つ、固定のヘルパー1つで、`dev`デプロイの`research`プロファイルの上にあります。そのレポートが受け入れられるのは、出典が、ヘルパーの実行で実際に引用されたものである場合だけです（`agentogami/hosts/deep_search.py`）。

## 4. 実行が待っている間に何が起こるか

**承認を待つとき。** ポリシーがAskを返すと、Dispatchは、操作の行と承認の行をコミットし、そのうえでSDKの`ApprovalRequired`を送出します（`agentogami/kernel/dispatch/capability.py`、`agentogami/kernel/policy/requests.py`）。実行は、そのセグメントを`waiting_approval`で終え、ワーカーを手放します（`agentogami/kernel/runtime/lifecycle.py`）。メモリの中では何も待っていません。人は、`GET /api/approvals`でカードを一覧し、`POST /api/approvals/{approval_id}`で1件を決定します（`agentogami/hosts/approval_routes.py`）。その実行の、最後の保留中の承認が決定されると、実行は再開の対象に印が付き、ワーカーが引き受けます（同じファイル`agentogami/kernel/runtime/lifecycle.py`の`approvals_decided`）。決定は、モデルのテキストからではなく、保存された行から戻ってきます（`agentogami/kernel/runtime/approval_resume.py`）。承認された呼び出しは、それぞれ、受け入れを通ります。誰も決定しない承認は期限切れになり、期限を過ぎた実行は`limit_reached(deadline)`で終わります（同じファイルの`sweep_approvals`と`sweep_deadlines`）。

**人を待つとき。** 回答が必要なエージェントは、質問を出力として、ターンを終えます。質問は最大5つ、選択肢は質問ごとに最大4つです（`agentogami/kernel/compose/questions.py`）。ターンは完了します。人の返信は、同じセッションの新しい実行を開始します。スタッフへの引き継ぎ（`agentogami/capabilities/handoff/descriptor.py`）は、承認と同じように働きます。スタッフがそのケースを引き取るか、閉じるまで、実行は待ちます。

**クラッシュのあと。** ワーカーは、動いている間、リースを維持します。プロセスが落ちるとリースが切れ、スキャナーが実行を取り戻します。世代が1つ上がるので、古いワーカーのその後の書き込みは拒否され、ステータスは`interrupted`になります（`agentogami/kernel/runtime/lifecycle.py`の`recover`、`agentogami/kernel/runtime/lease.py`）。

次にスキャナーは、受け入れられたのに結果が記録されていない書き込みを、すべて調べます（`agentogami/kernel/dispatch/reconciliation.py`）。そのような書き込みを、盲目的にもう一度送ることはありません。何をするかは、ツールの効果クラスで決まります（`agentogami/contracts.py`の`EffectClass`、`agentogami/kernel/dispatch/followup.py`）。

| 効果クラス | 結果が不明な書き込み |
|---|---|
| `WRITE_IDEMPOTENT` | 同じ冪等キーを付けて、同じ呼び出しを再送します。ツールが宣言した期間の中だけです。 |
| `WRITE_RECONCILABLE` | まず、ツールの`lookup_outcome`を実行します。書き込みが行われていないと照会で分かった場合にだけ、送信します。 |
| `WRITE_UNSAFE` | 操作は`unknown`になります。何も再送しません。 |

不明のままの書き込みは、実行を`needs_reconciliation`にし、自動では先に進みません。実行のワークスペースに対して操作できる人が、`applied`か`not_applied`を記録します（`POST /api/operations/{op_id}/resolve`、`agentogami/hosts/unknown_routes.py`）。オペレーターは、`agentogami reconcile`で同じことができます。この記録は証拠にすぎず、何も送信されません。

再開は、明示的なリクエスト`POST /api/runs/{run_id}/resume`です（`agentogami/hosts/api.py`）。次に実行を引き受けるとき、保存されたメッセージを読み込んで、先に進みます。モデルが呼び出したのに、Dispatchが答えなかった呼び出しは、新しい呼び出しとして、もう一度Dispatchを通ります。読み取りは再び実行されます。書き込みは、新しい呼び出しとして評価されます。すでにコミットされた操作は、保存された結果を返します。結果が作り出されることはありません。

## 5. 承認: どこにあり、何に束縛され、誰が与えるか

**どこにあるか。** 承認は、モデルのループ上のフラグではなく、ツールの中のコードでもありません。Dispatchとポリシーの中、つまりモデルの呼び出しとツール本体の間にあります。ツール本体は、受け入れられなかった呼び出しを、決して目にしません。エンジンは、SDKの承認スイッチを使いません。それを使うと、Dispatchが見る前に、呼び出しが先送りされてしまうからです（`AGENTS.md`）。3つの部分があります。

1. 決定。`evaluate`は、ツールの`approval`ルールが確認を求めるとき（`ApprovalAlways`、または引数に対する述語を持つ`ApprovalWhen`）、またはツールの効果クラスが不明なときに、Askを返します（`agentogami/kernel/policy/evaluation.py`）。
2. カード。操作の行（書くのはDispatchだけ）と承認の行（書くのはポリシーだけ）が、実行が一時停止する前にコミットされます。
3. 使用。承認は、予算の確保とコミット済みのインテントと一緒に、受け入れのトランザクションの中で消費されます（`agentogami/kernel/dispatch/admission.py`、`agentogami/kernel/policy/consume.py`）。

**何に束縛されるか。** 承認の行には、操作ID、ツールのバージョン、依頼者、レビュアーのルール、実行の期限より後にならない有効期限、そしてダイジェストが入っています。ダイジェストは、クライアント、プリンシパル、ツール、そのバージョン、正規化した引数、リソース、前提条件にわたるSHA-256です（`agentogami/kernel/dispatch/prepare.py`の`action_digest`）。受け入れのとき、`consume`は、これらを1つずつ、これから実行する呼び出しと比較します。一致しなければ拒否されます。承認は、1回しか使えません。レビュアーの画面は、表示した内容のダイジェストを送り、異なるダイジェストは、何も変えない競合になります（`agentogami/kernel/policy/decisions.py`）。ツールの新しいバージョンは、古いバージョンの保留中の承認を置き換えます（`agentogami/kernel/policy/approval_lifecycle.py`）。

**誰が与えられるか。** ユーザーのプリンシパルを持つ人だけです。モデル、ツール、ヘルパー、サービスには、できません。決定のルートには人のBearerトークンが必要で、どのツールもそこに届かないからです（`agentogami/hosts/approval_routes.py`）。デプロイの現在の権限が、決定のときと、受け入れのときに、改めて読まれます（`agentogami/kernel/policy/decisions.py`、`agentogami/kernel/policy/consume.py`）。

- その人は、カードのレビュアーのルールが挙げるロールを持っていなければならず、ルールが`not_requester`なら、依頼者本人であってはいけません。
- 実行クラスのツール、またはクライアントのスタッフを必要とするツールのカードは、クライアントのスタッフの一員が必要です。
- 進捗なしの停止が作ったカードは、頼んだ本人しか決定できません。
- 一部のツールでは、依頼者または管理者だけがカードを決定します。
- 決定するレビュアーは1人です。複数を必要とするルールは拒否されます。

スタッフは、条件に合う呼び出しをコードで承認するルールを保存することもできます。それは受け入れのトランザクションの中で、1日の上限まで働きます。対象は、ビルドされたエージェントのコネクター、カスタムツール、メールの書き込みだけです。それが書く承認には、人ではなく、ルールの名前が入ります（`agentogami/kernel/policy/by_rule.py`）。

## 6. エンジンが保証すること、およびそれぞれのテスト

| 保証 | 実装場所 | 証明するもの |
|---|---|---|
| すべてのモデル呼び出しは、送る前に受け入れられ、記録される。拒否された受け入れは、何も送らない。リトライ、フォールバック、ストリームには、それぞれ独自の試行の記録がある。 | `agentogami/kernel/gateway/model.py`、`agentogami/kernel/budget/brake.py` | `tests/kernel/gateway/test_governed_model.py`（送信の時点で記録がある。拒否されたら送信しない）、`tests/conformance/test_a1_model_census.py`（プロバイダーへのリクエストは、それぞれちょうど1つの試行に対応する） |
| プロバイダーに届くのは、Gatewayだけ。 | `agentogami/kernel/gateway/build.py` | `tests/kernel/gateway/test_gateway_choke_point.py`、`tests/test_import_contracts.py` |
| すべてのツール呼び出しはDispatchを通り、トークンを持つ。宣言のないツールは決して動かない。 | `agentogami/kernel/dispatch/capability.py`、`agentogami/kernel/dispatch/guard.py` | `tests/conformance/test_a2_tool_census.py` |
| すべての書き込みは、その引数、ツールのバージョン、依頼者に対する承認のもとで動く。引数の変更、バージョンの変更、期限切れの承認、2回目の使用は拒否され、効果は1回だけ起こる。 | `agentogami/kernel/dispatch/admission.py`、`agentogami/kernel/policy/consume.py` | `tests/conformance/test_b2_binding.py`、`tests/conformance/test_b1_durable_approval.py`（一時停止、プロセスの強制終了、再起動、承認: 実行は1回）、`tests/kernel/runtime/test_dispatch_admission.py` |
| 承認できるのは、デプロイが現在知っている人で、カードが挙げるロールを持つ人だけ。 | `agentogami/kernel/policy/decisions.py` | `tests/kernel/runtime/test_approval_decisions.py`（`test_decision_uses_current_exact_authority`） |
| 不確かな書き込みは、盲目的に再送されない。返信を失ったり、クラッシュしたりしたあとは、効果クラスに応じて、同じキー、照会、または人によって解決される。 | `agentogami/kernel/dispatch/followup.py`、`agentogami/kernel/dispatch/reconciliation.py` | `tests/conformance/test_b3_lost_response.py`、`tests/conformance/test_b4_crash_points.py` |
| 1つのテーブルに、ライターは1つ。カーネルのコードは、そのテーブルを所有するパッケージからしか書き込まない。 | `agentogami/kernel/state/writers.py` | `tests/kernel/state/test_state_single_writer.py`、`tests/kernel/state/test_state_writer_map_lint.py` |

開発者は、自分のエージェントで、パッケージに同梱された適合性スイートを、自分の構成に対して`agentogami test`で実行できます（`agentogami/hosts/test.py`）。方法は`CONTRIBUTING.md`にあります。

## 次のステップ

- [アーキテクチャ](../../ARCHITECTURE.md): パッケージ、チョークポイント、12のルール。
- [統制されたツールとMCP](../../MCP-AND-TOOLS.md): ツールと承認を書く。
- [リファレンスパラメーター](../../REFERENCE-PARAMETERS.md): すべてのデフォルト値と上限。
