# 전체 로드맵

**목표:** 실제로 재현한 장애를 AI가 분석하고, 사람의 승인을 받아 복구하는 백엔드를 만든다.

이 문서는 방향과 순서를 정한다. 작업별 계획과 검증 결과는 `docs/tasks/`에, 구현 설명은 [README](../README.md)에 둔다.

- 기준일: 2026-12-30, [T-017](tasks/T-017.md) 반영
- 상태는 코드를 읽고 판단했다. 직접 실행해 확인한 결과는 각 작업 기록에 남긴다.

## 마인드맵

`●` 구현됨 · `◐` 일부만 있음 · `○` 없음

```text
대규모 서비스를 안정적으로 운영하기
│
├─ A. 데이터가 틀리지 않는가?
│  ├─ 동시성·정합성 ●
│  └─ 데이터베이스 ◐
│
├─ B. 몰려도 버티는가?
│  ├─ 처리 용량 ◐
│  ├─ 서버 자원 ●
│  └─ 네트워크 ◐
│
├─ C. 고장 나도 살아나는가?
│  ├─ 장애 대응 ◐
│  └─ 관측성 ◐
│
└─ D. 안전하고 지속 가능한가?
   ├─ 보안 ◐
   ├─ 배포 ○
   └─ 비용 ○
```

### A. 데이터가 틀리지 않는가?

| 영역 | 항목 | 상태 | 근거 또는 빈틈 |
| --- | --- | --- | --- |
| 동시성·정합성 | 작업 중복 획득 방지 | ● | [`claim_job`](../app/storage/job_repository.py)의 `FOR UPDATE SKIP LOCKED` |
| | 이전 Worker의 단계 저장 차단 | ● | [`save_step`](../app/storage/step_repository.py)의 소유권 검사 |
| | 티켓 중복 생성 방지 | ● | 승인 기록의 멱등성 키를 [`ticket_repository.py`](../app/storage/ticket_repository.py)에 전달 |
| | 요청 중복 접수 방지 | ● | `Idempotency-Key` 헤더와 [`010_add_run_idempotency_key.sql`](../sql/010_add_run_idempotency_key.sql). 헤더가 없으면 매번 새 Run. [`test_idempotency.py`](../tests/test_idempotency.py)로 검증 ([T-017](tasks/T-017.md)) |
| 데이터베이스 | 트랜잭션과 제약 조건 | ● | [`create_run`](../app/storage/run_repository.py), [`sql/`](../sql) |
| | 작업 큐 인덱스 | ● | [`003_create_jobs.sql`](../sql/003_create_jobs.sql) |
| | 실행 계획 분석, 백업, 복제 | ○ | |

### B. 몰려도 버티는가?

| 영역 | 항목 | 상태 | 근거 또는 빈틈 |
| --- | --- | --- | --- |
| 처리 용량 | 부하 테스트, 한계 처리량 | ◐ | [`load_lab.py`](../experiments/load_lab.py)로 로컬 한계를 측정함. 실제 LLM 부하와 장시간 부하는 없음 |
| 서버 자원 | 도구 실행 격리 | ● | 로그와 매뉴얼 조회 도구는 [`tool_process.py`](../app/runtime/tool_process.py)의 별도 프로세스에서 실행하고, 시간이 지나면 강제로 끝냄. DB를 쓰는 도구는 Worker 안에서 실행하고 쿼리 시간을 제한함. [`test_tool_process.py`](../tests/test_tool_process.py)로 검증 |
| | DB 연결 풀 | ● | [`database.py`](../app/storage/database.py). Worker 1개, API 4개. 끊김과 고갈은 [`test_pool.py`](../tests/test_pool.py)로 검증 ([T-005](tasks/T-005.md)) |
| 네트워크 | DB 연결과 도구 실행 시간 제한 | ● | [`database.py`](../app/storage/database.py), [`gateway.py`](../app/runtime/gateway.py) |
| | 로드밸런서, 다중 API 서버 | ○ | |

### C. 고장 나도 살아나는가?

