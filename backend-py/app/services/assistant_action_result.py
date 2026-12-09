"""Keep informational repair outcomes separate from actual action failures."""


def clear_nonfailure_error(action: dict) -> bool:
    if action.get("state") in {"completed", "needs_review"} and "error" in action:
        action.pop("error", None)
        return True
    return False
