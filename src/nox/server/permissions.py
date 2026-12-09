"""Permission broker that asks connected clients over the event bus."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..events import Event, EventBus
from ..storage.repo import Repo
from ..tools.base import PermissionBroker


class BusPermissionBroker(PermissionBroker):
    def __init__(
        self,
        bus: EventBus,
        repo: Repo,
        session_id: str,
        *,
        timeout: float = 60.0,
    ) -> None:
        self.bus = bus
        self.repo = repo
        self.session_id = session_id
        self.timeout = timeout
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._sub = bus.subscribe(self._on_response, types=["permission.responded"])

    async def request(
        self,
        kind: str,
        detail: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> bool:
        permission_id = await self.repo.create_permission(
            session_id=self.session_id,
            kind=kind,
            request=detail,
            expires_at=int(time.time() * 1000) + int((timeout or self.timeout) * 1000),
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[permission_id] = future
        await self.bus.publish(
            Event(
                type="permission.requested",
                session_id=self.session_id,
                correlation_id=permission_id,
                payload={
                    "permission_id": permission_id,
                    "kind": kind,
                    "detail": detail,
                    "timeout_seconds": timeout or self.timeout,
                },
            )
        )
        try:
            approved = await asyncio.wait_for(future, timeout or self.timeout)
        except TimeoutError:
            approved = False
            await self.repo.resolve_permission(permission_id, False, "timeout")
            await self.bus.publish(
                Event(
                    type="permission.responded",
                    session_id=self.session_id,
                    correlation_id=permission_id,
                    payload={
                        "permission_id": permission_id,
                        "approved": False,
                        "reason": "timeout",
                    },
                )
            )
        else:
            await self.repo.resolve_permission(permission_id, approved, "client")
            await self.bus.publish(
                Event(
                    type="permission.responded",
                    session_id=self.session_id,
                    correlation_id=permission_id,
                    payload={"permission_id": permission_id, "approved": approved},
                )
            )
        finally:
            self._pending.pop(permission_id, None)
        return approved

    def resolve(self, permission_id: str, approved: bool) -> bool:
        future = self._pending.get(permission_id)
        if future is None or future.done():
            return False
        future.set_result(bool(approved))
        return True

    async def _on_response(self, event: Event) -> None:
        permission_id = event.payload.get("permission_id") or event.correlation_id
        if permission_id:
            self.resolve(str(permission_id), bool(event.payload.get("approved")))

    async def close(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_result(False)
        self._pending.clear()
        await self._sub.close()
