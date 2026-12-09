from agentrt.models import TaskGraph


def test_root_falls_back_to_first_node():
    graph = TaskGraph.from_dict(
        {
            "root": "does-not-exist",
            "nodes": [{"id": "a", "title": "A"}, {"id": "b", "title": "B"}],
        }
    )
    assert graph.root == "a"


def test_cycle_is_rejected():
    try:
        TaskGraph.from_dict(
            {
                "nodes": [
                    {"id": "a", "title": "A", "deps": ["b"]},
                    {"id": "b", "title": "B", "deps": ["a"]},
                ]
            }
        )
    except ValueError as exc:
        assert "cycle" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("cycle should be rejected")
