---
translation:
  source: 53cb84fcc381
  status: "draft, needs a native reader"
---
# 셀프 호스팅

대상: 자체 서버에서 Agentogami를 운영하는 사람 · 12분

Agentogami는 두 가지 셀프 호스팅 구성을 지원합니다.

1. **전체 Studio + Brain 스택 ([`docker-compose.yml`](../../../docker-compose.yml)):** PostgreSQL(`pgvector`), OCR, 데이터베이스 마이그레이션, Studio UI, 상주하는 Brain, 라이브 전환 배포기를 실행합니다. 그래서 팀은 브라우저에서 에이전트를 설계하고, 테스트하고, 승인하고, 라이브로 전환하고, 관리할 수 있습니다.
2. **컨테이너 하나짜리 에이전트 어플라이언스 ([`deploy/appliance/`](../../../deploy/appliance/README.md)):** 빌드되고 승인된 에이전트 **하나**(`agent.yaml` + 사용자 정의 도구 + 내장 지식 인덱스 + 웹 채팅 UI + `/v1` API + `/mcp` 엔드포인트)를 망 분리 환경이나 부서별 배포를 위해 독립된 컨테이너 하나로 묶습니다.

---

## 1. 전체 플랫폼을 운영 환경에서 실행하기

**Docker 버전.** Docker Engine 25 이상에서는 서비스되는 에이전트가 더 빨리 시작됩니다. 시작하는 동안 상태 확인을 1초마다 하기 때문입니다. 이전 엔진도 전과 같이 동작하지만 대기 시간이 더 깁니다. 라이브 전환 배포기는 Docker 서버의 버전을 읽고, 25 이상에서만 더 빠른 확인을 사용합니다.

### 구조

```text
Internet / Tailscale / Corporate VPN
          │
   Reverse Proxy (TLS: Caddy / Nginx / Cloudflare Tunnel)
          │  (forwards X-Forwarded-For when AGENTOGAMI_TRUST_PROXY=1)
          ▼
   ┌─────────────────────────────────────────────────────┐
   │  app (Agentogami Host + Studio UI, port 8000,       │
   │       non-root uid 10001)                           │
   └──────────┬──────────────────────────┬───────────────┘
              │                          │
              ▼                          ▼
   ┌──────────────────────┐   ┌──────────────────────────┐
   │ postgres             │   │ ocr                      │
   │ (pgvector:pg16)      │   │ (Tesseract + PDFium,     │
   │ forward-only schema  │   │  no outbound network)    │
   └──────────────────────┘   └──────────────────────────┘

   app ──(spool: requests, state)──> golive (Go live deployer, Docker socket)
                                        │ docker compose, one project per live agent
                                        ▼
                          live agent: app + postgres + chat page on 127.0.0.1:81xx
```

### 미리 만들어진 이미지

`docker compose up -d --wait`는 `ghcr.io/agentogami/agentogami`(앱이며, 마이그레이션과 라이브 전환 배포기도 실행합니다)와 `ghcr.io/agentogami/agentogami-ocr`를 내려받습니다. 이미지를 내려받을 수 없으면 내 사본에서 대신 빌드합니다. 이미지는 [`.github/workflows/image.yml`](../../../.github/workflows/image.yml)이 `linux/amd64`용으로 빌드합니다. `main`에서는 `latest`를, `v1.2.3` 태그 릴리스에서는 `1.2.3`과 `1.2`를 만듭니다. 다른 플랫폼에서는 Compose가 내 컴퓨터에서 빌드합니다.

| 원하는 것 | 할 일 |
|---|---|
| 고정된 릴리스 | `.env`에 `AGENTOGAMI_VERSION=1.2.3` |
| 가장 새로운 이미지 | `docker compose pull`을 실행한 뒤 `docker compose up -d --wait` |
| 코드를 직접 바꾼 경우 | `docker compose up --build -d --wait`(내 사본을 같은 이름으로 빌드하고 태그를 붙입니다) |

