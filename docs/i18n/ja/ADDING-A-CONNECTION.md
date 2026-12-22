---
translation:
  source: a5dc832f660e
  status: "draft, needs a native reader"
---
# 登録済みの接続を追加する

対象読者: デザイナーが接続できるシステムを追加するコントリビューター · 読むのに13分、テストにはさらにかかります

エージェントを作っている人が「Calendlyに予約が入るようにしたい」と言います。Agentogamiがそのシステムをすでに知っていれば、デザイナーはそれを調べ、**サインイン**（Sign in）ボタン（またはキー1つの入力欄）が付いたカードを1枚開きます。その人は、アドレスを入力することも、APIドキュメントを読むこともありません。この知識が**登録済みの接続**（ready connection）です。システム1つにつき、`agentogami/data/connections/`に小さなYAMLファイルが1つあります。そのファイルだけを含むプルリクエストで、システムを追加できます。システムごとのエンジンのコードはなく、どのエントリーも同じ書き方をします。

このガイドでは、フォーマットをフィールドごとに説明し、すべてのエントリーが守るルール、オフラインの検査、ライブ検査、プルリクエストに書く内容を説明します。

## 登録済みの接続が現在していること

- デザイナーの`find_connection`ツールは、名前または別名からエントリーを見つけ、それが何を提供するか、人がどう接続するか、どのツールがデータを読み、どのツールが変更するかをデザイナーに伝えます。
- `catalog: <slug>`を付けた`record_connection_need`が、カードを開きます。プラットフォームは、アドレス、サインインの方法、スコープを、モデルからではなく、あなたのエントリーから取ります。
- ツールが一覧に出るとき、エントリーが読み取りと印を付けたツールは、確認なしで動きます。ただし、サーバーが、あなたがレビューしたとおりの内容でそれらを提供し続けている間に限ります（「レビュー済みダイジェスト」を参照）。それ以外のツールはすべて書き込みで、書き込みのたびに、先に本人に確認します。

このバージョンで、カタログから開かれ、ライブ検査されるのは、`kind: mcp`のエントリーだけです（ベンダー自身のリモートMCPサーバーで、サインインまたはキーを使うもの）。ほかの種類はフォーマットとして受け付けられ、検索でも表示されるので、デザイナーは本人にすべきことを伝えられます。接続のしかたは、カタログがない場合と同じです。

## フォーマットをフィールドごとに

JSON Schemaは、`agentogami/schemas/connection-entry.schema.json`です。完全なエントリーの例です。

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# Its reviewed_digest is what the stand-in server in test_reviewed_digest.py serves; docs/ADDING-A-CONNECTION.md walks
# through it.
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

