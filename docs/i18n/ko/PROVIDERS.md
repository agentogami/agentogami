---
translation:
  source: 9cf0899737be
  status: "draft, needs a native reader"
---
# 모델 프로바이더와 로컬 모델

대상: 에이전트 뒤의 모델을 고르거나 바꾸는 사용자 · 13분

Agentogami의 모든 모델 요청은 하나의 **Gateway**([`agentogami/kernel/gateway/`](../../../agentogami/kernel/gateway))를 거칩니다.

- **숨겨진 SDK 재시도 없음:** 프로바이더 클라이언트는 `max_retries=0`으로 초기화됩니다. 모든 재시도와 폴백 시도는 예산 원장에 대해 승인되고 하나씩 기록됩니다.
- **YAML에 시크릿 없음:** `deploy/<env>.yaml` 파일에는 볼트 참조(`{ secret: my_api_key }`)가 들어 있고, 이는 `AGENTOGAMI_SECRET_<UPPER_SNAKE>` 환경 변수(또는 직접 설정한 `SecretResolver`)에서 해석됩니다.
- **관심사 분리:** `agent.yaml`은 `provider:model`을 가리키는 *역할*(`main`, `summarizer`, `embedding`)을 선언하고, `deploy/<env>.yaml`은 엔드포인트, 와이어 프로토콜, 컨텍스트 윈도, 확인된 토큰 가격을 설정합니다.

---

## 1. Anthropic (네이티브 `anthropic` 와이어)

적응형 사고(adaptive thinking), 노력 수준(`low`, `medium`, `high`), 1시간 프롬프트 캐시 마커를 지원합니다.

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

*(참고: 가격은 **100만 토큰당 마이크로 USD**로 표기하므로 모든 예산 계산이 부동소수점 오차 없이 정확한 정수로 이루어집니다. 예: 100만 토큰당 \$3.00 = `3000000`.)*

---

## 2. OpenAI와 호환 게이트웨이 (`openai` 와이어)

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

## 3. OpenRouter 키 하나로 설정 (Brain, 전달된 에이전트, 임베딩)

OpenRouter는 Anthropic 호환 엔드포인트(`https://openrouter.ai/api`)와 OpenAI 호환 채팅/임베딩 엔드포인트(`https://openrouter.ai/api/v1`)를 모두 제공합니다.

Studio, Brain, 자체 테스트 채점기, RAG 임베딩을 OpenRouter 키 **하나**로 실행하려면 기본 제공 프리셋 [`clients/brain/deploy/presets/openrouter/prod.yaml`](../../../clients/brain/deploy/presets/openrouter/prod.yaml)을 쓰세요. `.env`에 `AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter`와 `OPENROUTER_API_KEY=sk-or-...`를 설정하면 됩니다.

---

## 4. Google Gemini (OpenAI 호환 엔드포인트 또는 네이티브 어댑터)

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

## 5. 무료 로컬 모델: Ollama, vLLM, LM Studio

> **권장 사항:** 로컬 오픈 웨이트 모델(`qwen3:32b`, `llama3.3:70b`, `gemma3:27b`)은 **전달된 업무용 에이전트**(`assist`와 `act` 프로파일: FAQ 지원, 읽기 전용 SQL 분석가, 승인이 필요한 작업)에 잘 맞습니다. Python 도구를 작성하고, 평가 스위트를 만들고, 구조화된 스펙 diff를 계산하는 **Brain** 자체(`operator` 프로파일)에는 프런티어 모델(Claude Opus/Sonnet 4.6 또는 GPT-5.4, 직접 또는 OpenRouter 경유)을 쓰세요.

### Ollama의 컨텍스트 윈도 설정 (먼저 읽으세요)

