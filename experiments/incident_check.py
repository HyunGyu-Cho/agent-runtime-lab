"""실제 로그 분석 결과를 정답과 비교해 채점한다. DB에 접속하지 않는다."""

import re

from collections import Counter


TOPICS = (
    "db_connection_cut", "db_outage", "tool_hang", "worker_crash", "no_incident",
)

# 요약에 있으면 로그를 읽지 않고도 정답을 알 수 있는 이름
LEAKS = (
    "agent_runtime_load", "search_logs_", "get_runbook_", "create_ticket_",
    "_hang", "_chaos", "chaos", "[crash]", "load_lab", "incident_lab",
    "experiments", "-kill", "-hang", "-outage", "-crash", *TOPICS,
)


def find_leaks(summary: list[str]) -> list[str]:

    text = "\n".join(summary).lower()

    return [name for name in LEAKS if name in text]


# 저장된 실행 이력에서 도구를 부른 결과만 꺼낸다.
def tool_calls(history: list[dict], name: str) -> list[dict]:

    return [item for item in history if item.get("tool") == name]


# 여러 번 골랐으면 보고서에 쓰인 마지막 선택을 답으로 본다.
def chosen_topic(history: list[dict]) -> str | None:

    calls = tool_calls(history, "get_runbook")

    return calls[-1]["arguments"]["topic"] if calls else None


def seen_summary(history: list[dict]) -> list[str]:

    return [
        line for call in tool_calls(history, "search_logs")
        for line in call["result"]
    ]


def normalize(text: str) -> str:

    return re.sub(r"\s+", " ", re.sub(r"[`*]", "", text)).strip().lower()


# 요약의 한 줄이 끝의 건수까지 그대로 보고서에 있어야 한다.
def cited_lines(report: str | None, summary: list[str]) -> list[str]:

    text = normalize(report or "")

    return [line for line in summary if normalize(line) in text]


# LLM 없이 문자열만 찾는 비교 기준. 앞에 있는 규칙이 우선한다.
def rule_topic(summary: list[str]) -> str:

    text = "\n".join(summary).lower()

    if "not currently accepting" in text or "couldn't get a connection" in text:
        return "db_outage"

    if "terminating connection" in text or "adminshutdown" in text:
        return "db_connection_cut"

    if "timeouterror" in text or "timed out" in text:
        return "tool_hang"

    if "went silent" in text:
        return "worker_crash"

    return "no_incident"


def grade(results: list[dict], answers: dict[str, str]) -> dict:

    # 빠지거나 두 번 실행한 사례가 있으면 점수를 내지 않는다.
    if Counter(r["case"] for r in results) != Counter(answers.keys()):
        raise ValueError("Results do not match the answers")

    rows = []

    for result in results:

        history = result["history"]

        summary = seen_summary(history)

        topic = chosen_topic(history)

        answer = answers[result["case"]]

        completed = result["status"] == "COMPLETED"

        rows.append({
            "case": result["case"],
            "answer": answer,
            "topic": topic,
            "status": result["status"],
            "error": result["error"],
            # 끝까지 실행하지 못한 분석은 맞힌 것으로 세지 않는다.
            "correct": completed and topic == answer,
            "cited": completed and bool(cited_lines(result["report"], summary)),
            "rule_topic": rule_topic(summary),
            "leaks": find_leaks(summary),
        })

    return {
        "cases": len(rows),
        "correct": sum(r["correct"] for r in rows),
        "correct_by_topic": {
            topic: f"{sum(r['correct'] for r in own)}/{len(own)}"
            for topic in TOPICS
            if (own := [r for r in rows if r["answer"] == topic])
        },
        "cited": sum(r["cited"] for r in rows),
        "rule_correct": sum(r["rule_topic"] == r["answer"] for r in rows),
        "leaks": sum(bool(r["leaks"]) for r in rows),
        "rows": rows,
    }
