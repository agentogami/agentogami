---
translation:
  source: f30881f3fed2
  status: "draft, needs a native reader"
---
# エージェントを使う

対象読者: エージェントを公開中にして、人やソフトウェアから話しかけられるようにしたい人 · 10分

公開中のエージェントには、入口が4つあります。どれもあなたがオンにするもので、どの入口も、同じ統制されたエージェントを動かします。ツール、承認、予算、上限は、すべて同じです。

| 入口 | 使う人 | 共有するもの |
|---|---|---|
| [チャットページ](#1-チャットページ) | お客様、同僚 | リンク |
| [ウェブサイト用ウィジェット](#2-ウェブサイト用ウィジェット) | あなたのウェブサイトの訪問者 | HTMLの1行 |
| [API](#3-openai形式のapi) | 自社のソフトウェア | ベースURLとキー |
| [MCP](#4-mcp) | Claude、Cursor、VS CodeなどのAIアプリ | MCPのURLとキー |

それぞれのアドレスをどこで見つけるかは、エージェントがどこで動いているかによって変わります。最後の[アドレスの一覧](#アドレスの一覧)を見てください。

## 始める前に

- エージェントが**公開中**であること。公開（Go live）は、Studioでビルドの最後に出てくるカードです。
- **お客様向けエージェント**であること。社内向けエージェントは、自社のスタッフのためのもので、公開チャットページも、ウィジェットも、開発者用のキーもありません。
- サーバーがエージェントを公開アドレスで提供していること。そうでない場合、Studioは「Not switched on here」と表示します。[SELF-HOSTING.md](../../SELF-HOSTING.md)を見てください。

## 1. チャットページ

チャットページは、エージェントのためのWebページです。訪問者はアカウントを必要としません。

1. Studioでエージェントを開き、**設定**（Settings）の**利用者の接点**（Where people reach it）に進みます。
2. **公開リンク**（public link）をオンにします。リンクを知っている人なら誰でもエージェントを使えて、そのチャットがあなたの予算を使うので、Studioは確認を求めます。
3. **リンクをコピー**（Copy link）を押して、共有します。

リンクの末尾は`/chat`です。たとえば、ホスト型プラットフォームでは`https://<your-host>/agents/<agent-slug>/chat`、エージェントのアプライアンスでは`http://<your-host>:8080/chat`です。

エージェントのアプライアンスには、Studioがありません。エージェントのデプロイファイルが`public_widget`を宣言していると、チャットページがオンになり、`APPLIANCE_PUBLIC_URL`に設定したアドレスで提供されます。

訪問者には、アドレスごとの制限があるので、1人の訪問者があなたの予算を使い切ることはできません。アプライアンスでは、1つのアドレスから、1分あたり新しいセッション10件、メッセージ20件、コンプリーション30件までです。ホスト型プラットフォームでは、1分あたりウィジェットの呼び出し120回までです。制限を超えると、`Retry-After`ヘッダー付きの`429`が返ります。

## 2. ウェブサイト用ウィジェット

ウィジェットは、あなたのウェブサイトの上で開くチャットボタンです。専用のシャドウルートの中に描画されるので、サイトのスタイルとウィジェットのスタイルが干渉し合うことはありません。

1. 上と同じように、公開リンクをオンにします。ウィジェットはそれを使います。
2. **設定**（Settings）の**利用者の接点**（Where people reach it）で、あなたのウェブサイトを**許可するウェブサイト**（allowed websites）に追加します。たとえば`https://www.example.com`です。**許可して再起動**（Allow and restart）を押します。一覧にないウェブサイトにはチャットが表示されず、ブラウザーのコンソールに理由が出ます。アプライアンスでは、`APPLIANCE_WIDGET_ORIGINS`に、ウェブサイトをカンマ区切りで並べます。
3. Studioが示すスニペットをコピーして、ページに貼り付けます。形は次のとおりです。

```html
<script src="https://<your-host>/agents/<agent-slug>/widget.js" data-key="PUBLIC_KEY" data-host="https://<your-host>/agents/<agent-slug>" async></script>
```

必ず、Studioに表示される実際の行をコピーしてください。そこには、あなたのエージェント固有の`data-key`が入っています。`data-key`は、ウィジェット用に作られた公開キーです。APIキーではなく、ページに載せても安全です。`data-host`属性は、ホスト型プラットフォームのように、エージェントがパスの下で提供されているときに現れます。

ウェブサイトがユーザーをサインインさせている場合は、サイトの**サーバー**が、ユーザーが誰かをウィジェットに伝えることもできます。サーバーは、`data-user-id`、`data-user-ts`、`data-user-hmac`を送ります。これらは、サーバーの外に出さないIDシークレットで署名します。ブラウザーで計算してはいけません。署名する関数は、[`agentogami/hosts/delivery_widget.py`](../../../agentogami/hosts/delivery_widget.py)の`sign_identity`です。

## 3. OpenAI形式のAPI

あなたのソフトウェアは、どのOpenAIクライアントでも、エージェントと話せます。エージェントは`POST /v1/chat/completions`で答え、`GET /v1/models`で自分を一覧に出します。

### キーを取得する

1. Studioで**ソフトウェアと接続**（Connect your software）を開きます。公開中のエージェントが一覧に出ます。
2. エージェントを選び、**キーを作成**（Create key）を押します。「Order system」のような名前を付けます。
3. キーをコピーします。表示されるのは**1回だけ**です。キーはサーバーに置き、ブラウザーやアプリには置かないでください。

プラットフォームのキーは`alk_`で始まります。キーは1つのエージェントに属します。エージェント1つにつき、有効なキーは最大50個まで持てます。**取り消し**（Revoke）を押すと、そのキーはすぐに止まります。

同じパネルに、正確なベースURL、そのままコピーできる例、**接続をテスト**（Test connection）ボタンがあります。

### curl

```bash
curl "https://<your-host>/agents/<agent-slug>/v1/chat/completions" \
  -H "Authorization: Bearer $AGENTOGAMI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "agent", "user": "customer-1042",
       "messages": [{"role": "user", "content": "Where is my order 4417?"}]}'
```

### Python

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="https://<your-host>/agents/<agent-slug>/v1",
    api_key=os.environ["AGENTOGAMI_API_KEY"],
)

answer = client.chat.completions.create(
    model="agent",
    user="customer-1042",  # one id per customer
    messages=[{"role": "user", "content": "Where is my order 4417?"}],
)
print(answer.choices[0].message.content)
```

### JavaScript

```javascript
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://<your-host>/agents/<agent-slug>/v1",
  apiKey: process.env.AGENTOGAMI_API_KEY,
});

const answer = await client.chat.completions.create({
  model: "agent",
  user: "customer-1042", // one id per customer
  messages: [{ role: "user", content: "Where is my order 4417?" }],
});
console.log(answer.choices[0].message.content);
```

### エージェントがリクエストをどう読むか

- **会話はエージェントが保持します。** 送るのは新しいメッセージだけです。エージェントはそれまでのターンをすでに持っているので、各リクエストの最後の`user`メッセージだけを使います。
- **お客様ごとに`user`を送ってください。** キーは、あなたのシステム全体を表します。会話は、キーと`user`フィールド（または`X-Agentogami-Session`ヘッダー）で名前が付きます。これがないと、どちらも「こんにちは」で始めた2人のお客様が、1つの会話を共有してしまいます。
- **`model`の名前は無視されます。** エージェントは、エージェント自身として答えます。`GET /v1/models`に、その名前が出ます。
- **`tools`、`functions`、1以外の`n`は`400`で拒否されます。** エージェントのツールは、リクエストではなく、エージェントの一部です。
- **ストリーミングに対応しています。** `stream: true`を設定します。
- **出典。** 各回答には、`{title, url}`のリストである`x_agentogami.citations`が付きます。

### 遅い回答と承認

回答が失われることはなく、遅いというだけでAPIが5xxを返すこともありません。

- **遅い回答**は、固定の「処理中」の文と`x_agentogami: {run_id, status: "working"}`を付けて、`202`を返します。実行は続きます。結果は、あとから`GET /agents/<agent-slug>/v1/runs/<run_id>`で、同じキーを使って読みます。
- **承認が必要な書き込み**は、`x_agentogami: {run_id, status: "waiting_approval"}`を付けて、`200`を返します。承認するのは、Studioにいる人です。呼び出し側も、モデルも、承認することは決してできません。そのあと、実行IDで実行を読みます。

### 上限

これらは、ホスト型プラットフォームの上限です。すべてキーごとで、スライディングウィンドウの1分間で数えます。[REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)の「Developer platform」を見てください。

| 上限 | 値 |
|---|---|
| 実行を開始する質問 | 1分あたり30 |
| あらゆる種類のリクエスト | 1分あたり120 |
| 同時に書かれている回答 | 4 |
| エージェントごとの有効なキー | 50 |
| アドレスごとの誤ったキー | 1分あたり10、その後は`429` |

### エラー

エラーは、OpenAIのエラー形式です: `{"error": {"message", "type", "code"}}`。

| ステータス | コード | 対処 |
|---|---|---|
| `401` | `invalid_api_key` | キーが誤っているか、取り消されているか、別のエージェントのものです。どれなのかは、応答では分かりません。 |
| `400` | `unsupported_parameter` | `tools`、`functions`、`n`を外してください。 |
| `403` | `internal_agent` | 社内向けエージェントは、開発者用のキーを受け付けません。 |
| `409` | `session_busy` | エージェントが、この会話の回答をまだ書いています。`x_agentogami.run_id`に出ている実行を待ってください。 |
| `429` | `rate_limit_exceeded`、`too_many_concurrent_runs`、`agent_busy` | `Retry-After`ヘッダーの秒数だけ待ってから、もう一度試してください。 |
| `503` | `agent_unavailable` | たとえば再起動中など、エージェントが今は応答していません。`Retry-After`が、再試行の目安を示します。 |

ホスト型プラットフォームの`429`には、`X-RateLimit-Limit`、`X-RateLimit-Remaining`、`X-RateLimit-Reset`も付きます。

## 4. MCP

MCPを使うと、Claude、Cursor、VS CodeのようなAIアプリが、あなたのエージェントに質問できます。エージェントは、ステートレスな**Streamable HTTP**のMCPサーバーを提供します。

- **アドレス:** ホスト型プラットフォームでは`https://<your-host>/agents/<agent-slug>/mcp`、単独のエージェントでは`/mcp`です。
- **キー:** APIと同じキーを、`Authorization: Bearer <key>`として送ります。
- **ツール:** `ask(message, conversation_id?)`は、メッセージを1つ送り、出典付きの回答を返します。`get_run(run_id, wait_s?)`は、まだ処理中だった実行を確認します。
- **リソース:** `agent://card`が、エージェントを説明します。
- **統制:** MCPクライアントが書き込みを承認することは決してできません。書き込みは、Studioにいる人を待ちます。

接続パネルに、MCPのURLと、アプリごとの、そのまま使える例が表示されます。エージェントでMCPがまだオンになっていない場合は、エージェントを1度停止して、起動してください。

### Claude Code

```bash
claude mcp add --transport http --scope project my-agent \
  'https://<your-host>/agents/<agent-slug>/mcp' \
  --header 'Authorization: Bearer ${AGENTOGAMI_API_KEY}'
```

シングルクォートは重要です。これにより、Claude Codeは、キーそのものではなく、変数の名前を`.mcp.json`に保存します。

### Cursor

次の内容を`.cursor/mcp.json`として保存します。

```json
{
  "mcpServers": {
    "my-agent": {
      "url": "https://<your-host>/agents/<agent-slug>/mcp",
      "headers": { "Authorization": "Bearer ${env:AGENTOGAMI_API_KEY}" }
    }
  }
}
```

接続パネルには、Claude Desktop、VS Code、Windsurf、Python向けの例もあります。

### MCPの上限

- `ask`は実行を開始するので、キーの1分あたり30回の実行に数えられます。
- `ask`は、回答を最大50秒待ちます。それを過ぎると、`run_id`付きで`status: working`を返します。待つには、`wait_s`（0〜60秒）を付けて`get_run`を使います。
- 別のウェブサイトからのブラウザーのリクエストは、`403`で拒否されます。

## アドレスの一覧

自前のサーバーで動かす場合と、ホスト型プラットフォームを使う場合の、アドレスの違いです。

| エージェントが動く場所 | チャットページ | ウィジェット | APIとMCP | キー |
|---|---|---|---|---|
| **Studio付きのプラットフォーム**（ホスト型、または、公開（Go live）を設定した自前のもの） | `https://<host>/agents/<slug>/chat` | `https://<host>/agents/<slug>/widget.js` | `https://<host>/agents/<slug>/v1`と`/mcp` | `alk_...`。**ソフトウェアと接続**（Connect your software）で作成 |
| **エージェントのアプライアンス**（1エージェント、1コンテナ） | `http://<host>:8080/chat` | `http://<host>:8080/widget.js` | `http://<host>:8080/v1`と`/mcp` | `ak_...`。オーナーが`/console`のコンソールで作成 |

- **`<slug>`は、エージェントの公開アドレス用の単語です。** エージェントの名前に、ランダムな6文字を足したものです。Studioに表示されます。秘密ではなく、アクセスを与えるものでもありません。APIへのすべての呼び出しには、やはりキーが必要です。
- **自分で動かす場合。** デフォルトのDocker Composeスタックは、Studioとデザイナーを動かします。オペレーターが`AGENTOGAMI_SECRET_DEVELOPER_GATEWAY`と`AGENTOGAMI_PUBLIC_URL`を設定し、公開（Go live）のデプロイヤーを動かすまで、キーについてStudioは「Not switched on here」と表示します。[SELF-HOSTING.md](../../SELF-HOSTING.md)を見てください。それらをすべて省いて1つのエージェントだけを提供したいときは、アプライアンスとしてパッケージ化します: [`deploy/appliance/README.md`](../../../deploy/appliance/README.md)。
- **ホスト型プラットフォームを使う場合。** 正確なアドレスは、エージェントの接続パネルに表示されます。
- **リバースプロキシの内側。** `AGENTOGAMI_TRUST_PROXY=1`を設定するのは、プロキシが`X-Forwarded-For`を上書きする場合だけにしてください。設定しないと、訪問者ごとの制限が訪問者を区別できず、プラットフォームの公開チャットの入口は閉じたままになります。

## 入口をオフにする

| 入口 | オフにする方法 |
|---|---|
| チャットページとウィジェット | **設定 → 利用者の接点 → 公開リンクをオフにする**（Settings → Where people reach it → Turn off the public link）。両方が同時に止まります。アプライアンスでは、チャットのチャネルはエージェントのデプロイファイル（`public_widget`）で決まります。[`deploy/appliance/README.md`](../../../deploy/appliance/README.md)の「The chat channel」を見てください。 |
| 1つのウェブサイトのウィジェット | そのウェブサイトを、許可するウェブサイトから外します。 |
| APIとMCP | **ソフトウェアと接続**（Connect your software）で、キーの**取り消し**（Revoke）を押します。取り消しはすぐに効きます。アプライアンスでは、オーナーがコンソールで取り消します。 |
| すべて | Studioでエージェントを**停止**（Stop）します。データは残ります。 |

## 次のステップ

- [セルフホスト](../../SELF-HOSTING.md): 本番の設定、チームのサインイン、アプライアンス。
- [統制されたツールとMCPを書く](../../MCP-AND-TOOLS.md): 人が使えるようになったあと、エージェントが何をできるか。
- [リファレンスパラメーター](../../REFERENCE-PARAMETERS.md): すべての上限と、その値の出どころ。
