"""JSON-RPC style frames over a single WebSocket connection."""

from __future__ import annotations

from typing import Any

from ..events import Event


class RpcError(Exception):
    def __init__(self, code: str, message: str, data: Any | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def ok_response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"id": request_id, "ok": True, "result": result}


def error_response(request_id: Any, code: str, message: str) -> dict[str, Any]:
    return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


def event_frame(event: Event) -> dict[str, Any]:
    return {"type": "event", "event": event.to_dict()}