| フィールド | 内容 |
|---|---|
| `catalog_version` | 常に`1`。 |
| `slug` | `.yaml`を除いたファイル名。小文字の英字、数字、`_`で、英字で始まり、32文字までです。接続されるサーバーの名前にもなります。 |
| `name` | 人が書くとおりの、システムの名前。 |
| `also_called` | 人が使いそうな別名: ベンダーのドメイン、製品名、平易な言葉（「booking page」）。最大12個です。 |
| `what_it_gives` | 1行で: エージェントがそれで何を読めるか、何をできるか。 |
| `kind` | `mcp`（ベンダー自身のリモートMCPサーバー）、`http`（Web API）、`database`、`email`。 |
| `reach.url` | ベンダー自身のサーバーのアドレス。`mcp`では、リモートMCPのエンドポイントです。https、公開されたホスト名で、クエリ文字列は付けません。 |
| `auth.type` | `oauth`: 人がカードでサインインします。サーバーが、クライアントの自己登録を許可している必要があります。`key`: 人がカードにキーを1つ貼り付けます。`oauth_registered`: サーバーが、手作業で登録したアプリを必要とします。まだ使えません。 |
| `auth.header` | `key`のみ: キーを入れるヘッダー（たとえば`X-Api-Key`）。省略すると、キーはBearerトークンとして送られます。 |
| `scopes.read`、`scopes.write` | サインインのスコープ。現在、カードが求めるのは読み取りのスコープだけです。動く範囲で最小のものを求めてください。 |
| `tools.reviewed_digest` | ライブ検査が表示するダイジェスト。`mcp`では必須です。 |
| `tools.read` | 読み取りしかしないツール。どれも本当に読み取りしかしないこと。あなたがそれを保証します。 |
| `tools.write` | 何かを変更するツール。 |
| `tools.personal_data` | ほかの人のデータを表示する、または触れるツール（それぞれ、`read`か`write`にも載せます）。 |
| `steps` | `key`向け: キーの見つけ方を本人に伝える、平易な手順。最大5つです。 |
| `probe` | 引数を取らず、接続が動くことを確かめる、害のない読み取り1つ。`tools.read`に入っていなければなりません。 |
| `note` | エージェント向けの、5行ほどの説明: そのシステムが何のためのもので、ツールがどう組み合わさるか。600文字までです。 |
| `source` | サーバーまたはAPIについて、ベンダーのドキュメントのページ。 |
| `reviewed` | あなたがライブ検査をした日付。 |

## すべてのエントリーが守るルール

1. **ベンダー自身のサーバーまたはAPI。** サードパーティの中継や「すべてのアプリを1つに」というサービスは使いません。
2. **シークレットなし。** ファイルのどこにも、キー、トークン、パスワード、クライアントシークレットを書きません。シークレットの形をした値は、テストが拒否します。
3. **読み取り専用の印がないツールは書き込みで、書き込みは必ず本人に確認します。** ツールを`read`に載せてよいのは、読み取りしかしないことを確認したあとだけで、しかも、サーバーのツールがレビューしたとおりである間だけです（次の節）。
4. **最小のスコープ。** 読み取りのスコープを先に。書き込みのスコープは、エージェントが何かを変更する必要があるときだけ。
5. **ほかの人のデータは明示します。** ほかの人の記録を表示または変更するツールは、`personal_data`に載せます。
6. **サーバーからのテキストは信頼しません。** プラットフォームは、モデルが読む前に、各ツールの説明を1,200文字で切り、命令のような言い回しを取り除きます。サーバーの説明を`note`にコピーせず、自分の言葉で書いてください。

`tools`にあるすべてのツールは、`read`と`write`のちょうど一方に入ります。すべてのアドレスはhttpsで公開されたものです。IPアドレス、`localhost`、プライベートまたは内部のホスト名は使えません。

## レビュー済みダイジェスト

サーバーは、あなたがレビューしたあとで、ツールを変更することがあります。新しいパラメーター、新しい説明、同じ名前の裏にある異なる動作などです。そのため、あなたの`read`のリストが成り立つのは、あなたが見たとおりのツールについてだけです。ライブ検査は、各読み取りツールの名前、説明、入力スキーマを、サーバーが提供するそのままの形でハッシュにして、全部をまとめた1つのダイジェストを表示します。それを`tools.reviewed_digest`に貼り付けます。

誰かのエージェントがサーバーのツールを一覧するたびに、プラットフォームは読み取りツールをもう一度ハッシュにします。ダイジェストがあなたのものと同じなら、あなたの読み取りは読み取りのままです。読み取りツールのどれかが変わったか、なくなった場合は、エントリーのすべてのツールが、また書き込みとして扱われ（サーバー自身が読み取り専用と印を付けているものを除きます）、呼び出しのたびに本人に確認し、デザイナーには、レビュー以降にサーバーが変わったことが伝えられます。エントリーにない新しいツールは、常に書き込みです。サーバーに書き込みツールを足しても、あなたのレビューは取り消されません。

そうなったときは、ライブ検査をもう一度実行し、何が変わったかを見て、新しいダイジェストでプルリクエストを送ってください。

