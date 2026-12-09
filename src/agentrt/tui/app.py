"""Textual TUI client for agentrt."""

from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any, ClassVar

import aiohttp
from textual.app import App, ComposeResult
from textual.message import Message
from textual.widgets import Footer, Header, Input, RichLog, Static


class LogLine(Message):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text


class AgentTUI(App):
    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; padding: 0 1; background: $boost; }
    #log { height: 1fr; border: round $primary; padding: 0 1; }
    #input { dock: bottom; }
    """

    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [("ctrl+c", "quit", "Quit")]

    def __init__(
        self,
        url: str = "ws://127.0.0.1:8787/ws",
        token: str = "",
        workspace: str = ".",
    ) -> None:
        super().__init__()
        self.url = url
        self.token = token
        self.workspace = workspace
        self.http: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self.session_id: str | None = None
        self.run_id: str | None = None
        self.pending_permission: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("connecting...", id="status")
        yield RichLog(id="log", markup=True, wrap=True)
        yield Input(
            placeholder="输入目标，或 /new <goal> /steer <text> /approve <id> /tasks /quit",
            id="input",
        )
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#input", Input).focus()
        self.run_worker(self._bootstrap(), exclusive=False, name="bootstrap")

    # ------------------------------------------------------------------ plumbing
    async def _bootstrap(self) -> None:
        try:
            self.http = aiohttp.ClientSession()
            self.ws = await self.http.ws_connect(self.url, heartbeat=30)
            self._reader = asyncio.create_task(self._read_loop())
            result = await self.call("auth.login", {"token": self.token})
            self._status(f"connected as {result.get('user_id')}  ({self.url})")
            self._log("[green]connected[/green]. 输入目标开始，或 /new <goal>")
        except Exception as exc:  # noqa: BLE001 - show the failure in the UI
            self._log(f"[red]connect failed:[/red] {exc}")

    async def _read_loop(self) -> None:
        assert self.ws is not None
        try:
            async for message in self.ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(message.data)
                except json.JSONDecodeError:
                    continue
                if "id" in data:
                    future = self._pending.pop(str(data["id"]), None)
                    if future is not None and not future.done():
                        future.set_result(data)
                elif data.get("type") == "event":
                    await self._handle_event(data.get("event") or {})
        except (aiohttp.ClientError, asyncio.CancelledError):
            return

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if self.ws is None:
            raise RuntimeError("not connected")
        request_id = str(next(self._ids))
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self.ws.send_json({"id": request_id, "method": method, "params": params or {}})
        data = await asyncio.wait_for(future, timeout=30)
        if not data.get("ok"):
            error = data.get("error") or {}
            raise RuntimeError(f"{error.get('code')}: {error.get('message')}")
        return data.get("result")

    async def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        payload = event.get("payload") or {}
        if event_type in {"agent.message_delta", "agent.turn_started", "agent.message_started"}:
            return
        if event_type == "permission.requested":
            permission_id = payload.get("permission_id")
            self.pending_permission = permission_id
            self._log(
                f"[yellow]permission requested[/yellow] id={permission_id} "
                f"kind={payload.get('kind')} detail={payload.get('detail')}\n"
                f"  /approve {permission_id}  或  /deny {permission_id}"
            )
            return
        if event_type in {"task.completed", "task.failed", "session.closed", "monitor.alert"}:
            self._log(f"[bold]{event_type}[/bold] {self._short(payload)}")
            return
        if event_type.startswith(("task.", "tool.", "replan.", "orchestrator.")):
            self._log(f"{event_type} {self._short(payload)}")

    # ------------------------------------------------------------------ logging
    def _short(self, payload: dict[str, Any]) -> str:
        text = json.dumps(payload, ensure_ascii=False)
        return text if len(text) <= 300 else text[:300] + "..."

    def _log(self, text: str) -> None:
        self.post_message(LogLine(text))

    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def on_log_line(self, message: LogLine) -> None:
        self.query_one("#log", RichLog).write(message.text, markup=True)

    # ------------------------------------------------------------------- input
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        try:
            if text.startswith("/"):
                await self._command(text)
            elif self.run_id:
                await self._steer(text)
            else:
                await self._new_task(text)
        except Exception as exc:  # noqa: BLE001 - report to UI
            self._log(f"[red]error:[/red] {exc}")

    async def _command(self, text: str) -> None:
        command, _, rest = text.partition(" ")
        command = command.lower()
        rest = rest.strip()
        if command == "/new":
            if rest:
                await self._new_task(rest)
        elif command in {"/steer", "/s"}:
            await self._steer(rest)
        elif command in {"/approve", "/deny"}:
            await self._respond_permission(rest, command == "/approve")
        elif command in {"/tasks", "/task"}:
            await self._list_tasks()
        elif command in {"/stop", "/cancel"}:
            result = await self.call(
                "task.cancel", {"session_id": self.session_id, "run_id": self.run_id}
            )
            self._log(f"cancel requested: {result}")
        elif command == "/quit":
            self.exit()
        else:
            self._log(f"unknown command: {command}")

    async def _new_task(self, goal: str) -> None:
        if self.session_id is None:
            session = await self.call(
                "session.create", {"workspace": self.workspace}
            )
            self.session_id = session["id"]
            await self.call("subscribe", {"session_id": self.session_id})
            self._status(f"session {self.session_id}  |  workspace {self.workspace}")
        result = await self.call(
            "task.submit",
            {"session_id": self.session_id, "goal": goal, "decompose": True},
        )
        self.run_id = result["run_id"]
        self._log(f"[green]submitted[/green] run={self.run_id} goal={goal}")

    async def _steer(self, text: str) -> None:
        if not text:
            self._log("usage: /steer <text>")
            return
        result = await self.call(
            "user.steer",
            {"session_id": self.session_id, "run_id": self.run_id, "text": text},
        )
        self._log(f"steer: {result}")

    async def _respond_permission(self, permission_id: str, approved: bool) -> None:
        permission_id = permission_id or (self.pending_permission or "")
        if not permission_id:
            self._log("no pending permission; usage: /approve <id>")
            return
        result = await self.call(
            "permission.respond", {"permission_id": permission_id, "approved": approved}
        )
        self.pending_permission = None
        self._log(f"permission {permission_id}: {'approved' if approved else 'denied'} {result}")

    async def _list_tasks(self) -> None:
        if not self.session_id:
            self._log("no session yet")
            return
        tasks = await self.call("task.list", {"session_id": self.session_id})
        for task in tasks:
            self._log(f"task {task['id']}  {task['status']}  {task['title']}")

    async def on_unmount(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
        if self.ws is not None:
            await self.ws.close()
        if self.http is not None:
            await self.http.close()


def run_tui(url: str, token: str, workspace: str) -> None:
    AgentTUI(url=url, token=token, workspace=workspace).run()
