"""The calling agent's native session id, sent as MCP request metadata.

A shared MCP connection serves many sessions; a server that binds work to the calling session needs to
know which one called. The id comes from the tool dispatch, never from model arguments."""

from typing import Any

META_KEY = "io.mrpanache/oos-native-session"


def session_kwargs(dispatch_kwargs: dict) -> dict[str, str]:
    """The session keyword for one tool call; empty when the dispatch carries no session."""
    session_id = dispatch_kwargs.get("session_id")
    return {"session_id": session_id} if session_id else {}


def add_session_meta(extra: dict[str, Any], session_id: str | None) -> None:
    """Put the session id in the ``meta`` of a ``session.call_tool`` call."""
    if session_id:
        extra["meta"] = {META_KEY: {"session_id": session_id}}