## オフライン検査を実行する

これらは、すべてのエントリーについて、ネットワークなしでテストスイートの中で実行されます。

```bash
.venv/bin/python -m pytest tests/connections -q
```

検査するのは、すべてのエントリーがフォーマットで解析できること、シークレットの形をした値がないこと、httpsの公開アドレスだけを挙げていること、各ツールがちょうど1つのクラスに入っていること、probeが読み取りの中にあることです。テストスイートの準備は、`CONTRIBUTING.md`にあります。

フォーマット自体（`agentogami/connections.py`）を変更した場合は、スキーマを書き直して、コミットします。

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## ライブ検査を実行する

ライブ検査は、あなた自身のテストアカウントで、ベンダーのサーバーと実際にやり取りします。テストスイートはオフラインのままにするので、これはテストではなくスクリプトです。

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

オフライン検査を実行し、プラットフォーム自身のサインインのコード（またはあなたのキー）でサインインし、サーバーのツールを一覧し、probeを呼び出して、次を表示します。

- サーバーが一覧に出したすべてのツールと、あなたのエントリーがそれに与えたクラス、およびサーバーがそれを読み取り専用と印を付けているかどうか。
- probeが応答したかどうか。
- あなたの読み取りツールの`reviewed_digest`。初回は、各読み取りツールが本当に読み取りしかしないことを確かめ、ダイジェストをエントリーに貼り付けて、もう一度検査を実行します。一覧にあるすべてのツールが提供され、probeが応答し、ダイジェストが一致すると、合格します。

サインインでは、ブラウザーが、あなたのマシン上の1回限りのアドレス（127.0.0.1で、システムが選ぶポート）に戻ってきます。トークンはスクリプトのメモリの中にとどまり、書き込まれることも表示されることもありません。実際のお客様のデータがないテストアカウントを使ってください。

## プルリクエストに書く内容

- エントリーのファイル`agentogami/data/connections/<slug>.yaml`だけ。
- ライブ検査の出力（キーもトークンも表示されません）と、実行した日付。
- 読み取りツールごとに、なぜ読み取りしかしないのかを1行。`personal_data`のツールごとに、誰のデータに触れるかを1行。
- サーバーについてのベンダーのドキュメントのページ（`source`と同じもの）。

メンテナーは、マージする前に、ライブ検査をもう一度実行します。

下の実例は、この文章を埋めた形で終わります。

## 実例

ここでは、1つのエントリーを最初から最後まで通して説明します。「Example Bookings」は架空のものです。存在せず、そのアドレスは`example.com`（例のために予約されたドメイン）の下にあり、そのファイルは`agentogami/data/connections/`ではなく、テストと同じ場所の`tests/connections/example_bookings.yaml`にあります。テストスイートは、あなた自身のマシン上の小さな代役のサーバーから、3つのツールを提供します。そのため、下の出力は、検査が実際に表示するものです。あなた自身のエントリーは、`agentogami/data/connections/<slug>.yaml`に置き、ベンダーの実際のサーバーに対して検査されます。

### 現在追加できるもの

現在、エントリーが記述できるのは、人がサインインするリモートMCPサーバー（`auth.type: oauth`）、または人が貼り付けるキーを受け取るリモートMCPサーバー（`auth.type: key`）です。デザイナーはそれらのエントリーを見つけて、接続カードを開くことができ、ライブ検査もそれらに対して実行されます。ほかの種類の接続（普通のWeb API、ベンダーに先にクライアントを登録する必要があるサーバーなど）は、プロジェクトの公開Issueで管理されています。ほかの種類のエントリーは、フォーマットとして受け付けられ、デザイナーの検索でも表示されますが、そのカードはカタログからは開かれず、ライブ検査も実行されません。

### 1. エントリーを書く