이미지에는 비밀 정보가 없습니다. 키는 컨테이너가 실행될 때만, `.env`나 Studio의 운영자 영역에서 전달됩니다.

### 운영 환경 강화 체크리스트

| 설정 | 권장 값 | 이유 |
|---|---|---|
| **바인드 주소** | TLS 역방향 프록시 뒤에서 `STUDIO_BIND=127.0.0.1` | 공용 인터페이스의 `0.0.0.0`에 평문 HTTP를 직접 노출하지 마세요. |
| **역방향 프록시 신뢰** | `AGENTOGAMI_TRUST_PROXY=1`(위조된 `X-Forwarded-For`를 제거하는 프록시 뒤에서만) | 로그인과 공개 채팅의 IP별 한도가 프록시 IP가 아니라 실제 클라이언트 IP를 기준으로 적용되게 합니다. |
| **액세스 토큰** | `STUDIO_ACCESS_TOKEN`은 무작위 16진수/base64 문자 32자 이상 | 시작할 때 짧거나 자리 표시자인 토큰은 거부됩니다(`MIN_TOKEN_CHARS = 16`). |
| **Google OAuth(선택 사항)** | `deploy/prod.yaml`의 `identity.google`에 `public_origin: https://...`을 설정하고, `GOOGLE_CLIENT_ID`와 `GOOGLE_CLIENT_SECRET`을 모두 설정(둘 다 비우면 꺼짐) | `__Host-` 접두사가 붙은 일회용 HMAC 서명 OIDC 흐름 쿠키를 사용하고, `azp`, `iat`, `nonce`를 엄격하게 확인합니다. |
| **데이터베이스 백업과 업그레이드** | `agentogami migrate` 전에 `pg_dump -Fc` 실행 | 마이그레이션은 **앞으로만** 진행합니다(`alembic downgrade` 없음). 이전 앱 컨테이너가 추가형 스키마와 호환되므로 안전하게 되돌릴 수 있습니다. |
| **업그레이드 중 생성된 모듈** | 새 릴리스의 사본으로 바꿀 때 클라이언트 폴더의 `src/agentogami_*` 폴더를 모두 유지 | 엔진은 빌드된 에이전트의 승인된 쿼리, 커넥터, 설계된 도구, 연결된 MCP 서버를 그곳에 씁니다. 각 모듈은 내용 해시로 이름이 붙고 시작할 때마다 확인하므로, 업그레이드 후 없어진 모듈이 있으면 에이전트를 거부합니다(로그에 모듈 이름과 확인 내용이 나옵니다). |
| **샌드박스 소켓 격리** | [`docker-compose.sandbox.yml`](../../../docker-compose.sandbox.yml)은 전용 빌더 호스트에서만 켜기 | 코드 실행 없이 읽기 및 API 에이전트만 실행하는 호스트에서는 `/var/run/docker.sock`을 마운트하지 않은 상태로 둡니다. |
| **설계된 에이전트의 일일 한도** | `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT`을 비워 두기(배포 파일의 예산 통화로 하루 5), 또는 `20.00` 같은 양수 금액 | 설계에 한도가 없을 때 에이전트가 받는 하루 지출 한도입니다. 배포 파일의 `budget.per_deployment_day`에 따르며, 그 값이 누구도 넘을 수 없는 상한입니다. 쓸 수 없는 값이면 시작을 거부합니다. 라이브 에이전트가 하루(UTC) 한도를 다 쓰면 다음 날까지 답변을 멈춥니다. |


### 모델 키와 첫날 예산

