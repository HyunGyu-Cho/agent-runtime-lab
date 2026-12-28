from uuid import UUID

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.storage.run_repository import (
    create_run,
    get_run,
)

from app.storage.approval_repository import (
    get_approval,
    approve_approval,
    reject_approval,
    ApprovalConflictError,
)


app = FastAPI()


# Agent 실행 요청 DTO
class RunRequest(BaseModel):

    service: str


# 승인 요청 DTO
class ApproveRequest(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
    )

    decided_by: str = Field(min_length=1)


# 거절 요청 DTO
class RejectRequest(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
    )

    decided_by: str = Field(min_length=1)

    rejection_reason: str = Field(min_length=1)


# 1. 서버 상태 확인
@app.get("/health")
def health():

    return {
        "status": "ok",
    }


# 2. Agent 실행 요청
@app.post("/runs", status_code=202)
def create_run_api(request: RunRequest):

    created_run = create_run(request.service)

    return {
        "run_id": created_run["id"],
        "service": created_run["service"],
        "status": created_run["status"],
    }


# 3. Run 조회
@app.get("/runs/{run_id}")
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
def approve_api(
    approval_id: UUID,
    request: ApproveRequest,
):

    try:

        approval = approve_approval(
            approval_id=approval_id,
            decided_by=request.decided_by,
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


# 6. 사용자 거절
@app.post("/approvals/{approval_id}/reject")
def reject_api(
    approval_id: UUID,
    request: RejectRequest,
):

    try:

        approval = reject_approval(
            approval_id=approval_id,
            decided_by=request.decided_by,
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