ベンダーのMCPサーバーのドキュメントのページを読みます。アドレス、人のサインインのしかた、求めるスコープです。そのうえでファイルを書きます。`reviewed_digest`は今は空けておきます（ライブ検査が、手順4で教えてくれます）。手順4のあとの完全なファイルは、次のとおりです。

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

### 2. ツールごとに、読み取りか書き込みかを決める

各ツールの説明とパラメーターを、サーバーが提供するとおりに読みます（ライブ検査が一覧にします）。ツールが読み取りなのは、呼び出してもどこでも何も変わらない場合だけです。作成、変更、送信、予約、支払い、削除をせず、それらを引き起こす何かも開始しません。確信が持てなければ、書き込みにします。書き込みは、呼び出しの前に本人に確認するだけなので、間違いの代償はクリック1回です。一方、誤った読み取りの代償は、誰も承認していない変更です。

Example Bookingsでは:

- `list_event_types`は読み取りです。予約できる会議の種類を返し、パラメーターは取りません。
- `get_availability`は読み取りです。1種類の会議の空き枠を返し、1つのパラメーターは、どれを返すかを選ぶだけです。
- `create_booking`は書き込みです。枠を予約し、カレンダーを変更し、予約された人に通知します。名前とメールアドレスを取るので、`personal_data`にも入ります。

probeは、パラメーターが不要な読み取りで、検査が何も渡さずに呼べるものです。ここでは`list_event_types`です。

### 3. オフライン検査を実行する

```bash
.venv/bin/python -m pytest tests/connections -q
```

あなたのものを含め、すべてのエントリーがフォーマットとルールに従っていれば、合格します。

```text
............................................                            [100%]
44 passed in 4.71s
```

（数は、エントリーと検査が増えるにつれて増えます。）失敗すると、エントリーと問題が示されます。たとえば`reach.url is not an https address`です。

### 4. ライブ検査を実行して、ダイジェストを貼り付ける

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

初回は、一致するダイジェストがまだないので、検査は貼り付けるべきダイジェストを表示して、合格しません。

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
The read tools as served now hash to the digest below. If you reviewed them (each one only reads), paste it into the entry as tools.reviewed_digest and run the check again:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
NOT PASSED: see above.
```

一覧があなたのエントリーと合っていること、そして`read`と印を付けた各ツールが本当に読み取りしかしないこと（手順2）を確かめます。そのうえで、`reviewed_digest:`の行の値を、`sha256:`も含めて`tools.reviewed_digest`にコピーし、もう一度検査を実行します。

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

同じツールなら、ダイジェストはどのマシンでも同じです。したがって、検査を実行するメンテナーは、同じ行を得ます。あとでベンダーが読み取りツールを変更すると、ダイジェストは一致しなくなり、誰かがレビューして新しいダイジェストを送るまで、それらのツールは、また本人に確認するようになります。

### 5. プルリクエストを開く

プルリクエストに含めるのは、エントリーのファイルだけです。Example Bookings向けに埋めたその本文は、次のとおりです。

```markdown
Adds the ready connection `example_bookings` (Example Bookings).

Vendor documentation: https://docs.bookings.example.com/mcp

Live check, run on 2026-12-11 with a test account:

    The server lists 3 tool(s):
      create_booking                           write                        no read-only mark
      get_availability                         read                         no read-only mark
      list_event_types                         read                         no read-only mark
    OK: the probe list_event_types answered.
    OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
    PASSED: paste this output into your pull request.

Read tools, and why each only reads:
- list_event_types: returns the kinds of meeting; no parameters, changes nothing.
- get_availability: returns free slots of one kind of meeting; its parameter only picks the kind.

Personal data:
- create_booking: takes the booked person's name and email address.
```

## 次のステップ

- 送る準備ができましたか。プルリクエストの手順は、[CONTRIBUTING.md](../../../CONTRIBUTING.md)を読んでください。
- エージェントがツールをどう使うかを見る: [統制されたツールとMCP](../../MCP-AND-TOOLS.md)。
