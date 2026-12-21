class FakeLLM:

    def decide(self, context: dict) -> dict:

        service = context["service"]
        logs = context["logs"]
        manual = context["manual"]

        # 1. 아직 로그를 조회하지 않은 경우
        if logs is None:
            return {
                "type": "tool_call",
                "name": "search_logs",
                "arguments": {
                    "service": service
                }
            }

        # 2. 로그를 조회했지만 결과가 없는 경우
        if not logs:
            return {
                "type": "finish",
                "answer": "No logs found"
            }

        # 3. 로그를 조회했지만 매뉴얼을 조회하지 않은 경우
        if manual is None:
            log_text = "\n".join(logs)

            if "Database connection timeout" in log_text:
                topic = "database_timeout"

            elif "External API timeout" in log_text:
                topic = "external_api_timeout"

            else:
                return {
                    "type": "finish",
                    "answer": "Unknown error type"
                }

            return {
                "type": "tool_call",
                "name": "get_runbook",
                "arguments": {
                    "topic": topic
                }
            }

        # 4. 로그와 매뉴얼을 모두 확보한 경우
        log_text = "\n".join(logs)

        return {
            "type": "finish",
            "answer": (
                f"[Incident Report]\n\n"
                f"Service: {service}\n\n"
                f"Logs:\n{log_text}\n\n"
                f"Runbook:\n{manual}"
            )
        }

class RepeatingFakeLLM:

    def decide(self, context: dict) -> dict:

        # 실험용 안전장치
        if len(context["history"]) >= 6:
            raise RuntimeError("Experiment stopped after 6 tool calls")

        return {
            "type": "tool_call",
            "name": "search_logs",
            "arguments": {
                "service": context["service"]
            }
        }

