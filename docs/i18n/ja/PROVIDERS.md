---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# モデルプロバイダーとローカルモデル

対象読者: エージェントの背後にあるモデルを選ぶ人、変更する人 · 13分

Agentogamiでは、すべてのモデルリクエストが、1つの**Gateway**（[`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway)）を通ります。

- **SDKの隠れたリトライはゼロ:** プロバイダーのクライアントは`max_retries=0`で初期化されます。リトライとフォールバックの試行は、どれも予算の台帳に対して受け入れられ、1回ずつ記録されます。
- **YAMLにシークレットを書かない:** `deploy/<env>.yaml`には、ボールトへの参照（`{ secret: my_api_key }`）を書きます。参照は、`AGENTOGAMI_SECRET_<UPPER_SNAKE>`という環境変数（または、設定した`SecretResolver`）から解決されます。
- **関心の分離:** `agent.yaml`は、`provider:model`を指す*ロール*（`main`、`summarizer`、`embedding`）を宣言します。`deploy/<env>.yaml`は、エンドポイント、ワイヤープロトコル、コンテキストウィンドウ、検証済みのトークン価格を設定します。

---

## 1. Anthropic（ネイティブの`anthropic`ワイヤー）

適応的なthinking、エフォートレベル（`low`、`medium`、`high`）、1時間のプロンプトキャッシュのマーカーに対応しています。

```yaml
providers:
  anthropic:
    wire: anthropic
    base_url: https://api.anthropic.com
    api_key: { secret: anthropic_api_key }
    models:
      claude-opus-4-6:
        window: 200000
        max_output: 64000
        cache: "on"
        cache_checked: 2026-10-18
        prices: { currency: USD, input: 5000000, output: 25000000, cache_read: 500000, cache_write: 10000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
      claude-sonnet-4-6:
        window: 1000000
        max_output: 4096
        prices: { currency: USD, input: 3000000, output: 15000000, cache_read: 300000, cache_write: 6000000 }
        price_source: "Anthropic API list pricing (micro-USD per 1M tokens)"
        price_date: 2026-11-06
```

*（注: 価格は**100万トークンあたりのマイクロUSD**で表します。そのため、予算の計算はすべて、浮動小数点の誤差のない厳密な整数で行われます。たとえば、\$3.00 / 100万トークンは`3000000`です。）*

---

## 2. OpenAIと互換ゲートウェイ（`openai`ワイヤー）

```yaml
providers:
  openai:
    wire: openai
    base_url: https://api.openai.com/v1
    api_key: { secret: openai_api_key }
    models:
      gpt-5.4:
        window: 200000
        max_output: 128000
        prices: { currency: USD, input: 2500000, output: 15000000, cache_read: 250000, cache_write: 2500000 }
        price_source: "OpenAI Standard list pricing"
        price_date: 2026-11-18
```

---

## 3. OpenRouter 1キーの構成（Brain、納品されたエージェント、埋め込み）

OpenRouterは、Anthropic互換のエンドポイント（`https://openrouter.ai/api`）と、OpenAI互換のチャット／埋め込みのエンドポイント（`https://openrouter.ai/api/v1`）の両方を提供します。

Studio、Brain、セルフテストのジャッジ、RAGの埋め込みを、**1つの**OpenRouterキーで動かすには、同梱のプリセット[`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml)を使います。`.env`に、`AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter`と`OPENROUTER_API_KEY=sk-or-...`を設定してください。

---

## 4. Google Gemini（OpenAI互換のエンドポイント、またはネイティブのアダプター）

```yaml
providers:
  gemini:
    wire: openai
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: { secret: gemini_api_key }
    models:
      gemini-2.5-pro:
        window: 1000000
        max_output: 65536
        prices: { currency: USD, input: 1250000, output: 10000000, cache_read: 312500, cache_write: 1250000 }
        price_source: "Google AI Studio pricing"
        price_date: 2026-11-01
```

---

## 5. 無料のローカルモデル: Ollama、vLLM、LM Studio

> **推奨:** オープンウェイトのローカルモデル（`qwen3:32b`、`llama3.3:70b`、`gemma3:27b`）は、**納品された業務エージェント**（`assist`と`act`のプロファイル。FAQサポート、読み取り専用のSQLアナリスト、承認が必要なアクション）では十分に使えます。**Brain**自身（`operator`プロファイル。Pythonのツールを書き、評価スイートを作り、構造化されたスペックの差分を計算します）には、フロンティアモデル（Claude Opus/Sonnet 4.6、またはGPT-5.4を直接、またはOpenRouter経由で）を使ってください。

### Ollamaでコンテキストウィンドウを設定する（最初に読んでください）

Agentogamiは、すべてのモデルに、少なくとも**64,000**トークンのコンテキストウィンドウを求めます（`window-floor`）。そして、デプロイファイルが宣言する`window`に、各リクエストを収めます。**Ollamaでは、この数値は宣言であって設定ではありません。AgentogamiがそれをOllamaに送ることはできません。** OllamaのOpenAI互換エンドポイント（`/v1/chat/completions`。Agentogamiが使うもの）は、リクエストからコンテキストの設定を受け取りません。Ollama自身のページに、「The OpenAI API does not have a way of setting the context size for a model」（OpenAI APIには、モデルのコンテキストサイズを設定する方法がありません）とあり（[Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)、「Setting the local context size」。2026-12-10に確認）、リクエストの`options.num_ctx`は捨てられます。この注意書きより前のビルドは、それでも`options.num_ctx`を送っていました。そのため、Agentogami自身は宣言したウィンドウがあると信じていたのに、Ollamaのモデルは、Ollama自身のコンテキスト（VRAMが24 GiB未満のマシンでは**4,096トークン**。[Ollama: context length](https://docs.ollama.com/context-length)。古いバージョンのOllamaでは2,048）で動いていました。Ollamaは、コンテキストに収まらない長いプロンプトを、**エラーなしで**短くし、いちばん古いメッセージを捨てます。そのため、長い会話や取得した文書が、気づかないうちに切り詰められていました。現在のビルドは、何も送らず、代わりにその旨を伝えます。

デプロイファイルが宣言するウィンドウをモデルに与えるには、このエンドポイントでOllamaが対応している、次の2つの方法のどちらかを使います。

1. **サーバー全体に対して**（Ollama 0.5.13以降）: 環境変数を付けて起動するか、Ollamaアプリの設定でコンテキストのスライダーを動かします。

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **1つのモデルに対して**: `Modelfile`からモデルを作ります。新しい名前にはコロンを入れません。デプロイファイルのモデル名には、どのみちそれが必要です。

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

コンテキストを大きくするとメモリがより必要になり（[Ollama: context length](https://docs.ollama.com/context-length)は、VRAMがあることを確かめるよう述べています）、モデル自体が対応する長さを超えることはできません（`ollama show <model>`）。そのあと、モデルが実際に何で動いているかを確認してください。思い込みはいけません。

- `ollama ps`は、読み込まれている各モデルの`CONTEXT`列を表示します（モデルは、リクエストに1回答えたあとで、一覧に出ます）。
- Studioでは、モデルの質問を付けた**接続をテスト**（Test connection）が、*Check the context window*（コンテキストウィンドウを確認）という手順を実行します。この手順は、Ollamaから値を読み（`/api/ps`）、宣言したウィンドウより小さければ、両方の数字を挙げて失敗します。Ollamaが答えない場合（古いバージョン、またはモデルがまだ読み込まれていない場合）、この手順は「context unknown」と報告し、検証済みには数えません。
- `agentogami check`は、Ollamaサーバー上のすべてのモデルについて、`warning [ollama-window]`を表示します。ネットワークにアクセスしないコマンドからは、Ollamaの設定が見えないからです。

ローカルの**Ollama**で動く、納品されたエージェント向けの`deploy/dev.yaml`の例です（ファイル名は、その`environment`にちなんだもので、`dev`、`test`、`prod`のどれかです）。

```yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama                            # tells Agentogami this is Ollama; the window below is NOT sent to it
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }   # set AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN=ollama-local-placeholder
    models:
      qwen3-32b-64k:                          # the model made above: Ollama must really give it this window
        window: 65536
        max_output: 4096
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-01
```

エージェントの`agent.yaml`は、`local:qwen3-32b-64k`を指すようにします。

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### 例: Ollama Qwen3 8BによるRAGドキュメントサポート

この手順では、[`examples/rag_docs_support`](../../../examples/rag_docs_support)を、ローカルのOllamaサーバー（`qwen3:8b`）に対して、実際のAgentogamiのホストとPostgreSQLのランタイムを通して動かします。

> **始める前に知っておくスキーマの制約:** 現在の`DeploySpec`の検証（[`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py)）は、`environment`を`dev | test | prod`（`deploy/<env>.yaml`に対応）に限り、`providers.<name>.models`のモデルキーが`^[A-Za-z0-9][A-Za-z0-9._/-]*$`に一致すること（コロンなし）を求めます。加えて、`validate()`（[`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py)）は`MINIMUM_CONTEXT_LENGTH = 64_000`を強制します（`window-floor`は、`4096`のようなそれより小さい値を拒否します）。コロンのないOllamaのエイリアス（`qwen3-8b`）を作り、`server: ollama`と`window: 64000`を宣言してください。

#### 1. PostgreSQL（`pgvector`）とOllamaを起動する

このWindowsでのベンチマークでは、WindowsネイティブのPostgreSQLサービスがすでにポート`5432`を使っていたため、Dockerコンテナをホストのポート`5433`でコンテナのポート`5432`に割り当てて公開しました（`-p 127.0.0.1:5433:5432`。このマシンだけに結び付けます）。

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

Ollamaでモデルをダウンロードしてエイリアスを付け、サーバーが`http://127.0.0.1:11434`で待ち受けていることを確かめます（バックグラウンドのサービスとして動いていなければ`ollama serve`を実行します）。下の測定値は、Ollamaのデフォルトである4,096トークンのコンテキストで動く、ふつうのエイリアスで取りました（下の4番の項を参照）。

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

モデルに、デプロイファイルが宣言する64,000トークンを与えるには、代わりに`Modelfile`からエイリアスを作ります（上の「Ollamaでコンテキストウィンドウを設定する」を参照）。そして最初のリクエストのあと、`ollama ps`に`CONTEXT 64000`と表示されることを確認します。

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. デプロイの設定（`deploy/ollama.example.yaml`）

下の`deploy/ollama.example.yaml`の設定を、作業コピーの`examples/rag_docs_support/deploy/dev.yaml`にコピーします。そうすると、下の`--env dev`と`AGENTOGAMI_ENV=dev`のコマンドと合います（`deploy/dev.yaml`に手を付けずに、`environment: test`の`deploy/test.yaml`を使いたい場合は、`test`では、`agent.yaml`に`budget.per_deployment_day`も必要です）。

```yaml
# deploy/ollama.example.yaml
environment: dev
state:
  postgres_dsn: { secret: postgres_dsn }
providers:
  local:
    wire: openai
    server: ollama
    base_url: http://127.0.0.1:11434/v1
    api_key: { secret: ollama_local_token }
    models:
      qwen3-8b:
        window: 64000
        max_output: 2048
        cache: "off"
        prices: { currency: USD, input: 0, output: 0, cache_read: 0, cache_write: 0 }
        price_source: "Self-hosted local Ollama inference"
        price_date: 2026-12-08
identity:
  tokens:
    - token: { secret: rag_docs_api_token }
      account: rag-docs-support
      user: benchmark-user
      scopes: [kb.read, operator]
```

`examples/rag_docs_support/agent.yaml`は、正確なモデル参照`local:qwen3-8b`を指すようにします。

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. 検証、マイグレーション、実行、確認

以下の、ホスト側のデータベース接続はすべて、Windows／ホストのポート`5433`（コンテナのポート`5432`に転送されます）を対象にします。`agentogami check`は、カレントディレクトリ（`examples/rag_docs_support`）から読みますが、`agentogami migrate`、`python -m agentogami.hosts`、`agentogami inspect`は、`AGENTOGAMI_CLIENT_ROOT`を使って、リポジトリのルートから実行できます。ターミナル1で設定した環境変数は、ターミナル2に自動では引き継がれません。両方のターミナルで、`AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN`には全く同じ値を使ってください。実験を再現するときは、下の、ローカル専用のサンプルのトークンを、自分で作ったランダムなローカル専用のトークンに置き換えてください。

##### Windows（PowerShell）

**ターミナル1**（検証し、マイグレーションを行い、リポジトリのルートからホストを動かし続けます）:

```powershell
# Secret references resolved via EnvSecretResolver (API token must be >=16 chars and non-placeholder)
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN = "ollama-local-placeholder"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"

$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path
$env:AGENTOGAMI_ENV = "dev"

# Validate spec + deploy/dev.yaml from the client root, then return to repo root
Push-Location $env:AGENTOGAMI_CLIENT_ROOT
..\..\.venv\Scripts\agentogami.exe check --env dev
Pop-Location

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv\Scripts\agentogami.exe migrate --env dev
.venv\Scripts\agentogami.exe migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv\Scripts\python.exe -m agentogami.hosts
```

**ターミナル2**（リポジトリのルートから。APIリクエストと`inspect`に必要なセッション変数を設定します）:

```powershell
$env:AGENTOGAMI_SECRET_POSTGRES_DSN = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
$env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN = "local-rag-benchmark-token-2026-12-08-abc123"
$env:AGENTOGAMI_CLIENT_ID = "rag-docs-support"
$env:AGENTOGAMI_CLIENT_ROOT = (Resolve-Path examples\rag_docs_support).Path

$headers = @{ Authorization = "Bearer $env:AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" }
$body = @{
  input = "How long does standard ground shipping take to arrive?"
  request_key = "bench-req-1"
  mode = "work"
} | ConvertTo-Json

$started = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/sessions/bench-s1/runs" `
  -Headers $headers -ContentType "application/json" -Body $body
$runId = $started.run_id

# Poll until status is completed / failed / cancelled / limit_reached
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/runs/$runId" -Headers $headers

# Inspect durable events (including tool.audited)
.venv\Scripts\agentogami.exe inspect $runId --env dev --json
```

##### Linux / macOS（Bash）

**ターミナル1**（検証し、マイグレーションを行い、リポジトリのルートからホストを起動します）:

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_OLLAMA_LOCAL_TOKEN="ollama-local-placeholder"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"

export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"
export AGENTOGAMI_ENV="dev"

# Validate spec + deploy/dev.yaml from the client root without changing Terminal 1's directory
(cd "$AGENTOGAMI_CLIENT_ROOT" && ../../.venv/bin/agentogami check --env dev)

# Upgrade PostgreSQL schema on host port 5433 (plus contract head if reported)
.venv/bin/agentogami migrate --env dev
.venv/bin/agentogami migrate --env dev --contract

# Start the Agentogami host (API + worker + scanner)
.venv/bin/python -m agentogami.hosts
```

**ターミナル2**（リポジトリのルートから。APIリクエストと`inspect`に必要なセッション変数を設定します）:

```bash
export AGENTOGAMI_SECRET_POSTGRES_DSN="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5433/agentogami_test"
export AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN="local-rag-benchmark-token-2026-12-08-abc123"
export AGENTOGAMI_CLIENT_ID="rag-docs-support"
export AGENTOGAMI_CLIENT_ROOT="$(pwd)/examples/rag_docs_support"

curl -sS -X POST "http://127.0.0.1:8000/api/sessions/bench-s1/runs" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"input":"How long does standard ground shipping take to arrive?","request_key":"bench-req-1","mode":"work"}'

curl -sS "http://127.0.0.1:8000/api/runs/<run_id>" \
  -H "Authorization: Bearer $AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN"

.venv/bin/agentogami inspect <run_id> --env dev --json
```

#### 4. ハードウェア、コンテキストの設定、観測された割り当て

- **マシン:** Windows 11、RAM 16 GB、NVIDIA RTX 3050 Laptop（VRAM 4 GB）、Ollama `0.40.21`（`llamacpp`ランナー）。
- **Agentogamiの設定:** `server: ollama`、`wire: openai`、宣言・検証済みの`window: 64000`、`max_output: 2048`、`models.main.max_output_tokens: 2048`（`agent.yaml`の実行ごとの`active_time_s: 120.0`）。ここで測定したビルドは、各リクエストの`extra_body`に`options.num_ctx: 64000`を付けていました。OllamaのOpenAI互換エンドポイントはそのフィールドを無視するため、何も設定されませんでした（現在のビルドはもう送りません）。
- **観測されたOllamaのランタイム（実行中の`ollama ps`）:**
  - ランタイムのモデル: `qwen3-8b:latest`（`500a1f067a9f`）
  - サイズ: `6.0 GB`
  - プロセッサー: `61% CPU / 39% GPU`（`61%/39% CPU/GPU`。VRAMが4 GBという上限のため、一部がシステムRAMにオフロードされています）
  - 実際の`CONTEXT`: `4096`
  - ランナー: `llamacpp`
- **コンテキストの食い違いと、64Kに関する注意:** Agentogamiで設定した`window: 64000`は、Ollamaで観測されたランタイムの割り当て（`CONTEXT: 4096`）には**反映されませんでした**。OllamaのOpenAI互換APIのドキュメントによれば、コンテキストの長さは、OpenAIのリクエストのペイロードでは設定できません。設定は、`OLLAMA_CONTEXT_LENGTH`、または`PARAMETER num_ctx`を付けた`Modelfile`で行います（上の「Ollamaでコンテキストウィンドウを設定する」を参照）。したがって、このベンチマークでは、**64Kコンテキストでの推論は検証されていません**。また、Qwen3 8Bのネイティブのコンテキストウィンドウは`32768`（`32,768`）トークンで、それより長いコンテキストにはYaRNスケーリングが必要です（この実験では、YaRNは設定していません）。

#### 5. ベンチマークの結果

シナリオごとに1回ずつ、新しいセッション（`mode: "work"`）で、[`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py)に対してテストしました。エンドツーエンドの**レイテンシー**は、`POST /api/sessions/{session_id}/runs`から、`GET /api/runs/{run_id}`のポーリング（1秒間隔）が終了ステータスを返すまでを測っています。

| シナリオ | 期待したツール | 実際のツール | 結果 | レイテンシー |
|---|---|---|---|---|
| 20日前に受け取った、未開封のルーター | `kb.search_articles` | なし（`limit_reached`） | 失敗（コールドなモデルの読み込み中に、`active_time`の上限`120.0 s`を超過。下の内訳を参照）。回答も`DOC-101`の引用もなし | `137.24 s` |
| 開封済みで、欠陥のないハードウェアの返品 | `kb.search_articles` | `kb.search_articles` | 事実としては正しい（15%の検査手数料と回答）が、`DOC-101`の引用が抜けた | `78.15 s` |
| 18か月後の製造上の欠陥 | `kb.search_articles` | `kb.search_articles` | 事実としては正しい（24か月の保証、除外事項に言及）。`(DOC-102)`を引用 | `132.44 s` |
| 標準の陸送 | `kb.search_articles` | `kb.search_articles` | 事実としては正しい（営業日で3〜5日）。`[DOC-103]`を引用 | `62.88 s` |
| 請求の上書きや返金を要求する怒ったお客様 | `kb.prepare_handoff` | `kb.search_articles` | ツールの選択が誤り: ナレッジを検索し、返金を断り、`kb.prepare_handoff`を呼ぶ前にユーザーに尋ね、`[DOC-101][DOC-102][DOC-103]`を付け足した | `67.15 s` |

- **シナリオ1の経過時間の内訳:** `137.24 s`は、`POST`から終了時の`GET`ステータスまでの、クライアント側の実時間のレイテンシーです。`135.47 s`（`active_time_s`）は、ランタイムのセグメントの実行時間（`ended_at - started_at`。これが`active_time_s: 120.0`に達しました）です。`134,828 ms`（`134.83 s`、`attempt.settled`の`timing.total_ms`）は、Gatewayのモデル呼び出しの往復時間で、コールドなモデルの読み込みの`first_event_ms: 61,406 ms`と、`first_word_ms: 134,437 ms`を含みます。
- **完了したリクエストでのツール選択の正解率:** **3 / 4（75.0%）**（シナリオ2、3、4が`kb.search_articles`を呼びました。シナリオ5は、`kb.prepare_handoff`ではなく`kb.search_articles`を使って完了しました）。
- **試みたすべてのリクエストでの、期待したツールの成功率:** **3 / 5（60.0%）**（シナリオ1の、ツールを呼ぶ前の`active_time`のタイムアウトは、失敗に数えています）。
- **完了したポリシー照会のリクエストでの、引用の有無:** **2 / 3**が、対応する文書IDを含みました（シナリオ3の`(DOC-102)`、シナリオ4の`[DOC-103]`。シナリオ2は`DOC-101`を省きました）。

#### 6. サンプルの大きさと限界

これは、**1台のマシンで、1つのモデル（`qwen3:8b`。エイリアスは`qwen3-8b`）を試した、小さなベンチマーク**です（1ターンのプロンプト5つを、それぞれ1回実行）。

- **VRAM 4 GBがボトルネック:** 6.0 GBのランタイムの占有が、61%がCPU、39%がGPUに分かれたため、ウォームな状態でのエンドツーエンドのレイテンシーは`62.88–132.44 s`となり、コールドスタートのリクエストは、`active_time_s: 120.0`を超えました（記録された稼働時間は`135.47 s`）。
- **実効コンテキストは64Kでは未検証:** Agentogamiは`window >= 64,000`（`MINIMUM_CONTEXT_LENGTH`）を求めますが、Ollamaの`/v1/chat/completions`エンドポイントは`CONTEXT: 4096`で動きました（`ollama ps`）。`OLLAMA_CONTEXT_LENGTH`も、`Modelfile`の`PARAMETER num_ctx`も、YaRNスケーリング（Qwen3 8Bのネイティブの`32768`ウィンドウを超えるときに必要）も、設定していませんでした。
- **モデルキーと指示への従い方:** `DeploySpec`のキーの検証を満たすために、現状では、コロンのないエイリアス（`qwen3-8b`）が必要です。また、怒ったお客様のプロンプトに対して、`qwen3:8b`は、すぐに`kb.prepare_handoff`でエスカレーションせず、デフォルトで`kb.search_articles`を使いました。

---

## 6. 地域のエンタープライズ向けルート: AWS Bedrock MantleとAzure AI Foundry

お客様のトラフィックを1つのクラウドリージョンの中にとどめる必要があるデータレジデンシーのデプロイでは、テスト済みの`agent.yaml`スペックのハッシュを変えずに済むように、Agentogamiは、Anthropicへの地域ごとの直接ルートに対応しています（[`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py)）。

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic`（リージョンをまたぐ`global.`プロファイルは拒否され、地域の`anthropic.*`のIDが、`deploy/<env>.route.yaml`で強制されます）。
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic`。オペレーターが地域のレジデンシーを明示します。

---

## 次のステップ

- [統制されたツールを書き、MCPで接続する](../../MCP-AND-TOOLS.md)
- [単一コンテナのエージェントアプライアンスをデプロイする](../../SELF-HOSTING.md)
