"""Route a vault fill into the cross-origin frame that holds the login form.

The frame's OWN origin must be one the item was saved for; the top page's origin never authorises it.
"""
from __future__ import annotations

from typing import Any, Optional


def in_frame(frame: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Keyword args routing an eval into a cross-origin frame (none for the top page)."""
    return {"frame": frame} if frame else {}


def frame_login_page(task_id: str, allowed: list[str], kind: str) -> Any:
    """The checked frame holding the ``kind`` form on one of the ``allowed`` origins, as the vault's checked
    page; a refusal dict when several frames qualify; None when none does (also for a plugin page backend
    or without a supervisor, which have no frame route)."""
    from tools import browser_vault_tool as vault

    if vault._page_backend(task_id) is not None or not allowed:
        return None
    try:
        supervisor = vault._ensure_supervisor(task_id)
    except Exception:  # health: allow BLE001 -- no supervisor means no frame route
        supervisor = None
    if not callable(getattr(supervisor, "focus_frame", None)):
        return None
    found = supervisor.focus_frame(list(allowed), accept=vault._TAB_PROBES.get(kind))
    frames = list(found.get("frames") or []) if found.get("ok") else []
    if not frames:
        return None
    if len(frames) > 1:
        return {"success": False, "error_type": "ambiguous_frame",
                "error": (f"Refused: {len(frames)} frames on {', '.join(sorted({f['origin'] for f in frames}))} hold "
                          "the form, so it is unclear which one to fill. Close the extra tab or frame and retry.")}
    return vault._CheckedPage(frames[0]["origin"], session=supervisor.current_page_session(), frame={
        "session_id": frames[0]["session_id"], "context_id": frames[0].get("context_id")})
