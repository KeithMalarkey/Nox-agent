import asyncio
from pathlib import Path

from nox.events import Event, EventBus
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn, fake_call
from nox.models import Session, Spec, TaskNode, TaskStatus
from nox.runtime.deps import RuntimeDeps
from nox.runtime.ring import RingRunner
from nox.sandbox.base import ExecResult
from nox.storage.db import Database
from nox.storage.repo import Repo
from nox.tools.base import DenyAllPermissions
from nox.tools.builtin import build_registry

CHECKS = [
    {"id": "hello-exists", "kind": "file_exists", "path": "hello.py"},
    {"id": "greeting", "kind": "file_contains", "path": "hello.py", "pattern": "hello"},
]


def make_deps(fakes: dict[str, FakeLLM], events: list[Event] | None = None, **kwargs) -> RuntimeDeps:
    bus = EventBus()
    if events is not None:

        async def handler(event: Event) -> None:
            events.append(event)

        bus.subscribe(handler)
    return RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=lambda role: fakes[role],
        **kwargs,
    )


def make_session(tmp_path: Path) -> Session:
    return Session(id="ses1", user_id="u1", workspace=str(tmp_path), budget_total=100_000)


def make_task() -> TaskNode:
    return TaskNode(id="t1", graph_id="g1", title="hello", goal="create hello.py")


def happy_fakes() -> dict[str, FakeLLM]:
    return {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="Create hello.py that prints hello.",
                            checks=CHECKS,
                            image="python:3.12-slim",
                        )
                    ],
                    usage=Usage(10, 5),
                )
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("fs.write", path="hello.py", content="print('hello')\n")],
                    usage=Usage(10, 5),
                ),
                FakeTurn(text="done", usage=Usage(5, 2)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_verdict",
                            checks=[{"id": "hello-exists", "ok": True}, {"id": "greeting", "ok": True}],
                            summary="ok",
                        )
                    ],
                    usage=Usage(8, 3),
                )
            ]
        ),
    }


def test_verdict_spec_defect_detection():
    assert RingRunner._verdict_indicates_spec_defect(
        {"checks": [{"id": "x", "ok": False, "detail": "Malformed check: missing cmd"}]}
    )
    assert not RingRunner._verdict_indicates_spec_defect(
        {"checks": [{"id": "x", "ok": False, "detail": "assertion failed: expected 1"}]}
    )


async def test_happy_path(tmp_path: Path):
    events: list[Event] = []
    deps = make_deps(happy_fakes(), events)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()
    await asyncio.sleep(0.01)

    assert result.passed, result.reason
    assert result.status is TaskStatus.PASSED
    assert (tmp_path / "hello.py").read_text(encoding="utf-8") == "print('hello')\n"
    assert result.attempts == {"spec": 1, "executor": 1, "verifier": 1}
    types = [event.type for event in events]
    assert types[0] == "task.started"
    assert "task.spec_ready" in types
    assert "task.executed" in types
    assert "task.verified" in types
    assert types[-1] == "task.completed"


async def test_verifier_failure_retries_executor(tmp_path: Path):
    events: list[Event] = []
    fakes = {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("submit_spec", requirements="hello", checks=CHECKS)],
                    usage=Usage(1, 1),
                )
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("fs.write", path="hello.py", content="print('hello')\n")],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="first attempt", usage=Usage(1, 1)),
                FakeTurn(
                    tool_calls=[fake_call("fs.write", path="hello.py", content="print('hello again')\n")],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="second attempt", usage=Usage(1, 1)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("submit_verdict", checks=[{"id": "greeting", "ok": False, "detail": "missing"}])
                    ],
                    usage=Usage(1, 1),
                ),
                FakeTurn(
                    tool_calls=[fake_call("submit_verdict", checks=[{"id": "greeting", "ok": True}])],
                    usage=Usage(1, 1),
                ),
            ]
        ),
    }
    deps = make_deps(fakes, events, max_executor_retries=1, max_spec_retries=0)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()
    await asyncio.sleep(0.01)

    assert result.passed, result.reason
    assert result.attempts["executor"] == 2
    assert any(event.type == "task.retried" for event in events)
    assert (tmp_path / "hello.py").read_text(encoding="utf-8") == "print('hello again')\n"


class RecordingSandbox:
    def __init__(self, name: str, calls: list[tuple[str, str, str | None]]) -> None:
        self.name = name
        self.calls = calls

    async def start(self, *, image=None, workspace=None, task_id=None, network=False):
        self.calls.append((self.name, "start", task_id))

    async def exec(self, cmd, *, cwd=None, timeout=None, env=None):
        self.calls.append((self.name, "exec", cmd))
        return ExecResult(exit_code=0, stdout="ok")

    async def stop(self):
        self.calls.append((self.name, "stop", None))


async def test_checks_run_in_a_separate_checker_sandbox(tmp_path: Path):
    calls: list[tuple[str, str, str | None]] = []
    fakes = {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="check shell",
                            checks=[{"id": "shell-ok", "kind": "shell", "cmd": "echo ok"}],
                        )
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
        "executor": FakeLLM([FakeTurn(text="done", usage=Usage(1, 1))]),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("submit_verdict", checks=[{"id": "shell-ok", "ok": True}])
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
    }

    def sandbox_factory(session_id, task, spec):
        return RecordingSandbox("executor", calls)

    def checker_factory(session_id, task, spec):
        return RecordingSandbox("checker", calls)

    deps = make_deps(
        fakes,
        sandbox_factory=sandbox_factory,
        checker_sandbox_factory=checker_factory,
    )
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()

    assert result.passed, result.reason
    assert ("executor", "start", "t1") in calls
    assert ("checker", "start", "t1-check") in calls
    assert ("checker", "exec", "echo ok") in calls
    assert ("executor", "stop", None) in calls
    assert ("checker", "stop", None) in calls


