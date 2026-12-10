from nox.agent.context import ContextManager
from nox.agent.messages import AgentMessage
from nox.llm.base import ToolCall


def test_prunes_old_turns_but_keeps_recent():
    context = ContextManager("system", keep_turns=2)
    messages = [AgentMessage(role="user", content=f"u{i}") for i in range(5)]
    messages.append(AgentMessage(role="assistant", content="a"))
    built = context.build(messages)
    assert built[0].role == "system"
    assert [m.content for m in built[1:]] == ["u3", "u4", "a"]


def test_task_brief_and_summary_are_injected():
    context = ContextManager("system")
    built = context.build([AgentMessage(role="user", content="hi")], task_brief="goal", summary="old")
    assert built[0].content == "system"
    assert "[TASK BRIEF]" in built[1].content
    assert "[SUMMARY OF EARLIER WORK]" in built[2].content


def test_long_tool_output_is_truncated():
    context = ContextManager("system", max_tool_chars=50)
    built = context.build([AgentMessage(role="tool", content="x" * 200)])
    assert len(built[-1].content) <= 60
    assert "truncated" in built[-1].content


def test_dropping_old_turns_never_orphans_tool_results():
    context = ContextManager("", keep_turns=10, max_chars=100, compact_threshold=0.9)
    messages = [
        AgentMessage(role="user", content="u" * 40),
        AgentMessage(
            role="assistant",
            content="a" * 40,
            tool_calls=[ToolCall(id="call_1", name="fs.read")],
        ),
        AgentMessage(role="tool", content="t" * 40, tool_call_id="call_1"),
        AgentMessage(role="user", content="v" * 40),
    ]

    built = context.build(messages)

    seen_calls: set[str] = set()
    for message in built:
        if message.role == "assistant":
            seen_calls.update(call.id for call in message.tool_calls)
        if message.role == "tool":
            assert message.tool_call_id in seen_calls
    assert [message.content for message in built] == ["v" * 40]


def test_hard_limit_drops_oldest():
    context = ContextManager("system", keep_turns=50, max_chars=100, compact_threshold=0.9)
    messages = [AgentMessage(role="user", content="y" * 60) for _ in range(5)]
    built = context.build(messages)
    assert sum(len(m.content) for m in built) <= 110
