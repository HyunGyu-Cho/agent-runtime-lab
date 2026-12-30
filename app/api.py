import os

from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field

from app.auth import ApiKey, allow, authorize, load_keys, public

from app.storage.database import close_pool, open_pool

from app.storage.run_repository import (
    create_run,
    get_run,
    IdempotencyKeyReusedError,
)

from app.storage.approval_repository import (
    get_approval,
    approve_approval,
    reject_approval,
    ApprovalConflictError,
    SelfApprovalError,
)


# 4개로도 8개, 16개와 접수량이 비슷했다. (docs/tasks/T-005.md)
POOL_SIZE = int(os.getenv("API_DB_POOL_SIZE", "4"))


@asynccontextmanager
async def lifespan(app: FastAPI):

    # 키 파일이 없거나 잘못됐으면 여기서 시작을 멈춘다.
    app.state.api_keys = load_keys()

    open_pool(POOL_SIZE)

    try:
        yield
    finally:
        close_pool()


# 모든 API에 인증을 건다. 역할을 지정하지 않은 API는 아무도 쓸 수 없다.
app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize)])


# 연결을 빌리지 못하면 아무것도 저장되지 않았으므로 다시 요청해도 안전하다.
# 실행 도중 끊긴 오류는 저장 여부를 알 수 없어 여기서 처리하지 않는다.
@app.exception_handler(PoolTimeout)
def pool_timeout_handler(request: Request, error: PoolTimeout):

    return JSONResponse(
        status_code=503,
        content={"detail": "Database busy"},
        headers={"Retry-After": "1"},
    )


# Agent 실행 요청 DTO
class RunRequest(BaseModel):

    service: str


# 승인 요청 DTO. 승인자는 키에서 가져오므로 본문으로 받지 않는다.
class ApproveRequest(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
    )


# 거절 요청 DTO
class RejectRequest(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
    )

    rejection_reason: str = Field(min_length=1)


# 1. 서버 상태 확인
@app.get("/health")
@public
def health():

    return {
        "status": "ok",
    }


# 2. Agent 실행 요청
@app.post("/runs", status_code=202)
@allow("requester")
def create_run_api(
    request: RunRequest,
    api_key: ApiKey = Depends(authorize),
    idempotency_key: Annotated[
        str | None, Header(min_length=1, max_length=255)
    ] = None,
):

    try:

        created_run = create_run(
            service=request.service,
            requested_by=api_key.name,
            idempotency_key=idempotency_key,
        )

    except IdempotencyKeyReusedError as error:

        raise HTTPException(
            status_code=422,
            detail=str(error),
        ) from error

    return {
        "run_id": created_run["id"],
        "service": created_run["service"],
        "status": created_run["status"],
    }


# 3. Run 조회
@app.get("/runs/{run_id}")
@allow("requester", "approver")
def get_run_api(run_id: UUID):

    found_run = get_run(run_id)

    if found_run is None:

        raise HTTPException(
            status_code=404,
            detail="Run not found",
        )

    return found_run


# 4. 승인 요청 조회
@app.get("/approvals/{approval_id}")
@allow("approver")
def get_approval_api(approval_id: UUID):

    approval = get_approval(approval_id)

    if approval is None:

        raise HTTPException(
            status_code=404,
            detail="Approval not found",
        )

    return approval


# 5. 사용자 승인
@app.post("/approvals/{approval_id}/approve")
@allow("approver")
def approve_api(
    approval_id: UUID,
    request: ApproveRequest,
    api_key: ApiKey = Depends(authorize),
):

    try:

        approval = approve_approval(
            approval_id=approval_id,
            decided_by=api_key.name,
        )

        return approval

    except SelfApprovalError as error:

        raise HTTPException(
            status_code=403,
            detail=str(error),
        ) from error

    except LookupError as error:

        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except ApprovalConflictError as error:

        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error


# 6. 사용자 거절
@app.post("/approvals/{approval_id}/reject")
@allow("approver")
def reject_api(
    approval_id: UUID,
    request: RejectRequest,
    api_key: ApiKey = Depends(authorize),
):

    try:

        approval = reject_approval(
            approval_id=approval_id,
            decided_by=api_key.name,
            rejection_reason=request.rejection_reason,
        )

        return approval

    except LookupError as error:

        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except ApprovalConflictError as error:

        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error