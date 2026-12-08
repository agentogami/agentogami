<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/lockup-light.svg">
    <img alt="Agentogami" src="../assets/lockup-light.svg" height="54">
  </picture>
</p>

<p align="center">
  <strong>종이접기처럼 아이디어를 정교하게 통제되는 AI 에이전트로 완성하세요.</strong><br>
  상주 AI 엔지니어(<em>The Brain</em>)가 대화를 통해 에이전트를 설계·구현·테스트·배포하며, 결정론적 커널이 모든 모델 호출·도구 실행·시크릿·인간 승인을 아키텍처 수준에서 안전하게 통제합니다.
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.ja.md">日本語</a> ·
  <strong>한국어</strong> ·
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

## 왜 Agentogami인가요?

1. **복잡한 노드 그래프 없는 대화형 설계:** 수십 개의 노드를 수동으로 연결하는 대신 **Studio**에서 비즈니스 요구사항과 문서를 전달하면 **The Brain**이 인터뷰, Python 도구 작성, 자체 품질 테스트를 거쳐 `agent.yaml`을 생성합니다.
2. **배포 전 자동 골든 테스트 게이트:** 설정한 품질 기준과 안전성 케이스를 통과하기 전까지 고객에게 노출되지 않습니다.
3. **SHA-256 해시 바인딩 인간 승인:** 환불·데이터 수정 등 외부 쓰기 작업은 화면에 표시된 정확한 인자의 SHA-256 해시에 묶인 실제 사용자의 HTTP 승인이 있어야만 실행됩니다. 모델이나 MCP 클라이언트는 절대 스스로 승인할 수 없습니다.
4. **단일 관문 Gateway & Dispatch:** 모든 LLM 호출은 **Gateway**(예산 사전 예약, 숨겨진 SDK 재시도 차단, 명시적 폴백)를 거치며, 시크릿은 `{secret: name}` 참조로만 관리됩니다.
5. **MCP · OpenAI 호환 API · 단일 컨테이너 배포:** 모든 라이브 에이전트는 **Streamable HTTP `/mcp`**(Claude Code / Claude Desktop / Cursor 연동), **OpenAI 호환 `/v1` API**, 웹 위젯 및 단일 컨테이너 어플라이언스를 기본 지원합니다.

---

## 2분 퀵스타트 (Docker Compose)

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

- **단일 키 모드 (OpenRouter):** `.env`에 `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter` 및 `OPENROUTER_API_KEY=sk-or-...` 설정
- **직접 연결 모드:** `AGENTOGAMI_ENV=prod` 유지 및 `ANTHROPIC_API_KEY=sk-ant-...` 설정

```bash
docker compose up --build -d
```

브라우저에서 **http://127.0.0.1:8080** 접속 후 `STUDIO_ACCESS_TOKEN`(기본값 `agm-local-dev-token`)으로 로그인하세요.

## 문서 안내

- [퀵스타트 및 오프라인 테스트 가이드 (25,700+ 테스트)](../QUICKSTART.md)
- [모델 프로바이더 및 로컬 Ollama 설정](../PROVIDERS.md)
- [도구 작성 및 Claude / Cursor MCP 연동](../MCP-AND-TOOLS.md)
- [셀프 호스팅 및 단일 컨테이너 배포](../SELF-HOSTING.md)
- [아키텍처 및 12가지 안전 불변성](../ARCHITECTURE.md)

## 라이선스

[Apache License 2.0](../../LICENSE) 라이선스로 배포됩니다. 새로운 예제, 커넥터 및 Studio 한국어 번역 기여를 환영합니다!
