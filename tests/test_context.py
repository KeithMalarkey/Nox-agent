from agentrt.agent.context import ContextManager
from agentrt.agent.messages import AgentMessage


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


def test_hard_limit_drops_oldest():
    context = ContextManager("system", keep_turns=50, max_chars=100, compact_threshold=0.9)
    messages = [AgentMessage(role="user", content="y" * 60) for _ in range(5)]
    built = context.build(messages)
    assert sum(len(m.content) for m in built) <= 110
