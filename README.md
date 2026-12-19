# Agent Runtime Lab

LLM 기반 AI Agent의 실행 통제, 장애 복구, 데이터 정합성을
직접 구현하고 검증하는 백엔드 학습 프로젝트입니다.

> LLM은 확률적으로 제안하고, 백엔드는 결정론적으로 통제한다.

## Objectives

- Agent Harness를 통한 LLM 행동 통제
- Durable Execution을 통한 작업 상태 유지 및 장애 복구
- Human-in-the-loop 기반 승인 절차 구현
- Idempotency 및 동시성 제어를 통한 실행 정합성 확보

## Scenario

사용자가 결제 장애 분석을 요청하면 Agent가 로그와
장애 대응 매뉴얼을 조회하고, 원인 가설과 티켓 초안을 생성합니다.

쓰기 작업은 사용자의 명시적인 승인 이후에만
실행하도록 설계합니다.

## Tech Stack

- Python 3.12
- uv
- FastAPI (예정)
- Pydantic (예정)
- PostgreSQL (예정)
- Docker Compose (예정)
- pytest (예정)

## Roadmap

- [x] Stage 0. Python 개발 환경 구성
- [ ] Stage 1. Agent Loop 및 FakeLLM
- [ ] Stage 2. Agent Harness 및 Tool Gateway
- [ ] Stage 3. Durable Execution 및 Worker
- [ ] Stage 4. Human Approval 및 Execution Reliability
- [ ] Stage 5. 장애 재현 및 Evaluation
- [ ] Stage 6. 실제 LLM 및 LangGraph 비교

## Getting Started

```bash
git clone https://github.com/HyunGyu-Cho/agent-runtime-lab.git
cd agent-runtime-lab
uv sync --locked
```