"""CLI entry point: demo / demo-ring / run / initdb / serve / tui."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from .agent.loop import Agent, AgentOptions
from .config import load_config
from .events import Event, EventBus
from .llm.base import Usage
from .llm.fake import FakeLLM, FakeTurn, fake_call
from .llm.openai import OpenAICompatibleClient
from .runtime.budget import BudgetLedger, TokenBucket
from .runtime.deps import RuntimeDeps
from .runtime.session import SessionRunner
from .sandbox.factory import create_sandbox
from .storage.db import Database
from .storage.repo import Repo
from .tools.base import AllowAllPermissions, ToolContext
from .tools.builtin import ROLE_TOOLS, build_registry


async def _printer(event: Event) -> None:
    if event.type == "agent.message_delta" or event.type.startswith("agent.turn_"):
        return
    if event.type in {"agent.message_started", "agent.message_completed"}:
        return
    payload = json.dumps(event.payload, ensure_ascii=False)
    if len(payload) > 240:
        payload = payload[:240] + "..."
    print(f"{event.type:<28} {payload}")


async def _demo() -> int:
    workspace = Path(tempfile.mkdtemp(prefix="nox-demo-"))
    bus = EventBus()
    bus.subscribe(_printer)

    registry = build_registry()
    llm = FakeLLM(
        [
            FakeTurn(
                text="Writing hello.py.",
                tool_calls=[
                    fake_call("fs.write", path="hello.py", content="print('hello from nox')\n")
                ],
                usage=Usage(prompt_tokens=120, completion_tokens=30),
            ),
            FakeTurn(text="Done. Created hello.py.", usage=Usage(prompt_tokens=80, completion_tokens=12)),
        ]
    )

    async def emit(event_type: str, payload: dict) -> None:
        await bus.publish(
            Event(
                type=event_type,
                session_id="ses_demo",
                agent_id="agent_demo",
                role="executor",
                payload=payload,
            )
        )

    agent = Agent(
        agent_id="agent_demo",
        role="executor",
        session_id="ses_demo",
        llm=llm,
        registry=registry,
        tool_names=ROLE_TOOLS["executor"],
        system_prompt="You are a demo executor.",
        model="fake",
        options=AgentOptions(max_turns=5),
        emit=emit,
    )
    ctx = ToolContext(
        session_id="ses_demo",
        agent_id="agent_demo",
        role="executor",
        workspace=workspace,
        permissions=AllowAllPermissions(),
        bus=bus,
    )
    result = await agent.run("Create hello.py", ctx, task_brief="Create hello.py that prints a greeting.")
    await asyncio.sleep(0.05)

    print("-" * 60)
    print(f"workspace : {workspace}")
    print(f"stop      : {result.stop_reason}")
    print(f"tokens    : {result.usage.total}")
    target = workspace / "hello.py"
    print(f"hello.py  : {'created' if target.exists() else 'missing'}")
    return 0 if result.stop_reason == "completed" and target.exists() else 1


async def _demo_e2e() -> int:
    from .runtime.global_scheduler import GlobalScheduler

    workspace = Path(tempfile.mkdtemp(prefix="nox-e2e-"))
    db = Database(Path(tempfile.mkdtemp(prefix="nox-e2e-db-")) / "e2e.sqlite3")
    await db.connect()
    repo = Repo(db)
    bus = EventBus(sink=repo.append_event)
    bus.subscribe(_printer)

    plan = {
        "root": "a",
        "nodes": [
            {"id": "a", "title": "A", "goal": "write out.txt"},
            {"id": "b", "title": "B", "goal": "write out.txt"},
            {"id": "c", "title": "C", "goal": "write out.txt", "deps": ["a", "b"]},
        ],
    }
    checks = [{"id": "exists", "kind": "file_exists", "path": "out.txt"}]

    def factory(role: str):
        if role == "decomposer":
            return FakeLLM(
                [FakeTurn(tool_calls=[fake_call("submit_plan", **plan)], usage=Usage(5, 5))]
            )
        if role == "specs":
            return FakeLLM(
                [
                    FakeTurn(
                        tool_calls=[
                            fake_call(
                                "submit_spec",
                                requirements="write out.txt",
                                checks=checks,
                            )
                        ],
                        usage=Usage(5, 5),
                    )
                ]
            )
        if role == "executor":
            return FakeLLM(
                [
                    FakeTurn(
                        tool_calls=[fake_call("fs.write", path="out.txt", content="x")],
                        usage=Usage(5, 5),
                    ),
                    FakeTurn(text="done", usage=Usage(5, 5)),
                ]
            )
        return FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("submit_verdict", checks=[{"id": "exists", "ok": True}])
                    ],
                    usage=Usage(5, 5),
                )
            ]
        )

    scheduler = GlobalScheduler(2, 1)
    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=factory,
        repo=repo,
    )
    runner = SessionRunner(
        deps,
        workspace,
        budget_total=100_000,
        max_concurrent=2,
        scheduler=scheduler,
    )
    session = await runner.start("create out.txt in three steps")
    await asyncio.sleep(0.05)

    tasks = await repo.list_tasks(session.id)
    print("-" * 60)
    print(f"session   : {session.id}")
    print(f"status    : {session.status.value}")
    for task in tasks:
        print(f"task {task.id}: {task.status.value:<10} {task.title}")
    print(f"scheduler : {scheduler.snapshot()}")
    target = workspace / "out.txt"
    print(f"out.txt   : {'created' if target.exists() else 'missing'}")
    print(f"tokens    : {session.budget_used}")
    ok = (
        len(tasks) == 3
        and all(task.status.value == "done" for task in tasks)
        and target.exists()
    )
    await db.close()
    return 0 if ok else 1


async def _demo_ring() -> int:
    workspace = Path(tempfile.mkdtemp(prefix="nox-ring-"))
    db = Database(Path(tempfile.mkdtemp(prefix="nox-db-")) / "ring.sqlite3")
    await db.connect()
    repo = Repo(db)
    bus = EventBus(sink=repo.append_event)
    bus.subscribe(_printer)

    checks = [
        {"id": "hello-exists", "kind": "file_exists", "path": "hello.py"},
        {"id": "greeting", "kind": "file_contains", "path": "hello.py", "pattern": "hello"},
    ]
    fakes = {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="Create hello.py that prints 'hello'.",
                            checks=checks,
                            image="python:3.12-slim",
                        )
                    ],
                    usage=Usage(100, 20),
                )
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("fs.write", path="hello.py", content="print('hello')\n")
                    ],
                    usage=Usage(100, 20),
                ),
                FakeTurn(text="Created hello.py.", usage=Usage(50, 10)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_verdict",
                            checks=[
                                {"id": "hello-exists", "ok": True, "detail": "exists"},
                                {"id": "greeting", "ok": True, "detail": "contains hello"},
                            ],
                            summary="all checks passed",
                        )
                    ],
                    usage=Usage(60, 10),
                ),
            ]
        ),
    }

    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=lambda role: fakes[role],
        repo=repo,
    )
    runner = SessionRunner(deps, workspace, budget_total=100_000)
    session = await runner.start("Create hello.py that prints hello", decompose=False)
    await asyncio.sleep(0.05)

    print("-" * 60)
    print(f"workspace : {workspace}")
    print(f"session   : {session.id}")
    print(f"status    : {session.status.value}")
    print(f"tokens    : {session.budget_used}")
    print(f"hello.py  : {'created' if (workspace / 'hello.py').exists() else 'missing'}")
    tasks = await repo.list_tasks(session.id)
    for task in tasks:
        print(f"task {task.id}: {task.status.value}")
    await db.close()
    ok = (workspace / "hello.py").exists() and all(t.status.value == "done" for t in tasks)
    return 0 if ok else 1


async def _run(
    goal: str,
    workspace_arg: str,
    budget: int | None,
    config_path: str | None,
    decompose: bool = True,
) -> int:
    config = load_config(config_path)
    if not config.llm.api_key():
        print(f"missing API key: set {config.llm.api_key_env} or edit config.toml")
        return 2

    workspace = Path(workspace_arg).resolve()
    from .guardrails.policy import PolicyEngine

    policy = PolicyEngine(config.guardrails)
    allowed, reason = policy.check_workspace(workspace)
    if not allowed:
        print(f"workspace rejected: {reason}")
        return 2
    workspace.mkdir(parents=True, exist_ok=True)

    db = Database(config.db_path())
    await db.connect()
    repo = Repo(db)
    bus = EventBus(sink=repo.append_event)
    bus.subscribe(_printer)

    llm = OpenAICompatibleClient(config.llm)

    def sandbox_factory(session_id, task, spec):
        return create_sandbox(config.sandbox, workspace, task.id, session_id)

    def checker_sandbox_factory(session_id, task, spec):
        return create_sandbox(config.sandbox, workspace, f"{task.id}-check", session_id)

    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=lambda role: llm,
        models=config.models,
        repo=repo,
        budget=BudgetLedger(repo),
        rate_limiter=(
            TokenBucket(
                config.budget.rate_burst_tokens,
                config.budget.rate_tokens_per_sec,
            )
            if config.budget.rate_tokens_per_sec > 0
            and config.budget.rate_burst_tokens > 0
            else None
        ),
        budget_ttl_ms=config.budget.reservation_ttl_seconds * 1000,
        sandbox_factory=sandbox_factory,
        checker_sandbox_factory=checker_sandbox_factory,
        snapshot_checker_workspace=config.sandbox.snapshot_checker_workspace,
        options=AgentOptions(
            max_turns=config.agent.max_turns,
            max_tool_calls_per_turn=config.agent.max_tool_calls_per_turn,
            keep_turns=config.agent.keep_turns,
            max_context_chars=config.agent.max_context_chars,
            max_output_tokens=config.agent.max_output_tokens,
            compact_threshold=config.agent.compact_threshold,
            max_tool_output_chars=config.agent.max_tool_output_chars,
        ),
        max_executor_retries=3,
        max_spec_retries=2,
        max_depth=config.max_depth(),
        default_image=config.sandbox.default_image,
        task_token_budget=config.budget.task_tokens,
        policy=policy,
    )
    from .runtime.global_scheduler import GlobalScheduler

    scheduler = GlobalScheduler(
        config.scheduler.max_concurrent, config.scheduler.reserved_normal
    )
    runner = SessionRunner(
        deps,
        workspace,
        budget_total=budget or config.budget.default_session_tokens,
        max_concurrent=config.scheduler.max_concurrent,
        scheduler=scheduler,
    )
    session = await runner.start(goal, decompose=decompose)
    await asyncio.sleep(0.05)

    tasks = await repo.list_tasks(session.id)
    done = sum(1 for task in tasks if task.status.value == "done")
    print("-" * 60)
    print(f"session : {session.id}")
    print(f"status  : {session.status.value}")
    print(f"tasks   : {done}/{len(tasks)} done")
    print(f"tokens  : {session.budget_used}/{session.budget_total}")
    await db.close()
    return 0 if tasks and done == len(tasks) else 1


async def _initdb(path: str) -> int:
    db = Database(path)
    await db.connect()
    await db.close()
    print(f"initialized {Path(path).resolve()}")
    return 0


async def _archive(session_id: str, config_path: str | None) -> int:
    from .storage.archive import archive_session

    config = load_config(config_path)
    db = Database(config.db_path())
    await db.connect()
    repo = Repo(db)
    try:
        path = await archive_session(db, repo, session_id)
        print(f"archived {session_id} -> {path}")
        return 0
    finally:
        await db.close()


async def _compact(session_id: str, config_path: str | None, max_chars: int) -> int:
    from .storage.archive import compact_session

    config = load_config(config_path)
    db = Database(config.db_path())
    await db.connect()
    repo = Repo(db)
    try:
        changed = await compact_session(repo, session_id, max_payload_chars=max_chars)
        print(f"compacted {changed} event(s) in {session_id}")
        return 0
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nox", description="Event-driven multi-agent runtime")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("demo", help="offline single-agent demo with a scripted LLM")
    sub.add_parser("demo-ring", help="offline spec/executor/verifier ring demo")
    sub.add_parser("demo-e2e", help="offline multi-task DAG demo")
    run = sub.add_parser("run", help="run a goal with the real LLM")
    run.add_argument("goal")
    run.add_argument("--workspace", default=".")
    run.add_argument("--budget", type=int, default=None)
    run.add_argument("--config", default=None)
    run.add_argument("--no-decompose", action="store_true")

    initdb = sub.add_parser("initdb", help="create the SQLite database")
    initdb.add_argument("--path", default="data/nox.sqlite3")

    archive = sub.add_parser("archive", help="archive a session's events to a separate file")
    archive.add_argument("session_id")
    archive.add_argument("--config", default=None)

    compact = sub.add_parser("compact", help="truncate oversized event payloads")
    compact.add_argument("session_id")
    compact.add_argument("--max-chars", type=int, default=4000)
    compact.add_argument("--config", default=None)

    serve = sub.add_parser("serve", help="start the WebSocket server")
    serve.add_argument("--config", default=None)

    tui = sub.add_parser("tui", help="start the terminal client")
    tui.add_argument("--config", default=None)
    tui.add_argument("--token", default="")
    tui.add_argument("--workspace", default=".")

    args = parser.parse_args(argv)
    if args.command == "demo":
        return asyncio.run(_demo())
    if args.command == "demo-ring":
        return asyncio.run(_demo_ring())
    if args.command == "demo-e2e":
        return asyncio.run(_demo_e2e())
    if args.command == "run":
        return asyncio.run(
            _run(
                args.goal,
                args.workspace,
                args.budget,
                args.config,
                decompose=not args.no_decompose,
            )
        )
    if args.command == "initdb":
        return asyncio.run(_initdb(args.path))
    if args.command == "archive":
        return asyncio.run(_archive(args.session_id, args.config))
    if args.command == "compact":
        return asyncio.run(_compact(args.session_id, args.config, args.max_chars))
    if args.command == "serve":
        from .server.app import run_server

        run_server(load_config(args.config))
        return 0
    if args.command == "tui":
        from .tui.app import run_tui

        config = load_config(args.config)
        url = f"ws://{config.server.host}:{config.server.port}/ws"
        run_tui(url, args.token, args.workspace)
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
