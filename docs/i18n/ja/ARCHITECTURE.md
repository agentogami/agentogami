---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# アーキテクチャと統制の不変条件

対象読者: システムの全体像を知りたいコントリビューターとレビュアー · 7分

Agentogamiは、**対話によるエージェント開発**（常駐のBrainが担当します。[`clients/brain/`](../../../clients/brain)）と、**決定的なランタイムの統制**（[`agentogami/kernel/`](../../../agentogami/kernel)と[`agentogami/hosts/`](../../../agentogami/hosts)が強制します）を分けています。

```mermaid
flowchart TB
    subgraph Surface["ユーザーと開発者の接点"]
        UI["Studio Web UI (ui/)"]
        API["OpenAI互換 /v1 API"]
        MCP["Streamable HTTP /mcp (Claude, Cursor, VS Code)"]
        SDK["TypeScript SDK (sdk/typescript/)"]
    end

    subgraph Host["ホスト層 (agentogami/hosts/)"]
        HTTP["FastAPI HTTP / SSE ホストと認証"]
        EVAL["セルフテストランナーと較正済みジャッジ"]
        APP["アプライアンスと公開デプロイヤー"]
    end

    subgraph Clients["1つのエンジンの上のエージェント (フォークしない)"]
        BRAIN["Brain (clients/brain/ — オペレータープロファイル)"]
        AGENT["納品された業務エージェント (agent.yaml + tools/)"]
    end

    subgraph Kernel["統制されたカーネル (PydanticAI上の agentogami/kernel/)"]
        COMP["構成とコンテキストの調整"]
        GW["モデルGateway (予算の確保, max_retries=0, フォールバック, キャッシュ)"]
        DISP["ツールDispatch (スコープ, ハッシュに束縛された人間の承認, 永続的なインテント)"]
        STATE["単一ライターの状態とアウトボックスのイベント"]
    end

    subgraph Infra["支える基盤と機能"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["隔離された兄弟サンドボックス (--network none)"]
        EXT["プロバイダー (Anthropic, OpenAI, OpenRouter, ローカル, Bedrock, Foundry)"]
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

## 書き込みの承認と、冪等な実行のライフサイクル

```mermaid
sequenceDiagram
    participant U as 人間のレビュアー (Studio)
    participant H as HTTPホスト
    participant D as カーネルのDispatch
    participant DB as PostgreSQL (単一ライター)
    participant T as 外部の宛先ツール

    Note over D,DB: 1. モデルが WRITE_RECONCILABLE のツール呼び出しを提案する
    D->>DB: 保留中の承認の行と、表示した引数そのもののSHA-256ハッシュを保存
    D-->>H: 実行が一時停止 (status = waiting_approval)
    U->>H: 承認をクリック (コンテンツハッシュ付きの、認証済みHTTP POST)
    H->>DB: 検証済みの user_confirmed イベントを記録 (LLM/MCPからは呼び出せない)
    D->>DB: 現在の認可、引数ハッシュの一致、予算の確保、永続的なインテントを再検証
    D->>T: 決定的な idempotency_key で書き込みを実行
    alt ネットワークのタイムアウトやクラッシュで結果が不明
        D->>T: lookup_outcome(idempotency_key) で照合 — 盲目的な再実行はしない
    end
    D->>DB: 受領記録をコミットし、予算を精算
