"""app의 에이전트와 같은 일을 하는 LangGraph 버전. LLM, 도구, 한도는 app의 것을 쓴다.

불러와도 접속 DB를 바꾸지 않는다. 실험은 langgraph_lab.py가 한다.
"""

import operator

from dataclasses import dataclass
from typing import Annotated, TypedDict

import langsmith

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from app.runtime.control_plane import ControlPlane
from app.runtime.gateway import ApprovalRequired, execute_tool
from app.runtime.llm import FakeLLM, create_chat_llm
from app.runtime.registry import get_tool
from app.runtime.schemas import Finish, ToolCall


# 함께 설치되는 langsmith가 실행 기록을 외부로 보내지 못하게 한다.
# 환경변수로 켜져 있어도 이 설정이 우선한다.
langsmith.configure(enabled=False)


# LLM에 그대로 넘길 수 있도록 app의 context와 같은 이름을 쓴다.
class State(TypedDict, total=False):

    service: str
    logs: list[str] | None
    manual: str | None
    history: Annotated[list[dict], operator.add]
    ticket: dict | None
    propose_ticket: bool

    step: int
    used_tokens: int
    action: dict | None
    approval: dict | None


# invoke 한 번 동안만 쓰는 값. 저장되지 않는다.
@dataclass
class Session:

    llm: object
    control: ControlPlane


# app/runtime/agent.py의 권한과 같다.
def permissions(state: State) -> dict:

    agent_scopes = ["logs:read", "runbook:read"]

    if state["propose_ticket"] and state["service"] in ("payment", "agent-runtime"):
        agent_scopes.append("ticket:create")

    return {
        "user_id": "user-001",
        "agent_id": "incident-agent",
        "user_scopes": ["logs:read", "runbook:read", "ticket:create"],
        "agent_scopes": agent_scopes,
        "allowed_services": ["payment", "order", "agent-runtime"],
        "requested_service": state["service"],
        "worker_mode": True,
    }


# ===== 노드 =====

def decide(state: State, config: RunnableConfig, runtime: Runtime[Session]) -> dict:

    llm, control = runtime.context.llm, runtime.context.control

    control.step = state["step"]

    control.used_tokens = state["used_tokens"]

    llm.start(
        run_id=config["configurable"]["thread_id"],
        scopes=permissions(state)["agent_scopes"],
        deadline=control.deadline,
    )

    control.before_llm_call(token_budget=llm.estimate_tokens(state))

    raw_action = llm.decide(state)

    control.record_tokens(llm.used_tokens)

    control.check_deadline()

    schema = {"tool_call": ToolCall, "finish": Finish}[raw_action["type"]]

    action = schema.model_validate(raw_action).model_dump()

    update = {
        "action": action,
        "step": control.step,
        "used_tokens": control.used_tokens,
    }

    if action["type"] == "finish":

        update["history"] = [{
            "step": control.step, "type": "finish", "answer": action["answer"],
        }]

    return update


# 재개하면 처음부터 다시 실행되므로 interrupt 앞에 부작용을 두지 않는다.
def approve(state: State, config: RunnableConfig, runtime: Runtime[Session]) -> dict:

    # 승인 없이 부르면 Gateway가 권한과 입력을 검사한 뒤 여기서 멈춘다.
    try:

        execute_tool(
            state["action"], permissions(state), runtime.context.control.deadline,
        )

    except ApprovalRequired as pending:

        action = pending.action

    else:

        raise RuntimeError("Tool ran without approval")

    status = interrupt({"tool": action["name"], "arguments": action["arguments"]})

    thread_id = config["configurable"]["thread_id"]

    return {"approval": {
        "status": status,
        "tool_name": action["name"],
        "arguments": action["arguments"],
        # 다시 실행해도 같은 키가 나와야 티켓이 하나만 생긴다.
        "idempotency_key": f"{thread_id}:{state['step']}:{action['name']}",
    }}


def tool(state: State, runtime: Runtime[Session]) -> dict:

    action = state["action"]

    control = runtime.context.control

    result = execute_tool(
        action, permissions(state), control.deadline, approval=state["approval"],
    )

    control.check_deadline()

    target = {
        "search_logs": "logs", "get_runbook": "manual", "create_ticket": "ticket",
    }[action["name"]]

    return {
        target: result,
        # 승인은 해당 단계에서 한 번만 사용
        "approval": None,
        "history": [{
            "step": state["step"],
            "type": "tool_call",
            "tool": action["name"],
            "arguments": action["arguments"],
            "result": result,
        }],
    }


def after_decide(state: State) -> str:

    action = state["action"]

    if action["type"] == "finish":
        return END

    registered = get_tool(action["name"])

    needs_approval = (
        registered["tool_type"] == "WRITE" or registered["requires_approval"]
    )

    return "approve" if needs_approval else "tool"


def after_approve(state: State) -> str:

    return "tool" if state["approval"]["status"] == "APPROVED" else END


def build_graph(checkpointer=None):

    graph = StateGraph(State, context_schema=Session)

    graph.add_node("decide", decide)
    graph.add_node("approve", approve)
    graph.add_node("tool", tool)

    graph.add_edge(START, "decide")
    graph.add_conditional_edges("decide", after_decide, ["approve", "tool", END])
    graph.add_conditional_edges("approve", after_approve, ["tool", END])
    graph.add_edge("tool", "decide")

    return graph.compile(checkpointer=checkpointer)


# ===== 실행 =====

def invoke(graph, thread_id: str, value, durability: str = "sync") -> dict:

    llm = create_chat_llm() or FakeLLM()

    return graph.invoke(
        value,
        {"configurable": {"thread_id": thread_id}},
        context=Session(llm, ControlPlane(llm.max_tokens, llm.timeout_seconds)),
        # sync만 다음 노드를 실행하기 전에 저장을 마친다.
        durability=durability if graph.checkpointer else None,
    )


def start(
    graph, thread_id: str, service: str, propose_ticket: bool = False, **options
) -> dict:

    return invoke(graph, thread_id, {
        "service": service, "logs": None, "manual": None, "history": [],
        "ticket": None, "propose_ticket": propose_ticket,
        "step": 0, "used_tokens": 0, "action": None, "approval": None,
    }, **options)


# 멈춘 곳부터 이어간다.
def resume(graph, thread_id: str, **options) -> dict:

    return invoke(graph, thread_id, None, **options)


# 승인 대기에 답한다. status는 APPROVED 또는 REJECTED
def answer(graph, thread_id: str, status: str, **options) -> dict:

    return invoke(graph, thread_id, Command(resume=status), **options)