`.env`에 비워 둔 프로바이더 키는 서버에 compose 파일의 자리 표시자(`local-compose-set-<provider>-api-key`)로 전달되며, 어떤 프로바이더도 이 값을 받지 않습니다. 그러면 호스트는 시작할 때 그런 키마다 한 줄씩 기록해 변수 이름을 알려 주고, Studio의 모델 페이지는 이 서버의 모델이 설정되지 않았다고 표시하며, 이 키 때문에 실패한 턴은 변수 이름을 함께 알려 줍니다. 키는 두 가지 방법 중 하나로 설정하세요. Studio에서 운영자 영역 > 모델 및 키로 들어가 설정하거나(액세스 토큰이 배포의 운영자이며, 키는 다음 모델 요청부터 재시작 없이 적용됩니다), `.env`에 넣은 뒤 `docker compose up -d`를 실행하세요. 모델 > 내 키에서 추가한 키는 내 워크스페이스에 속하며 에이전트 자신의 모델에 쓰입니다. 디자이너는 서버의 키로 실행됩니다. OpenRouter 프리셋에서는 액세스 토큰의 계정(`brain`)이 유료 요금제(하루 USD 50)이므로, 서버의 소유자는 다른 로그인에 적용되는 USD 2 체험 한도를 받지 않습니다.

### 팀 로그인: 빌더와 멤버

기본적으로 공유 액세스 토큰 하나로 Studio에 로그인합니다. 동료가 각자 로그인하게 하려면 소유자에게 Google 로그인을 켜고, 소유자가 사람들을 초대하게 하세요. 두 가지 역할에 초대할 수 있습니다.

- **빌더:** 계정의 에이전트를 소유자와 같은 방식으로 다룹니다. 설계하고, 빌드하고, 테스트하고, 도구를 연결하고, 웹훅을 관리하고, 에이전트의 모델을 바꾸고, 라이브로 전환하거나 중지합니다. 빌더는 계정 에이전트의 모든 것(파일, 명세, 지식, 대화)을 볼 수 있지만, 에이전트를 삭제하거나, 다른 곳에서 실행할 패키지를 내보내거나 내려받거나, 개발자 키를 만들거나, 프로바이더 키나 프로바이더 기본값을 바꾸거나, 사람을 초대하거나 제거하거나, 결제를 쓸 수는 없습니다. 그 밖의 모든 경로는 빌더에게 403 `owner_only`로 응답합니다. 나중에 추가된 경로와 옵트인하지 않은 호스트 플러그인 경로도 마찬가지입니다.
- **멤버:** 계정의 라이브 팀 에이전트와만 대화합니다.

Google 로그인은 `GOOGLE_CLIENT_ID`와 `GOOGLE_CLIENT_SECRET`이 모두 설정된 경우에만 켜집니다. 둘 다 비어 있으면(기본값) 배포 파일에 `identity.google` 섹션이 있어도 꺼져 있습니다. 이때 호스트는 그렇다고 한 줄 기록하고, Studio에는 토큰 로그인만 보이며 Google 버튼은 없습니다. 토큰이 유일한 로그인 수단입니다. 이때 토큰은 Google이 켜진 서버에서 관리자만 할 수 있는 일(운영자 영역에서 프로바이더 키 저장 등)도 합니다. 둘 중 하나만 설정되었거나 값이 자리 표시자이거나 너무 짧으면 호스트는 시작을 거부합니다. 그래서 반쯤 설정되었거나 오타가 난 운영 환경이 조용히 Google 로그인을 잃는 일이 없습니다.

절차:

