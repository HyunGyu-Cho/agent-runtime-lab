import json


def request_approval(name: str, arguments: dict) -> bool:

    print("\n===== APPROVAL REQUIRED =====")

    print(f"Tool: {name}")

    print(json.dumps(
        arguments,
        indent=4,
        ensure_ascii=False
    ))

    decision = input("\nApprove? (y/n): ")

    return decision.strip().lower() == "y"