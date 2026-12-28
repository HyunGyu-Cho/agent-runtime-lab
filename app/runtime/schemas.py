from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


# 공통 검증 설정
class StrictModel(BaseModel):

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        str_strip_whitespace=True
    )


# LLM의 Tool 호출 응답
class ToolCall(StrictModel):

    type: Literal["tool_call"]
    name: str = Field(min_length=1)
    arguments: dict


# LLM의 종료 응답
class Finish(StrictModel):

    type: Literal["finish"]
    answer: str = Field(min_length=1)


# search_logs 입력값
class SearchLogsArgs(StrictModel):

    service: str = Field(min_length=1)


# get_runbook 입력값
class GetRunbookArgs(StrictModel):

    topic: Literal[
        "database_timeout",
        "external_api_timeout"
    ]

class CreateTicketArgs(StrictModel):

    team: Literal["backend", "infra", "security"]

    title: str = Field(min_length=1, max_length=200)

    priority: Literal["LOW", "MEDIUM", "HIGH"]