1. Google OAuth 클라이언트(유형 "Web application")를 만들고, 리디렉션 주소를 `https://<your address>/api/auth/google/callback`으로 설정합니다. ID와 시크릿을 `.env`에 `GOOGLE_CLIENT_ID`와 `GOOGLE_CLIENT_SECRET`으로 넣으세요.
2. 배포 파일(`AGENTOGAMI_DEPLOY_DIR`의 `prod.yaml`)에서 `identity.google.public_origin`을 브라우저에 보이는 주소 그대로 설정합니다(`https://studio.example.com`). `identity.google.allow`에는 소유자 항목 하나를 넣고, **`identity.tokens`의 토큰과 같은 `account`, `user`, `scopes`, `roles`, `client_staff`**로 설정하세요. 그러면 소유자는 토큰이 만든 계정에 로그인하고, 지금까지 토큰으로 만든 에이전트를 모두 그대로 갖게 됩니다.
3. 관리자 패널이 별도 계정으로 사람을 초대해야 하는 경우가 아니라면 `identity.google.invite_grant`를 삭제합니다.
4. 공개 가입은 끈 상태로 둡니다(`AGENTOGAMI_GOOGLE_OPEN_SIGNUP`을 설정하지 않음).
5. `.env`에 `AGENTOGAMI_TEAM_INVITES=1`을 설정합니다. `X-Forwarded-For`를 덮어쓰는 nginx, Caddy 또는 다른 프록시 뒤라면 `AGENTOGAMI_TRUST_PROXY=1`도 설정하세요.
6. 재시작(`docker compose up -d`)하고, 소유자의 Google 주소로 로그인한 뒤 **설정 → 팀**에서 빌더나 멤버로 사람들을 초대하세요.

토큰은 계속 작동하며 소유자로서 동작합니다.

이 버전의 제한:

- **계정당 홈 대화 하나.** 소유자와 빌더는 디자이너와의 홈 대화를 함께 씁니다. 사람마다 대화를 따로 두는 기능은 이 버전에 없습니다.
- **기록에는 계정 이름이 남습니다.** 에이전트, 실행, 변경 기록은 계정의 것입니다. 어떤 사람이 바꿨는지는 기록이 아니라 호스트 로그(`team: request account=... person=... role=... <METHOD> <route>`)에 남습니다.
- **빌더를 제거하면**, 그가 만든 것은 모두 계정의 것으로 남고, 열려 있던 Studio 탭은 15초 안에 멈춥니다. 다만 빌더가 Studio 밖에서 보았거나 만든 것은 여전히 가지고 있을 수 있습니다. 웹훅 서명 비밀(교체하세요), 누군가에게 자격 증명을 입력하라고 요청하는 링크(24시간 후 만료), 빌더가 자기 계정으로 로그인한 연결(연결 메뉴에서 제거하세요)이 여기에 해당합니다.
- 소유자가 둘 이상의 주체로 로그인한 계정에는 빌더를 둘 수 없습니다.

### 팀 역할을 자동 검사하기 위한 QA 로그인

이 기능은 한 가지 목적을 위한 것입니다. 운영자의 자동 검사(스크립트, Playwright 실행)가 소유자, 빌더, 멤버로 로그인해, 실제 Google 계정 없이 팀 역할을 테스트하게 하는 것입니다. **이 기능이 필요 없는 배포에서는 빼 두세요.** 배포 파일에 `qa_people`이 없으면 아래 경로는 존재하지 않습니다.

QA 사용자는 새로운 종류의 계정이 아닙니다. QA 경로는 Google의 답변만 대신합니다. 비밀 값이 주소를 가리키면, 그 주소는 Google 로그인과 같은 허가(허용 목록, 계정 소유자의 초대, 그렇지 않으면 거부)를 거치고 같은 Studio 세션을 받습니다. 역할은 요청이 아니라 팀의 기록에서 가져오며, 빌더 게이트는 Google 빌더와 똑같이 적용됩니다.

