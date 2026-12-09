"""Global concurrency limiter with a reserved slot for normal users."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class GlobalScheduler:
    def __init__(self, max_concurrent: int = 4, reserved_normal: int = 1) -> None:
        self.max_concurrent = max(1, max_concurrent)
        self.reserved_normal = min(max(0, reserved_normal), max(0, self.max_concurrent - 1))
        self._condition = asyncio.Condition()
        self.running = 0
        self.by_tier: dict[str, int] = {"vip": 0, "normal": 0}
        self.waiting: dict[str, int] = {"vip": 0, "normal": 0}
        self.peak = 0

    def _can_start(self, tier: str) -> bool:
        if self.running >= self.max_concurrent:
            return False
        return not (
            tier == "vip"
            and self.waiting["normal"] > 0
            and self.running >= self.max_concurrent - self.reserved_normal
        )

    @asynccontextmanager
    async def slot(self, tier: str = "normal") -> AsyncIterator[None]:
        tier = tier if tier in self.by_tier else "normal"
        async with self._condition:
            self.waiting[tier] += 1
            try:
                while not self._can_start(tier):
                    await self._condition.wait()
            finally:
                self.waiting[tier] -= 1
            self.running += 1
            self.by_tier[tier] += 1
            self.peak = max(self.peak, self.running)
            self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                self.running -= 1
                self.by_tier[tier] -= 1
                self._condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        return {
            "running": self.running,
            "peak": self.peak,
            "vip": self.by_tier["vip"],
            "normal": self.by_tier["normal"],
            "max_concurrent": self.max_concurrent,
            "reserved_normal": self.reserved_normal,
        }
