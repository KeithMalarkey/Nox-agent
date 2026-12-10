from pathlib import Path

from nox.agent.loop import Agent, AgentOptions
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn
from nox.runtime.budget import BudgetLedger, TokenBucket
from nox.storage.db import Database
from nox.storage.repo import Repo
from nox.tools.base import AllowAllPermissions, ToolContext
from nox.tools.builtin import ROLE_TOOLS, build_registry


async def make_repo(tmp_path: Path) -> tuple[Database, Repo]:
    db = Database(tmp_path / "budget.sqlite3")
    await db.connect()
    return db, Repo(db)


async def test_reservation_is_atomic_and_settles(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    try:
        limits = {"session:s": 100, "task:t": 100}
        first = await repo.reserve_budget(
            session_id="s", task_id="t", agent_id="a", amount=60, limits=limits
        )
        assert first is not None

        second = await repo.reserve_budget(
            session_id="s", task_id="t", agent_id="a", amount=60, limits=limits
        )
        assert second is None

        settled = await repo.settle_budget(first["id"], 40)
        assert settled is not None
        assert settled["actual"] == 40
        assert settled["overrun"] == []

        third = await repo.reserve_budget(
            session_id="s", task_id="t", agent_id="a", amount=60, limits=limits
        )
        assert third is not None
        assert await repo.release_budget(third["id"])
    finally:
        await db.close()


async def test_expired_reservation_is_charged_conservatively(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    try:
        limits = {"session:s": 100}
        reservation = await repo.reserve_budget(
            session_id="s",
            task_id=None,
            agent_id="a",
            amount=60,
            limits=limits,
            ttl_ms=1,
        )
        assert reservation is not None
        assert await repo.expire_budget_reservations(now=10**15) == 1
        # The full reservation was charged because actual usage is unknown.
        assert await repo.reserve_budget(
            session_id="s", task_id=None, agent_id="a", amount=50, limits=limits
        ) is None
    finally:
        await db.close()


async def test_account_can_be_seeded_from_persisted_usage(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    try:
        await repo.ensure_budget_account("session:s", 100, used_tokens=90)
        assert await repo.reserve_budget(
            session_id="s",
            task_id=None,
            agent_id="a",
            amount=20,
            limits={"session:s": 100},
        ) is None
    finally:
        await db.close()


async def test_agent_refuses_call_when_reservation_fails(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    try:
        gate = BudgetLedger(repo).gate(
            session_id="s",
            task_id="t",
            agent_id="a",
            limits={"session:s": 50, "task:t": 50},
        )
        llm = FakeLLM([FakeTurn(text="expensive", usage=Usage(100, 0))])
        agent = Agent(
            agent_id="a",
            role="executor",
            session_id="s",
            llm=llm,
            registry=build_registry(),
            tool_names=ROLE_TOOLS["executor"],
            system_prompt="test",
            model="fake",
            task_id="t",
            options=AgentOptions(),
            budget_gate=gate,
        )
        ctx = ToolContext(
            session_id="s",
            agent_id="a",
            role="executor",
            workspace=tmp_path,
            permissions=AllowAllPermissions(),
        )

        result = await agent.run("do work", ctx)

        assert result.stop_reason == "budget"
        assert llm.calls == []
    finally:
        await db.close()


async def test_actual_usage_is_settled_after_the_call(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    try:
        gate = BudgetLedger(repo).gate(
            session_id="s",
            task_id="t",
            agent_id="a",
            limits={"session:s": 10_000, "task:t": 10_000},
        )
        llm = FakeLLM([FakeTurn(text="done", usage=Usage(80, 20))])
        agent = Agent(
            agent_id="a",
            role="executor",
            session_id="s",
            llm=llm,
            registry=build_registry(),
            tool_names=ROLE_TOOLS["executor"],
            system_prompt="test",
            model="fake",
            task_id="t",
            options=AgentOptions(),
            budget_gate=gate,
        )
        ctx = ToolContext(
            session_id="s",
            agent_id="a",
            role="executor",
            workspace=tmp_path,
            permissions=AllowAllPermissions(),
        )

        result = await agent.run("do work", ctx)
        assert result.stop_reason == "completed"

        conn = db.get()
        cur = await conn.execute(
            "SELECT used_tokens, reserved_tokens FROM budget_accounts WHERE scope = 'session:s'"
        )
        row = await cur.fetchone()
        assert row is not None
        assert row["used_tokens"] == 100
        assert row["reserved_tokens"] == 0
    finally:
        await db.close()


async def test_token_bucket_refunds_and_limits():
    bucket = TokenBucket(capacity=1024, refill_per_sec=0)
    await bucket.acquire(1024)  # disabled bucket never blocks
    bucket.refund(1024)
    bucket = TokenBucket(capacity=10, refill_per_sec=1000)
    await bucket.acquire(10)
    assert bucket.tokens < 10
