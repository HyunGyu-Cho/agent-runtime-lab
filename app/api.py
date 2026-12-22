from fastapi import FastAPI
from pydantic import BaseModel

from app.agent import run


app = FastAPI()


class RunRequest(BaseModel):
    service: str


@app.get("/health")
def health():
    return {
        "status": "ok",
    }


@app.post("/runs")
def create_run(request: RunRequest):

    result = run(request.service)

    return {
        "service": request.service,
        "result": result,
    }