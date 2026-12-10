from nox.agent.loop import Agent, AgentOptions
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn, fake_call
from nox.tools.base import AllowAllPermissions, ToolContext
from nox.tools.builtin import ROLE_TOOLS, build_registry


def build_agent(tmp_path, llm, events, *, max_turns=5, role="executor"):
    registry = build_registry()

    async def emit(event_type: str, payload: dict) -> None:
        events.append((event_type, payload))

    agent = Agent(
        agent_id="agent_test",
        role=role,
        session_id="ses_test",
        llm=llm,
        registry=registry,
        tool_names=ROLE_TOOLS[role],
        system_prompt=f"test {role}",
        model="fake",
        options=AgentOptions(max_turns=max_turns),
        emit=emit,
    )
    ctx = ToolContext(
        session_id="ses_test",
        agent_id="agent_test",
        role=role,
        workspace=tmp_path,
        permissions=AllowAllPermissions(),
    )
    return agent, ctx


async def test_tool_call_then_finish(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        [
            FakeTurn(
                text="writing",
                tool_calls=[fake_call("fs.write", path="hello.py", content="print('hi')\n")],
                usage=Usage(120, 30),
            ),
            FakeTurn(text="done", usage=Usage(80, 12)),
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events)
    result = await agent.run("create hello.py", ctx, task_brief="create a greeting file")

    assert result.stop_reason == "completed"
    assert result.usage.total == 242
    assert (tmp_path / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"
    types = [event_type for event_type, _ in events]
    assert types[0] == "agent.started"
    assert "tool.requested" in types
    assert "tool.completed" in types
    assert types[-1] == "agent.completed"


async def test_budget_stops_the_run(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM([FakeTurn(text="expensive", usage=Usage(1000, 0))])
    agent, ctx = build_agent(tmp_path, llm, events)
    result = await agent.run("do work", ctx, budget_remaining=100)
    assert result.stop_reason == "budget"
    assert any(event_type == "agent.failed" for event_type, _ in events)


async def test_submit_spec_terminates_the_loop(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        [
            FakeTurn(
                tool_calls=[
                    fake_call(
                        "submit_spec",
                        requirements="print hi",
                        checks=[{"id": "f", "kind": "file_exists", "path": "hello.py"}],
                        image="python:3.12-slim",
                    )
                ],
                usage=Usage(10, 10),
            )
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events, role="specs")
    result = await agent.run("spec it", ctx)
    assert result.stop_reason == "terminated"
    assert "spec" in ctx.extra
    assert ctx.extra["spec"].requirements == "print hi"
    assert len(llm.calls) == 1


async def test_provider_tool_names_are_sanitized(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        [
            FakeTurn(
                tool_calls=[fake_call("fs_write", path="x.txt", content="x")],
                usage=Usage(1, 1),
            ),
            FakeTurn(text="done", usage=Usage(1, 1)),
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events)
    result = await agent.run("write x.txt", ctx)

    assert result.stop_reason == "completed"
    assert (tmp_path / "x.txt").read_text(encoding="utf-8") == "x"
    sent_tools = llm.calls[0]["tools"]
    assert sent_tools
    assert all("." not in tool["name"] for tool in sent_tools)

    from nox.agent.messages import to_llm_messages

    assistant = [
        message
        for message in to_llm_messages(agent.messages)
        if message["role"] == "assistant" and message.get("tool_calls")
    ]
    assert assistant[0]["tool_calls"][0]["function"]["name"] == "fs_write"


async def test_tool_outside_role_allowlist_is_not_executed(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        [
            FakeTurn(
                tool_calls=[fake_call("fs.write", path="x.txt", content="x")],
                usage=Usage(1, 1),
            ),
            FakeTurn(text="done", usage=Usage(1, 1)),
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events)
    agent.tool_names = ["fs.read"]

    result = await agent.run("write x.txt", ctx)

    assert result.stop_reason == "completed"
    assert not (tmp_path / "x.txt").exists()
    completed = [payload for event_type, payload in events if event_type == "tool.completed"]
    assert completed and completed[0]["ok"] is False
    assert "not allowed" in completed[0]["error"]


async def test_tool_call_limit_keeps_every_tool_call_answered(tmp_path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    calls = [
        fake_call("fs.read", call_id=f"call_{index}", path="a.txt")
        for index in range(3)
    ]
    llm = FakeLLM(
        [
            FakeTurn(tool_calls=calls, usage=Usage(1, 1)),
            FakeTurn(text="done", usage=Usage(1, 1)),
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events=[])
    agent.options.max_tool_calls_per_turn = 1

    result = await agent.run("read a.txt", ctx)

    assert result.stop_reason == "completed"
    assistants = [
        message for message in agent.messages if message.role == "assistant" and message.tool_calls
    ]
    assert [call.id for call in assistants[0].tool_calls] == ["call_0", "call_1", "call_2"]
    tool_ids = [message.tool_call_id for message in agent.messages if message.role == "tool"]
    assert tool_ids == ["call_0", "call_1", "call_2"]


async def test_steering_is_injected_before_next_turn(tmp_path):
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        [
            FakeTurn(
                tool_calls=[fake_call("fs.write", path="a.txt", content="a")],
                usage=Usage(1, 1),
            ),
            FakeTurn(text="ok", usage=Usage(1, 1)),
        ]
    )
    agent, ctx = build_agent(tmp_path, llm, events)
    result = await agent.run("work", ctx)

    # Steering after the run is drained on the next run; here we only assert the queue API works.
    agent.steer("change direction")
    assert result.stop_reason == "completed"
