from uuid import UUID

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app.run_repository import create_run, get_run


app = FastAPI()


class RunRequest(BaseModel):
    service: str


# 서버 상태 확인
@app.get("/health")
def health():

    return {
        "status": "ok",
    }


# Run 생성
@app.post("/runs", status_code=202)
def create_run_api(request: RunRequest):

    created_run = create_run(request.service)

    return {
        "run_id": created_run["id"],
        "service": created_run["service"],
        "status": created_run["status"],
    }


# Run 조회
@app.get("/runs/{run_id}")
def get_run_api(run_id: UUID):

    found_run = get_run(run_id)

    if found_run is None:
        raise HTTPException(
            status_code=404,
            detail="Run not found",
        )

    return found_run