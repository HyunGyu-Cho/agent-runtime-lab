from app.tools import search_logs, get_runbook


TOOL_REGISTRY = {
    "search_logs": search_logs,
    "get_runbook": get_runbook,
}


def execute_tool(action: dict):

    name = action["name"]
    arguments = action["arguments"]

    tool = TOOL_REGISTRY.get(name)

    if tool is None:
        raise ValueError(f"Unknown tool: {name}")

    return tool(**arguments)