1. 이를 지원하는 릴리스가 배포되고 안정된 뒤에만 배포 파일에 `qa_people`을 추가하세요. 업그레이드와 같은 배포에서 추가하지 마세요. 이전 릴리스는 모르는 필드가 있는 배포 파일을 거부하므로, 되돌리면 시작되지 않습니다.
2. 예약된 최상위 도메인(`.test`, `.example`, `.invalid`, `.localhost`)의 주소를 고르세요. Google 계정은 그런 주소를 가질 수 없으므로 QA 비밀 값이 실제 사람처럼 행동할 수 없습니다. 다른 주소는 배포 파일을 읽을 때 거부됩니다. 추측할 수 없게 만드세요. 예: `builder-k3v9q2@x7m4p1.test`(각 부분마다 `openssl rand -hex 3`). QA 주소는 다른 QA 주소가 소유한 계정에만 합류할 수 있지만, 아래 예시를 그대로 복사하지 마세요.
3. 주소마다 무작위 비밀 값을 하나씩 만드세요(`openssl rand -hex 32`). 32자보다 짧거나, 서로 다른 문자가 8개 미만이거나, 한 덩어리가 반복되거나, 자리 표시자이거나, 배포 파일의 다른 비밀 값과 같은 값은 시작할 때 거부되며, 메시지에도 값은 나오지 않습니다. 다른 비밀 값과 마찬가지로 비밀로서 호스트에 전달하세요. Compose 재정의 파일에서 `app` 서비스의 `environment` 아래 `AGENTOGAMI_SECRET_QA_OWNER_TOKEN: ${QA_OWNER_TOKEN}`처럼 쓰고, 값은 `.env`에 둡니다.
4. 배포 파일의 `identity.google` 아래에 이들을 나열하고, QA 소유자에게 검사가 쓰는 계정(내 실제 계정이 아님)의 `allow` 항목을 주세요.

   ```yaml
   identity:
     google:
       public_origin: https://studio.example.com
       allow:
         - {email: owner-<random>@<random>.test, account: qa-account, user: qa-owner}   # plus the scopes and roles your checks need
       qa_people:
         - {email: owner-<random>@<random>.test,   token: {secret: QA_OWNER_TOKEN}}
         - {email: builder-<random>@<random>.test, token: {secret: QA_BUILDER_TOKEN}}
         - {email: member-<random>@<random>.test,  token: {secret: QA_MEMBER_TOKEN}}
   ```

   Google 클라이언트가 없는 테스트 사본도 `identity.google`과 두 비밀 값이 모두 필요합니다. `client_id`와 `client_secret`에 긴 무작위 값을 넣으세요. 그러면 Google 로그인은 실패하고 QA 경로는 작동합니다. 비워 두면 Google 로그인이 꺼지고, QA 경로도 함께 꺼집니다.
5. 재시작합니다. 호스트는 QA 로그인이 켜졌다는 경고를 배포 환경과 함께 기록합니다.
6. QA 소유자로 로그인하고, 다른 사람을 초대하듯 빌더와 멤버를 초대하세요(**설정 → 팀**, 또는 소유자 세션으로 팀 API 사용). 그들은 처음 QA 로그인할 때 합류합니다. QA 주소는 다른 QA 주소(여기서는 QA 소유자)가 소유한 계정에만 합류합니다. 다른 계정의 초대는 무시되며, 내 계정도 예외가 아닙니다. QA 주소는 공개 가입으로 자기 계정을 받을 수 없습니다.
7. 각 검사는 다음과 같이 로그인합니다.

   ```bash
   curl -sS -c cookies.txt -X POST https://studio.example.com/api/auth/qa \
     -H "Origin: https://studio.example.com" \
     -H "Authorization: Bearer $QA_BUILDER_TOKEN"
   ```

   응답은 Studio 세션 쿠키와 함께 `{"signed_in": true}`입니다. 이후 요청에는 이 쿠키를 사용하세요. 새 QA 로그인은 그 주소의 이전 세션을 끝내므로, 주소마다 한 번에 세션 하나만 유지됩니다. 잘못된 비밀 값은 401 `not_a_qa_secret`, 아무도 허가하지 않은 주소는 403 `not_invited`, 다른 출처의 요청은 403으로 응답합니다. QA 로그인은 Google 콜백과 같은 한도를 공유합니다. 클라이언트 주소 하나당 15분에 30회(IPv6는 /64 단위), 그 뒤에는 429 `rate_limited`입니다.