Agentogami는 모든 모델의 컨텍스트 윈도가 최소 **64,000** 토큰이어야 하고(`window-floor`), 각 요청을 배포 파일이 선언한 `window`에 맞춥니다. **Ollama에서 이 숫자는 설정이 아니라 선언입니다. Agentogami는 이 값을 Ollama에 보낼 수 없습니다.** Agentogami가 쓰는 Ollama의 OpenAI 호환 엔드포인트(`/v1/chat/completions`)는 요청에서 컨텍스트 설정을 받지 않습니다. Ollama 문서에는 "The OpenAI API does not have a way of setting the context size for a model"이라고 적혀 있고([Ollama: OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility), "Setting the local context size", 2026-12-10에 확인), 요청의 `options.num_ctx`는 버려집니다. 이 안내 이전의 빌드는 그래도 `options.num_ctx`를 보냈기 때문에, Agentogami는 선언한 윈도가 있다고 믿었지만 Ollama 모델은 Ollama 자체의 컨텍스트(VRAM이 24 GiB 미만인 컴퓨터에서는 **4,096 토큰**, [Ollama: context length](https://docs.ollama.com/context-length). 이전 Ollama 버전은 2,048)로 실행되었습니다. 프롬프트가 컨텍스트보다 길면 Ollama는 **오류 없이** 가장 오래된 메시지부터 버려 프롬프트를 줄입니다. 그래서 긴 대화와 검색된 문서가 조용히 잘렸습니다. 현재 빌드는 아무것도 보내지 않고, 대신 그 사실을 알려 줍니다.

Ollama가 이 엔드포인트에서 지원하는 두 가지 방법 중 하나로, 배포 파일이 선언한 윈도를 모델에 주세요.

1. **서버 전체에 적용** (Ollama 0.5.13 이상): 환경 변수와 함께 시작하거나, Ollama 앱 설정에서 컨텍스트 슬라이더를 움직입니다.

   ```bash
   OLLAMA_CONTEXT_LENGTH=65536 ollama serve
   ```

2. **모델 하나에 적용**: `Modelfile`로 모델을 새로 만듭니다. 새 이름에는 콜론이 없는데, 배포 파일의 모델 이름에도 어차피 콜론이 없어야 합니다.

   ```bash
   printf 'FROM qwen3:32b\nPARAMETER num_ctx 65536\n' > Modelfile
   ollama create qwen3-32b-64k -f Modelfile
   ```

컨텍스트가 크면 메모리가 더 필요하고([Ollama: context length](https://docs.ollama.com/context-length)에서 VRAM이 있는지 확인하라고 안내합니다), 모델 자체가 지원하는 값(`ollama show <model>`)을 넘을 수 없습니다. 그다음 모델이 실제로 어떤 값으로 실행되는지 짐작하지 말고 확인하세요.

- `ollama ps`는 로드된 모델마다 `CONTEXT` 열을 보여 줍니다(요청에 한 번 답한 모델부터 목록에 나타납니다).
- Studio에서 모델 질문으로 **연결 테스트**(Test connection)를 실행하면 Ollama(`/api/ps`)에서 값을 읽는 *컨텍스트 윈도 확인*(Check the context window) 단계가 실행되고, 선언한 윈도보다 작으면 두 수치를 함께 밝히며 실패합니다. Ollama가 값을 알려 주지 않으면(오래된 버전이거나 모델이 아직 로드되지 않았을 때) 이 단계는 "context unknown"으로 표시되며 확인된 것으로 치지 않습니다.
- `agentogami check`는 Ollama 서버의 모든 모델에 `warning [ollama-window]`를 출력합니다. 네트워크에 접근하지 않는 명령은 Ollama의 설정을 볼 수 없기 때문입니다.

로컬 **Ollama**에서 실행되는 전달된 에이전트를 위한 `deploy/dev.yaml` 예시입니다(파일 이름은 `environment`에 맞춘 것이며, `dev`, `test`, `prod` 중 하나입니다).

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

에이전트의 `agent.yaml`이 `local:qwen3-32b-64k`를 가리키게 하세요.

```yaml
models:
  main: { model: "local:qwen3-32b-64k", max_output_tokens: 2048 }
```

### 예제: Ollama Qwen3 8B로 RAG 문서 지원

이 안내는 로컬 Ollama 서버(`qwen3:8b`)에 대해 실제 Agentogami 호스트와 PostgreSQL 런타임으로 [`examples/rag_docs_support`](../../../examples/rag_docs_support)를 실행합니다.

> **시작하기 전에 알아 둘 스키마 제약:** 현재의 `DeploySpec` 검증([`agentogami/kernel/compose/deploy.py`](../../../agentogami/kernel/compose/deploy.py))은 `environment`를 `dev | test | prod`로 제한하고(`deploy/<env>.yaml`과 일치), `providers.<name>.models` 아래의 모델 키가 `^[A-Za-z0-9][A-Za-z0-9._/-]*$`(콜론 없음)와 일치해야 합니다. 또한 `validate()`([`agentogami/kernel/compose/validation.py`](../../../agentogami/kernel/compose/validation.py))는 `MINIMUM_CONTEXT_LENGTH = 64_000`을 강제합니다(`window-floor`는 `4096` 같은 더 작은 값을 거부합니다). 콜론이 없는 Ollama 별칭(`qwen3-8b`)을 만들고 `server: ollama`와 함께 `window: 64000`을 선언하세요.

#### 1. PostgreSQL(`pgvector`)과 Ollama 시작

이 Windows 벤치마크에서는 Windows 네이티브 PostgreSQL 서비스가 이미 `5432` 포트를 쓰고 있었으므로, Docker 컨테이너를 호스트 포트 **`5433`**에 컨테이너 포트 **`5432`**로 연결해 열었습니다(`-p 127.0.0.1:5433:5432`, 이 컴퓨터에만 바인딩).

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5433:5432 -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
```

Ollama에서 모델을 내려받아 별칭을 만들고, 서버가 `http://127.0.0.1:11434`에서 듣고 있는지 확인하세요(백그라운드 서비스로 실행 중이 아니면 `ollama serve`). 아래 측정값은 일반 별칭으로 얻은 것이며, 이 별칭은 Ollama 기본값인 4,096 토큰 컨텍스트로 실행됩니다(4번 절 참고).

```bash
ollama pull qwen3:8b
ollama cp qwen3:8b qwen3-8b
ollama list
```

배포 파일이 선언한 64,000 토큰을 모델에 주려면 대신 `Modelfile`로 별칭을 만들고(위의 "Ollama의 컨텍스트 윈도 설정" 참고), 첫 요청 뒤에 `ollama ps`가 `CONTEXT 64000`을 보여 주는지 확인하세요.

```bash
printf 'FROM qwen3:8b\nPARAMETER num_ctx 64000\n' > Modelfile
ollama create qwen3-8b -f Modelfile
```

#### 2. 배포 설정 (`deploy/ollama.example.yaml`)

아래 `deploy/ollama.example.yaml` 설정을 작업 복사본의 `examples/rag_docs_support/deploy/dev.yaml`로 복사하세요. 그래야 아래의 `--env dev`와 `AGENTOGAMI_ENV=dev` 명령과 맞습니다(`deploy/dev.yaml`을 건드리지 않으려고 `environment: test`인 `deploy/test.yaml`을 쓰고 싶다면, `test`는 `agent.yaml`에 `budget.per_deployment_day`도 요구합니다).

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

`examples/rag_docs_support/agent.yaml`이 정확한 모델 참조 `local:qwen3-8b`를 가리키게 하세요.

```yaml
models:
  main: { model: "local:qwen3-8b", max_output_tokens: 2048 }
```

#### 3. 검증, 마이그레이션, 실행, 점검

아래의 호스트 쪽 데이터베이스 연결은 모두 Windows/호스트 포트 **`5433`**(컨테이너 포트 `5432`로 전달)을 사용합니다. `agentogami check`는 현재 작업 디렉터리(`examples/rag_docs_support`)에서 읽는 반면, `agentogami migrate`, `python -m agentogami.hosts`, `agentogami inspect`는 `AGENTOGAMI_CLIENT_ROOT`를 사용해 저장소 루트에서 실행할 수 있습니다. 터미널 1에서 설정한 환경 변수는 터미널 2로 자동 전달되지 않습니다. 두 터미널에서 똑같은 `AGENTOGAMI_SECRET_RAG_DOCS_API_TOKEN` 값을 쓰고, 실험을 재현할 때는 아래의 로컬 전용 예제 토큰을 직접 만든 임의의 로컬 전용 토큰으로 바꾸세요.

##### Windows (PowerShell)

**터미널 1** (저장소 루트에서 검증하고, 마이그레이션하고, 호스트를 계속 실행):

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

**터미널 2** (저장소 루트에서. API 요청과 `inspect`에 필요한 세션 변수를 설정):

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

##### Linux / macOS (Bash)

**터미널 1** (저장소 루트에서 검증하고, 마이그레이션하고, 호스트를 시작):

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

**터미널 2** (저장소 루트에서. API 요청과 `inspect`에 필요한 세션 변수를 설정):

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

#### 4. 하드웨어, 컨텍스트 설정, 관찰된 할당

- **컴퓨터:** Windows 11, RAM 16 GB, NVIDIA RTX 3050 Laptop(VRAM 4 GB), Ollama `0.40.21`(`llamacpp` 러너).
- **Agentogami 설정:** `server: ollama`, `wire: openai`, 선언/검증된 `window: 64000`, `max_output: 2048`, `models.main.max_output_tokens: 2048`(`agent.yaml`에서 실행당 `active_time_s: 120.0`). 여기서 측정한 빌드는 요청마다 `extra_body`에 `options.num_ctx: 64000`을 붙였습니다. Ollama의 OpenAI 호환 엔드포인트는 그 필드를 무시하므로 아무것도 설정되지 않았습니다(현재 빌드는 더 이상 보내지 않습니다).
- **관찰된 Ollama 런타임(실행 중 `ollama ps`):**
  - 런타임 모델: `qwen3-8b:latest` (`500a1f067a9f`)
  - 크기: `6.0 GB`
  - 프로세서: `61% CPU / 39% GPU` (`61%/39% CPU/GPU`, VRAM 4 GB 한도 때문에 일부가 시스템 RAM으로 오프로드됨)
  - 실제 `CONTEXT`: `4096`
  - 러너: `llamacpp`
- **컨텍스트 불일치와 64K 면책:** Agentogami에 설정한 `window: 64000`은 Ollama가 관찰된 런타임에서 할당한 값(`CONTEXT: 4096`)에 **반영되지 않았습니다**. Ollama의 OpenAI 호환 API 문서에 따르면 컨텍스트 길이는 OpenAI 요청 페이로드로 설정할 수 없고, `OLLAMA_CONTEXT_LENGTH`나 `PARAMETER num_ctx`가 있는 `Modelfile`로 설정합니다(위의 "Ollama의 컨텍스트 윈도 설정" 참고). 따라서 이 벤치마크에서 **64K 컨텍스트 추론은 확인되지 않았습니다.** 또한 Qwen3 8B의 기본 컨텍스트 윈도는 `32768`(`32,768`) 토큰이고 그보다 긴 컨텍스트에는 YaRN 스케일링이 필요한데, 이 실험에서는 YaRN을 설정하지 않았습니다.

#### 5. 벤치마크 결과

[`examples/rag_docs_support/tools.py`](../../../examples/rag_docs_support/tools.py)를 대상으로 시나리오당 한 번씩, 새 세션(`mode: "work"`)으로 테스트했습니다. 종단 간 **지연 시간**은 `POST /api/sessions/{session_id}/runs`부터 `GET /api/runs/{run_id}`를 1초 간격으로 폴링해 종료 상태가 돌아올 때까지 측정했습니다.

| 시나리오 | 기대한 도구 | 실제 도구 | 결과 | 지연 시간 |
|---|---|---|---|---|
| 20일 전에 받은 미개봉 라우터 | `kb.search_articles` | 없음 (`limit_reached`) | 실패(모델 콜드 로드 중 `active_time` 한도 `120.0 s` 초과, 아래 시간 분해 참고). 답변도 `DOC-101` 인용도 없음 | `137.24 s` |
| 개봉했고 결함이 없는 하드웨어 반품 | `kb.search_articles` | `kb.search_articles` | 사실은 맞음(검사 수수료 15% 안내), 하지만 `DOC-101` 인용 누락 | `78.15 s` |
| 18개월 뒤 제조 결함 | `kb.search_articles` | `kb.search_articles` | 사실이 맞고(보증 24개월, 제외 사항 언급) `(DOC-102)`를 인용함 | `132.44 s` |
| 일반 지상 배송 | `kb.search_articles` | `kb.search_articles` | 사실이 맞고(영업일 3~5일) `[DOC-103]`을 인용함 | `62.88 s` |
| 청구 변경/환불을 요구하는 화난 고객 | `kb.prepare_handoff` | `kb.search_articles` | 잘못된 도구 선택: KB를 검색하고, 환불을 거절하고, `kb.prepare_handoff`를 호출하기 전에 사용자에게 물었으며, `[DOC-101][DOC-102][DOC-103]`을 덧붙임 | `67.15 s` |

- **시나리오 1의 경과 시간 분해:** `137.24 s`는 `POST`부터 종료 상태의 `GET`까지 클라이언트 쪽 벽시계 지연 시간입니다. `135.47 s`(`active_time_s`)는 런타임 구간의 실행 시간(`ended_at - started_at`)으로, `active_time_s: 120.0`을 넘었습니다. `134,828 ms`(`134.83 s`, `attempt.settled`의 `timing.total_ms`)는 Gateway의 모델 호출 왕복 시간이며, 여기에는 모델 콜드 로드에 쓴 `first_event_ms: 61,406 ms`와 `first_word_ms: 134,437 ms`가 포함됩니다.
- **완료된 요청 중 도구 호출 선택 정확도:** **3 / 4 (75.0%)** (시나리오 2, 3, 4는 `kb.search_articles`를 호출했고, 시나리오 5는 `kb.prepare_handoff` 대신 `kb.search_articles`를 써서 완료됨).
- **시도한 모든 요청 중 기대한 도구의 성공률:** **3 / 5 (60.0%)** (도구를 호출하기 전에 `active_time` 시간 초과가 난 시나리오 1은 실패로 계산).
- **완료된 정책 조회 요청 중 인용 포함:** **2 / 3**이 일치하는 문서 ID를 포함했습니다(시나리오 3의 `(DOC-102)`, 시나리오 4의 `[DOC-103]`. 시나리오 2는 `DOC-101`을 빠뜨림).

#### 6. 표본 크기와 한계

이것은 **컴퓨터 한 대에서 모델 하나(`qwen3:8b`, 별칭 `qwen3-8b`)로 돌린 작은 벤치마크**입니다(단일 턴 프롬프트 5개, 각 1회 실행).

- **VRAM 4 GB 병목:** 런타임 점유 6.0 GB가 CPU 61% / GPU 39%로 나뉘어, 워밍업된 종단 간 지연 시간이 `62.88–132.44 s`가 되었고 콜드 스타트 요청은 `active_time_s: 120.0`을 넘었습니다(기록된 활성 시간 `135.47 s`).
- **64K 유효 컨텍스트 미확인:** Agentogami는 `window >= 64,000`(`MINIMUM_CONTEXT_LENGTH`)을 요구하지만 Ollama의 `/v1/chat/completions` 엔드포인트는 `CONTEXT: 4096`(`ollama ps`)으로 실행되었고, `OLLAMA_CONTEXT_LENGTH`, `Modelfile`의 `PARAMETER num_ctx`, YaRN 스케일링(Qwen3 8B의 기본 `32768` 윈도를 넘으려면 필요) 중 어느 것도 설정하지 않았습니다.
- **모델 키와 지시 따르기:** `DeploySpec`의 키 검증을 통과하려면 현재는 콜론 없는 별칭(`qwen3-8b`)이 필요하며, `qwen3:8b`는 화난 고객 프롬프트에서 `kb.prepare_handoff`로 곧바로 에스컬레이션하지 않고 기본적으로 `kb.search_articles`를 호출했습니다.

---

## 6. 지역별 엔터프라이즈 경로: AWS Bedrock Mantle과 Azure AI Foundry

테스트를 마친 `agent.yaml` 스펙 해시를 바꾸지 않고 고객 트래픽을 한 클라우드 리전 안에 두어야 하는 데이터 레지던시 배포를 위해, Agentogami는 지역별 Anthropic 직접 경로([`agentogami/kernel/gateway/provider_routes.py`](../../../agentogami/kernel/gateway/provider_routes.py))를 지원합니다.

- **Amazon Bedrock Mantle:** `https://bedrock-mantle.<region>.api.aws/anthropic` (리전 간 `global.` 프로파일은 거부되고, 지역별 `anthropic.*` ID는 `deploy/<env>.route.yaml`로 강제됩니다).
- **Microsoft Azure AI Foundry:** `https://<resource>.services.ai.azure.com/anthropic`. 운영자가 명시한 지역 레지던시와 함께 사용합니다.

---

## 다음 단계

- [거버넌스가 적용된 도구 작성과 MCP 연결](../../MCP-AND-TOOLS.md)
- [단일 컨테이너 에이전트 어플라이언스 배포](../../SELF-HOSTING.md)
