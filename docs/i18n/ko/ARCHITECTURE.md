---
translation:
  source: 43283e94a90d
  status: "draft, needs a native reader"
---
# 아키텍처와 거버넌스 불변 조건

대상: 시스템의 전체 지도가 필요한 기여자와 검토자 · 7분

Agentogami는 **대화형 에이전트 엔지니어링**([`clients/brain/`](../../../clients/brain)에 있는 상주 Brain이 담당)과 **결정론적 런타임 거버넌스**([`agentogami/kernel/`](../../../agentogami/kernel)와 [`agentogami/hosts/`](../../../agentogami/hosts)가 강제)를 분리합니다.

```mermaid
flowchart TB
    subgraph Surface["User & Developer Surfaces"]
        UI["Studio Web UI (ui/)"]
        API["OpenAI-Compatible /v1 API"]
        MCP["Streamable HTTP /mcp (Claude, Cursor, VS Code)"]
        SDK["TypeScript SDK (sdk/typescript/)"]
    end

    subgraph Host["Host Layer (agentogami/hosts/)"]
        HTTP["FastAPI HTTP / SSE Host & Auth"]
        EVAL["Self-Test Runner & Calibrated Judge"]
        APP["Appliance & Go-Live Deployer"]
    end

    subgraph Clients["Agents on One Engine (Never Forked)"]
        BRAIN["The Brain (clients/brain/ — Operator Profile)"]
        AGENT["Delivered Business Agents (agent.yaml + tools/)"]
    end

    subgraph Kernel["Governed Kernel (agentogami/kernel/ on PydanticAI)"]
        COMP["Compose & Context Fitting"]
        GW["Model Gateway (Budget Hold, max_retries=0, Fallback, Cache)"]
        DISP["Tool Dispatch (Scopes, Hash-Bound Human Approvals, Durable Intents)"]
        STATE["Single-Writer State & Outbox Events"]
    end

    subgraph Infra["Backing Services & Capabilities"]
        PG[("PostgreSQL 16 + pgvector")]
        SBX["Isolated Sibling Sandbox (--network none)"]
        EXT["Providers (Anthropic, OpenAI, OpenRouter, Local, Bedrock, Foundry)"]
    end

    Surface --> Host
    Host --> Clients
    Clients --> COMP
    COMP --> GW
    COMP --> DISP
    GW --> EXT
    DISP --> SBX
    GW --> STATE
    DISP --> STATE
    STATE --> PG
```

---

## 쓰기 승인과 멱등 실행의 수명 주기

```mermaid
sequenceDiagram
    participant U as Human Reviewer (Studio)
    participant H as HTTP Host
    participant D as Kernel Dispatch
    participant DB as PostgreSQL (Single-Writer)
    participant T as External Destination Tool

    Note over D,DB: 1. Model proposes WRITE_RECONCILABLE tool call
    D->>DB: Persist pending approval row + SHA-256 hash of exact shown args
    D-->>H: Run pauses (status = waiting_approval)
    U->>H: Clicks Approve (authenticated HTTP POST with content hash)
    H->>DB: Record verified user_confirmed event (never callable by LLM/MCP)
    D->>DB: Re-verify current auth + exact arg hash + budget hold + durable intent
    D->>T: Execute write with deterministic idempotency_key
    alt Uncertain network timeout / crash
        D->>T: Reconcile via lookup_outcome(idempotency_key) — never blind replay
    end
    D->>DB: Commit receipt & settle budget
```

---

## 헬퍼(위임)

헬퍼는 부모가 `delegate` 도구로 시작하는 자식 실행입니다. 한 턴 안에서 헬퍼가 놓이는 위치는 [에이전트는 여기서 어떻게 동작하나](../../HOW-AN-AGENT-WORKS.md)에서 볼 수 있습니다. 이 절은 규칙을 설명합니다.

**헬퍼 선언.** 에이전트는 `agent.yaml`의 `capabilities.delegation.helpers` 아래에 헬퍼를 나열하고(각각 이름, 설명, 지침), `limits.max_depth: 1`을 지정합니다. 자식 스펙과 한도는 직접 쓰지 않습니다. 엔진이 부모에서 각 자식 스펙을 만들어 해시로 고정합니다(`agentogami/hosts/designed_delegation.py`). 컴포즈 규칙 `designed-helpers`는 `allowed_specs`, `max_concurrent`, `sublimit`, `timeout_s`를 직접 지정한 스펙을 거부합니다(`agentogami/kernel/compose/validation.py`).

**헬퍼가 받는 것.**