운영 배포(`environment: prod`)에서 QA 주소는 운영자로 행동하지 않습니다. QA 주소의 `allow` 항목에 `admin: true`, `operator` 범위나 역할, 또는 `client_staff: true`를 설정한 배포 파일은 거부됩니다. 사람 페이지는 QA 주소를 관리자로 만들지 못하게 하며, 이미 저장된 QA 주소의 관리자 표시는 아무 권한도 주지 않습니다(호스트가 계정 이름과 함께 경고를 기록합니다). 관리자 작업에는 Google로 운영자 로그인을 하세요. 비밀 값도 그 해시도 로그, 이벤트, 세션 기록, 내보내기에 기록되지 않습니다. 호스트는 해시만 메모리에 보관합니다.

### Docker Compose에서 라이브로 전환

[`docker-compose.yml`](../../../docker-compose.yml)의 `golive` 서비스가 라이브 전환 배포기입니다([`agentogami/hosts/golive_service.py`](../../../agentogami/hosts/golive_service.py)가 준비한 뒤 `python -m agentogami.hosts.golive_deployer`를 실행합니다). 사람이 Studio에서 **라이브로 전환**, **시작**, **중지**를 누르면 앱이 요청을 두 컨테이너가 함께 쓰는 spool에 쓰고, 배포기가 그 요청을 수행합니다.

- 각 라이브 에이전트를 자체 Docker Compose 프로젝트(`agentogami-live-<workspace>`)로 시작합니다. 에이전트의 앱, 자체 Postgres, 채팅 페이지가 각자의 전용 네트워크 두 개에 올라갑니다. 채팅 페이지만 공개되며, `AGENTOGAMI_GOLIVE_PORTS`(기본값 `8100-8199`)의 빈 포트 하나가 `127.0.0.1`에 연결됩니다. Studio는 그 주소를 서버 운영자에게 보여 주며, 운영자는 Studio 토큰을 가진 사람입니다.
- 먼저 에이전트의 내보내기를 검사하고, 이 서버가 서비스할 수 없는 것은 이름을 대고 거부합니다(예: 코드 샌드박스가 필요한 에이전트, 자격 증명을 전달할 수 없는 연결).
- 라이브 에이전트는 이 서버의 모델 키를 받습니다. 배포 파일의 프로바이더마다 Studio 운영자 영역에 있는 키를 쓰고, 없으면 `.env`의 키를 씁니다. 그 밖의 환경 변수는 받지 않습니다. 데이터베이스 주소도, Studio 토큰도 받지 않습니다. 모델 호출은 배포 파일의 `base_url`로 프로바이더에 바로 갑니다. 키를 바꾼 뒤에는 `docker compose restart golive`를 실행하고, 각 라이브 에이전트에서 **시작**을 누르세요.
- 라이브 에이전트는 스택을 멈춰도 계속 실행되며, 재부팅 후에도 돌아옵니다(컨테이너에 `restart: unless-stopped`가 있습니다). Studio에서 **중지**하면 컨테이너는 제거되고 데이터는 남습니다.

**Docker 소켓이 뜻하는 것.** 배포기는 Docker 소켓(`/var/run/docker.sock`, 또는 `DOCKER_SOCKET`)을 마운트합니다. 이 소켓을 가진 사람은 루트로서 이 호스트를 제어할 수 있습니다. 그래서 소켓은 배포기만 가집니다. Brain을 실행하고 모든 클라이언트의 입력을 읽는 앱은 소켓을 갖지 않습니다(`tests/hosts/test_golive_compose_service.py`가 이를 확인합니다). 배포기는 요청을 데이터로만 받습니다(ID, 버전, 대상, 웹사이트 출처, 에이전트 내보내기). 각 에이전트의 Compose 파일은 고정된 템플릿에서 만들며, 요청이 지정하는 명령, 이미지, 포트, 볼륨은 어떤 것도 실행하지 않습니다. 배포기는 권한이 없는 `golive` 사용자(uid 10002)로, 소켓의 그룹을 쓰며 실행됩니다. 폴더는 루트가 먼저 준비합니다. 배포기는 각 에이전트를 `127.0.0.1`에서 다시 읽기 때문에 호스트 네트워크를 씁니다.

