import asyncio

from agentrt.runtime.global_scheduler import GlobalScheduler


async def test_global_limit_is_respected():
    scheduler = GlobalScheduler(max_concurrent=2, reserved_normal=1)
    peak = 0

    async def work() -> None:
        nonlocal peak
        async with scheduler.slot("normal"):
            peak = max(peak, scheduler.running)
            await asyncio.sleep(0.02)

    await asyncio.gather(*(work() for _ in range(6)))
    assert peak <= 2
    assert scheduler.running == 0
    assert scheduler.peak <= 2


async def test_vip_cannot_take_the_reserved_slot():
    scheduler = GlobalScheduler(max_concurrent=2, reserved_normal=1)
    scheduler.running = 1
    scheduler.waiting["normal"] = 1
    assert not scheduler._can_start("vip")

    scheduler.waiting["normal"] = 0
    assert scheduler._can_start("vip")


async def test_normal_users_are_not_starved():
    scheduler = GlobalScheduler(max_concurrent=2, reserved_normal=1)
    order: list[str] = []

    async def job(name: str, tier: str, delay: float) -> None:
        async with scheduler.slot(tier):
            order.append(name)
            await asyncio.sleep(delay)

    vip = asyncio.create_task(job("vip", "vip", 0.05))
    await asyncio.sleep(0.005)
    normal = asyncio.create_task(job("normal", "normal", 0.01))
    await asyncio.gather(vip, normal)
    assert "normal" in order
    assert scheduler.running == 0