```

---

## ヘルパー（委任）

ヘルパーは、親が`delegate`ツールで起動する子の実行です。[エージェントの仕組み](../../HOW-AN-AGENT-WORKS.md)に、これがターンのどこにあるかを示しています。この節では、そのルールを説明します。

**ヘルパーの宣言。** エージェントは、`agent.yaml`の`capabilities.delegation.helpers`にヘルパーを並べ（それぞれに名前、説明、指示）、`limits.max_depth: 1`を設定します。子のスペックや上限は書きません。エンジンが親から子のスペックを導き出し、ハッシュで固定します（`agentogami/hosts/designed_delegation.py`）。構成ルール`designed-helpers`は、`allowed_specs`、`max_concurrent`、`sublimit`、`timeout_s`を手で設定したスペックを拒否します（`agentogami/kernel/compose/validation.py`）。

**ヘルパーが受け取るもの。**

- 1つのテキスト、つまり呼び出しの`input`引数だけです。履歴のない新しいセッションで渡されます（`agentogami/kernel/runtime/children.py`）。
- 親のモデル、ポリシー、予算の通貨と、短いレポートで返信せよという指示。
- ナレッジ検索、ウェブ、ショップの機能だけで、しかも読み取りツールだけです。ヘルパーは、スキル、MCPサーバー、メモリ、タスク、コード実行を持たず、自分のヘルパーも持ちません（`limits.max_depth: 0`）。`create_schedule`、`set_auto_resume`、`memory_write`、`memory_edit`は、どの子でもブロックされます（`agentogami/capabilities/delegation/scope.py`）。
- 親と同じ人物、同じGateway、同じDispatch。ヘルパーのモデル呼び出しは受け入れられて記録され、ツール呼び出しは、ほかの実行と同じように認可されます。

**戻ってくるもの。** 親の`delegate`呼び出しはヘルパーの完了を待ち、受領記録（receipt）を受け取ります。ヘルパーの実行ID、ステータス、出力、途中までの出力、到達した上限、未解決の操作が入っています（`agentogami/kernel/runtime/children.py`の`child_outcome`）。返信は2,000トークンで切られます。この受領記録は、信頼できないテキストです。親の次のリクエストには、ウェブページと同じように`<untrusted_tool_result>`ブロックに入って届きます（`agentogami/kernel/dispatch/children.py`、`agentogami/kernel/context/tail.py`）。ヘルパーは読み取りだけを行うので、ヘルパーが提案する変更は、親による新しい呼び出しになります。その呼び出しは、ほかの呼び出しと同じように、Dispatchとポリシーを通ります。

**深さと上限。**

- 深さは1です。深さ0の親はヘルパーを起動できます。ヘルパーがさらにヘルパーを起動することはできません（`agentogami/kernel/dispatch/children.py`、`agentogami/capabilities/delegation/scope.py`）。
- 1つの親について、開いているヘルパーの割り当ては最大3つです（`agentogami/kernel/budget/children.py`の`allocate_child`）。`delegate`ツールは逐次実行なので、実際には、親が同時に持つヘルパーは1つです。
- 各ヘルパーに与えられるのは、親の実行の上限の最大30パーセントです。対象は、モデルリクエスト、ツール呼び出し、稼働時間、拒否、支出です。下限は、モデルリクエスト3回とツール呼び出し1回です。これらは、実行ツリーに残っている分を上限とし、親自身の回答のために、モデルリクエストを1回分残します。ヘルパー自身のスペックが許す以上を取ることはありません。
- 親は、予算の10パーセントを予備として保ちます。ヘルパーの支出は、ヘルパーの起動時に、親の許容額から確保されます。確保によって予備を割り込む場合、呼び出しは`limit_reached(budget)`で止まります（`agentogami/kernel/budget/children.py`）。
- ヘルパーの期限が、親の期限より後になることはありません。
- 実行をキャンセルすると、ヘルパーを含む実行ツリー全体がキャンセルされます（`agentogami/kernel/runtime/lifecycle.py`の`cancel`）。
- これらの数値は、[REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)の行になっています。

**ディープサーチ。** `deep_search`ツールは、ウェブツールだけを持つ、固定のヘルパーです。使えるのは、`dev`デプロイの`research`プロファイルだけです（`agentogami/hosts/deep_search.py`）。出典付きのレポートを返し、エンジンは、その出典がヘルパーの実行で実際に引用されたものである場合に限り、レポートを受け入れます。その結果も、信頼できないテキストです。

---

## 強制されるパッケージの境界（`.importlinter`）

[`.importlinter`](../../../.importlinter)は、CIを実行するたびに、22のアーキテクチャ上の契約を検査します。

1. **`agentogami.contracts`と`agentogami.api`:** バージョン管理された末端の契約です（`tests/contracts/`のゴールデンファイルとsemver検査）。ランタイムの内部、Webフレームワーク、プロバイダーSDKは、一切インポートしません。
2. **`agentogami.kernel`:** PydanticAI上で`AgentSpec`と`DeploySpec`を構成し（`compose`）、コンテキストを調整し（`context`）、モデルリクエストを受け入れて振り分け（`gateway`）、ツールを分類して認可し（`dispatch`、`policy`、`budget`）、状態を永続化します（`state`、`events`）。**プロバイダーSDK（`anthropic`、`openai`、`google`）をインポートしてよいのは、`agentogami.kernel.gateway`だけです。**
3. **`agentogami.capabilities`と`agentogami.adapters`:** pgvectorとBM25の語彙検索を組み合わせた検索（ペルシア語とアラビア語の正規化、任意のTesseract/PDFium OCR付き）、隔離されたDockerコードサンドボックス、ガード付きの外向きHTTP/SQL/MCPアダプター、ボールトのシークレットリゾルバー。
4. **`agentogami.hosts`:** 1つのASGIホスト、バックグラウンドのワーカー、品質セルフテストのランナー、単一コンテナのアプライアンススーパーバイザー、そして`/v1`、`/mcp`、ウィジェットの配信チャネル。
5. **`clients/brain`:** `agentogami.api`の上だけに作られた、常駐AIエンジニアのパッケージです。**ルートの`agentogami`パッケージが`brain`をインポートすることはありません。**

---

## 12のエンジニアリングの不変条件

1. **ゲートを開くのは、検証された人間のHTTPイベントだけです:** モデル、ツール、MCPクライアント、ヘルパーのどれも、自分の作業を確認済みや承認済みにはできません。
2. **Brainは機械的な事実を書きません:** ビルドの状態、セルフテストの合格率、公開の状態、トークンの支出は、実際に動いたものからエンジンが記録します。
3. **確認はSHA-256コンテンツハッシュに束縛されます:** 提案やツールの引数が1バイトでも変われば、以前の承認は無効になります。
4. **シークレットはボールトへの参照です:** プロンプト、スペック、ログ、イベント、エクスポートが持つのは`{secret: name}`であり、生の認証情報ではありません。
5. **チョークポイントは1つ:** すべてのモデル呼び出しは**Gateway**を通り、すべてのツール呼び出しは**Dispatch**を通ります。
6. **書き込みの受け入れはアトミックで、盲目的な再実行はゼロ:** 書き込みが実行されるのは、現在の認可、期限内で引数が完全に一致する承認、予算の確保、コミット済みの永続的なインテントがそろったときだけです。結果が不明なときは、盲目的に再実行せず、実行を止めます。
7. **1つのテーブルに、ライターは1つ:** すべてのデータベーステーブルには、それを所有する1つのライターモジュールがあり、`tests/kernel/state/`のASTダイジェスト固定で強制されます。
8. **プロバイダー固有の癖はGatewayの中に閉じ込めます:** エラーは構造で分類し、Gatewayの外で壊れやすい部分文字列の一致に頼ることはしません。
9. **エージェントは設定とドメインツールです:** ユースケースのためにエンジンをフォークすることはありません。振る舞いは、プリセットと`agent.yaml`で決まります。
10. **公開契約はバージョン管理されます:** 追加するフィールドにはデフォルト値を付けます。互換性を壊すワイヤーや契約の変更は、`tests/test_contract_semver.py`で失敗します。
11. **すべてのデフォルト値は[REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)にたどれます:** `OBSERVED`、`PROPOSED`、`NET-NEW`のラベルが付き、`tests/test_config_conformance.py`で検証されます。
12. **マイグレーションは前方のみ:** Alembicのheadは1本の直線です（`alembic heads`で確認します）。`downgrade`スクリプトはなく、無停止のロールバックのために、後方互換の追加的なDDLだけを使います。

## 次のステップ

- [エージェントの仕組み](../../HOW-AN-AGENT-WORKS.md): 1回のターンを、手順を追って説明します。
- [リファレンスパラメーター](../../REFERENCE-PARAMETERS.md): すべてのデフォルト値と上限。
- [CONTRIBUTING.md](../../../CONTRIBUTING.md): これらのルールの下でコードを変更する方法。