- 호출의 `input` 인자인 텍스트 하나. 이전 기록이 없는 새 세션으로 전달됩니다(`agentogami/kernel/runtime/children.py`).
- 부모의 모델, 정책, 예산 통화, 그리고 짧은 보고서로 답하라는 지시.
- 지식 검색, 웹, 쇼핑 기능과 그 읽기 도구만. 헬퍼에게는 스킬, MCP 서버, 메모리, 작업, 코드 실행이 없고, 자기만의 헬퍼도 없습니다(`limits.max_depth: 0`). `create_schedule`, `set_auto_resume`, `memory_write`, `memory_edit`는 모든 자식에서 차단됩니다(`agentogami/capabilities/delegation/scope.py`).
- 부모와 같은 사용자, 같은 Gateway, 같은 Dispatch. 헬퍼의 모델 호출은 다른 실행과 똑같이 승인되고 기록되며, 도구 호출도 똑같이 권한을 확인합니다.

**돌아오는 것.** 부모의 `delegate` 호출은 헬퍼를 기다렸다가 영수증을 받습니다. 영수증에는 헬퍼의 실행 id, 상태, 출력, 일부만 나온 출력, 도달한 한도, 해결되지 않은 작업이 들어 있습니다(`agentogami/kernel/runtime/children.py`의 `child_outcome`). 답변은 2,000 토큰에서 잘립니다. 영수증은 신뢰할 수 없는 텍스트입니다. 웹 페이지와 마찬가지로 `<untrusted_tool_result>` 블록에 담겨 부모의 다음 요청에 들어갑니다(`agentogami/kernel/dispatch/children.py`, `agentogami/kernel/context/tail.py`). 헬퍼는 읽기만 하므로, 헬퍼가 제안하는 변경은 부모가 하는 새 호출이 되고, 그 호출도 다른 호출처럼 Dispatch와 정책을 거칩니다.

**깊이와 한도.**

- 깊이는 1입니다. 깊이 0의 부모는 헬퍼를 시작할 수 있고, 헬퍼는 헬퍼를 시작할 수 없습니다(`agentogami/kernel/dispatch/children.py`, `agentogami/capabilities/delegation/scope.py`).
- 한 부모에게 열려 있는 헬퍼 할당은 최대 3개입니다(`agentogami/kernel/budget/children.py`의 `allocate_child`). `delegate` 도구는 순차 실행이므로 실제로는 부모에게 헬퍼가 한 번에 하나만 있습니다.
- 각 헬퍼는 부모 실행 한도(모델 요청, 도구 호출, 활성 시간, 거부 횟수, 지출)의 최대 30퍼센트를 받습니다. 최소치는 모델 요청 3회와 도구 호출 1회입니다. 이 값은 실행 트리에 남은 양을 넘지 않도록 제한되고, 부모 자신의 답변을 위해 모델 요청 1회가 남겨집니다. 헬퍼는 자기 스펙이 허용하는 양보다 더 가져가지 못합니다.
- 부모는 예산의 10퍼센트를 예비분으로 남깁니다. 헬퍼의 지출은 헬퍼가 시작될 때 부모의 허용량에서 미리 확보됩니다. 확보하면 예비분이 깨지는 경우 호출은 `limit_reached(budget)`으로 멈춥니다(`agentogami/kernel/budget/children.py`).
- 헬퍼의 마감 시각은 부모의 마감 시각보다 늦지 않습니다.
- 실행을 취소하면 헬퍼를 포함한 전체 트리가 취소됩니다(`agentogami/kernel/runtime/lifecycle.py`의 `cancel`).
- 수치는 [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)의 행으로 있습니다.

**딥 서치.** `deep_search` 도구는 웹 도구만 가진 고정 헬퍼입니다. `dev` 배포의 `research` 프로파일에서만 쓸 수 있습니다(`agentogami/hosts/deep_search.py`). 출처가 달린 보고서를 돌려주며, 엔진은 그 출처가 헬퍼의 실행이 실제로 인용한 것일 때만 보고서를 받아들입니다. 이 결과도 신뢰할 수 없는 텍스트입니다.

---

## 강제되는 패키지 경계 (`.importlinter`)

[`.importlinter`](../../../.importlinter)는 CI를 실행할 때마다 22개의 아키텍처 계약을 검사합니다.

