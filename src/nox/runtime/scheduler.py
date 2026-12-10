"""Priority / fair scheduling for ready tasks.

``FairScheduler`` is a small weighted-fair-queue: tasks that arrived earlier
accumulate priority as the virtual clock advances, while higher-weight tasks
still receive proportionally more service.
"""

from __future__ import annotations

import heapq
import itertools
import time
from dataclasses import dataclass

Priority = tuple[int, int, int, int, int]


def compute_priority(
    *,
    pinned: bool = False,
    tier_rank: int = 0,
    explicit: int = 0,
    critical_path: int = 0,
    age_turns: int = 0,
) -> Priority:
    """Smaller tuples run first.

    Order: pinned > user tier > explicit priority > critical path > aging.
    """
    return (
        0 if pinned else 1,
        -tier_rank,
        -explicit,
        -critical_path,
        -age_turns,
    )


class Scheduler:
    def __init__(self) -> None:
        self._heap: list[tuple[Priority, int, str]] = []
        self._versions: dict[str, int] = {}
        self._counter = itertools.count(1)

    def push(self, key: str, priority: Priority) -> None:
        version = next(self._counter)
        self._versions[key] = version
        heapq.heappush(self._heap, (priority, version, key))

    def pop(self) -> tuple[str, Priority] | None:
        while self._heap:
            priority, version, key = heapq.heappop(self._heap)
            if self._versions.get(key) == version:
                del self._versions[key]
                return key, priority
        return None

    def remove(self, key: str) -> None:
        self._versions.pop(key, None)

    def rebuild(self, items: list[tuple[str, Priority]]) -> None:
        self._heap.clear()
        self._versions.clear()
        for key, priority in items:
            self.push(key, priority)

    def __len__(self) -> int:
        return len(self._versions)

    def snapshot(self) -> list[tuple[str, Priority]]:
        return [(key, priority) for priority, version, key in sorted(self._heap) if self._versions.get(key) == version]


@dataclass(slots=True)
class FairItem:
    key: str
    weight: float
    cost: float
    vstart: float
    pinned: bool = False
    next_eligible_at: float = 0.0


class FairScheduler:
    """Weighted-fair ready queue with dynamic aging via virtual time."""

    def __init__(self) -> None:
        self._items: dict[str, FairItem] = {}
        self._vtime = 0.0
        self._last_finish: dict[bool, float] = {False: 0.0, True: 0.0}

    def push(
        self,
        key: str,
        *,
        weight: float = 1.0,
        cost: float = 1.0,
        pinned: bool = False,
        next_eligible_at: float = 0.0,
    ) -> None:
        self._items[key] = FairItem(
            key=key,
            weight=max(0.1, float(weight)),
            cost=max(0.1, float(cost)),
            vstart=max(self._vtime, self._last_finish.get(pinned, 0.0)),
            pinned=pinned,
            next_eligible_at=float(next_eligible_at),
        )

    def remove(self, key: str) -> None:
        self._items.pop(key, None)

    def __len__(self) -> int:
        return len(self._items)

    def next_eligible_at(self) -> float | None:
        if not self._items:
            return None
        return min(item.next_eligible_at for item in self._items.values())

    def pop(self, now: float | None = None) -> str | None:
        now = time.monotonic() if now is None else now
        eligible = [item for item in self._items.values() if item.next_eligible_at <= now]
        if not eligible:
            return None
        pinned = [item for item in eligible if item.pinned]
        pool = pinned or eligible
        best = min(
            pool,
            key=lambda item: item.vstart + item.cost / item.weight,
        )
        finish = best.vstart + best.cost / best.weight
        self._vtime = max(self._vtime, finish)
        self._last_finish[best.pinned] = max(
            self._last_finish.get(best.pinned, 0.0), finish
        )
        self._items.pop(best.key, None)
        return best.key

    def snapshot(self) -> list[tuple[str, float, float]]:
        return [
            (item.key, item.vstart + item.cost / item.weight, item.weight)
            for item in self._items.values()
        ]
