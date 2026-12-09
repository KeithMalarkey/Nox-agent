"""Priority scheduler: a single ready heap with stale-entry skipping."""

from __future__ import annotations

import heapq
import itertools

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
