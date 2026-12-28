# Agent Runtime Lab

**장애 분석 보고서를 작성하던 Worker가 종료되면, 다음 Worker는 어디서부터 시작해야 할까?**

결제 서비스의 로그와 대응 매뉴얼을 조회하고 보고서를 만드는 Python 백엔드 실습 프로젝트입니다. 모델이 제안한 행동을 검증하고, 각 단계의 결과를 PostgreSQL에 저장합니다. 매뉴얼 조회까지 저장한 뒤 프로세스가 종료되면 다른 Worker가 보고서 작성부터 이어갑니다.

> LLM은 확률적으로 제안하고, 백엔드는 결정론적으로 통제한다.

**현재 Stage 3 완료 · 다음 Stage 4**  
현재는 규칙 기반 `FakeLLM`과 모의 장애 데이터를 사용합니다. 외부 LLM API 키 없이 실행할 수 있습니다.

[전체 로드맵](#로드맵) · [실행 흐름](#실행-흐름) · [로컬 실행](#로컬-실행) · [장애 복구 실험](#장애-복구-실험)

## 로드맵

| Stage | 상태 | 주제 | 구현 범위와 목표 |
| --- | --- | --- | --- |
| 0 | 완료 | Python 개발 환경 | Python 3.12, uv, 가상환경, 의존성 잠금, Git 저장소 구성 |
| 1 | 완료 | Agent Loop 및 FakeLLM | Context를 읽고 `tool_call` 또는 `finish`를 선택하는 반복 실행 구조 구현 |
| 2 | 완료 | Agent Harness 및 Tool Gateway | 응답 스키마, 실행 예산, 도구별 권한, CLI 승인, 시간과 결과 크기 제한 검증 |
| 3 | 완료 | Durable Execution 및 Worker | 비동기 요청 접수, PostgreSQL 작업 큐, 다중 Worker, 소유권 검증, 장애 복구 및 실행 재개 |
| 4 | 예정 | Human Approval 및 Execution Reliability | 승인 요청과 결정을 저장하고, 승인 후 재개되는 티켓 생성에 멱등성 키 적용 |
| 5 | 예정 | 장애 재현 및 Evaluation | 장애 시나리오를 반복 실행하고 복구 성공 여부와 중복 실행을 평가 |
| 6 | 예정 | 실제 LLM 및 LangGraph 비교 | 실제 모델을 연결하고 동일한 시나리오에서 직접 구현한 런타임과 LangGraph 비교 |

운영 관점의 전체 지도와 단계별 완료 기준은 [전체 로드맵 문서](docs/ROADMAP.md)에 정리했습니다.

## 실행 흐름

`payment` 요청 한 건을 기준으로 위에서 아래로 읽으면 됩니다.

```mermaid
flowchart TD
    A["1. Client · POST /runs"] --> B["2. FastAPI · Run과 Job 등록 후 202 응답"]
    B --> C["3. Worker · 대기 중인 Job 획득"]
    C --> D["4. Agent · 로그와 매뉴얼 조회 후 보고서 작성"]
    D --> E["5. Worker · 최종 결과 저장 및 완료 처리"]
    E --> F["6. Client · GET /runs/{run_id}로 결과 확인"]
```

FastAPI는 접수 단계에서 `run_id`를 반환합니다. 이후 Worker가 독립적으로 작업하며, 클라이언트는 같은 ID로 진행 상황을 조회할 수 있습니다.

### Stage 1–2 · 다음 행동을 누가 결정하고 실행하는가

[FakeLLM](app/llm.py)은 현재 Context를 읽고 다음 행동을 제안합니다. [Agent](app/agent.py)는 응답 형식을 검증하고, [Tool Gateway](app/gateway.py)는 호출 권한과 인자를 검사한 뒤 도구를 실행합니다.

| 단계 | 행동 | `payment` 실행 결과 |
| --- | --- | --- |
| 1 | `search_logs` | DB 연결 시간 초과가 포함된 로그를 `context.logs`에 저장 |
| 2 | `get_runbook` | `database_timeout` 대응 절차를 `context.manual`에 저장 |
| 3 | `finish` | 로그와 대응 절차를 합친 보고서를 반환 |

- [Control Plane](app/control_plane.py)은 최대 5단계, 2,000토큰, 30초의 실행 제한을 적용합니다. 현재 토큰은 단계당 100으로 모의 계산합니다.
- [Gateway](app/gateway.py)는 사용자와 Agent의 권한, 요청 대상 서비스, 도구 실행 시간, 결과 크기를 검사합니다. 쓰기 도구에는 CLI 승인 절차가 있습니다. 기본 장애 분석은 조회 도구만 사용합니다.

### Stage 3 · 어디까지 실행했는지 어떻게 기억하는가

| 테이블 | 보관하는 정보 | 확인할 수 있는 것 |
| --- | --- | --- |
| [runs](sql/001_create_runs.sql) | 상태, Context, 현재 단계, 누적 토큰, 결과와 오류 | 어느 단계부터 이어갈 수 있는가 |
| [jobs](sql/003_create_jobs.sql) | Worker ID, 시도 횟수, 소유권 만료 시각 | 누가 이 작업을 실행할 수 있는가 |
| [run_steps](sql/002_create_run_steps.sql) | 단계별 행동, 도구 인자와 결과 | 각 단계에서 무엇을 실행했는가 |

[Run 생성](app/run_repository.py) 시 `runs`와 `jobs`를 하나의 트랜잭션으로 등록합니다. [단계 저장](app/step_repository.py) 시에도 실행 이력 추가와 Run 갱신을 함께 커밋합니다. 같은 Run의 단계 번호는 중복될 수 없습니다.

**STEP 2를 저장한 직후 Worker A가 종료된 경우**

| 순서 | 담당 | 상태 | 시도 | 일어난 일 |
| --- | --- | --- | --- | --- |
| 1 | API | `QUEUED` | 0 | 요청을 접수합니다. |
| 2 | Worker A | `RUNNING` | 1 | Job을 획득하고 STEP 2까지 저장합니다. |
| 3 | Worker A 종료 | `RUNNING` | 1 | Heartbeat가 끊깁니다. Lease가 만료돼도 DB 상태는 그대로입니다. |
| 4 | Recovery | `QUEUED` | 1 | 다른 Worker가 만료를 확인하고 기존 소유권을 해제합니다. |
| 5 | Worker B | `RUNNING` | 2 | 같은 Job을 획득하고 STEP 2와 누적 200토큰을 복원합니다. |
| 6 | Worker B | `COMPLETED` | 2 | STEP 3에서 보고서를 작성하고 누적 300토큰으로 마칩니다. |

[Worker](app/worker.py)와 [Job 저장소](app/job_repository.py)가 적용하는 규칙은 다음과 같습니다.

- **Claim** — `FOR UPDATE SKIP LOCKED`로 다른 Worker가 잠근 행을 건너뜁니다. 획득 시 `attempts`가 증가합니다.
- **Lease와 Heartbeat** — 소유권은 30초간 유효하며 별도 스레드가 10초마다 갱신합니다.
- **Recovery** — Worker가 다음 작업을 찾기 전에 만료된 Job을 검사합니다. 기본 설정에서 세 번째 시도까지 만료되면 `FAILED`로 종료합니다.
- **Fencing** — 단계 저장 시 Job과 Run의 연결, Worker ID, 시도 번호, 실행 상태, Lease를 검사하고 Job 행을 잠급니다. 이전 시도의 저장은 거부합니다.
- **Resume** — 마지막으로 커밋된 Context, 단계, 토큰을 복원합니다. `finish`가 저장됐다면 기존 답변을 사용합니다. 시간 제한은 실행을 재개할 때 새로 시작합니다.

## 로컬 실행

Python 3.12, uv, Docker Compose를 사용합니다. 아래 명령은 Bash 기준입니다.

```bash
git clone https://github.com/HyunGyu-Cho/agent-runtime-lab.git
cd agent-runtime-lab
uv sync --locked
```

도구 선택과 보고서 생성만 확인하려면 `uv run python -m app`을 실행하고 `payment` 또는 `order`를 입력합니다. CLI 단독 실행에서는 체크포인트가 저장되지 않습니다.

### 1. PostgreSQL 준비

프로젝트 루트의 `.env`에 다음 값을 설정합니다. 비밀번호는 로컬 전용 값으로 변경하세요. 기존 볼륨을 사용한다면 최초 초기화 때 설정한 계정 정보를 사용합니다.

```dotenv
POSTGRES_USER=agent
POSTGRES_PASSWORD=replace_with_local_password
POSTGRES_DB=agent_runtime
POSTGRES_PORT=15432
```

```bash
docker compose up -d --wait
uv run python -m app.database
```

빈 데이터베이스에서만 아래 세 파일을 순서대로 한 번 실행합니다. Compose는 PostgreSQL을 시작하고 테이블은 SQL로 생성합니다.

```bash
for file in sql/001_create_runs.sql sql/002_create_run_steps.sql sql/003_create_jobs.sql; do
  docker compose exec -T postgres psql -U agent -d agent_runtime -v ON_ERROR_STOP=1 < "$file" || break
done
```

### 2. API와 Worker 실행

프로젝트 루트에서 터미널을 나눠 실행합니다.

**터미널 1 · API**

```bash
uv run uvicorn app.api:app --host 127.0.0.1 --port 8000
```

**터미널 2 · Worker**

```bash
uv run python -m app.worker
```

### 3. 요청 접수 및 결과 조회

**터미널 3 · Client**

```bash
curl -sS http://127.0.0.1:8000/health

response=$(curl -fsS http://127.0.0.1:8000/runs \
  -H 'Content-Type: application/json' \
  -d '{"service":"payment"}')
echo "$response"
run_id=$(echo "$response" | uv run python -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')

curl -sS "http://127.0.0.1:8000/runs/$run_id" | uv run python -m json.tool
```

[API](app/api.py)의 `POST /runs`는 `202 Accepted`를 반환합니다. 조회 결과가 `QUEUED` 또는 `RUNNING`이면 마지막 `GET` 명령만 다시 실행합니다. `POST`를 반복하면 별도 Run이 생성됩니다.

## 장애 복구 실험

다른 Worker를 종료하고 대기 작업이 없는 로컬 DB에서 진행합니다. API는 켜 둡니다.

1. 터미널 2에서 `CRASH_AFTER_STEP=2 uv run python -m app.worker`를 실행합니다.
2. 터미널 3에서 위의 `payment` 요청을 한 건 보냅니다. STEP 2 저장 후 Worker가 강제 종료됩니다.
3. 터미널 2에서 `uv run python -m app.worker`를 실행합니다. 마지막 Lease가 만료되면 새 Worker가 작업을 회수합니다.
4. 터미널 3에서 기존 `run_id`로 조회합니다. 성공 기준은 같은 Job의 두 번째 시도에서 STEP 3만 실행되고 최종 상태가 `COMPLETED`가 되는 것입니다.

```text
[RECOVERY] 1 expired jobs processed
[ATTEMPT] 2
[RESUME] Current step: 2
[RESUME] Used tokens: 200
===== STEP 3 =====
[TOKENS] 300/2000
[JOB COMPLETED]
```

### 검증 기록

```bash
uv run python -m pytest -v
```

기존 Agent, Control Plane, Gateway, 스키마 테스트 40개가 통과했습니다. 아래는 별도로 진행한 로컬 실험입니다.

| 실험 | 관찰 결과 |
| --- | --- |
| Worker 3개에 요청 10건 동시 제출 | 서로 다른 Job을 4건, 3건, 3건씩 처리했습니다. |
| `WORKER_DELAY=45`로 실행 지연 | 30초 Lease를 네 차례 갱신하고 첫 시도에서 완료했습니다. |
| [이전 시도 번호로 저장](experiments/fencing_lab.py) | 소유권 검증이 잘못된 토큰을 거부했습니다. |
| STEP 2 저장 직후 프로세스 종료 | 다른 Worker가 로그와 매뉴얼을 재조회하지 않고 STEP 3부터 실행했습니다. |

## Stage 4에서 해결할 문제

외부 티켓 API가 티켓을 생성한 직후, 결과를 DB에 저장하기 전에 Worker가 종료될 수 있습니다. 새 Worker는 마지막 체크포인트만 볼 수 있어 같은 티켓을 다시 생성할 위험이 있습니다.

다음 단계에서는 승인 결정을 저장하고 **동일한 티켓 생성 요청에 재시도마다 같은 멱등성 키**를 전달할 계획입니다. 티켓을 만드는 쪽에서도 해당 키로 중복을 판별해야 합니다. 현재 Fencing은 이전 Worker의 DB 저장을 차단하며 외부 티켓의 중복 생성까지 막아주지는 않습니다.
