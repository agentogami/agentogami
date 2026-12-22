---
translation:
  source: c387251f5905
  status: "draft, needs a native reader"
---
# 最初のエージェント: クローンから回答まで

対象読者: エンジンが自分のツールを動かすところを見たいPython開発者 · 読むだけなら5分、手順を試すなら10分ほど

手順は5つです。インストール、プロジェクトの作成、ツールを1つ書く、起動する、エージェントと会話する。必要なものは、Python 3.12、Anthropic APIキー、Docker（または、pgvectorが入った自前のPostgres 16データベース）です。

## 1. インストール

このリポジトリのクローンから始めます。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[kernel,service]"
```

## 2. プロジェクトを作成する

```bash
agentogami new my-agent --dir ../my-agent
cd ../my-agent
```

プロジェクトには、エージェント（`agent.yaml`）、そのプロンプト（`prompts/system.md`）、ツール1つ（`src/my_agent/tools/words.py`の`text.word_count`）、デプロイ用のファイルが入っています。各ファイルの説明は、プロジェクトの`README.md`にあります。

## 3. ツールを1つ書く

`src/my_agent/tools/units.py`を作成します。

```python
from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class Distance(BaseModel):
    km: float


@tool(ToolSpec(name="units.km_to_miles", version="1", input_model=Distance, effect=EffectClass.READ,
               scopes=frozenset({"units.read"}), approval=NEVER))
async def km_to_miles(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """Convert a distance in kilometres to miles."""
    args = Distance.model_validate(action.prepared.args)
    return ToolOutcome.success(receipt=None, model_result=f"{args.km * 0.621371:.2f} miles")
```

エージェントのツールモジュールがこのツールを持つように、`src/my_agent/tools/__init__.py`に1行を追加します。

```python
from my_agent.tools.units import km_to_miles
```

さらに、エージェントがいつ使うかを分かるように、`prompts/system.md`にも1行を追加します。

```text
When you are asked to convert kilometres to miles, call the units.km_to_miles tool and report its result.
```

ツールが受け取るのは`AuthorizedAction`です。これは検証と認可を済ませた引数であり、モデルが出した生のテキストではありません。外部のものを変更するツール（書き込み）は、承認の方法を宣言します。詳しくは、[MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md)と、プロジェクトの`write_tools.py`の例を見てください。

## 4. 起動する

モデルのキーの値は環境変数に設定します（ファイルには書かないでください）。そのうえで、開発用ホストを起動します。

```bash
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-...
agentogami dev
```

`agentogami dev`は次のことをします。

- エージェントを`http://127.0.0.1:8000`で、このマシンの中だけに公開します（公開アドレスは拒否されます）。APIリファレンスは`http://127.0.0.1:8000/api/docs`にあります。
- `AGENTOGAMI_SECRET_POSTGRES_DSN`が設定されていれば、そのデータベースを使います。設定されていなければ、使い捨てのPostgresコンテナ（`pgvector/pgvector:pg16`）を`127.0.0.1`上に起動します。データはメモリ上に置かれ、devを止めると削除されます。
- データベースのマイグレーションを実行します。
- 新しいローカルトークンを`.agentogami/dev-token`に書き込みます。読み取れるのはあなただけです。このトークンが使えるのは、このdevプロセスだけです。ほかの方法で起動したホストは受け付けず、次にdevを起動すると新しいトークンが書き込まれます。このフォルダーは`.gitignore`に載っています。

そのほかのオプション: 別のポートを使うには`agentogami dev --port 8010`とします。止めるにはCtrl+Cを押します。ファイルを変更しても自動では再読み込みされません。いったん止めて、もう一度起動してください。

## 5. エージェントと会話する

別のターミナルで、プロジェクトのフォルダーに移動します（同じ仮想環境を有効にしておきます）。

```bash
agentogami run
```

```text
you> How far is 42 km in miles?
agent> 42 km is 26.10 miles.
```

`agentogami run`は、ホスト自身のHTTPルートを、`.agentogami/dev-token`のトークンで呼び出します。あるアクションが承認待ちになると、そのアクションを表示して、あなたに尋ねます。あなたの答えは、レビュアーの場合と同じように、ホストの承認ルートに送られます。`exit`と入力すると終了します。別のポートを使う場合は、`agentogami run --url http://127.0.0.1:8010`とします。

## 任意: 型付きの（JSON）回答

別のプログラムがエージェントの回答を読むときは、`agent.yaml`に、その形をJSON Schema（Draft 2020-12、ルートはオブジェクト）として書きます。

```yaml
output:
  always: true
  schema:
    type: object
    properties:
      km: { type: number }
      miles: { type: number }
    required: [km, miles]
    additionalProperties: false
```

`prompts/system.md`で、そのオブジェクトで回答するようにエージェントに指示します。devを止めて、もう一度起動してから、質問します。

```text
you> How far is 10 km in miles?
agent> {"km":10,"miles":6.21}
```

- JSONオブジェクトである回答は、保存する前にスキーマで検証されます。誤っている回答は、問題点の一覧とともにモデルに戻されます。戻せるのは、その実行の3回の出力リトライの範囲内です。
- `always: true`の場合は、JSONオブジェクトでない回答も、やり直しになります。ときどき普通の文章で答えるエージェントでは、この指定を省くか、`false`にしてください。
- リトライを使い切ると、実行は失敗し、回答は保存されません。`agentogami run`は`the run ended failed (output_invalid)`と表示します。
- 回答は、あくまで文字列（JSONのテキスト）です。プログラム側でパースしてください。

## 次のステップ

- 人に使ってもらう: [USE-YOUR-AGENT.md](../../USE-YOUR-AGENT.md)
- CIと同じようにプロジェクトを検査する: `agentogami check --env dev`
- 別のモデルやプロバイダーを選ぶ: [PROVIDERS.md](../../PROVIDERS.md)
- ツール、承認、MCPサーバー: [MCP-AND-TOOLS.md](../../MCP-AND-TOOLS.md)
- エンジンの仕組みと保証していること: [ARCHITECTURE.md](../../ARCHITECTURE.md)