async def test_checker_runs_against_a_workspace_snapshot(tmp_path: Path):
    fakes = {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="check snapshot",
                            checks=[
                                {
                                    "id": "snapshot-shell",
                                    "kind": "shell",
                                    "cmd": "touch checker-wrote.txt",
                                }
                            ],
                        )
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
        "executor": FakeLLM([FakeTurn(text="done", usage=Usage(1, 1))]),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_verdict", checks=[{"id": "snapshot-shell", "ok": True}]
                        )
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
    }
    deps = make_deps(fakes)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()

    assert result.passed, result.reason
    # The check wrote into the checker snapshot, not the real workspace.
    assert not (tmp_path / "checker-wrote.txt").exists()


async def test_resume_reuses_spec_and_skips_spec_agent(tmp_path: Path):
    db = Database(tmp_path / "resume-spec.sqlite3")
    await db.connect()
    repo = Repo(db)
    try:
        spec = {
            "requirements": "create hello.py",
            "checks": [
                {"id": "hello-exists", "kind": "file_exists", "path": "hello.py"}
            ],
        }
        task = make_task()
        task.spec = Spec.from_dict(spec)
        task.status = TaskStatus.CREATED
        await repo.save_checkpoint(
            session_id="ses1",
            task_id=task.id,
            agent_id="old-executor",
            role="executor",
            turn=1,
            payload={"messages": [{"role": "user", "content": "old prompt"}]},
        )
        fakes = {
            "specs": FakeLLM([]),
            "executor": FakeLLM(
                [
                    FakeTurn(
                        tool_calls=[
                            fake_call("fs.write", path="hello.py", content="print('hello')\n")
                        ],
                        usage=Usage(1, 1),
                    ),
                    FakeTurn(text="done", usage=Usage(1, 1)),
                ]
            ),
            "verifier": FakeLLM(
                [
                    FakeTurn(
                        tool_calls=[
                            fake_call(
                                "submit_verdict", checks=[{"id": "hello-exists", "ok": True}]
                            )
                        ],
                        usage=Usage(1, 1),
                    )
                ]
            ),
        }
        deps = make_deps(fakes, repo=repo)
        result = await RingRunner(
            deps, make_session(tmp_path), tmp_path, task, resume=True
        ).run()

        assert result.passed, result.reason
        assert fakes["specs"].calls == []
        assert (tmp_path / "hello.py").exists()
    finally:
        await db.close()


async def test_runtime_checks_override_a_false_positive_verifier(tmp_path: Path):
    fakes = {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="create hello.py",
                            checks=CHECKS,
                        )
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("fs.write", path="wrong.py", content="nope")],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="done", usage=Usage(1, 1)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_verdict",
                            checks=[
                                {"id": "hello-exists", "ok": True},
                                {"id": "greeting", "ok": True},
                            ],
                        )
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
    }
    deps = make_deps(fakes, max_executor_retries=0, max_spec_retries=0)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()

    assert not result.passed
    assert result.status is TaskStatus.FAILED
    assert "hello-exists" in result.reason
    # The verifier must not run when the runtime's deterministic checks fail.
    assert fakes["verifier"].calls == []


async def test_spec_failure_after_retries(tmp_path: Path):
    events: list[Event] = []
    fakes = {
        "specs": FakeLLM([FakeTurn(text="no spec"), FakeTurn(text="still no spec"), FakeTurn(text="nope")]),
        "executor": FakeLLM([]),
        "verifier": FakeLLM([]),
    }
    deps = make_deps(fakes, events, max_spec_retries=2)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()
    await asyncio.sleep(0.01)

    assert not result.passed
    assert result.status is TaskStatus.FAILED
    assert result.attempts["spec"] == 3
    assert sum(1 for event in events if event.type == "task.retried") == 2
    assert events[-1].type == "task.failed"


async def test_budget_stops_the_ring(tmp_path: Path):
    fakes = happy_fakes()
    deps = make_deps(fakes)
    session = make_session(tmp_path)
    session.budget_total = 10
    result = await RingRunner(deps, session, tmp_path, make_task()).run()

    assert not result.passed
    assert result.status is TaskStatus.FAILED
    assert "budget" in result.reason.lower()


async def test_artifacts_are_recorded(tmp_path: Path):
    db = Database(tmp_path / "artifacts.sqlite3")
    await db.connect()
    repo = Repo(db)
    deps = make_deps(happy_fakes(), repo=repo)
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()

    assert result.passed
    artifacts = await repo.list_artifacts("t1")
    assert any(item["path"] == "hello.py" for item in artifacts)
    assert all(len(item["sha256"]) == 64 for item in artifacts)
    await db.close()


async def test_network_permission_denied_fails_task(tmp_path: Path):
    fakes = happy_fakes()
    fakes["specs"] = FakeLLM(
        [
            FakeTurn(
                tool_calls=[
                    fake_call(
                        "submit_spec",
                        requirements="needs network",
                        checks=CHECKS,
                        network=True,
                    )
                ],
                usage=Usage(1, 1),
            )
        ]
    )
    deps = make_deps(fakes, permissions=DenyAllPermissions())
    result = await RingRunner(deps, make_session(tmp_path), tmp_path, make_task()).run()

    assert not result.passed
    assert "network" in result.reason.lower()
