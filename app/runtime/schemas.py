from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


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


# list_failed_runs 입력값
class ListFailedRunsArgs(StrictModel):

    pass


def check_unique(values: list) -> list:

    if len(set(values)) != len(values):
        raise ValueError("Duplicate values")

    return values


# 소문자 표준 형식만 받아 같은 작업이 다른 글자로 두 번 들어오지 않게 한다.
def check_run_id(value: str) -> str:

    if str(UUID(value)) != value:
        raise ValueError("Invalid run id")

    return value


# requeue_runs 입력값. 승인자는 이 ID를 보고 승인한다.
class RequeueRunsArgs(StrictModel):

    run_ids: Annotated[
        list[Annotated[str, AfterValidator(check_run_id)]],
        Field(min_length=1, max_length=10), AfterValidator(check_unique),
    ]


# LLM이 고르는 값. 긴 ID를 옮겨 적다 틀려서 목록의 번호만 받는다.
class RequeueRunsChoice(StrictModel):

    numbers: Annotated[
        list[int],
        Field(
            min_length=1, max_length=10,
            description="The number of each run in the list_failed_runs result",
        ),
        AfterValidator(check_unique),
    ]
