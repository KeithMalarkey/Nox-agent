"""Token budget reservation and provider rate limiting.

Two independent mechanisms:

* ``BudgetGate`` reserves tokens against persisted session/task accounts and
  settles the reservation with actual provider usage.
* ``TokenBucket`` limits how many tokens/requests may be sent per second. It is
  in-memory and is *not* the hard budget cap.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..storage.repo import Repo


class TokenBucket:
    """Simple asyncio token bucket used as a provider rate limiter."""

    def __init__(self, capacity: int, refill_per_sec: float) -> None:
        self.capacity = max(1, int(capacity))
        self.refill_per_sec = max(0.0, float(refill_per_sec))
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated)
        self.updated = now
        if self.refill_per_sec > 0:
            self.tokens = min(
                float(self.capacity), self.tokens + elapsed * self.refill_per_sec
            )

    async def acquire(self, amount: int = 1) -> None:
        if self.refill_per_sec <= 0:
            return
        amount = max(1, int(amount))
        while True:
            self._refill()
            if self.tokens >= amount:
                self.tokens -= amount
                return
            wait = (amount - self.tokens) / self.refill_per_sec
            await asyncio.sleep(max(0.01, wait))

    def refund(self, amount: int) -> None:
        self.tokens = min(float(self.capacity), self.tokens + max(0, int(amount)))


def estimate_call_tokens(messages: list[Any], max_output_tokens: int) -> int:
    """Conservative token estimate for an LLM request.

    Uses a character heuristic because tokenizers are provider-specific. The
    provider is also asked for ``max_tokens`` so the output side is bounded.
    """
    chars = 0
    for message in messages:
        chars += len(getattr(message, "content", "") or "")
    # Roughly 3.2 chars/token for mixed English/code. Add schema/role overhead.
    input_tokens = max(1, int(chars / 3.2) + 512)
    return max(1, int((input_tokens + max(0, int(max_output_tokens))) * 1.1))


class BudgetGate:
    """Per-agent reservation gate bound to one session/task."""

    def __init__(
        self,
        repo: Repo,
        *,
        session_id: str,
        task_id: str | None,
        agent_id: str,
        limits: dict[str, int],
        rate_limiter: TokenBucket | None = None,
        ttl_ms: int = 600_000,
    ) -> None:
        self.repo = repo
        self.session_id = session_id
        self.task_id = task_id
        self.agent_id = agent_id
        self.limits = limits
        self.rate_limiter = rate_limiter
        self.ttl_ms = ttl_ms

    def estimate(self, messages: list[Any], max_output_tokens: int) -> int:
        return estimate_call_tokens(messages, max_output_tokens)

    async def reserve(self, amount: int) -> str | None:
        if self.rate_limiter is not None:
            await self.rate_limiter.acquire(amount)
        reservation = await self.repo.reserve_budget(
            session_id=self.session_id,
            task_id=self.task_id,
            agent_id=self.agent_id,
            amount=amount,
            limits=self.limits,
            ttl_ms=self.ttl_ms,
        )
        if reservation is None:
            if self.rate_limiter is not None:
                self.rate_limiter.refund(amount)
            return None
        return str(reservation["id"])

    async def settle(self, reservation_id: str, actual_tokens: int) -> dict | None:
        return await self.repo.settle_budget(reservation_id, actual_tokens)

    async def release(self, reservation_id: str) -> bool:
        return await self.repo.release_budget(reservation_id)


class BudgetLedger:
    """Thin factory around persisted budget accounts."""

    def __init__(self, repo: Repo) -> None:
        self.repo = repo

    def gate(
        self,
        *,
        session_id: str,
        task_id: str | None,
        agent_id: str,
        limits: dict[str, int],
        rate_limiter: TokenBucket | None = None,
        ttl_ms: int = 600_000,
    ) -> BudgetGate:
        return BudgetGate(
            self.repo,
            session_id=session_id,
            task_id=task_id,
            agent_id=agent_id,
            limits=limits,
            rate_limiter=rate_limiter,
            ttl_ms=ttl_ms,
        )

    async def expire_stale(self) -> int:
        return await self.repo.expire_budget_reservations()
