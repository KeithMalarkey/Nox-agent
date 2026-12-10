"""Ring orchestration: spec -> executor -> verifier with retry routing."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..agent.loop import AgentResult
from ..events import Event, now_ms
from ..models import Artifact, Session, Spec, TaskNode, TaskStatus
from ..sandbox.base import Sandbox
from ..sandbox.local import LocalSandbox
from ..tools.base import ToolContext
from .agent_runner import run_role_agent
from .deps import RuntimeDeps
from .workspace import create_checker_snapshot, remove_snapshot, workspace_manifest

log = logging.getLogger(__name__)


@dataclass(slots=True)
class RingResult:
    passed: bool
    status: TaskStatus
    spec: Spec | None = None
    verdict: dict[str, Any] | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    tokens: int = 0
    reason: str = ""


class RingRunner:
    def __init__(
        self,
        deps: RuntimeDeps,
        session: Session,
        workspace: Path,
        task: TaskNode,
        *,
        resume: bool = False,
    ) -> None:
        self.deps = deps
        self.session = session
        self.workspace = Path(workspace)
        self.task = task
        self.resume = resume
        self._resume_executor = resume
        self.tokens = 0
        self.attempts: dict[str, int] = {"spec": 0, "executor": 0, "verifier": 0}
        self.spec: Spec | None = None
        self.verdict: dict[str, Any] | None = None
        self.failure_note = ""
        self.spec_defect = False
        self.fatal = False

    async def run(self, goal: str | None = None) -> RingResult:
        goal = goal or self.task.goal or self.task.title
        try:
            return await self._run(goal)
        except Exception as exc:  # noqa: BLE001 - any failure must mark the task
            return await self._fail(f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ phases
    async def _run(self, goal: str) -> RingResult:
        await self._set_status(TaskStatus.SPEC_WRITING)
        await self._emit("task.started", goal=goal)

        spec_attempts = 0
        while spec_attempts <= self.deps.max_spec_retries:
            spec_attempts += 1
            self.attempts["spec"] = spec_attempts
            self.spec_defect = False
            await self._set_status(TaskStatus.SPEC_WRITING)
            if self.resume and self.task.spec is not None:
                # Reuse the checkpointed spec instead of re-planning from scratch.
                spec = self.task.spec
                self.resume = False
                await self._emit("task.resumed", stage="specs")
            else:
                spec = await self._obtain_spec(goal)
            if spec is None:
                if self._budget_exhausted() or self._task_budget_exhausted():
                    return await self._fail("budget exhausted")
                if spec_attempts <= self.deps.max_spec_retries:
                    await self._emit(
                        "task.retried",
                        stage="specs",
                        attempt=spec_attempts,
                        reason=self.failure_note,
                    )
                    continue
                return await self._fail(self.failure_note or "spec failed")
            if self._budget_exhausted():
                return await self._fail("budget exhausted")

            self.spec = spec
            self.task.spec = spec
            await self._set_status(TaskStatus.SPEC_READY)
            await self._persist()
            await self._emit("task.spec_ready", spec=spec.to_dict())

            if await self._execute_and_verify():
                await self._set_status(TaskStatus.PASSED)
                await self._persist()
                await self._emit("task.completed", tokens=self.tokens)
                return self._result(True, TaskStatus.PASSED)

            if self.fatal:
                return await self._fail(self.failure_note or "fatal task error")
            if self._budget_exhausted() or self._task_budget_exhausted():
                return await self._fail("budget exhausted")
            if spec_attempts <= self.deps.max_spec_retries:
                self.failure_note = "verification still failed after executor retries; revise the spec"
                await self._emit(
                    "task.retried",
                    stage="specs",
                    attempt=spec_attempts,
                    reason=self.failure_note,
                )
                continue
            return await self._fail(self.failure_note or "verification failed")

        return await self._fail("spec retries exhausted")

    async def _obtain_spec(self, goal: str) -> Spec | None:
        prompt = (
            f"Task: {self.task.title}\n"
            f"Goal: {goal}\n"
            f"Workspace (host): {self.workspace}\n"
            f"Container workspace: /workspace\n"
            f"Depth: {self.task.depth}\n"
            "Use workspace-relative paths only; never put host absolute paths in requirements or checks.\n"
        )
        if self.failure_note:
            prompt += f"\nFeedback from the previous attempt:\n{self.failure_note}\n"
        if self._remaining_budget() <= 0:
            self.failure_note = "task budget exhausted"
            return None
        result, ctx = await run_role_agent(
            self.deps,
            self.session,
            "specs",
            prompt,
            workspace=self.workspace,
            task=self.task,
            budget_remaining=self._remaining_budget(),
        )
        self.tokens += result.usage.total
        if result.stop_reason == "budget":
            self.failure_note = "task budget exhausted while writing the spec"
            return None
        spec = ctx.extra.get("spec")
        if spec is None:
            self.failure_note = "spec agent finished without calling submit_spec"
        return spec

    async def _execute_and_verify(self) -> bool:
        assert self.spec is not None
        self.fatal = False
        image = self.spec.image or self.deps.default_image
        if self.deps.policy is not None:
            allowed, reason = self.deps.policy.check_image(image)
            if not allowed:
                self.failure_note = reason
                self.fatal = True
                return False
        network = False
        if self.spec.network:
            approved = await self.deps.permissions.request(
                "network",
                {"task": self.task.id, "image": image},
                timeout=60,
            )
            if not approved:
                self.failure_note = "network access denied"
                self.fatal = True
                return False
            network = True
        sandbox = self._make_sandbox()
        try:
            await sandbox.start(
                image=image,
                workspace=str(self.workspace),
                task_id=self.task.id,
                network=network,
            )
            for exec_attempt in range(1, self.deps.max_executor_retries + 2):
                self.attempts["executor"] = exec_attempt
                await self._set_status(TaskStatus.EXECUTING)
                if self._remaining_budget() <= 0:
                    self.failure_note = "task budget exhausted"
                    return False
                resume_exec = self._resume_executor and exec_attempt == 1
                self._resume_executor = False
                exec_result, _ = await run_role_agent(
                    self.deps,
                    self.session,
                    "executor",
                    self._executor_prompt(),
                    workspace=self.workspace,
                    task=self.task,
                    sandbox=sandbox,
                    budget_remaining=self._remaining_budget(),
                    resume=resume_exec,
                )
                self.tokens += exec_result.usage.total
                if (
                    self._budget_exhausted()
                    or self._task_budget_exhausted()
                    or exec_result.stop_reason == "budget"
                ):
                    self.failure_note = "budget exhausted during execution"
                    return False
                if exec_result.stop_reason == "aborted":
                    self.failure_note = "executor was aborted"
                    return False
                await self._persist()
                await self._emit(
                    "task.executed",
                    summary=exec_result.text[:2000],
                    tokens=exec_result.usage.total,
                )
                if exec_result.stop_reason == "error":
                    self.failure_note = "executor failed with an error"
                    await self._emit(
                        "task.retried",
                        stage="executor",
                        attempt=exec_attempt,
                        reason=self.failure_note,
                    )
                    continue

                await self._set_status(TaskStatus.VERIFYING)

                # Deterministic checks are executed by the runtime in a fresh
                # checker container, not in the executor's container and not by
                # the verifier agent. The verifier may add semantic judgement,
                # but it cannot turn a failed check into a pass.
                runtime = await self._run_spec_checks(image=image, network=network)
                await self._emit(
                    "task.checks_completed",
                    passed=runtime["passed"],
                    results=runtime.get("results", []),
                )
                if not runtime["passed"]:
                    self.verdict = runtime
                    await self._persist()
                    await self._emit("task.verified", verdict=runtime)
                    self.failure_note = self._format_verdict(runtime)
                    if self._verdict_indicates_spec_defect(runtime):
                        self.spec_defect = True
                        return False
                    await self._emit(
                        "task.retried",
                        stage="verifier",
                        attempt=exec_attempt,
                        reason=self.failure_note,
                    )
                    continue

                ver_result, ver_ctx = await run_role_agent(
                    self.deps,
                    self.session,
                    "verifier",
                    self._verifier_prompt(exec_result.text, runtime),
                    workspace=self.workspace,
                    task=self.task,
                    sandbox=sandbox,
                    extra={"spec": self.spec.to_dict()},
                    budget_remaining=self._remaining_budget(),
                    resume=resume_exec,
                )
                self.tokens += ver_result.usage.total
                self.attempts["verifier"] = self.attempts.get("verifier", 0) + 1
                if (
                    self._budget_exhausted()
                    or self._task_budget_exhausted()
                    or ver_result.stop_reason == "budget"
                ):
                    self.failure_note = "budget exhausted during verification"
                    return False

                verdict = ver_ctx.extra.get("verdict")
                if verdict is None:
                    self.failure_note = "verifier finished without calling submit_verdict"
                    await self._emit(
                        "task.retried",
                        stage="verifier",
                        attempt=exec_attempt,
                        reason=self.failure_note,
                    )
                    continue

                combined = self._combine_verdict(runtime, verdict)
                self.verdict = combined
                await self._persist()
                await self._emit("task.verified", verdict=combined)
                if combined["passed"]:
                    await self._record_artifacts(exec_result)
                    return True
                if self._verdict_indicates_spec_defect(combined):
                    self.failure_note = self._format_verdict(combined)
                    self.spec_defect = True
                    return False

                self.failure_note = self._format_verdict(combined)
                await self._emit(
                    "task.retried",
                    stage="verifier",
                    attempt=exec_attempt,
                    reason=self.failure_note,
                )
            return False
        finally:
            await sandbox.stop()

    # ------------------------------------------------------------------ prompts
    def _executor_prompt(self) -> str:
        assert self.spec is not None
        checks = json.dumps([c.to_dict() for c in self.spec.checks], ensure_ascii=False, indent=2)
        prompt = (
            f"Task: {self.task.title}\n"
            f"Workspace (host): {self.workspace}\n"
            f"Container workspace: /workspace\n"
            f"Requirements:\n{self.spec.requirements}\n\n"
            f"The verifier will run these checks:\n{checks}\n"
        )
        if self.failure_note:
            prompt += f"\nThe previous attempt failed verification:\n{self.failure_note}\nFix the implementation.\n"
        return prompt

    def _verifier_prompt(self, executor_summary: str, runtime: dict[str, Any]) -> str:
        assert self.spec is not None
        checks = json.dumps([c.to_dict() for c in self.spec.checks], ensure_ascii=False, indent=2)
        runtime_results = json.dumps(
            runtime.get("results", []), ensure_ascii=False, indent=2
        )
        return (
            f"Task: {self.task.title}\n"
            f"Workspace (host): {self.workspace}\n"
            f"Container workspace: /workspace\n"
            f"Checks:\n{checks}\n\n"
            f"Runtime check results:\n{runtime_results}\n\n"
            f"Executor summary:\n{executor_summary[:2000]}\n\n"
            "The runtime already executed the deterministic checks. Review the "
            "results and submit_verdict with one entry per check id. Do not "
            "override a failed runtime check to pass."
        )

    async def _run_spec_checks(
        self, *, image: str | None, network: bool
    ) -> dict[str, Any]:
        """Execute the spec's checks in a fresh checker sandbox."""
        assert self.spec is not None
        if self.deps.registry.get_spec("assert.run") is None:
            missing = [
                {
                    "id": "runtime",
                    "kind": "runtime",
                    "ok": False,
                    "detail": "assert.run tool is not registered",
                }
            ]
            return {"passed": False, "checks": missing, "results": missing}

        extra: dict[str, Any] = {}
        if self.deps.judge is not None:
            extra["judge"] = self.deps.judge

        checker = self._make_checker_sandbox()
        snapshot_dir: Path | None = None
        checks_workspace = self.workspace
        manifest: dict[str, Any] = {}
        try:
            if self.deps.snapshot_checker_workspace:
                snapshot_dir, manifest = create_checker_snapshot(self.workspace)
                checks_workspace = snapshot_dir
            await checker.start(
                image=image,
                workspace=str(checks_workspace),
                task_id=f"{self.task.id}-check",
                network=network,
            )
            ctx = ToolContext(
                session_id=self.session.id,
                agent_id=f"runtime_checks_{self.task.id}",
                role="verifier",
                workspace=checks_workspace,
                task_id=self.task.id,
                sandbox=checker,
                permissions=self.deps.permissions,
                bus=self.deps.bus,
                repo=self.deps.repo,
                policy=self.deps.policy,
                extra=extra,
            )
            result = await self.deps.registry.execute(
                "assert.run",
                {"checks": [check.to_dict() for check in self.spec.checks]},
                ctx,
            )
        except Exception as exc:  # noqa: BLE001 - checker failure fails closed
            detail = f"checker sandbox failed: {type(exc).__name__}: {exc}"
            failed = [{"id": "runtime", "kind": "runtime", "ok": False, "detail": detail}]
            return {"passed": False, "checks": failed, "results": failed, "error": detail}
        finally:
            try:
                await checker.stop()
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask checks
                log.warning("checker sandbox cleanup failed: %s", exc)
            if snapshot_dir is not None:
                remove_snapshot(snapshot_dir)

        if not manifest:
            manifest = workspace_manifest(self.workspace)
        if self.deps.repo is not None:
            await self.deps.repo.save_checkpoint(
                session_id=self.session.id,
                task_id=self.task.id,
                agent_id=None,
                role="task",
                turn=0,
                payload={
                    "spec": self.spec.to_dict(),
                    "workspace": manifest,
                },
            )

        data = result.data if isinstance(result.data, dict) else {}
        results = data.get("results") or []
        passed = bool(data.get("passed")) and result.ok
        return {
            "passed": passed,
            "checks": results,
            "results": results,
            "workspace_digest": manifest.get("digest"),
            "error": result.error,
        }

    @staticmethod
    def _combine_verdict(
        runtime: dict[str, Any], verifier: dict[str, Any]
    ) -> dict[str, Any]:
        """Runtime results are authoritative; the verifier can only add failures."""
        verifier_by_id = {
            str(item.get("id")): item
            for item in verifier.get("checks") or []
            if isinstance(item, dict) and item.get("id") is not None
        }
        checks: list[dict[str, Any]] = []
        for item in runtime.get("results") or []:
            check = dict(item)
            extra = verifier_by_id.get(str(check.get("id")))
            if extra is not None and not bool(extra.get("ok")):
                check["ok"] = False
                detail = str(extra.get("detail") or "").strip()
                check["detail"] = (
                    f"{check.get('detail') or ''}; verifier: {detail}".strip("; ")
                )
            checks.append(check)
        return {
            "passed": bool(runtime.get("passed")) and bool(verifier.get("passed")),
            "checks": checks,
            "runtime_passed": bool(runtime.get("passed")),
            "verifier_passed": bool(verifier.get("passed")),
            "verifier": verifier,
        }

    # ------------------------------------------------------------------ helpers
    async def _record_artifacts(self, result: AgentResult) -> None:
        if self.deps.repo is None:
            return
        root = self.workspace.resolve()
        touched: dict[str, Path] = {}
        for trace in result.tool_trace:
            if trace.get("name") not in {"fs.write", "fs.edit"} or not trace.get("ok"):
                continue
            rel = str((trace.get("args") or {}).get("path") or "")
            if not rel:
                continue
            target = (root / rel).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            if target.is_file():
                touched[rel.replace("\\", "/")] = target
        for rel, target in touched.items():
            try:
                data = target.read_bytes()
            except OSError:
                continue
            artifact = Artifact(
                path=rel,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
            )
            await self.deps.repo.add_artifact(
                artifact,
                session_id=self.session.id,
                task_id=self.task.id,
            )
            await self._emit(
                "artifact.created",
                path=rel,
                sha256=artifact.sha256,
                size=artifact.size,
            )

    def _make_sandbox(self) -> Sandbox:
        if self.deps.sandbox_factory is not None:
            return self.deps.sandbox_factory(self.session.id, self.task, self.spec)
        return LocalSandbox(self.workspace)

    def _make_checker_sandbox(self) -> Sandbox:
        if self.deps.checker_sandbox_factory is not None:
            return self.deps.checker_sandbox_factory(self.session.id, self.task, self.spec)
        checker_task = replace(self.task, id=f"{self.task.id}-check")
        if self.deps.sandbox_factory is not None:
            return self.deps.sandbox_factory(self.session.id, checker_task, self.spec)
        return LocalSandbox(self.workspace)

    def _budget_exhausted(self) -> bool:
        return self.session.budget_used >= self.session.budget_total

    def _task_budget_exhausted(self) -> bool:
        return self.tokens >= self.deps.task_token_budget

    def _remaining_budget(self) -> int:
        session_left = max(0, self.session.budget_total - self.session.budget_used)
        task_left = max(0, self.deps.task_token_budget - self.tokens)
        return min(session_left, task_left)

    async def _set_status(self, status: TaskStatus) -> None:
        self.task.status = status
        self.task.updated_at = now_ms()

    async def _persist(self) -> None:
        self.task.updated_at = now_ms()
        if self.deps.repo is not None:
            await self.deps.repo.upsert_task(self.session.id, self.task)

    async def _emit(self, event_type: str, **payload: Any) -> None:
        await self.deps.bus.publish(
            Event(
                type=event_type,
                session_id=self.session.id,
                task_id=self.task.id,
                payload=payload,
            )
        )

    async def _fail(self, reason: str) -> RingResult:
        self.failure_note = reason
        await self._set_status(TaskStatus.FAILED)
        await self._persist()
        await self._emit("task.failed", reason=reason, tokens=self.tokens)
        return self._result(False, TaskStatus.FAILED, reason)

    def _result(self, passed: bool, status: TaskStatus, reason: str = "") -> RingResult:
        return RingResult(
            passed=passed,
            status=status,
            spec=self.spec,
            verdict=self.verdict,
            attempts=dict(self.attempts),
            tokens=self.tokens,
            reason=reason,
        )

    @staticmethod
    def _verdict_indicates_spec_defect(verdict: dict[str, Any]) -> bool:
        markers = (
            "malformed check",
            "missing cmd",
            "unknown check kind",
            "spec provides kind",
            "spec defect",
            "missing required",
        )
        for check in verdict.get("checks") or []:
            detail = str(check.get("detail") or "").lower()
            if any(marker in detail for marker in markers):
                return True
        return False

    @staticmethod
    def _format_verdict(verdict: dict[str, Any]) -> str:
        lines: list[str] = []
        for check in verdict.get("checks") or []:
            mark = "PASS" if check.get("ok") else "FAIL"
            lines.append(f"- {check.get('id')}: {mark} {check.get('detail') or ''}".rstrip())
        verifier = verdict.get("verifier")
        if isinstance(verifier, dict) and not verifier.get("passed"):
            for check in verifier.get("checks") or []:
                if not check.get("ok"):
                    lines.append(
                        f"- verifier {check.get('id')}: FAIL {check.get('detail') or ''}".rstrip()
                    )
        return "\n".join(lines) or "verification failed"
