<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="56">
  </picture>
</p>

翻訳は下書きです。ネイティブの読者による確認はまだです。英語のREADMEが基準です。
<!-- translation: source=535f325174c3, status="draft, needs a native reader" -->

<h3 align="center">仕事を説明するだけ。Agentogamiが、あなたの業務のAIエージェントを構築し、テストし、動かします。</h3>

<p align="center">
  BrainというAIがあなたに話を聞き、エージェントを構築し、テストして、チャットページ、ウェブサイト用ウィジェット、API、MCPサーバーとして公開します。<br>
  承認、支出上限、シークレットは、モデルに任せるのではなく、エンジンが強制します。
</p>

<p align="center">
  <a href="https://app.agentogami.com"><b>Agentogami Cloudを試す</b></a> ·
  <a href="#クイックスタート"><b>Dockerでセルフホスト</b></a> ·
  <a href="https://agentogami.github.io/agentogami/"><b>ドキュメント</b></a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache_2.0-4F46E5.svg" alt="ライセンス: Apache 2.0"></a>
  <a href="https://github.com/agentogami/agentogami/actions/workflows/ci.yml"><img src="https://github.com/agentogami/agentogami/actions/workflows/ci.yml/badge.svg" alt="CIの状態"></a>
  <a href="https://github.com/agentogami/agentogami/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-4F46E5.svg?logo=github" alt="GitHub Discussions"></a>
  <!-- Discord badge, once the server's invite link exists:
  <a href="DISCORD_INVITE_URL"><img src="https://img.shields.io/badge/chat-Discord-5865F2.svg?logo=discord&logoColor=white" alt="Discord"></a> -->
</p>

<p align="center"><sub>
  <a href="../../README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <b>日本語</b> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ar.md">العربية</a>&lrm; ·
  <a href="README.fa.md">فارسی</a>&lrm; ·
  <a href="README.de.md">Deutsch</a>
</sub></p>

<p align="center">
  <img src="../assets/screenshots/studio-designer.png" alt="Studio: Brainがフラワーショップのヘルプエージェントを構築し、17問のテストのうち16問に合格。公開の準備ができています" width="100%">
  <br><sub>左側でBrainと話します。Brainがエージェントを構築し、セルフテストを行い、右側に報告を表示します。いつ公開（Go live）するかは、あなたが決めます。</sub>
</p>

## クイックスタート

