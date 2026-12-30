# Agent Runtime Lab

**장애 분석 보고서를 작성하던 Worker가 종료되면, 다음 Worker는 어디서부터 시작해야 할까?**

결제 서비스의 로그와 대응 매뉴얼을 조회하고 보고서를 만드는 Python 백엔드 실습 프로젝트입니다. 모델이 제안한 행동을 검증하고, 각 단계의 결과를 PostgreSQL에 저장합니다. 매뉴얼 조회까지 저장한 뒤 프로세스가 종료되면 다른 Worker가 보고서 작성부터 이어갑니다.

> LLM은 확률적으로 제안하고, 백엔드는 결정론적으로 통제한다.

## 목표와 현재 상태

**최종 목표:** 실제로 재현한 장애를 AI가 분석하고, 사람의 승인을 받아 안전하게 복구하는 백엔드를 만듭니다.

**현재: Stage 7 완료 (장애 분석, 사람의 승인, 실패한 작업의 재실행까지 연결)**

- **되는 것:** 모의 장애 데이터를 분석해 보고서를 작성합니다. Worker가 종료돼도 다른 Worker가 저장된 단계부터 이어서 실행합니다.
- **승인 후 실행:** 사람이 승인하면 작업을 재개하고, 중간에 Worker가 종료돼도 티켓을 한 번만 생성합니다.
- **승인 후 복구:** 도구가 멈춰 실패한 작업을 AI가 찾아 제안하고, 사람이 승인하면 다시 실행합니다.
- **API 인증:** 키가 있어야 API를 쓸 수 있고, 승인은 요청한 사람이 아닌 승인자만 할 수 있습니다. ([키 발급](#2-api-키-발급))
- **중복 접수 방지:** `Idempotency-Key` 헤더를 붙이면 같은 요청을 다시 보내도 작업이 하나만 생깁니다. ([사용법](#4-요청-접수-및-결과-조회))
- **측정:** 대기 시간, 처리 시간, 실패율, DB 연결 수를 로그에서 집계합니다.
- **부하 실험:** DB 커넥션 풀을 적용해 Worker 8개의 처리량이 초당 약 25건에서 72건으로 늘었습니다.
- **실제 LLM:** 로컬 Ollama의 `qwen2.5:7b`로 모의 장애와 실험에서 모은 실제 Worker 로그를 분석합니다. 설정하지 않으면 규칙 기반 `FakeLLM`을 사용합니다. ([LLM 선택](#llm-선택))
- **아직 아닌 것:** 실험이 아닌 운영 환경의 장애 로그는 다루지 않았습니다. OpenAI는 설정만 있고 실제 호출로 확인하지 않았습니다.

단계별 계획과 완료 기준은 [전체 로드맵](docs/ROADMAP.md)에 있습니다.

[실행 흐름](#실행-흐름) · [로컬 실행](#로컬-실행) · [장애 복구 실험](#장애-복구-실험) · [승인 후 재개 실험](#승인-후-재개-실험) · [승인 후 복구 실험](#승인-후-복구-실험) · [측정](#측정) · [부하 실험](#부하-실험)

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

[LLM](app/runtime/llm.py)은 현재 Context를 읽고 다음 행동을 제안합니다. [Agent](app/runtime/agent.py)는 응답 형식을 검증하고, [Tool Gateway](app/runtime/gateway.py)는 호출 권한과 인자를 검사한 뒤 도구를 실행합니다.

| 단계 | 행동 | `payment` 실행 결과 |
| --- | --- | --- |
| 1 | `search_logs` | DB 연결 시간 초과가 포함된 로그를 `context.logs`에 저장 |
| 2 | `get_runbook` | `database_timeout` 대응 절차를 `context.manual`에 저장 |
| 3 | `finish` | 로그와 대응 절차를 합친 보고서를 반환 |

- [Control Plane](app/runtime/control_plane.py)은 최대 5단계의 실행 제한과 LLM별 토큰·시간 제한을 적용합니다. `FakeLLM`은 2,000토큰·30초이며 단계당 100토큰으로 모의 계산합니다. 실제 LLM은 20,000토큰·300초이며 실제 사용량을 기록합니다.
- [Gateway](app/runtime/gateway.py)는 사용자와 Agent의 권한, 요청 대상 서비스, 도구 실행 시간, 결과 크기를 검사합니다. 쓰기 도구는 CLI에서는 직접, Worker에서는 API로 승인을 받아야 실행됩니다. 기본 장애 분석은 조회 도구만 사용합니다.

### Stage 3 · 어디까지 실행했는지 어떻게 기억하는가

| 테이블 | 보관하는 정보 | 확인할 수 있는 것 |
| --- | --- | --- |
| [runs](sql/001_create_runs.sql) | 상태, Context, 현재 단계, 누적 토큰, 결과와 오류, [요청자](sql/009_add_requested_by.sql), [중복 방지 키](sql/010_add_run_idempotency_key.sql) | 어느 단계부터 이어갈 수 있는가, 누가 요청했는가 |
| [jobs](sql/003_create_jobs.sql) | Worker ID, 시도 횟수, 소유권 만료 시각 | 누가 이 작업을 실행할 수 있는가 |
| [run_steps](sql/002_create_run_steps.sql) | 단계별 행동, 도구 인자와 결과 | 각 단계에서 무엇을 실행했는가 |
| [approvals](sql/005_create_approvals.sql) | 승인받을 도구와 인자, 결정과 승인자, 멱등성 키 | 누가 무엇을 승인했는가 |
| [tickets](sql/004_create_tickets.sql) | 티켓 내용, 멱등성 키 | 티켓을 이미 만들었는가 |
| [recoveries](sql/008_create_recoveries.sql) | 다시 실행한 작업 ID, 멱등성 키 | 승인받은 재실행을 이미 했는가 |

[Run 생성](app/storage/run_repository.py) 시 `runs`와 `jobs`를 하나의 트랜잭션으로 등록합니다. [단계 저장](app/storage/step_repository.py) 시에도 실행 이력 추가와 Run 갱신을 함께 커밋합니다. 같은 Run의 단계 번호는 중복될 수 없습니다.

**STEP 2를 저장한 직후 Worker A가 종료된 경우**

| 순서 | 담당 | 상태 | 시도 | 일어난 일 |
| --- | --- | --- | --- | --- |
| 1 | API | `QUEUED` | 0 | 요청을 접수합니다. |
| 2 | Worker A | `RUNNING` | 1 | Job을 획득하고 STEP 2까지 저장합니다. |
| 3 | Worker A 종료 | `RUNNING` | 1 | Heartbeat가 끊깁니다. Lease가 만료돼도 DB 상태는 그대로입니다. |
| 4 | Recovery | `QUEUED` | 1 | 다른 Worker가 만료를 확인하고 기존 소유권을 해제합니다. |
| 5 | Worker B | `RUNNING` | 2 | 같은 Job을 획득하고 STEP 2와 누적 200토큰을 복원합니다. |
| 6 | Worker B | `COMPLETED` | 2 | STEP 3에서 보고서를 작성하고 누적 300토큰으로 마칩니다. |

[Worker](app/worker.py)와 [Job 저장소](app/storage/job_repository.py)가 적용하는 규칙은 다음과 같습니다.

- **Claim** — `FOR UPDATE SKIP LOCKED`로 다른 Worker가 잠근 행을 건너뜁니다. 획득 시 `attempts`가 증가합니다.
- **Lease와 Heartbeat** — 소유권은 30초간 유효하며 별도 스레드가 10초마다 갱신합니다.
- **Recovery** — Worker가 다음 작업을 찾기 전에 만료된 Job을 검사합니다. 기본 설정에서 Lease가 세 번 만료되면 `FAILED`로 종료합니다. 승인 대기 후 재개는 만료 횟수에 포함하지 않습니다.
- **Retry** — 연결 끊김 같은 일시적 DB 오류가 나거나, LLM에 연결할 수 없거나, 조회 도구가 시간 초과되면 약 1초, 4초 뒤 저장된 단계부터 다시 실행합니다. 횟수는 Lease 만료와 합쳐 세며 세 번째에 `FAILED`로 종료합니다. 도구가 직접 낸 오류는 재시도하지 않습니다.
- **도구 격리** — 로그와 매뉴얼을 조회하는 도구는 별도 프로세스에서 실행합니다. 시간이 지나면 강제로 끝내고 새로 띄워, 멈춘 도구가 다른 Job을 막지 않게 합니다. Worker마다 메모리를 약 32MB 더 씁니다. DB를 쓰는 도구는 Worker 안에서 실행하고 쿼리 시간을 제한합니다.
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
uv run python -m app.storage.database
```

빈 데이터베이스에서만 `sql/`의 파일을 번호 순서대로 한 번 실행합니다. Compose는 PostgreSQL을 시작하고 테이블은 SQL로 생성합니다.

```bash
for file in sql/*.sql; do
  docker compose exec -T postgres psql -U agent -d agent_runtime -v ON_ERROR_STOP=1 < "$file" || break
done
```

이미 쓰던 데이터베이스에는 아직 실행하지 않은 파일만 실행합니다. [`008_create_recoveries.sql`](sql/008_create_recoveries.sql)이 없으면 실패한 작업의 재실행만 동작하지 않습니다. [`009`](sql/009_add_requested_by.sql)와 [`010`](sql/010_add_run_idempotency_key.sql)이 없으면 요청 접수와 승인이 실패합니다.

### 2. API 키 발급

`/health`를 뺀 모든 API에 키가 필요합니다. 이름은 사람을 뜻하고, 한 사람은 역할마다 키를 하나씩 가질 수 있습니다. **자기가 요청한 작업은 승인할 수 없으므로** 요청자와 승인자를 다른 이름으로 만듭니다.

| 역할 | 할 수 있는 일 |
| --- | --- |
| `requester` | 실행 요청, 결과 조회 |
| `approver` | 승인 요청 조회, 승인, 거절, 결과 조회 |

```bash
# 키를 화면이나 명령 인자에 남기지 않고 curl이 읽을 파일에 저장
(
  umask 077
  issue() {
    key=$(uv run python -m app.auth create "$1" "$2") &&
      printf 'Authorization: Bearer %s\n' "$key" > ".env.header.$2"
  }
  issue lee requester
  issue kim approver
)
```

- [`.env.api-keys`](app/auth.py)에는 이름, 역할, SHA-256 해시만 저장합니다. 원문은 발급할 때 한 번만 나오므로 잃어버리면 새로 만듭니다.
- 키를 없애려면 `.env.api-keys`에서 해당 항목을 지웁니다. 추가하거나 없앤 키는 API를 다시 켜야 반영됩니다.
- 키 파일이 없거나 잘못되면 API가 시작하지 않습니다. 다른 파일을 쓰려면 `API_KEYS_FILE`로 지정합니다.
- 두 파일 모두 Git에 올라가지 않습니다. HTTPS가 없으므로 로컬에서만 사용하세요.

### 3. API와 Worker 실행

프로젝트 루트에서 터미널을 나눠 실행합니다.

**터미널 1 · API**

```bash
uv run uvicorn app.api:app --host 127.0.0.1 --port 8000
```

**터미널 2 · Worker**

```bash
uv run python -m app.worker
```

### LLM 선택

`.env`의 `LLM_PROVIDER`로 고릅니다. 값이 잘못되면 Worker가 시작하지 않습니다.

| 값 | 모델 | 준비 |
| --- | --- | --- |
| `fake` (기본) | 규칙 기반 | 없음 |
| `ollama` | `qwen2.5:7b` | Ollama 실행 후 `ollama pull qwen2.5:7b` |
| `openai` | `gpt-6-luna` | `OPENAI_API_KEY` 설정. **실제 호출 미검증, 유료** |

- 모델과 주소는 `OLLAMA_MODEL`, `OLLAMA_BASE_URL`, `OPENAI_MODEL`로 바꿉니다. OpenAI 모델을 바꾸면 [llm.py](app/runtime/llm.py)의 가격도 고칩니다.
- `LLM_COST_LIMIT_USD`(기본 1달러)는 Worker 프로세스 하나의 한도입니다. Worker를 다시 켜면 처음부터 셉니다.
- 테스트와 부하 실험은 이 설정과 관계없이 `FakeLLM`을 사용합니다.

실제 LLM의 성공률은 전용 DB에서 잽니다. 결과는 [T-011](docs/tasks/T-011.md)에 있습니다.

```bash
uv run python -m experiments.load_lab setup
uv run python -m experiments.llm_lab basic
uv run python -m experiments.llm_lab approval
uv run python -m experiments.llm_lab crash
uv run python -m experiments.load_lab drop
```

### 실제 Worker 로그 분석

`service`를 `agent-runtime`으로 요청하면 모의 데이터 대신 실제 Worker 로그를 [요약](app/runtime/incident_log.py)해 LLM에 줍니다. Worker를 켤 때 로그 폴더를 지정합니다. 폴더에는 `worker*.jsonl`(stderr)과 `worker*.out`(stdout)이 있어야 합니다.

```bash
LLM_PROVIDER=ollama INCIDENT_LOG_DIR=<로그 폴더> uv run python -m app.worker
```

원인은 DB 연결 끊김, DB 접속 중단, 도구 멈춤, Worker 강제 종료, 정상 중에서 고릅니다. 일부러 낸 장애로 채점한 결과와 한계는 [T-012](docs/tasks/T-012.md)에 있습니다.

### LangGraph와 비교

같은 LLM 어댑터와 도구를 쓰는 [LangGraph 버전](experiments/langgraph_agent.py)을 만들어 중단 후 재개, 승인, 중복 실행을 비교합니다. LangGraph는 `compare` 그룹에만 있고 앱은 쓰지 않습니다. 결과는 [T-013](docs/tasks/T-013.md)에 있습니다.

```bash
uv run --group compare python -m experiments.load_lab setup
uv run --group compare python -m experiments.langgraph_lab crash
uv run --group compare python -m experiments.langgraph_lab ticket
uv run --group compare python -m experiments.langgraph_lab stall
uv run --group compare python -m experiments.langgraph_lab cost
uv run --group compare python -m experiments.langgraph_lab lines
uv run --group compare python -m experiments.load_lab drop
```

### 4. 요청 접수 및 결과 조회

**터미널 3 · Client** (프로젝트 루트에서 실행)

```bash
curl -sS http://127.0.0.1:8000/health

response=$(curl -fsS http://127.0.0.1:8000/runs \
  -H @.env.header.requester \
  -H 'Content-Type: application/json' \
  -d '{"service":"payment"}')
echo "$response"
run_id=$(echo "$response" | uv run python -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')

curl -sS -H @.env.header.requester "http://127.0.0.1:8000/runs/$run_id" | uv run python -m json.tool
```

[API](app/api.py)의 `POST /runs`는 `202 Accepted`를 반환합니다. 조회 결과가 `QUEUED` 또는 `RUNNING`이면 마지막 `GET` 명령만 다시 실행합니다. `POST`를 반복하면 별도 Run이 생성됩니다.

응답을 받지 못해 다시 보낼 때 작업이 두 번 생기지 않게 하려면 `Idempotency-Key` 헤더를 붙입니다. 같은 요청자가 같은 키로 다시 보내면 기존 Run을 돌려줍니다. 새 작업에는 새 키를 씁니다. 같은 키로 `service`를 바꿔 보내면 422로 거부합니다.

```bash
request_key=$(uuidgen)
# 이 명령은 여러 번 실행해도 Run이 하나만 생깁니다.
curl -sS http://127.0.0.1:8000/runs \
  -H @.env.header.requester \
  -H "Idempotency-Key: $request_key" \
  -H 'Content-Type: application/json' \
  -d '{"service":"payment"}'
```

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

전체 테스트 329개가 통과했습니다. PostgreSQL이 켜져 있으면 임시 DB `agent_runtime_test`를 만들어 승인 흐름, 측정, 커넥션 풀, 재시도, 도구 격리, API 인증, 중복 접수 방지까지 검사하고 삭제합니다. 연결할 수 없으면 해당 테스트는 건너뜁니다. 아래는 별도로 진행한 로컬 실험입니다.

| 실험 | 관찰 결과 |
| --- | --- |
| Worker 3개에 요청 10건 동시 제출 | 서로 다른 Job을 4건, 3건, 3건씩 처리했습니다. |
| `WORKER_DELAY=45`로 실행 지연 | 30초 Lease를 네 차례 갱신하고 첫 시도에서 완료했습니다. |
| [이전 시도 번호로 저장](experiments/fencing_lab.py) | 소유권 검증이 잘못된 토큰을 거부했습니다. |
| STEP 2 저장 직후 프로세스 종료 | 다른 Worker가 로그와 매뉴얼을 재조회하지 않고 STEP 3부터 실행했습니다. |

## 승인 후 재개 실험

`APPROVAL_LAB=1`로 Worker를 실행하면 `payment` 분석 중 티켓 생성을 제안하고 승인을 기다립니다. API는 켜 둡니다.

1. 터미널 2에서 `APPROVAL_LAB=1 uv run python -m app.worker`를 실행합니다.
2. 터미널 3에서 `payment` 요청을 한 건 보냅니다. Run은 `WAITING_APPROVAL`이 되고 Worker 로그에 `[APPROVAL ID]`가 출력됩니다.
3. 출력된 ID로 승인합니다. Worker가 STEP 3부터 이어서 티켓을 만들고 `COMPLETED`로 마칩니다.

```bash
approval_id=출력된_ID
curl -sS "http://127.0.0.1:8000/approvals/$approval_id/approve" \
  -H @.env.header.approver \
  -H 'Content-Type: application/json' \
  -d '{}'
```

거절하려면 `/reject`에 `rejection_reason`을 보냅니다. Run은 `CANCELLED`가 되고 티켓은 생기지 않습니다. 승인자 이름(`decided_by`)은 키의 이름으로 저장하며, 본문에 적어 보내면 422로 거부합니다. 자기가 요청한 작업을 승인하면 403이고, 거절은 할 수 있습니다.

**티켓을 만든 직후 Worker가 종료되면?** 단계가 저장되지 않아 다음 Worker가 티켓 생성을 다시 실행합니다. 이때 승인 기록에 저장된 같은 멱등성 키를 사용하므로 새 티켓 대신 기존 티켓을 돌려받습니다. Fencing은 이전 Worker의 DB 저장을 막고, 멱등성 키는 티켓 중복 생성을 막습니다.

[연동 테스트](tests/test_approval_flow.py)는 이 상황을 Worker 프로세스를 강제 종료해 확인합니다. 티켓은 같은 PostgreSQL에 저장되며 외부 티켓 API는 연결하지 않았습니다.

## 승인 후 복구 실험

도구가 응답하지 않으면 작업은 3번까지 시도한 뒤 `FAILED`로 끝납니다. 도구를 고쳐도 저절로 다시 실행되지는 않습니다. `APPROVAL_LAB=1`로 `agent-runtime`을 분석하면 다음 순서로 되살립니다.

1. LLM이 Worker 로그를 보고 원인을 도구 멈춤(`tool_hang`)으로 고릅니다.
2. 실패한 작업을 최대 10건 조회하고, 다시 실행할 작업을 번호로 고릅니다. 번호는 코드가 실제 ID로 바꿉니다.
3. 사람이 승인 요청의 `arguments`에서 작업 ID를 확인하고 승인합니다. 그 전에는 아무것도 바뀌지 않습니다.
4. 작업을 모두 `QUEUED`로 되돌리고 분석 보고서를 씁니다. 되살릴 수 없는 작업이 하나라도 섞여 있으면 전체를 거부합니다.

원인이 다르면 재실행 도구를 주지 않고 전처럼 티켓을 만듭니다. 되살리기와 [복구 기록](sql/008_create_recoveries.sql)을 한 트랜잭션에 저장하므로, 직후에 Worker가 종료돼 도구가 다시 실행돼도 작업은 한 번만 되살아납니다.

```bash
uv run python -m experiments.load_lab setup
uv run python -m experiments.recovery_lab recover
uv run python -m experiments.recovery_lab crash
uv run python -m experiments.recovery_lab others
uv run python -m experiments.load_lab drop
```

결과와 한계는 [T-014](docs/tasks/T-014.md)에 있습니다.

## 측정

Worker는 측정 이벤트를 stderr에 한 줄 JSON으로 남깁니다. 기존 진행 출력은 stdout에 그대로 나옵니다. API를 켠 상태에서 터미널을 나눠 실행합니다.

```bash
mkdir -p logs

# Worker마다 다른 파일에 기록
uv run python -m app.worker 2> logs/worker-1.jsonl

# DB 연결 수와 대기 중인 Job 수를 0.5초마다 기록. 끝낼 때 Ctrl+C
uv run python -m app.metrics sample 2> logs/db.jsonl

# 요청을 보낸 뒤 집계
uv run python -m app.metrics report logs/worker-1.jsonl logs/db.jsonl
```

`2>`는 실행할 때마다 파일을 새로 씁니다. 이전 기록을 남기려면 파일 이름을 바꾸세요.

| 지표 | 계산 방법 |
| --- | --- |
| 대기 시간 | Job이 `QUEUED`가 된 시각부터 Worker가 가져갈 때까지. 승인을 기다린 시간은 제외합니다. |
| 처리 시간 | Worker가 가져간 뒤 완료·실패·승인 대기로 바뀔 때까지. 재시도는 따로 셉니다. |
| 실패율 | `FAILED` ÷ (`COMPLETED` + `FAILED`). 승인 거절은 제외합니다. |
| DB 연결 수 | 표본 중 최대 동시 연결 수와 수집하는 동안 새로 맺은 연결 수. 수집기 자신은 제외합니다. |
| 대기 중인 Job | 아직 `QUEUED`인 Job의 마지막 값과 최대값. 대기 시간은 Worker가 가져간 Job만 세므로 함께 봅니다. |

- 연결이 표본 사이에 열렸다 닫히면 최대 동시 연결 수에 잡히지 않습니다. 새로 맺은 연결 수와 함께 보세요.
- 수집을 끝낼 때 표본을 한 번 더 남깁니다. Worker를 먼저 끝내고 수집기를 끝내세요.
- Compose의 healthcheck는 `postgres` DB에 접속하므로 신규 연결 수에 섞이지 않습니다. 이전 설정으로 만든 컨테이너는 `docker compose up -d --wait`로 다시 만듭니다.
- 같은 DB에 접속한 `psql` 같은 다른 프로그램의 연결도 포함됩니다.
- 강제 종료된 Worker의 처리 시간은 남지 않습니다. 다른 Worker가 회수할 때 `Lease 만료`로 셉니다.
- 이벤트에는 ID와 예외 종류만 남기고 오류 원문, Context, 도구 인자는 기록하지 않습니다.

## 부하 실험

[load_lab.py](experiments/load_lab.py)는 전용 DB `agent_runtime_load`를 만들어 실험합니다. 다른 DB에 연결되면 Worker를 켜지 않고 멈춥니다. 같은 PostgreSQL 서버를 쓰므로 실험 중에는 개발 DB도 느려질 수 있습니다.

```bash
uv run python -m experiments.load_lab setup

# Worker 수 늘리기, 동시 요청 늘리기
uv run python -m experiments.load_lab workers
uv run python -m experiments.load_lab api

# 초당 28건의 50, 80, 120%로 요청
uv run python -m experiments.load_lab combined --workers 8 --limit 28

# 매번 새로 연결하는 이전 방식과 비교
uv run python -m experiments.load_lab compare --workers 8

# DB 접속을 20초 막았다가 풀기
uv run python -m experiments.load_lab outage --workers 8

# 부하 중에 Worker의 DB 연결을 0.5초마다 끊기
uv run python -m experiments.load_lab kill --workers 8

# 일부 요청의 도구를 멈추게 하기
uv run python -m experiments.load_lab hang --workers 4

# 연결 끊기, Worker 강제 종료, 접속 중단, 도구 멈춤을 섞어 복구 결과 평가
uv run python -m experiments.load_lab chaos --workers 8 --seeds 1 2 3

# 일이 없을 때 DB 조회 수
uv run python -m experiments.load_lab idle --workers 64

uv run python -m experiments.load_lab drop
```

한 번에 하나씩 실행하세요. 동시에 돌리면 서로 CPU를 빼앗아 결과가 달라집니다. 원본 로그는 `logs/load/`에 남습니다.

| Worker 8개 | 초당 완료 (3회 중앙값) |
| --- | --- |
| 요청 1건에 DB를 9번 새로 연결 (이전) | 24.9건 |
| 커넥션 풀 (현재) | 72.1건 |

전체 측정값과 한계는 [T-004](docs/tasks/T-004.md)(적용 전)와 [T-005](docs/tasks/T-005.md)(적용 후)에 있습니다.

네 장애를 섞은 실험에서는 접수한 1,365건 중 1,362건(99.8%)이 완료됐고 중복 티켓은 없었습니다. 실험 조건은 [T-008](docs/tasks/T-008.md), 최근 결과와 남은 실패는 [T-010](docs/tasks/T-010.md)에 있습니다.

### 커넥션 풀 크기

| 환경 변수 | 기본값 |
| --- | --- |
| `WORKER_DB_POOL_SIZE` | Worker마다 1개 |
| `API_DB_POOL_SIZE` | API 프로세스마다 4개 |

`Worker 수 × Worker 풀 + API 풀`이 PostgreSQL의 일반 계정 한도 97개를 넘지 않게 정하세요. API는 5초 안에 연결을 빌리지 못하면 503을 반환합니다. 이때 요청은 저장되지 않았으므로 다시 보내도 됩니다.
