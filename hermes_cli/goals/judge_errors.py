"""What a failed goal-judge call may tell the operator, and how a kanban block labels it."""

from __future__ import annotations

import re


def judge_error_reason(exc: Exception) -> str:
    """Retain bounded machine fields, never arbitrary provider messages or headers,
    so an infrastructure refusal does not become a generic 500."""
    reason = f"judge error: {type(exc).__name__}"
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None
    if type(status) is int:
        reason += f" (HTTP {status}"
        if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", code):
            reason += f", code={code}"
        reason += ")"
    return reason


def judge_transport_block_kind(reason: str) -> str:
    """Do not label permanent credential/request failures as transient."""
    if re.search(r"\(HTTP (?:408|409|429|5\d\d)(?:,|\))", reason):
        return "transient"
    if reason in ("judge error: APIConnectionError", "judge error: APITimeoutError"):
        return "transient"
    return "capability"