Dockerと、モデルのキーが1つ必要です（例：[OpenRouter](https://openrouter.ai)のキー）。

**1. コードを取得する**

```bash
git clone https://github.com/agentogami/agentogami.git && cd agentogami
```

**2. 起動する**

```bash
docker compose up -d --wait
```

これで、Studio、Brain、PostgreSQL、公開（Go live）のサービスが起動し、Studioが応答すると戻ります。公開済みのイメージを使います。取得できない場合は、あなたのコピーからビルドします。コードを変えた場合は、`docker compose up --build -d --wait`を実行します。

**3. Studioを開き、キーを追加する**

<http://127.0.0.1:8080>を開き、トークン`agm-local-dev-token`でサインインします。**オペレーター → モデルとキー**（Operator → Models and keys）を開き、モデルのキーを追加してください。Brainはすぐに使います。再起動は要りません。そのあと、入力欄に作りたいエージェントを説明すると、Brainが引き継ぎます。構築が終わったら**公開**（Go live）を押すと、Studioにそのチャットページが表示されます（例：<http://127.0.0.1:8100/chat>）。

8080番ポートが使用中の場合は、`.env`ファイルで`STUDIO_PORT=8090`を設定し（[`.env.example`](../../.env.example)をコピーします）、8090番ポートを開いてください。サーバーを共有する前に、`STUDIO_ACCESS_TOKEN`も自分のものに設定してください。キー、初日の支出上限、公開（Go live）は、[セルフホスト](https://agentogami.github.io/agentogami/ja/self-hosting/#モデルキーと初日の予算)で説明しています。ほかのモデルの設定と開発環境は、[クイックスタートのガイド](https://agentogami.github.io/agentogami/ja/quickstart/)にあります。

## できること

| | | |
|---|---|---|
| **Brainが代わりに構築**<br>ビジネスについて質問し、そのうえでエージェント、そのナレッジ、テストの質問を書きます。変更は、ふつうの言葉で頼めます。 | **公開の前のセルフテスト**<br>Brainは、エージェントをテストの質問で動かし、その報告を見せます。公開（Go live）は、あなたのクリックで行われます。 | **公開中のエージェントに届く4つの方法**<br>共有できるチャットページ、あなたのウェブサイト用のウィジェット、OpenAI形式のAPI、Claude、Cursor、VS Code向けのMCPサーバー。 |
| **行動の承認**<br>何かを変える行動は、人が正確な引数を承認するまで待ちます。引数が変わると、新しい承認が必要です。 | **支出上限**<br>モデルへの呼び出しはすべて、送る前に予算と照らし合わせて検査されます。エージェントごとに1日の上限と、1回の回答ごとの上限があります。 | **あなたのサイトとファイルからのナレッジ**<br>ウェブサイトのページと文書（PDF、Word、テキスト）が、検索できるナレッジになり、回答は出典を示します。 |
| **オープンな形式のスキル**<br>Agent Skills形式のテキストのフォルダーで、エージェントに仕事を教えます。スキルはハッシュで検査して固定され、ツールの権限を与えることは決してありません。 | **どのモデルプロバイダーでも**<br>Anthropic、OpenAI、OpenRouter、Gemini、または、OllamaやvLLM、LM Studioによるローカルのモデル。1つのGatewayが、再試行とフォールバックを担当します。 | **シークレットは秘密のまま**<br>キーは暗号化して保存されます。プロンプト、ログ、エクスポートが持つのは、キーへの参照だけで、値は決して持ちません。 |

## 画面で見る

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/studio-use-your-agent.png" alt="Studio: 公開中のエージェントのチャットページ、ウェブサイト用ウィジェット、API、MCP。それぞれアドレスと上限が付いています"></td>
    <td width="50%"><img src="../assets/screenshots/public-chat.png" alt="公開中のエージェントの公開チャットページが、お客様の質問に答えている画面"></td>
  </tr>
  <tr>
    <td><sub><b>エージェントを使う。</b> 公開中のエージェントに届く方法を、アドレスと上限とともに、1つのページにまとめています。</sub></td>
    <td><sub><b>チャットページ。</b> お客様に見える画面です。アカウントは要りません。</sub></td>
  </tr>
</table>

## ほかの方法との比較

それぞれの方法は、違う仕事に合います。Agentogamiの位置は、ここです。

| | 何をするか | 合うのは |
|---|---|---|
| **手作業で作る**（エージェントのフレームワークと自分のコード） | エージェントのループ、ツール、テスト、ホスティング、ガードレールを、自分で書きます。 | 完全に自分で制御したく、そのためのエンジニアがいる場合。Agentogamiは[PydanticAI](https://ai.pydantic.dev/)の上で動き、Pythonで[自分のツールを書く](https://agentogami.github.io/agentogami/ja/mcp-and-tools/)こともできます。 |
| **ワークフローのツール**（n8n型） | キャンバスで、ノードごとに処理の流れを描き、多くのアプリをつなぎます。 | 手順があらかじめ分かっていて、仕事がシステム間のデータの移動である場合。 |
| **アプリのビルダー**（Dify型） | ビジュアルのビルダーで、プロンプト、ナレッジ、フローを組み立て、テストして公開します。 | アプリのすべての部分を、自分で形づくりたい場合。 |
| **Agentogami** | 会話で仕事を説明します。Brainがエージェントを構築しテストし、エンジンが承認、支出上限、シークレットを強制します。 | 自分で設計しなくても、1つの業務のために、動く統制されたエージェントがほしい場合。 |

## 仕組み

```mermaid
flowchart LR
    you(["あなた"]) --> brain["Brain<br/>あなたに話を聞く"]
    brain --> build["ビルド"]
    build --> test["セルフテスト"]
    test --> live["公開（Go live）<br/>（あなたのクリック）"]
    live --> chat["チャットページ"]
    live --> widget["ウェブサイト用ウィジェット"]
    live --> api["OpenAI形式のAPI"]
    live --> mcp["MCP"]

    subgraph kernel["統制されたエンジン"]
        direction LR
        gw["Gateway<br/>モデル、予算、再試行"]
        dp["Dispatch<br/>ツール、権限、承認"]
        db[("PostgreSQL<br/>テーブルごとに書き込み元は1つ")]
    end
    brain -.-> kernel
    live -.-> kernel

    classDef action fill:#EEF2FF,stroke:#4F46E5,color:#1E1B4B
    classDef brainNode fill:#FDF4FF,stroke:#C026D3,color:#4A044E
    classDef core fill:#F8FAFC,stroke:#94A3B8,color:#0F172A
    class build,test,live,chat,widget,api,mcp,you action
    class brain brainNode
    class gw,dp,db core
```

すべてのモデル呼び出しは1つのGatewayを通り、すべてのツール呼び出しはDispatchを通ります。Dispatchは、権限、予算、承認を確かめ、呼び出しを記録します。Brainはエージェントを構築できますが、自分の仕事を承認することはできません。詳しくは、[エージェントの仕組み](https://agentogami.github.io/agentogami/ja/how-an-agent-works/)と[アーキテクチャ](https://agentogami.github.io/agentogami/ja/architecture/)を見てください。

## コードから使う

公開中のエージェントは、OpenAI形式のチャットで話すため、どのOpenAIのクライアントでも使えます：

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://<your-host>/agents/<agent-slug>/v1", api_key=os.environ["AGENTOGAMI_API_KEY"])
reply = client.chat.completions.create(model="agent", messages=[{"role": "user", "content": "Where is my order 4417?"}])
print(reply.choices[0].message.content)
```

Studioが正確なアドレスを表示し、キーも作ります。ウィジェット、MCP、上限、エラーについては、[エージェントを使う](https://agentogami.github.io/agentogami/ja/use-your-agent/)を見てください。

## 動かし方

- **Agentogami Cloud。** [app.agentogami.com](https://app.agentogami.com)で提供されるホスト型のサービスです。インストールは要りません。
- **Docker Composeでセルフホスト。** [クイックスタート](#クイックスタート)のように、StudioとBrainとPostgreSQLを、自分のマシンやサーバーで動かします。本番の設定とチームのサインインは、[セルフホスト](https://agentogami.github.io/agentogami/ja/self-hosting/)にあります。
- **1つのエージェント、1つのコンテナ。** 構築したエージェントを、そのチャットページ、API、MCPサーバーとともに、[単一コンテナ](https://agentogami.github.io/agentogami/ja/self-hosting/#2-構築した1つのエージェントを単一コンテナのアプライアンスとしてまとめる)にまとめます。
- **コードから。** [最初のエージェント](https://agentogami.github.io/agentogami/ja/first-agent/)は、コマンドラインから5つの手順で1つ作ります。[`examples/`](../../examples)には、読んで動かせる小さなエージェントが5つあります。

## ドキュメント

[ドキュメントのサイト](https://agentogami.github.io/agentogami/)に、すべてのガイドがあります。同じページは[`docs/`](../README.md)にもあります。

| はじめに | 動かす | 拡張する | 理解する |
|---|---|---|---|
| [クイックスタート](https://agentogami.github.io/agentogami/ja/quickstart/) | [セルフホスト](https://agentogami.github.io/agentogami/ja/self-hosting/) | [ツールとMCP](https://agentogami.github.io/agentogami/ja/mcp-and-tools/) | [エージェントの仕組み](https://agentogami.github.io/agentogami/ja/how-an-agent-works/) |
| [最初のエージェント](https://agentogami.github.io/agentogami/ja/first-agent/) | [モデルプロバイダー](https://agentogami.github.io/agentogami/ja/providers/) | [接続を追加する](https://agentogami.github.io/agentogami/ja/adding-a-connection/) | [アーキテクチャ](https://agentogami.github.io/agentogami/ja/architecture/) |
| [エージェントを使う](https://agentogami.github.io/agentogami/ja/use-your-agent/) | | [スキルを追加する](https://agentogami.github.io/agentogami/ja/adding-a-skill/) | [リファレンスパラメーター](../REFERENCE-PARAMETERS.md)（英語） |

## コミュニティ

- [GitHub Discussions](https://github.com/agentogami/agentogami/discussions)：[Q&A](https://github.com/agentogami/agentogami/discussions/categories/q-a)で質問し、[Ideas](https://github.com/agentogami/agentogami/discussions/categories/ideas)で提案し、[Show and tell](https://github.com/agentogami/agentogami/discussions/categories/show-and-tell)で作ったエージェントを紹介できます。
<!-- Discord: add a line here (a link to the server and what it is for) once the server's invite link exists. -->
- [Issues](https://github.com/agentogami/agentogami/issues)：再現できるバグを、手順とともに。
- **セキュリティ**：脆弱性は、公開のIssueではなく、非公開で報告してください。[SECURITY.md](../../SECURITY.md)を見てください。

良い質問のしかたと、作ったものの共有のしかたは、[COMMUNITY.md](../../COMMUNITY.md)にあります。参加するすべての人は、[行動規範](../../CODE_OF_CONDUCT.md)に従います。

## 貢献する

貢献は歓迎します。ほとんどは、エンジンの知識がなくてもできます：

- **最初の貢献。** [良い最初のIssue](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22)を1つ選び、コメントで取り組むことを伝えてください。
- **スキル。** エージェントに1つの仕事を教える、テキストのフォルダーです。[スキルを追加する](https://agentogami.github.io/agentogami/ja/adding-a-skill/)を見てください。
- **接続。** Brainに外部のシステムを教える、小さなYAMLファイルです。[接続を追加する](https://agentogami.github.io/agentogami/ja/adding-a-connection/)を見てください。
- **翻訳。** [`i18n`](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3Ai18n)のラベルが付いたIssueです。

[CONTRIBUTING.md](../../CONTRIBUTING.md)は、クローンからプルリクエストまでを5つの手順で案内します。[AGENTS.md](../../AGENTS.md)には、すべての変更が従うルールがあります。

## ライセンス

[Apache License 2.0](../../LICENSE)です。[NOTICE](../../NOTICE)と[THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)も見てください。

「Agentogami」とAgentogamiの折り紙のマークは、Alex Mofidiの商標であり、Apache-2.0ライセンスでは許諾されません。
