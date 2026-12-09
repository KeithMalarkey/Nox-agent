from nox.models import Check, TaskGraph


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


def test_prefix_node_ids_makes_them_globally_unique():
    graph = TaskGraph.from_dict(
        {
            "root": "a",
            "nodes": [
                {"id": "a", "title": "A"},
                {"id": "b", "title": "B", "deps": ["a"]},
            ],
        }
    )
    graph_id = graph.id
    graph.prefix_node_ids()
    assert graph.root == f"{graph_id}:a"
    assert set(graph.nodes) == {f"{graph_id}:a", f"{graph_id}:b"}
    assert graph.edges[f"{graph_id}:b"] == [f"{graph_id}:a"]


def test_shell_check_requires_cmd():
    try:
        Check.from_dict({"id": "x", "kind": "shell"})
    except ValueError as exc:
        assert "requires a non-empty cmd" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("shell check without cmd should be rejected")


def test_check_path_must_be_relative():
    for path in ("C:\\Users\\me\\a.txt", "/tmp/a.txt", "../a.txt"):
        try:
            Check.from_dict({"id": "x", "kind": "file_exists", "path": path})
        except ValueError as exc:
            assert "workspace-relative" in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"absolute/escaping path should be rejected: {path}")

