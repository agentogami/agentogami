<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>一枚の紙から折り紙を折るように、アイデアを統制された AI エージェントへ。</strong><br>
  常駐 AI エンジニア（<em>The Brain</em>）が対話を通じて設計・ツール実装・自動テスト・公開までを一貫して担当。すべてのモデル呼び出し、ツール実行、シークレット、人間による承認をアーキテクチャレベルで厳格に統制（ガバナンス）します。
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <strong>日本語</strong> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.de.md">Deutsch</a> ·
  <a href="README.ar.md">العربية</a>
</p>

---

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/studio-design-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/studio-design-light.png">
    <img alt="Agentogami Studio" src="../assets/studio-design-dark.png" width="100%">
  </picture>
</p>

## Agentogami の特徴

折り紙が一枚の正方形の紙から正確な折り目によって形を作るように、Agentogami は**単一の堅牢なカーネル（フォーク不要）**からあらゆる業務エージェントを構成します。

1. **ノード配線不要の対話型エンジニアリング：** 複雑なドラッグ＆ドロップのフロー図を手作業で繋ぐ代わりに、**Studio** で業務内容や PDF・API 仕様を伝えるだけで、**The Brain** がヒアリング・Python ツール作成・評価テストを実行し `agent.yaml` を生成します。
2. **公開前の自動セルフテスト＆品質ゲート：** 独自ケースによる自動評価と安全性チェックをクリアしたエージェントだけを本番公開できます。
3. **SHA-256 ハッシュ束縛型の人間承認（自己承認の完全防止）：** 返金・データ更新・外部送信などの書き込み操作は、表示内容の SHA-256 ハッシュに紐づく人間の HTTP 承認が必須です。LLM や MCP クライアントが自ら承認することは構造上不可能です。
4. **単一チョークポイント設計（Gateway & Dispatch）：** すべての LLM 呼び出しは **Gateway**（予算枠の事前確保、SDK 暗黙リトライの無効化、明示的フォールバック）を通過し、すべてのツール実行は **Dispatch** を通過します。認証情報は `{secret: name}` 参照のみで扱われます。
5. **マルチチャネル配信（MCP・OpenAI API・単一コンテナ）：** 公開エージェントは **Streamable HTTP `/mcp`**（Claude Code / Claude Desktop / Cursor 対応）、**OpenAI 互換 `/v1` API**、Web チャット／ウィジェット、または自己完結型 Docker アプライアンスとして即座に利用できます。

---

## 2分で試すクイックスタート（Docker Compose）

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

- **OpenRouter 単一キーモード（最短）：** `.env` に `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` と `OPENROUTER_API_KEY=sk-or-...` を設定
- **直接プロバイダモード：** `AGENTOGAMI_ENV=prod` のまま `ANTHROPIC_API_KEY=sk-ant-...` を設定

```bash
docker compose up --build -d
```

**http://127.0.0.1:8080** を開き、`.env` の `STUDIO_ACCESS_TOKEN`（初期値 `agm-local-dev-token`）でサインインしてください。

---

## Claude Code / Cursor との MCP 連携

```bash
claude mcp add --transport http my-agent https://your-agent.example.com/mcp \
  --header "Authorization: Bearer ${AGENT_API_KEY}"
```

## ドキュメント

- [クイックスタート＆オフライン開発環境（25,700件以上のオフラインテスト）](../QUICKSTART.md)
- [モデルプロバイダ設定＆ローカル Ollama 連携](../PROVIDERS.md)
- [統制ツールの実装と MCP 接続ガイド](../MCP-AND-TOOLS.md)
- [セルフホスティング＆単一コンテナ・アプライアンス](../SELF-HOSTING.md)
- [アーキテクチャと12の安全不変条件](../ARCHITECTURE.md)

## ライセンス

[Apache License 2.0](../../LICENSE) の下で公開されています。コネクタ追加、サンプルエージェント、Studio UI の日本語ローカライズ PR を歓迎します！
