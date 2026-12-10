"""One WebSocket client connection."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aiohttp import WSMsgType, web

from ..events import Event, new_id
from .protocol import RpcError, error_response, event_frame, ok_response

if TYPE_CHECKING:  # pragma: no cover
    from .app import AgentServer

log = logging.getLogger(__name__)


@dataclass
class _SubscriptionState:
    sub: Any = None
    live: bool = False
    last_seq: int = 0
    buffer: list[Event] = field(default_factory=list)


class ClientConnection:
    def __init__(self, server: AgentServer, ws: web.WebSocketResponse) -> None:
        self.server = server
        self.ws = ws
        self.user_id: str | None = None
        self.tier: str = "normal"
        self.subscriptions: dict[str, _SubscriptionState] = {}
        self._rl_window = time.monotonic()
        self._rl_count = 0
        self._rl_limit = server.config.guardrails.max_ws_messages_per_sec

    async def run(self) -> None:
        try:
            async for message in self.ws:
                if message.type == WSMsgType.TEXT:
                    await self._handle_text(message.data)
                elif message.type in {
                    WSMsgType.ERROR,
                    WSMsgType.CLOSE,
                    WSMsgType.CLOSING,
                    WSMsgType.CLOSED,
                }:
                    break
        finally:
            await self.close()

    async def _handle_text(self, text: str) -> None:
        now = time.monotonic()
        if now - self._rl_window >= 1.0:
            self._rl_window = now
            self._rl_count = 0
        self._rl_count += 1
        if self._rl_count > self._rl_limit:
            await self.send(
                error_response(None, "RATE_LIMITED", "too many messages per second")
            )
            return
        request_id: Any = None
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise RpcError("BAD_REQUEST", "frame must be a JSON object")
            request_id = data.get("id")
            method = data.get("method")
            params = data.get("params") or {}
            if not isinstance(method, str):
                raise RpcError("BAD_REQUEST", "missing method")
            if not isinstance(params, dict):
                raise RpcError("BAD_REQUEST", "params must be an object")
            result = await self.server.dispatch(self, method, params)
        except RpcError as exc:
            await self.send(error_response(request_id, exc.code, exc.message))
        except json.JSONDecodeError:
            await self.send(error_response(request_id, "BAD_JSON", "invalid JSON frame"))
        except Exception:
            log.exception("unhandled request error")
            await self.send(error_response(request_id, "INTERNAL", "internal server error"))
        else:
            await self.send(ok_response(request_id, result))

    async def send(self, payload: dict[str, Any]) -> None:
        if self.ws.closed:
            return
        try:
            await self.ws.send_json(payload)
        except (ConnectionError, RuntimeError):  # pragma: no cover
            pass

    async def subscribe(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if not session_id:
            raise RpcError("BAD_REQUEST", "session_id is required")
        subscription_id = new_id("sub")
        state = _SubscriptionState(last_seq=int(params.get("from_seq") or 0))

        async def handler(event: Event) -> None:
            if not state.live:
                state.buffer.append(event)
                return
            await self._send_event(state, event)

        state.sub = self.server.bus.subscribe(
            handler,
            session_id=session_id,
            types=params.get("types"),
            task_id=params.get("task_id"),
            agent_id=params.get("agent_id"),
            maxsize=5000,
        )
        self.subscriptions[subscription_id] = state

        replayed = 0
        # Paginate instead of silently skipping everything after the first batch.
        # Events published while we are replaying are buffered by the handler and
        # deduplicated by seq when the cursor goes live.
        cursor = state.last_seq
        while True:
            batch = await self.server.repo.recent_events(
                session_id, from_seq=cursor, limit=2000
            )
            if not batch:
                break
            for event in batch:
                if state.sub.matches(event):
                    await self._send_event(state, event)
                    replayed += 1
            last_seq = batch[-1].seq
            if last_seq is None or last_seq <= cursor:
                break
            cursor = last_seq
            if len(batch) < 2000:
                break
        state.live = True
        buffered, state.buffer = state.buffer, []
        for event in buffered:
            await self._send_event(state, event)
        return {"subscription_id": subscription_id, "replayed": replayed}

    async def unsubscribe(self, params: dict[str, Any]) -> dict[str, Any]:
        subscription_id = params.get("subscription_id")
        state = self.subscriptions.pop(str(subscription_id), None)
        if state is None:
            raise RpcError("NOT_FOUND", "unknown subscription")
        await state.sub.close()
        return {"subscription_id": subscription_id, "closed": True}

    async def _send_event(self, state: _SubscriptionState, event: Event) -> None:
        if event.seq is not None:
            if event.seq <= state.last_seq:
                return
            state.last_seq = event.seq
        await self.send(event_frame(event))

    async def close(self) -> None:
        for state in self.subscriptions.values():
            await state.sub.close()
        self.subscriptions.clear()
