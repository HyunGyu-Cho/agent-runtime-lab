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
        "external_api_timeout",
        "db_connection_cut",
        "db_outage",
        "tool_hang",
        "worker_crash",
        "no_incident",
    ] = Field(description=(
        "For the agent-runtime service choose one of: "
        "db_connection_cut = existing DB connections were terminated "
        "(AdminShutdown, terminating connection), "
        "but new connections were accepted; "
        "db_outage = the DB was not accepting new connections; "
        "tool_hang = the log shows timeout errors of a tool "
        "(ToolTimeoutError, TimeoutError); "
        "worker_crash = a worker process died, so its attempts went silent "
        "without any error; "
        "no_incident = every attempt ended normally and there is no error. "
        "For other services choose database_timeout or external_api_timeout."
    ))

class CreateTicketArgs(StrictModel):

    team: Literal["backend", "infra", "security"]

    title: str = Field(min_length=1, max_length=200)

    priority: Literal["LOW", "MEDIUM", "HIGH"]