| 영역 | 항목 | 상태 | 근거 또는 빈틈 |
| --- | --- | --- | --- |
| 장애 대응 | Worker 종료 후 이어서 실행 | ● | [`recover_expired_jobs`](../app/storage/job_repository.py)와 [`agent.py`](../app/runtime/agent.py)의 체크포인트 복원 |
| | 승인 후 이어서 실행 | ● | [`agent.py`](../app/runtime/agent.py)가 [`approval_repository.py`](../app/storage/approval_repository.py)에 저장된 행동을 실행. [`test_approval_flow.py`](../tests/test_approval_flow.py)로 검증 |
| | 승인받은 작업 재실행 | ◐ | [`recovery_repository.py`](../app/storage/recovery_repository.py). 도구 멈춤으로 실패한 작업만 되살림. [`test_recovery.py`](../tests/test_recovery.py)로 검증 ([T-014](tasks/T-014.md)) |
| | 섞인 장애에서 복구 평가 | ◐ | [`load_lab.py`](../experiments/load_lab.py)의 `chaos`와 [`recovery_check.py`](../experiments/recovery_check.py). 답변 전에 세 번 방해받은 Run은 `FAILED` ([T-010](tasks/T-010.md)) |
| | 일시적 오류 재시도, backoff | ◐ | DB 오류, LLM 연결 오류, 조회 도구 시간 초과를 [`retry_job`](../app/storage/job_repository.py)으로 재시도함. [`test_retry.py`](../tests/test_retry.py)로 검증. 도구가 직접 낸 오류는 바로 `FAILED` |
| | circuit breaker | ○ | |
| 관측성 | 단계별 실행 이력 | ● | [`run_steps`](../sql/002_create_run_steps.sql) |
| | 구조화 로그, 메트릭 | ◐ | [`events.py`](../app/events.py), [`metrics.py`](../app/metrics.py). Worker, DB 연결, 대기 Job 수를 측정함. API 응답 시간은 부하 실험에서만 잼 |
| | 알림 | ○ | |

### D. 안전하고 지속 가능한가?

| 영역 | 항목 | 상태 | 근거 또는 빈틈 |
| --- | --- | --- | --- |
| 보안 | 도구별 권한 검사 | ● | [`gateway.py`](../app/runtime/gateway.py) |
| | API 인증 | ◐ | [`auth.py`](../app/auth.py). 고정 API 키와 두 가지 역할. 승인자 이름은 키에서 가져오고, 자기 요청은 승인하지 못함([T-016](tasks/T-016.md)). [`test_auth.py`](../tests/test_auth.py)로 검증. HTTPS, 요청 횟수 제한, 키 만료는 없음 ([T-015](tasks/T-015.md)) |
| 배포 | CI/CD, graceful shutdown, 롤백 | ○ | |
| 비용 | 자원 사용량에 따른 비용 판단 | ○ | 측정값이 생긴 뒤 다룸 |

## 단계별 계획

앞 단계의 결과를 다음 단계의 입력으로 쓴다.

### 완료

| Stage | 주제 | 구현 범위 |
| --- | --- | --- |
| 0 | Python 개발 환경 | Python 3.12, uv, 가상환경, 의존성 잠금, Git 저장소 구성 |
| 1 | Agent Loop 및 FakeLLM | Context를 읽고 `tool_call` 또는 `finish`를 선택하는 반복 실행 구조 구현 |
| 2 | Agent Harness 및 Tool Gateway | 응답 스키마, 실행 예산, 도구별 권한, CLI 승인, 시간과 결과 크기 제한 검증 |
| 3 | Durable Execution 및 Worker | 비동기 요청 접수, PostgreSQL 작업 큐, 다중 Worker, 소유권 검증, 장애 복구 및 실행 재개 |
| 4 | Human Approval 및 Execution Reliability | 승인 요청과 결정 저장, 승인 후 실행 재개, 멱등성 키로 티켓 중복 생성 방지 ([T-002](tasks/T-002.md)) |
| 5-1 | 측정 | Worker 이벤트를 JSON 로그로 기록하고 대기·처리 시간, 실패율, DB 연결 수 집계 ([T-003](tasks/T-003.md)) |
| 5-2 | 부하 | 요청과 Worker 수를 늘려 실험. DB에 매번 새로 연결하는 CPU 비용이 가장 먼저 막힘 ([T-004](tasks/T-004.md)) |
| 5-3 | DB 커넥션 풀 | 같은 조건에서 처리량 약 2.9배. 연결 끊김과 풀 고갈 동작 검증 ([T-005](tasks/T-005.md)) |
| 5-3 | 빈 큐에서 쉬는 시간 | 0.05초에서 1초까지 점점 늘려 쉼. 초당 14건에서 대기 시간 0.43초 → 0.02초 ([T-009](tasks/T-009.md)) |
| 5-3 | 일시적 DB 오류 재시도 | 연결을 반복해서 끊어도 실패한 Job 5~12건 → 0건 ([T-006](tasks/T-006.md)) |
| 5-3 | 도구 고갈 | 멈춘 조회 도구를 강제로 끝내고 교체. 함께 실패한 정상 Job 300건 중 약 163건 → 0건 ([T-007](tasks/T-007.md)) |
| 5-3 | 장애 재현 및 Evaluation | 네 장애를 섞어 반복 실행. 완료율 86.2% → 99.7%, 중복 티켓 0건 ([T-008](tasks/T-008.md)) |
| 5-3 | 답변과 완료 상태를 함께 저장 | 답변은 있는데 끝나지 않은 상태 31건 → 0건, 그 때문에 `FAILED`가 된 Run 2건 → 0건 ([T-010](tasks/T-010.md)) |

