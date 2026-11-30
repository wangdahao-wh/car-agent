"""单进程运行管理：注册、并发控制、停止和 checkpoint 恢复。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from langgraph.types import Command

from src.memory import sessions

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {"running", "stopping"}
_PAUSED_STATUSES = {"awaiting_web_confirm", "awaiting_clarify"}


@dataclass
class RunRecord:
    session_id: str
    run_id: str
    status: str
    baseline: dict[str, Any]
    task: asyncio.Task | None = None
    stop_requested: bool = False
    result: dict | None = None
    error: BaseException | None = None
    stage: str = "registered"


class RunManager:
    """管理每个 session 的当前或最近一次运行。"""

    def __init__(self, graph):
        self.graph = graph
        self._records: dict[str, RunRecord] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._deleted: set[str] = set()
        self._accepting = True

    @staticmethod
    def _config(session_id: str) -> dict:
        return {"configurable": {"thread_id": session_id}}

    def _lock(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    @staticmethod
    def _baseline(
        session_id: str,
        messages: list,
        user_id: str = "default",
        vehicle_memory: dict | None = None,
    ) -> dict:
        """停止后只保留稳定字段、车型记忆和本轮用户消息。"""
        return {
            "session_id": session_id,
            "user_id": user_id,
            "messages": list(messages),
            "vehicle_memory": vehicle_memory,
            "effective_vehicle": None,
            "explicit_vehicle": None,
            "run_id": "",
            "raw_input": "",
            "intent": "",
            "rewrite_query": "",
            "agree_web": False,
            "pending_web": [],
            "await_clarify": False,
            "clarify_options": [],
            "incident_brief": None,
            "rag_result": None,
            "web_result": None,
            "safety_verdict": None,
            "answer": "",
            "sources": [],
            "await_web_confirm": False,
        }

    @staticmethod
    def _interrupts(snapshot, kind: str) -> list:
        interrupts = []
        for task in snapshot.tasks or []:
            for item in task.interrupts or []:
                value = item.value or {}
                if isinstance(value, dict) and value.get("type") == kind:
                    interrupts.append(item)
        return interrupts

    @staticmethod
    def _web_interrupts(snapshot) -> list:
        return RunManager._interrupts(snapshot, "web_confirm")

    @staticmethod
    def _clarify_interrupts(snapshot) -> list:
        return RunManager._interrupts(snapshot, "clarify")

    @staticmethod
    def _interrupt_payload(result: dict) -> dict | None:
        interrupts = result.get("__interrupt__")
        if not interrupts:
            return None
        return interrupts[0].value

    def _title(self, session_id: str) -> str:
        meta = sessions.get_session(session_id)
        return (meta or {}).get("title", "")

    def _payload(self, record: RunRecord, status: str, result: dict | None = None) -> dict:
        result = result or {}
        return {
            "session_id": record.session_id,
            "run_id": record.run_id,
            "status": status,
            "title": self._title(record.session_id),
            "intent": result.get("intent") or "",
            "answer": result.get("answer") or "",
            "sources": result.get("sources") or [],
            "await_web_confirm": bool(result.get("await_web_confirm")),
            "await_clarify": bool(result.get("await_clarify")),
            "clarify_options": result.get("clarify_options") or [],
            "pending_web": result.get("pending_web") or [],
        }

    def _stopped_payload(self, record: RunRecord) -> dict:
        return self._payload(record, "stopped")

    def _ensure_session(self, session_id: str, title_hint: str) -> None:
        if sessions.get_session(session_id) is None:
            sessions.create_session(session_id, title_hint[:20])
        else:
            sessions.touch(session_id)

    async def _restore_baseline(self, record: RunRecord) -> None:
        """通过公共 finish 节点写成终止 checkpoint，并验证不变量。"""
        config = self._config(record.session_id)
        snapshot = await self.graph.aget_state(config)
        current_memory = (snapshot.values or {}).get("vehicle_memory")
        if current_memory is not None:
            record.baseline["vehicle_memory"] = current_memory
        await self.graph.aupdate_state(config, record.baseline, as_node="finish")
        snapshot = await self.graph.aget_state(config)
        if snapshot.next or any(task.interrupts for task in snapshot.tasks or []):
            raise RuntimeError("checkpoint 仍存在待执行节点或 interrupt")
        logger.info(
            "checkpoint restored session_id=%s run_id=%s",
            record.session_id,
            record.run_id,
        )

    async def _restore_protected(self, record: RunRecord) -> None:
        """清理阶段忽略重复 cancel，直到数据库恢复成功或明确失败。"""
        cleanup = asyncio.create_task(self._restore_baseline(record))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()

    async def _append_assistant(self, record: RunRecord, result: dict) -> None:
        config = self._config(record.session_id)
        snapshot = await self.graph.aget_state(config)
        current = list((snapshot.values or {}).get("messages") or [])
        assistant_msg = {
            "role": "assistant",
            "content": result.get("answer") or "",
            "sources": result.get("sources") or [],
        }
        await self.graph.aupdate_state(config, {"messages": current + [assistant_msg]})

    async def _invoke_and_persist(self, record: RunRecord, resume: bool | dict | None) -> dict:
        if record.stop_requested:
            raise asyncio.CancelledError

        config = self._config(record.session_id)
        record.stage = "graph"
        if resume is None:
            # 新启动：从 START 节点开始执行，result 由 start() 保证非空
            assert record.result is not None, "新启动任务的 result 必须存在"
            invoke_input = {
                **record.baseline,
                "run_id": record.run_id,
                "raw_input": record.result.pop("raw_input"),
            }
            result = await self.graph.ainvoke(invoke_input, config)
        else:
            # HITL 续跑：从 checkpoint 中断点恢复执行
            result = await self.graph.ainvoke(Command(resume=resume), config)

        if record.stop_requested:
            raise asyncio.CancelledError

        interrupt = self._interrupt_payload(result)
        if interrupt is not None:
            kind = interrupt.get("type")
            if kind == "web_confirm":
                status = "awaiting_web_confirm"
                stage = "web_confirm"
                paused = {
                    "await_web_confirm": True,
                    "pending_web": interrupt.get("pending_web") or [],
                }
            elif kind == "clarify":
                status = "awaiting_clarify"
                stage = "clarify"
                paused = {
                    "await_clarify": True,
                    "clarify_options": interrupt.get("clarify_options") or [],
                }
            else:
                raise RuntimeError(f"未知 interrupt 类型: {kind!r}")
            record.status = status
            record.stage = stage
            record.result = self._payload(
                record,
                status,
                {
                    "intent": result.get("intent") or "",
                    "answer": interrupt.get("answer") or "",
                    "sources": interrupt.get("sources") or [],
                    **paused,
                },
            )
            logger.info(
                "HITL interrupted session_id=%s run_id=%s type=%s",
                record.session_id,
                record.run_id,
                kind,
            )
            return record.result

        if result.get("intent") != "session":
            record.stage = "assistant"
            await self._append_assistant(record, result)

        if record.stop_requested:
            raise asyncio.CancelledError

        sessions.touch(record.session_id)
        record.status = "completed"
        record.stage = "completed"
        record.result = self._payload(record, "completed", result)
        logger.info(
            "run completed session_id=%s run_id=%s",
            record.session_id,
            record.run_id,
        )
        return record.result

    async def _stop_worker(self, record: RunRecord) -> dict:
        record.status = "stopping"
        record.stage = "checkpoint"
        try:
            await self._restore_protected(record)
        except Exception as exc:
            record.status = "failed"
            record.error = exc
            logger.exception(
                "stop cleanup failed session_id=%s run_id=%s",
                record.session_id,
                record.run_id,
            )
            raise HTTPException(status_code=500, detail="停止清理失败") from exc

        record.status = "stopped"
        record.stage = "stopped"
        record.result = self._stopped_payload(record)
        logger.info(
            "run stopped session_id=%s run_id=%s",
            record.session_id,
            record.run_id,
        )
        return record.result

    async def _fail_worker(self, record: RunRecord, exc: Exception) -> None:
        record.stage = "checkpoint"
        try:
            await self._restore_protected(record)
        except Exception as cleanup_exc:
            record.status = "failed"
            record.error = cleanup_exc
            logger.exception(
                "failure cleanup failed session_id=%s run_id=%s",
                record.session_id,
                record.run_id,
            )
            raise HTTPException(status_code=500, detail="异常后的 checkpoint 清理失败") from cleanup_exc
        record.status = "failed"
        record.error = exc
        record.stage = "failed"
        logger.error(
            "run failed session_id=%s run_id=%s error=%s",
            record.session_id,
            record.run_id,
            exc,
        )
        raise exc

    async def _worker(self, record: RunRecord, resume: bool | dict | None) -> dict:
        try:
            return await self._invoke_and_persist(record, resume)
        except asyncio.CancelledError:
            return await self._stop_worker(record)
        except Exception as exc:
            await self._fail_worker(record, exc)
            raise

    @staticmethod
    def _observe_task(task: asyncio.Task) -> None:
        # 浏览器断开后仍读取异常，避免 worker 异常无人收口。
        if not task.cancelled():
            task.exception()

    def _new_worker(self, record: RunRecord, resume: bool | dict | None) -> None:
        record.task = asyncio.create_task(self._worker(record, resume))
        record.task.add_done_callback(self._observe_task)

    async def _recover_locked(self, session_id: str) -> RunRecord | None:
        """在 session 临界区内从 checkpoint 重建暂停或异常中断的运行。

        调用方必须已持有该 session 的锁（start / resume / stop / get_session /
        delete 都在锁内调用），否则恢复与注册会并发写同一个 thread 的 checkpoint。

        恢复优先级：
        1. 内存记录仍活跃（running / stopping）→ 直接复用，不再读 checkpoint。
        2. checkpoint 存在 web_confirm interrupt → 重建 awaiting_web_confirm 记录，
           不启动 worker，等待前端复用原 run_id 调用 resume 或 stop。
        3. checkpoint 有 next 但没有可恢复的 interrupt → 进程异常退出遗留的未完成
           运行，按"取消本轮"收口成 baseline，不让下一次提问续跑旧节点。
        4. 其余情况返回内存中的旧记录（completed / stopped / failed）或 None（idle）。
        """
        # 活跃运行由自己的 worker 推进，任何 API 都不应重建它，直接短路返回。
        existing = self._records.get(session_id)
        if existing is not None and existing.status in _ACTIVE_STATUSES:
            return existing

        # 进程重启后内存注册表为空，checkpoint 才是唯一可信来源。
        snapshot = await self.graph.aget_state(self._config(session_id))
        values = snapshot.values or {}
        # 两类 HITL 都从 checkpoint 恢复原 run_id 和暂停载荷。
        web_interrupts = self._web_interrupts(snapshot)
        clarify_interrupts = self._clarify_interrupts(snapshot)
        interrupts = web_interrupts or clarify_interrupts

        # 分支 1：HITL 暂停中。只重建记录，worker 由用户 resume 时再启动。
        if interrupts:
            run_id = values.get("run_id")
            if not run_id:
                raise HTTPException(status_code=500, detail="暂停 checkpoint 缺少 run_id")
            is_web = bool(web_interrupts)
            status = "awaiting_web_confirm" if is_web else "awaiting_clarify"
            stage = "web_confirm" if is_web else "clarify"
            if existing is not None and existing.status in _PAUSED_STATUSES:
                if existing.run_id != run_id or existing.status != status:
                    raise HTTPException(status_code=500, detail="暂停运行与 checkpoint 不一致")
                return existing
            record = RunRecord(
                session_id=session_id,
                run_id=run_id,
                status=status,
                baseline=self._baseline(
                    session_id,
                    values.get("messages") or [],
                    values.get("user_id") or "default",
                    values.get("vehicle_memory"),
                ),
                stage=stage,
            )
            payload = interrupts[0].value or {}
            paused = (
                {
                    "await_web_confirm": True,
                    "pending_web": payload.get("pending_web") or [],
                }
                if is_web
                else {
                    "await_clarify": True,
                    "clarify_options": payload.get("clarify_options") or [],
                }
            )
            record.result = self._payload(
                record,
                status,
                {
                    "answer": payload.get("answer") or "",
                    "sources": payload.get("sources") or [],
                    **paused,
                },
            )
            self._records[session_id] = record
            logger.info(
                "HITL recovered session_id=%s run_id=%s type=%s",
                session_id,
                run_id,
                payload.get("type"),
            )
            return record

        # 分支 2：有 next 却没有可恢复的 interrupt = 上次进程异常中断（含节点执行
        # 中崩溃、节点抛异常）。按既定语义"取消本轮"：清空中间结果，只保留历史
        # 消息和本轮用户消息，下一次 start 从 START 重新执行整张图。
        if snapshot.next:
            run_id = values.get("run_id")
            if not run_id:
                raise HTTPException(status_code=500, detail="未完成 checkpoint 缺少 run_id")
            record = RunRecord(
                session_id=session_id,
                run_id=run_id,
                status="stopping",
                baseline=self._baseline(
                    session_id,
                    values.get("messages") or [],
                    values.get("user_id") or "default",
                    values.get("vehicle_memory"),
                ),
                # 预置停止标记：_stop_worker 不再依赖外部 cancel 触发。
                stop_requested=True,
            )
            self._records[session_id] = record
            # 同步收口，确保返回 stopped 时 checkpoint 已无 next 和 interrupt。
            await self._stop_worker(record)
            return record

        # 分支 3：内存说在等确认，checkpoint 却没有 interrupt —— 两边漂移，
        # 说明 checkpoint 被清理或被人为改写，按不可恢复错误暴露。
        if existing is not None and existing.status in _PAUSED_STATUSES:
            raise HTTPException(status_code=500, detail="暂停运行缺少 checkpoint interrupt")
        # 没有待恢复的运行：可能是 completed / stopped / failed 的旧记录，或 None。
        return existing

    def _ensure_accepting(self, session_id: str) -> None:
        if not self._accepting or session_id in self._deleted:
            raise HTTPException(status_code=409, detail="会话当前不接受新任务")

    async def start(self, session_id: str, run_id: str, message: str) -> RunRecord:
        async with self._lock(session_id):
            self._ensure_accepting(session_id)
            previous = await self._recover_locked(session_id)
            if previous is not None and previous.status in _ACTIVE_STATUSES | _PAUSED_STATUSES:
                raise HTTPException(status_code=409, detail="当前会话仍有进行中的任务")

            self._ensure_session(session_id, message)
            snapshot = await self.graph.aget_state(self._config(session_id))
            values = snapshot.values or {}
            history = list(values.get("messages") or [])
            baseline = self._baseline(
                session_id,
                history + [{"role": "user", "content": message}],
                values.get("user_id") or "default",
                values.get("vehicle_memory"),
            )
            record = RunRecord(
                session_id=session_id,
                run_id=run_id,
                status="running",
                baseline=baseline,
                result={"raw_input": message},
            )
            self._records[session_id] = record
            self._new_worker(record, resume=None)
            logger.info(
                "run registered session_id=%s run_id=%s", session_id, run_id
            )
            return record

    @staticmethod
    def _clarify_choice(record: RunRecord, answer: str) -> dict:
        """把封闭选项回答映射回结构化车型。"""
        normalized = "".join(answer.split()).casefold()
        matches = []
        for vehicle in (record.result or {}).get("clarify_options") or []:
            label = f"{vehicle.get('brand', '')}{vehicle.get('model', '')}"
            model = str(vehicle.get("model") or "")
            if normalized in {
                "".join(label.split()).casefold(),
                "".join(model.split()).casefold(),
            }:
                matches.append(vehicle)
        if len(matches) != 1:
            raise HTTPException(status_code=400, detail="请从给定车型选项中选择")
        return dict(matches[0])

    async def resume(
        self,
        session_id: str,
        run_id: str,
        web_confirm: bool | None = None,
        clarify_answer: str | None = None,
    ) -> RunRecord:
        async with self._lock(session_id):
            self._ensure_accepting(session_id)
            if (web_confirm is None) == (clarify_answer is None):
                raise HTTPException(status_code=400, detail="续跑参数必须且只能提供一种")
            record = await self._recover_locked(session_id)
            if record is not None and record.run_id != run_id:
                raise HTTPException(status_code=409, detail="run_id 与当前运行不匹配")

            expected = "awaiting_web_confirm" if web_confirm is not None else "awaiting_clarify"
            if record is None or record.status != expected:
                raise HTTPException(status_code=400, detail="当前任务不等待该类型的确认")
            resume_value: bool | dict
            if web_confirm is not None:
                resume_value = web_confirm
            else:
                assert clarify_answer is not None
                resume_value = self._clarify_choice(record, clarify_answer)
                # 用户已明确确认车型，即使随后停止，本轮选择也保留为稳定记忆和用户消息。
                record.baseline["vehicle_memory"] = dict(resume_value)
                record.baseline["messages"] = list(record.baseline.get("messages") or []) + [
                    {"role": "user", "content": clarify_answer}
                ]

            record.status = "running"
            record.stage = "resume"
            record.stop_requested = False
            record.error = None
            self._new_worker(record, resume=resume_value)
            logger.info(
                "run resumed session_id=%s run_id=%s type=%s",
                session_id,
                run_id,
                expected,
            )
            return record

    async def stop(self, session_id: str, run_id: str) -> dict:
        """停止指定 run_id 的运行，等待 worker 完成清理后返回终态。

        停止语义：取消本轮回答，清空中间结果，保留历史消息和本轮用户消息。
        不支持"断点续传"，下次 start 会从 START 重新执行整张图。

        状态处理：
        - running/stopping：只 cancel 一次，释放锁后 shield 等待 worker 自己收口。
        - awaiting_web_confirm：锁内同步调用 _stop_worker 清理 interrupt。
        - completed/stopped：幂等返回当前状态。
        - failed：拒绝停止（409），避免与异常处理冲突。

        返回保证：status 为 stopped 时 checkpoint 已无 next 和 interrupt，可立即 start。
        """
        task = None
        # === 锁内阶段：设置停止标记、触发 cancel、获取 task 引用 ===
        async with self._lock(session_id):
            # 进程重启后先恢复内存状态（可能触发异常中断的自动收口）。
            record = await self._recover_locked(session_id)
            if record is None:
                raise HTTPException(status_code=404, detail="未找到运行记录")
            if record.run_id != run_id:
                raise HTTPException(status_code=409, detail="run_id 与当前运行不匹配")

            # 分支 1：活跃运行（running / stopping）→ cancel 后锁外等待。
            if record.status in _ACTIVE_STATUSES:
                if not record.stop_requested:
                    # 只 cancel 一次：重复调用 stop 不会重复 cancel 同一个 task。
                    record.stop_requested = True
                    record.status = "stopping"
                    if record.task is not None:
                        record.task.cancel()
                    logger.info(
                        "stop requested session_id=%s run_id=%s", session_id, run_id
                    )
                task = record.task  # 保存引用，锁外 shield 等待
            # 分支 2：HITL 暂停中 → 锁内同步清理（无并发 worker）。
            elif record.status in _PAUSED_STATUSES:
                record.stop_requested = True
                await self._stop_worker(record)  # 同步收口，退出锁时已是 stopped
            # 分支 3：已失败 → 拒绝停止，避免与 _fail_worker 的清理冲突。
            elif record.status == "failed":
                raise HTTPException(status_code=409, detail="本轮任务已失败")

            # 分支 2/3 或重复停止：已经是终态，直接返回。
            if task is None:
                return {"session_id": session_id, "run_id": run_id, "status": record.status}

        # === 锁外阶段：shield 等待 worker 自己完成 checkpoint 清理 ===
        # shield 确保本请求被 HTTP 客户端断开时不取消 worker 的清理工作。
        try:
            await asyncio.shield(task)
        except Exception:
            # worker 抛异常说明清理失败（_fail_worker 会设 status="failed"）。
            if record.status == "failed":
                raise HTTPException(status_code=500, detail="任务停止收口失败")
            raise
        # worker 正常结束但状态不对 = 收口逻辑 bug，必须暴露。
        if record.status not in {"stopped", "completed"}:
            raise HTTPException(status_code=500, detail="任务停止收口失败")
        return {"session_id": session_id, "run_id": run_id, "status": record.status}

    async def get_session(self, session_id: str) -> dict:
        async with self._lock(session_id):
            meta = sessions.get_session(session_id)
            if meta is None:
                raise HTTPException(status_code=404, detail="会话不存在")
            record = await self._recover_locked(session_id)
            snapshot = await self.graph.aget_state(self._config(session_id))
            values = snapshot.values or {}
            clarify_interrupts = self._clarify_interrupts(snapshot)
            clarify_options = (
                (clarify_interrupts[0].value or {}).get("clarify_options") or []
                if clarify_interrupts
                else []
            )
            paused_result = (
                record.result or {}
                if record is not None and record.status in _PAUSED_STATUSES
                else {}
            )
            return {
                "id": meta["id"],
                "title": meta["title"],
                "messages": list(values.get("messages") or []),
                "vehicle_memory": values.get("vehicle_memory"),
                "run_id": record.run_id if record is not None else None,
                "run_status": record.status if record is not None else "idle",
                "await_web_confirm": bool(self._web_interrupts(snapshot)),
                "await_clarify": bool(clarify_interrupts),
                "clarify_options": clarify_options,
                "pending_web": paused_result.get("pending_web") or [],
                "pending_answer": paused_result.get("answer") or "",
                "pending_sources": paused_result.get("sources") or [],
            }

    async def delete(self, session_id: str) -> None:
        async with self._lock(session_id):
            if sessions.get_session(session_id) is None:
                raise HTTPException(status_code=404, detail="会话不存在")
            self._deleted.add(session_id)
            record = await self._recover_locked(session_id)
            if record is not None and record.status in _ACTIVE_STATUSES:
                if not record.stop_requested:
                    record.stop_requested = True
                    record.status = "stopping"
                    if record.task is not None:
                        record.task.cancel()
                if record.task is not None:
                    await asyncio.shield(record.task)
            elif record is not None and record.status in _PAUSED_STATUSES:
                record.stop_requested = True
                await self._stop_worker(record)

            await self.graph.checkpointer.adelete_thread(session_id)
            sessions.delete_session(session_id)
            self._records.pop(session_id, None)
            logger.info("session deleted session_id=%s", session_id)

    async def shutdown(self) -> None:
        self._accepting = False
        tasks = []
        for record in self._records.values():
            if record.status not in _ACTIVE_STATUSES:
                continue
            if not record.stop_requested:
                record.stop_requested = True
                record.status = "stopping"
                if record.task is not None:
                    record.task.cancel()
            if record.task is not None:
                tasks.append(record.task)
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    logger.error("shutdown worker cleanup failed error=%s", result)