**파일이 있는 곳.**

| 설정 (`.env`) | 기본값 | 내용 |
|---|---|---|
| `AGENTOGAMI_GOLIVE_HOME` | `docker compose`를 실행하는 폴더의 `.golive` | 라이브 에이전트의 폴더, 생성된 비밀 값(`0600`), 배포기 자체 설정. 절대 경로이며, Docker 데몬이 호스트의 에이전트 폴더를 읽으므로 안에서도 같은 경로에 마운트됩니다. Docker 볼륨과 함께 백업하세요. 파일은 uid 10002 소유이므로, 에이전트를 중지한 뒤에는 `docker run --rm -v "$PWD:/x" alpine rm -rf /x/.golive`로 삭제하세요. |
| `AGENTOGAMI_GOLIVE_PORTS` | `8100-8199` | 채팅 페이지의 포트(`127.0.0.1`) |
| `AGENTOGAMI_GOLIVE_SUBNETS` | 비움: `10.231.0.0/16` | 에이전트의 네트워크가 가져올 사설 대역. 이 호스트가 그 대역을 이미 쓰고 있으면 다른 대역을 설정하세요(한 호스트에 스택이 둘이면 대역도 둘 필요합니다). |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | 내 Docker 소켓. 루트리스 Docker라면 예: `$XDG_RUNTIME_DIR/docker.sock` |

매번 같은 폴더에서 `docker compose`를 실행하거나 `AGENTOGAMI_GOLIVE_HOME`을 절대 경로로 설정하세요. 배포기는 그 폴더에서 라이브 에이전트를 찾습니다.

**배포기 없이.** `docker compose up -d --wait --scale golive=0`은 배포기 없이 스택을 실행합니다. 그러면 Studio는 배포기가 실행 중이 아니라고 표시하고, 라이브 전환은 배포기가 실행될 때까지 기다리며, 이미 라이브인 에이전트는 계속 서비스합니다. 내보내기(**설정 → 내보내기 / 패키지 다운로드**)는 계속 작동합니다.

`docker compose logs golive`는 배포기가 한 일을 단계마다 한 줄씩, 라이브 전환이 거부된 이유와 함께 보여 줍니다. 키는 절대 기록하지 않습니다.

### 라이브 에이전트의 모델 호출이 가는 곳

Go live가 내 서버에서 에이전트를 서비스할 때(위의 `golive` 서비스인 라이브 전환 배포기, 또는 직접 설정한 호스트에서 `python -m agentogami.hosts.golive_deployer --config <golive.yaml>`), 내부용이든 고객용이든 모든 에이전트는 기본적으로 **서버 자체의 모델 서비스**에서 실행됩니다. 배포기가 설정된 게이트웨이와 프로바이더 키를 말합니다. 에이전트를 만든 사람은 운영자가 따로 할 일 없이 에이전트를 라이브로 전환할 수 있습니다. Studio, 에이전트의 경로 기록, 내보내기는 이를 분명히 표시합니다. "이 서버의 관리형 모델 서비스"이며, 지역 이름은 없습니다.

고객용 에이전트가 이름이 있는 지역의 프로바이더 계정에서 실행되도록 요구하려면(예: 고객 데이터가 처리되는 곳을 계약으로 약속한 경우) 배포기 설정과 같은 폴더에 `golive.routes.yaml`을 만드세요(Compose 스택에서는 `AGENTOGAMI_GOLIVE_HOME`).

```yaml
policy: client        # managed (the default when there is no file) | client | test
```