### 완료 · Stage 6

| 작업 | 할 일 | 상태 |
| --- | --- | --- |
| T-011 | 모의 데이터는 그대로 두고 FakeLLM 자리에 실제 LLM 연결 | 완료. 로컬 Qwen 사용 ([기록](tasks/T-011.md)) |
| T-012 | Stage 5 로그로 실제 장애 원인을 분석하고 정답과 비교해 채점 | 완료. 새 로그 20건 중 20건 정답. 단순 규칙도 20건 ([기록](tasks/T-012.md)) |
| T-013 | 같은 모델·도구·시나리오로 LangGraph와 비교 | 완료. 정답률은 같음. LangGraph는 코드를 줄이지만 죽은 작업 회수와 늦은 저장 차단은 없음 ([기록](tasks/T-013.md)) |

모델을 먼저 바꾸고 데이터를 나중에 바꾼다. 둘을 함께 바꾸면 실패 원인을 구분하기 어렵다.

### 완료 · Stage 7

승인받은 조치가 티켓 생성에서 끝나지 않고 실제 복구로 이어지게 한다.

| 작업 | 할 일 | 상태 |
| --- | --- | --- |
| T-014 | 도구가 멈춰 실패한 작업을 AI가 제안하고 사람이 승인하면 다시 실행 | 완료. 실제로 멈춘 도구로 만든 실패를 5번 중 5번 모두 복구 ([기록](tasks/T-014.md)) |
| T-015 | API 키로 요청자와 승인자를 구분하고 승인자 이름을 키에서 가져오기 | 완료 ([기록](tasks/T-015.md)) |
| T-016 | 자기가 요청한 작업은 승인하지 못하게 하기 | 완료 ([기록](tasks/T-016.md)) |
| T-017 | `Idempotency-Key`로 같은 요청의 중복 접수 막기 | 완료 ([기록](tasks/T-017.md)) |

승인하면 실패한 작업이 실제로 다시 실행되므로, 미뤄 둔 API 인증을 Stage 7로 옮겼다. 누가 승인했는지 믿을 수 있어야 한다.

## 지금 하지 않을 것

| 항목 | 다시 검토할 조건 |
| --- | --- |
| DB 복제 | 읽기 부하가 병목으로 측정되거나 DB 장애 전환이 목표가 될 때 |
| 로드밸런서, 다중 API 서버 | API 서버가 병목으로 측정될 때 |
| HTTPS, 요청 횟수 제한, 키 만료 | 로컬 밖에 공개하기 전에 반드시 진행 |
| CI/CD, 무중단 배포 | 배포할 환경이 정해질 때 |
| 비용 최적화 | 부하 측정값과 배포 환경이 모두 있을 때 |

## 갱신 규칙

- 작업이 끝나면 해당 항목의 상태와 근거, 기준일을 갱신한다.
- Stage가 끝나면 `예정`에서 `완료` 표로 옮긴다.
- 근거 파일이 없으면 `●`나 `◐`로 표시하지 않는다.
- 순서를 바꾸면 이유를 한 줄 남긴다.
- 로드맵에 적혀 있어도 구현 승인을 뜻하지 않는다. 작업마다 계획을 승인받는다.
