---
translation:
  source: dccc93480af9
  status: "draft, needs a native reader"
---
# 빠른 시작

대상: 내 컴퓨터에서 Agentogami를 직접 실행하려는 모든 사용자 · 읽는 데 3분, 실행하는 데 약 2분

**Agentogami Studio**, 상주하는 **Brain**, **PostgreSQL(`pgvector`)**, **OCR**, **라이브 전환 배포기(Go live deployer)**를 내 컴퓨터에서 2분 안에 실행하거나, 오프라인 Python과 TypeScript 개발 작업 공간을 설정합니다.

---

## 옵션 1: OpenRouter 키 하나로 (가장 빠른 방법)

[OpenRouter](https://openrouter.ai) API 키가 있다면 키 하나로 플랫폼 전체를 실행할 수 있습니다. Brain에는 Claude Opus와 Sonnet을, 예비(폴백) 모델로 GPT-5.4를, 지식 임베딩에는 `baai/bge-m3`(1024차원)를 사용합니다.

```bash
git clone https://github.com/agentogami/agentogami.git
cd agentogami
cp .env.example .env
```

`.env`를 편집하고 다음을 설정하세요.

```dotenv
AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
OPENROUTER_API_KEY=sk-or-v1-...
```

스택을 시작하세요.

```bash
docker compose up -d --wait
```

Compose는 미리 만들어진 이미지(`ghcr.io/agentogami/agentogami`)를 내려받습니다. 내려받을 수 없으면 내 사본에서 빌드합니다. `--wait`는 Studio가 응답할 때 끝나며, 그보다 먼저 끝나지 않습니다.

브라우저에서 **http://127.0.0.1:8080**을 열고, `.env`의 `STUDIO_ACCESS_TOKEN`(기본값 `agm-local-dev-token`)으로 로그인하세요.

- **8080 포트가 이미 사용 중인가요?** `.env`에 `STUDIO_PORT`를 설정하세요(예: `STUDIO_PORT=8090`). `docker compose up -d --wait`를 다시 실행한 뒤 그 포트를 여세요.
- **코드를 바꿨나요?** `--build`를 붙이세요. `docker compose up --build -d --wait`는 배포된 이미지 대신 내 사본을 빌드합니다.
- **버전 고정:** `.env`의 `AGENTOGAMI_VERSION`에 릴리스 번호를 넣으세요(예: `v0.2.0` 태그의 릴리스는 `0.2.0`). 설정하지 않으면 스택은 가장 최신 `main`인 `latest`를 실행합니다. 업데이트하려면 `docker compose pull`을 실행한 뒤 `docker compose up -d --wait`를 실행하세요.

### 라이브로 전환(Go live)

스택에는 라이브 전환 배포기(`golive` 서비스)가 들어 있습니다. 빌드된 에이전트에서 **라이브로 전환**(Go live)을 누르면, 배포기가 그 에이전트를 이 컴퓨터에서 자체 컨테이너 묶음으로 시작하고, Studio는 에이전트의 채팅 페이지를 보여 줍니다(예: `http://127.0.0.1:8100/chat`). 라이브 에이전트마다 8100에서 8199 사이의 빈 포트가 하나씩 배정되며(`AGENTOGAMI_GOLIVE_PORTS`), 127.0.0.1에서만 열립니다. 라이브 에이전트는 이 서버의 모델 키를 사용합니다(`.env`에서 가져오거나 Studio의 **운영자 영역**에서 설정). 스택을 멈춰도(`docker compose down`) 라이브 에이전트는 계속 실행됩니다. 멈추려면 Studio에서 **중지**(Stop)를 누르세요.

배포기는 Docker 소켓을 가지고 있어서 이 컴퓨터의 컨테이너를 시작하고 멈출 수 있습니다. [셀프 호스팅](SELF-HOSTING.md#docker-compose에서-라이브로-전환)에서 배포기가 소켓으로 무엇을 하는지, 데이터를 어디에 두는지, 배포기 없이 실행하는 방법을 설명합니다.

---

## 옵션 2: Anthropic과 OpenAI 키를 직접 사용 (기본 `prod` 프리셋)

`.env`에 `AGENTOGAMI_ENV=prod`를 그대로 두고 프로바이더 키를 직접 추가하세요.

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

## 옵션 3: 격리된 코드 샌드박스

기본적으로 [`docker-compose.yml`](../../../docker-compose.yml)은 `app`을 권한이 없는 사용자(`uid 10001`)로 실행하며, `/var/run/docker.sock`은 **마운트하지 않습니다**.

Brain이 신뢰할 수 없는 Python을 실행하거나 새로 만든 사용자 정의 도구를 격리된 형제 컨테이너(`--network none`, `--read-only`, `--cap-drop ALL`, `--pull=never`) 안에서 검증하게 하려면 [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml)을 겹쳐 쓰세요.

```bash
# 1. Pre-pull the pinned sandbox runtime digest once on the host
docker pull python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# 2. Start Studio & Brain with isolated sandbox execution enabled
DOCKER_GID=$(stat -c '%g' /var/run/docker.sock) \
  docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d --wait
```

---

## 옵션 4: 개발 환경 설정과 오프라인 테스트

Agentogami의 테스트 모음은 루프백이 아닌 모든 네트워크 통신을 차단하고(`tests/conftest.py`), 결과가 늘 같은 스크립트 모델 가짜(fake)를 사용합니다. 그래서 **인터넷 연결 없이, API 비용 \$0으로** 개발하고 테스트를 실행할 수 있습니다.

### 사전 준비 사항
- **Python 3.12 이상**
- **Node.js 20 이상 / 22 이상** (Studio `ui/`용)
- **PostgreSQL 16과 `pgvector`** (`@pytest.mark.postgres` 상태 및 RAG 테스트에 필요)

### 설치와 확인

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

### 명령줄에서 예제 에이전트 검증하기

```bash
# Static validation of an example agent spec against its deployment config
cd examples/assist_minimal
../../.venv/bin/agentogami check --env dev
```

---

## 다음으로

- [첫 번째 에이전트](../../FIRST-AGENT.md): `agentogami new`, `dev`, `run`.
- [에이전트 사용하기](../../USE-YOUR-AGENT.md): 채팅 페이지, 위젯, API, MCP.
- [모델 프로바이더](../../PROVIDERS.md): 다른 모델과 Ollama로 실행하는 로컬 모델.
- [셀프 호스팅](../../SELF-HOSTING.md): 운영 환경 설정과 컨테이너 하나짜리 어플라이언스.
- [아키텍처](../../ARCHITECTURE.md): 설계가 지키는 규칙.
