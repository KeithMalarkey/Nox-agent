from pathlib import Path

from nox.agent.loop import Agent, AgentOptions
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn, fake_call
from nox.runtime.agent_runner import RepoActionJournal, serialize_messages
from nox.storage.db import Database
from nox.storage.repo import Repo
from nox.tools.base import AllowAllPermissions, ToolContext
from nox.tools.builtin import ROLE_TOOLS, build_registry


async def make_agent(tmp_path: Path, repo: Repo, llm: FakeLLM, events: list[str], *, journal=None):
    async def emit(event_type: str, payload: dict) -> None:
        if event_type == "tool.completed":
            events.append("replayed" if payload.get("replayed") else "executed")

    async def checkpoint(messages, turn):
        await repo.save_checkpoint(
            session_id="s",
            task_id="t",
            agent_id="a",
            role="executor",
            turn=turn,
            payload={"messages": serialize_messages(messages)},
        )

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
        options=AgentOptions(max_turns=3),
        emit=emit,
        action_journal=journal,
        checkpoint=checkpoint,
    )
    ctx = ToolContext(
        session_id="s",
        agent_id="a",
        role="executor",
        workspace=tmp_path,
        repo=repo,
        permissions=AllowAllPermissions(),
    )
    return agent, ctx


async def test_successful_action_is_replayed_without_side_effects(tmp_path: Path):
    db = Database(tmp_path / "checkpoint.sqlite3")
    await db.connect()
    repo = Repo(db)
    try:
        events: list[str] = []
        journal = RepoActionJournal(repo, session_id="s", task_id="t", agent_id="a")
        first = FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("fs.write", call_id="call_1", path="x.txt", content="x")
                    ],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="done", usage=Usage(1, 1)),
            ]
        )
        agent, ctx = await make_agent(tmp_path, repo, first, events, journal=journal)
        await agent.run("write x.txt", ctx)
        assert (tmp_path / "x.txt").exists()

        (tmp_path / "x.txt").unlink()
        second = FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("fs.write", call_id="call_1", path="x.txt", content="x")
                    ],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="done", usage=Usage(1, 1)),
            ]
        )
        agent2, ctx2 = await make_agent(tmp_path, repo, second, events, journal=journal)
        await agent2.run("write x.txt", ctx2)

        assert not (tmp_path / "x.txt").exists()
        assert "replayed" in events
    finally:
        await db.close()


async def test_checkpoint_contains_messages(tmp_path: Path):
    db = Database(tmp_path / "checkpoint2.sqlite3")
    await db.connect()
    repo = Repo(db)
    try:
        events: list[str] = []
        llm = FakeLLM([FakeTurn(text="done", usage=Usage(1, 1))])
        agent, ctx = await make_agent(tmp_path, repo, llm, events)
        await agent.run("do work", ctx)

        checkpoint = await repo.latest_checkpoint("t", "executor")
        assert checkpoint is not None
        messages = checkpoint["payload"]["messages"]
        assert messages[0]["role"] == "user"
        assert messages[-1]["role"] == "assistant"
    finally:
        await db.close()
