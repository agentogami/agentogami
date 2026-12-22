---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# クイックスタート

対象読者: Agentogamiを自分のマシンで動かしたい人 · 読むのに3分、実行するのに約2分

**Agentogami Studio**、常駐の**Brain**、**PostgreSQL**（`pgvector`）、**OCR**、**公開**（Go live）のデプロイヤーを、2分足らずでローカルに動かします。または、オフラインで使えるPython + TypeScriptの開発環境を用意します。

---

## 方法1: OpenRouterのキー1つで（最も速い）

[OpenRouter](https://openrouter.ai)のAPIキーをお持ちなら、**キー1つ**で、プラットフォーム全体を動かせます（Brainには Claude OpusとSonnet、フォールバックにGPT-5.4、ナレッジの埋め込みには1024次元の`baai/bge-m3`を使います）。

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

`.env`を編集して、次を設定します：

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

スタックを起動します：

```bash
docker compose up -d --wait
```

Composeは、用意されたイメージ（`ghcr.io/agentogami/agentogami`）を取得します。取得できない場合は、あなたのコピーからビルドします。`--wait`は、Studioが応答するまで戻りません。

ブラウザーで `http://127.0.0.1:8080` を開き、`.env`の`STUDIO_ACCESS_TOKEN`でサインインします（既定値は`agm-local-dev-token`）。

- **8080番ポートがすでに使われている**場合は、`.env`で`STUDIO_PORT`を設定します（例: `STUDIO_PORT=8090`）。`docker compose up -d --wait`をもう一度実行し、そのポートを開きます。
- **コードを変えた場合**は、`docker compose up --build -d --wait`を実行します。公開されているイメージではなく、あなたのコピーをビルドします。
- **リリースを固定する場合**は、`.env`の`AGENTOGAMI_VERSION`にリリース番号を設定します（例: `v0.2.0`のリリースなら`0.2.0`）。未設定の場合、スタックは最新の`main`（`latest`）を動かします。更新するには、`docker compose pull`を実行してから、`docker compose up -d --wait`を実行します。

### 公開（Go live）

スタックには、公開（Go live）のデプロイヤー（`golive`サービス）が含まれています。ビルドが終わったエージェントで**公開**（Go live）を押すと、デプロイヤーは、そのエージェントを、このマシン上で独自のコンテナ群として起動します。Studioには、そのチャットページが表示されます（例: `http://127.0.0.1:8100/chat`）。

公開中の各エージェントには、8100から8199までの、次の空いているポートが割り当てられます（`AGENTOGAMI_GOLIVE_PORTS`）。割り当ては127.0.0.1だけです。公開中のエージェントは、このサーバーのモデルキー（`.env`、またはStudioの**オペレーター**（Operator）で設定したもの）を使います。スタックを停止しても（`docker compose down`）、公開中のエージェントは動き続けます。止めるには、Studioで**停止**を押します。

デプロイヤーは Docker のソケットを持つため、このマシン上でコンテナを起動・停止できます。[セルフホスト](SELF-HOSTING.md#docker-composeでの公開go-live)では、その権限で何をするか、何をどこに保存するか、そしてデプロイヤーなしで動かす方法を説明しています。

---

## 方法2: AnthropicとOpenAIのキーを直接使う（既定の`prod`プリセット）

`.env`で`AGENTOGAMI_ENV=prod`のままにして、各プロバイダーの直接のキーを追加します：

```dotenv
AGENTOGAMI_ENV=prod
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...          # optional fallback & judge models
OPENROUTER_API_KEY=sk-or-...   # used when ingesting PDF/web documents into pgvector
```

```bash
docker compose up -d --wait
```

---

## 方法3: 隔離されたコードのサンドボックス

デフォルトでは、[`docker-compose.yml`](../../../docker-compose.yml)は`app`を権限のないユーザー（`uid 10001`）として動かし、`/var/run/docker.sock`はマウントしません。

Brainに、信頼できないPythonを実行させたり、新しく生成したカスタムツールを検証させたりする場合は、隔離された兄弟コンテナの中で行わせます（`--network none`、`--read-only`、`--cap-drop ALL`、`--pull=never`）。その場合は、[`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml)を重ねます：

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## 方法4: 開発環境とオフラインのテストスイート

Agentogamiのテストスイートは、ループバック以外へのネットワーク通信をすべて遮断し（`tests/conftest.py`）、決まった動きをするモデルの模擬（fake）を使います。そのため、**API料金は0ドル**で、完全にオフラインで開発とテストができます。

### 前提条件

- **Python 3.12以上**
- **Node.js 20以上 / 22以上**（Studioの`ui/`用）
- **PostgreSQL 16とpgvector**（`@pytest.mark.postgres`が付いた、ステートとRAGのテストに必要）

### インストールして確認する

```bash
# 1. Start a disposable local pgvector test database (optional if you already run Postgres 16 + pgvector)
docker run -d --name agentogami-pg-test \
  -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami \
  -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test \
  pgvector/pgvector:pg16

# 2. Create virtualenv and install exact pinned dependencies
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip>=25.1"
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain

# 3. Verify architecture boundaries, single Alembic head, and generated wire schemas
.venv/bin/lint-imports
.venv/bin/alembic heads
.venv/bin/python scripts/gen_wire_types.py --check
.venv/bin/python scripts/gen_agentspec_schema.py --check

# 4. Run offline tests (database name must end in `_test`)
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
.venv/bin/python -m pytest tests/conformance tests/contracts -q

# 5. Build Studio and run the design-system & WCAG contrast checks
npm --prefix ui ci
npm --prefix ui run build
npm --prefix ui run check:design-system
```

### 例のエージェントをコマンドラインで検証する

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## 次に読むもの

- [最初のエージェント](FIRST-AGENT.md): `agentogami new`、`dev`、`run`。
- [エージェントを使う](USE-YOUR-AGENT.md): チャットページ、ウィジェット、APIとMCP。
- [モデルプロバイダー](PROVIDERS.md): ほかのモデルと、Ollamaによるローカルのモデル。
- [セルフホスト](SELF-HOSTING.md): 本番の設定と、単一コンテナのアプライアンス。
- [アーキテクチャ](ARCHITECTURE.md): この設計が守るルール。
