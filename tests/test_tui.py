from agentrt.tui.app import AgentTUI


def test_tui_can_be_constructed():
    app = AgentTUI(url="ws://127.0.0.1:9/ws", token="t", workspace=".")
    assert app.url == "ws://127.0.0.1:9/ws"
    assert app.workspace == "."
    assert app.session_id is None