1. **`agentogami.contracts`와 `agentogami.api`:** 버전이 있는 말단 계약입니다(`tests/contracts/`의 골든 파일과 semver 검사). 런타임 내부, 웹 프레임워크, 프로바이더 SDK를 전혀 임포트하지 않습니다.
2. **`agentogami.kernel`:** PydanticAI 위에서 `AgentSpec`과 `DeploySpec`을 구성하고(`compose`), 컨텍스트를 맞추고(`context`), 모델 요청을 승인하고 라우팅하고(`gateway`), 도구를 분류하고 권한을 확인하고(`dispatch`, `policy`, `budget`), 상태를 저장합니다(`state`, `events`). **프로바이더 SDK(`anthropic`, `openai`, `google`)는 `agentogami.kernel.gateway`만 임포트할 수 있습니다.**
3. **`agentogami.capabilities`와 `agentogami.adapters`:** pgvector와 BM25를 합친 어휘 검색(페르시아어/아랍어 정규화, 선택 사항인 Tesseract/PDFium OCR 포함), 격리된 Docker 코드 샌드박스, 보호된 외부 송신 HTTP/SQL/MCP 어댑터, 볼트 시크릿 리졸버.
4. **`agentogami.hosts`:** 하나의 ASGI 호스트, 백그라운드 워커, 품질 자체 테스트 러너, 단일 컨테이너 어플라이언스 감독기, 그리고 `/v1`, `/mcp`, 위젯 전달 채널.
5. **`clients/brain`:** `agentogami.api` 위에서만 만들어진 상주 AI 엔지니어 패키지. **루트 `agentogami` 패키지는 `brain`을 임포트하지 않습니다.**

---

## 12가지 핵심 엔지니어링 불변 조건

1. **게이트는 검증된 사람의 HTTP 이벤트로만 열립니다.** 모델, 도구, MCP 클라이언트, 헬퍼 어느 쪽도 자기 작업을 확인됨이나 승인됨으로 표시할 수 없습니다.
2. **Brain은 기계적 사실을 쓰지 않습니다.** 빌드 상태, 자체 테스트 통과율, 라이브 상태, 토큰 지출은 실제로 실행된 것을 근거로 엔진이 기록합니다.
3. **확인은 SHA-256 콘텐츠 해시에 묶입니다.** 제안이나 도구 인자가 1바이트만 바뀌어도 이전 승인은 무효가 됩니다.
4. **시크릿은 볼트 참조입니다.** 프롬프트, 스펙, 로그, 이벤트, 내보내기에는 원본 자격 증명이 아니라 `{secret: name}`이 들어갑니다.
5. **관문은 하나씩입니다.** 모든 모델 호출은 **Gateway**를, 모든 도구 호출은 **Dispatch**를 거칩니다.
6. **쓰기는 원자적으로 승인하고, 맹목적인 재실행은 없습니다.** 쓰기는 현재 유효한 권한, 만료되지 않은 정확한 인자의 승인, 예산 확보, 커밋된 영속 의도가 모두 있을 때만 실행됩니다. 결과를 알 수 없으면 맹목적으로 재실행하지 않고 실행을 멈춥니다.
7. **테이블 하나에 쓰는 주체는 하나입니다.** 모든 데이터베이스 테이블에는 소유 라이터 모듈이 하나뿐이며, `tests/kernel/state/`의 AST 다이제스트 고정으로 강제합니다.
8. **프로바이더의 특이점은 Gateway 안에 머뭅니다.** 오류는 구조로 분류하며, Gateway 밖에서 취약한 부분 문자열 일치로 분류하지 않습니다.
9. **에이전트는 설정과 업무 도구입니다.** 사용 사례 하나를 위해 엔진을 포크하지 않으며, 프리셋과 `agent.yaml`이 동작을 정의합니다.
10. **공개 계약에는 버전이 있습니다.** 추가하는 필드에는 기본값이 있고, 호환을 깨는 와이어/계약 변경은 `tests/test_contract_semver.py`에서 실패합니다.
11. **모든 기본값은 [REFERENCE-PARAMETERS.md](../../REFERENCE-PARAMETERS.md)로 추적됩니다.** `OBSERVED`, `PROPOSED`, `NET-NEW` 중 하나로 표시하고 `tests/test_config_conformance.py`가 검증합니다.
12. **마이그레이션은 앞으로만 갑니다.** 선형 Alembic head는 하나뿐이고(`alembic heads`로 확인), `downgrade` 스크립트는 없으며, 무중단 롤백이 가능하도록 하위 호환되는 추가형 DDL만 씁니다.

## 다음 단계

- [에이전트는 여기서 어떻게 동작하나](../../HOW-AN-AGENT-WORKS.md): 한 턴을 단계별로.
- [참조 파라미터](../../REFERENCE-PARAMETERS.md): 모든 기본값과 한도.
- [CONTRIBUTING.md](../../../CONTRIBUTING.md): 이 규칙 아래에서 코드를 바꾸는 방법.