`policy: client`에서 고객 에이전트는 워크스페이스가 `golive.deployments.yaml`(같은 폴더)에서 지역 직접 경로에 배정된 경우에만, 또는 `exceptions:`에 나열된 경우에만 라이브가 됩니다. 그렇지 않으면 "이 에이전트는 고객에게 서비스하므로 이름 있는 지역의 모델 경로가 필요합니다…"라는 문장과 함께 라이브 전환이 거부됩니다. 내부용 에이전트는 서버의 모델 서비스를 계속 씁니다. `policy: test`는 모든 것을 서비스하며, `env: prod`에서는 거부됩니다. 배포기는 두 파일을 매분, 그리고 서비스할 때마다 다시 읽으므로 재시작이 필요 없습니다.

배포기는 내가 쓴 파일을 따를 수 없을 때 항상 닫힌 상태로 동작합니다(fail closed). 읽을 수 없거나, 알 수 없는 키나 정책 단어가 있거나, 정책 이름이 없는 `golive.routes.yaml`은 `policy: client`로 읽습니다. 있지만 쓸 수 없는 `golive.deployments.yaml`은 모든 고객 에이전트를 거부합니다. 점검에 실패한 경로에 배정된 워크스페이스는 서버 자체 모델 서비스로 대신 서비스하지 않고 거부합니다. 에이전트, 그 내보내기, Studio가 보내는 어떤 것도 정책을 바꿀 수 없습니다. 서버의 이 파일만 바꿀 수 있습니다.

### 라이브 전환: 서버를 재시작한 뒤

라이브 에이전트는 서버를 재시작하면 스스로 돌아옵니다. 오래 실행되는 컨테이너(앱, 데이터베이스, 채팅 페이지, 내부용 에이전트라면 코드 샌드박스)에는 Docker의 `restart: unless-stopped`가 붙어 있어서, Docker가 시작될 때 다시 실행합니다. 일회성 단계(데이터베이스 마이그레이션과 지식 로드)는 다시 실행되지 않습니다. 누군가 중지한 에이전트는 멈춘 채로 남습니다. **중지**는 컨테이너를 제거하며(데이터는 남김), Docker가 시작할 것이 없습니다. 두 가지는 운영자가 맡아야 합니다. 부팅할 때 Docker가 시작되어야 하고(`systemctl enable docker`), 배포기 자체가 계속 실행되어야 합니다. Compose 스택의 `golive` 서비스에는 `restart: unless-stopped`가 있으며, 호스트에서 직접 실행하는 배포기에는 `Restart=always` 같은 systemd 유닛이 필요합니다. 배포기가 멈춰 있는 동안에도 이미 라이브인 에이전트는 계속 서비스합니다. 그동안 누군가 요청한 라이브 전환이나 중지는 대기열에서 기다렸다가, 배포기가 돌아오면 실행됩니다.

---

## 2. 빌드된 에이전트를 컨테이너 하나짜리 어플라이언스로 묶기

에이전트가 Studio에서 골든 자체 테스트를 통과하면, Studio에서 묶음을 내보내거나(**설정 → 내보내기 / 패키지 다운로드**), 에이전트 폴더(`agent.yaml`, `tools/`, `knowledge/`)를 만든 뒤 [`deploy/appliance/Dockerfile`](../../../deploy/appliance/Dockerfile)로 빌드하세요.

아래 내용은 전체 어플라이언스 운영 런북 [`deploy/appliance/README.md`](../../../deploy/appliance/README.md)에서 확인하세요.
- 내장형과 외부 PostgreSQL 모드
- 첫 부팅 때 지식 벡터 자동 로드
- `/v1/chat/completions`와 `/mcp`용 `ak_` 베어러 키 발급과 교체
- 이미지를 다시 빌드하지 않고 모델 프로바이더를 바꾸거나 API 키를 교체하는 내장 소유자 콘솔(`/console`)

## 다음으로

- [에이전트 사용하기](../../USE-YOUR-AGENT.md): 채팅 페이지, 위젯, API, MCP의 주소, 키, 한도.
- [모델 프로바이더](../../PROVIDERS.md): 모델을 고르고 설정합니다.
- [참조 파라미터](../../REFERENCE-PARAMETERS.md): 모든 한도와 기본값(영어 원문).
