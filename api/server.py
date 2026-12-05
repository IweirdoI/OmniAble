"""REST API for OS Agent integration. Module: core."""

from __future__ import annotations

import asyncio
import threading
import json
import os
import secrets
import sys
import time
from uuid import uuid4
from collections import defaultdict, deque
from contextlib import aclosing
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Depends, Query, Request, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from api.agentarts import create_router as create_agentarts_router
from src.common.models import MemoryType, RetrievalQuery
from src.core.factory import create_orchestrator
from src.core.orchestrator import MemoryOrchestrator, ProcessInputResult
from src.knowledge.memory_service.memory_schema import MemoryEntry
from src.agent.context import ContextLimitExceeded
from src.agent.runtime import RunAborted, RunTimedOut, get_stream_slots
from src.agent.service import ChatMessage, ChatRequest, MemoryAgent, ModelUnavailable
from src.agent.session_store import SessionStore
from src.agent.run_store import RunStore, active_runs



from src.agent.scheduler import LocalScheduler, TaskStore as SchedulerTaskStore, default_runner


from src.agent.plugin_host import PluginHost, PluginHostError
from src.agent.task_store import TaskStore, TaskStoreError
from src.agent.task_runner import TaskRunner, TaskStepError, build_plan
from src.knowledge.memory_service.milvus_client import MemoryBackendUnavailable
from src.security.semantic_detector import SemanticDetectionUnavailable
from src.integrations.agentarts.client import execution_profile

agentarts_runtime = execution_profile()
orchestrator: MemoryOrchestrator = create_orchestrator()

# Agent 本地会话存储（TASK-018 / Issue #23）：data/agent_sessions.db，
# 与 Memory Orchestrator 长期记忆生命周期独立；设计说明见 docs/AGENT_SESSIONS.md
session_store = SessionStore(project_root=str(Path(__file__).resolve().parents[1]))

# Agent 运行记录持久层（TASK-022 / Issue #30）：data/agent_runs.db，
# 执行步骤/工件/终态落盘；两用户隔离、幂等去重、中断恢复。
run_store = RunStore(project_root=str(Path(__file__).resolve().parents[1]))

# 本地定时任务（TASK-031 / Issue #39）：任务定义与触发历史持久化
scheduler_store = SchedulerTaskStore(project_root=str(Path(__file__).resolve().parents[1]))


# 受限插件宿主（TASK-024 / Issue #32）：安装/启用/停用/升级/回滚与受限执行
def _load_plugin_trust():
    from src.plugin_package import PluginPackageError, TrustStore
    root = Path(__file__).resolve().parents[1] / 'plugins' / 'trust'
    try:
        return TrustStore.load(root / 'test-root.json', root / 'revocations.json')
    except PluginPackageError:
        return None

def _plugin_execution_enabled() -> bool:
    """TASK-024：仅在 Windows 宿主级隔离可用时开放插件执行。

    非 Windows 保持关闭（Linux CI 的插件执行测试自行显式开启）；显式
    关闭开关便于排障，不会把“隔离不可用”静默降级为 AST 约束。
    """
    if os.getenv("AGENT_DISABLE_PLUGIN_EXECUTION", "").strip() == "1":
        return False
    if sys.platform != "win32":
        return False
    try:
        from src.agent.windows_sandbox import is_supported
        return is_supported()
    except Exception:  # noqa: BLE001
        return False


plugin_host = PluginHost(project_root=str(Path(__file__).resolve().parents[1]),
                         trust_store=_load_plugin_trust(),
                         allow_trusted_python=_plugin_execution_enabled())
# 通用任务（TASK-042 / Issue #62，DOC-002 契约）：任务/步骤/草稿持久化与
# 执行门控；数据位置与状态机见 docs/AGENT_TASKS.md
task_store = TaskStore(project_root=str(Path(__file__).resolve().parents[1]))
task_runner = TaskRunner(task_store, run_store)


class TaskCreateRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=64)
    goal: str = Field(min_length=1, max_length=500)
    mode: str = Field(pattern="^(assist|step|delegate)$")
    payload: dict[str, Any] = Field(default_factory=dict)
    scope: list[str] = Field(default_factory=list)


class TaskDraftUpdate(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    draft: dict[str, Any]

class SessionCreateRequest(BaseModel):
    # 定义在路由注册之前：`from __future__ import annotations` 下 FastAPI 在
    # 装饰器执行时解析注解，模型必须已定义（TASK-018 实测踩坑）
    user_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=200)


class SchedulerTaskCreate(BaseModel):
    # 本地定时任务（TASK-031）：动作 + 参数 + 调度定义
    user_id: str = Field(min_length=1, max_length=128)
    action: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    schedule_kind: str = Field(pattern="^(once|interval|daily)$")
    schedule: dict[str, Any] = Field(default_factory=dict)


class SchedulerAuthorizationRequest(BaseModel):
    granted: bool


class SchedulerConfirmRequest(BaseModel):
    fire_key: str = Field(min_length=1, max_length=200)
    decision_token: str = Field(min_length=1, max_length=128)


class ConfirmationDecision(BaseModel):
    # 一次性确认决定（TASK-020 / Issue #25）：approve / deny；
    # token 为 SSE confirmation_request 事件下发的可信宿主凭据
    decision: str = Field(pattern="^(approve|deny)$")
    token: str = Field(min_length=1, max_length=128)


app = FastAPI(title="OmniAble API", version="0.3.0")
app.include_router(create_agentarts_router(agentarts_runtime))

from api.workspace import require_action_host, router as workspace_router
from src.agent.workspace import WorkspaceError

app.include_router(workspace_router)


@app.exception_handler(WorkspaceError)
async def workspace_error(request, exc):
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


@app.exception_handler(SemanticDetectionUnavailable)
async def privacy_unavailable(request, exc):
    return JSONResponse(
        status_code=503,
        content={
            "detail": "敏感信息检测服务暂不可用：已开启语义级检测但本地 LLM 服务"
            "（如 LM Studio）未就绪或不可达。可关闭 semantic_detection 回退到"
            "正则脱敏，或检查本地检测服务后重试。"
        },
    )


@app.exception_handler(MemoryBackendUnavailable)
async def backend_unavailable(request, exc):
    return JSONResponse(
        status_code=503,
        content={
            "detail": "记忆后端（向量库）暂不可用：Milvus 连接或集合初始化失败。"
            "请检查向量库服务是否就绪后重试。"
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # 统一兜底：不向客户端泄露内部细节/堆栈，仅返回通用 500；详细异常由服务端日志记录。
    # 注：HTTPException(401/413/429/503 等) 与已注册的业务异常处理器优先级更高，不受影响。
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误，请稍后重试或联系管理员。"},
    )


def _restore_session(req: ChatRequest) -> set[str]:
    if not req.session_id:
        return set()
    restored = session_store.load_model_history(req.user_id, req.session_id)
    if restored is None:
        raise HTTPException(status_code=404, detail="session not found")
    history, memory_ids = restored
    req.history = [ChatMessage(**item) for item in history]
    return memory_ids


def _begin_chat_run(req: ChatRequest, request: Request):
    key = request.headers.get("Idempotency-Key", "").strip()
    if len(key) > 128:
        raise HTTPException(status_code=422, detail="Idempotency-Key 不能超过 128 字符。")
    return run_store.begin_run(req.user_id, uuid4().hex, session_id=req.session_id,
                               idempotency_key=f"chat:{key}" if key else None)


def _duplicate_chat_run(record: dict[str, Any]) -> JSONResponse:
    active = record["status"] in {"pending", "running"}
    return JSONResponse(status_code=409, content={
        "detail": "相同操作键已关联运行记录，未重复发起。",
        "run_record_id": record["id"], "status": record["status"], "duplicate": True,
    }, headers={"Retry-After": "2"} if active else None)


def _activate_chat_run(user_id: str, run_id: str, ctx) -> None:
    active_runs().register(run_id, ctx)
    if not run_store.mark_running(user_id, run_id):
        ctx.cancel("user_stop")


@app.post("/agent/chat")
def agent_chat(req: ChatRequest, request: Request) -> dict[str, Any]:
    if agentarts_runtime is not None:
        raise HTTPException(status_code=409, detail='AgentArts 模式请从项目资料打开订单核验练习。')
    history_memory_ids = _restore_session(req)
    agent = MemoryAgent(orchestrator)
    record, dup = _begin_chat_run(req, request)
    actual_run_id = record["id"]
    if dup:
        return _duplicate_chat_run(record)
    try:
        # ctx 在 chat() 内部创建：经 on_ctx_ready 回调在创建后立即注册，
        # 取消入口才能触达同步执行器（TASK-022 复核项：原实现注册时
        # agent._ctx 仍为 None，从未注册）
        result = agent.chat(
            req, on_ctx_ready=lambda ctx: _activate_chat_run(req.user_id, actual_run_id, ctx))
        workflow = result.get("workflow") or {}
        result["run_record_id"] = actual_run_id
        run_store.finish_run(
            req.user_id, actual_run_id, _run_status(workflow.get("status", "completed")),
            stop_reason=workflow.get("stop_reason"),
            latency_ms=result.get("latency_ms"),
            steps=workflow.get("steps"),
            artifacts=workflow.get("artifacts"))
    except ContextLimitExceeded as exc:
        run_store.finish_run(req.user_id, actual_run_id, "failed",
                             stop_reason="context_budget",
                             steps=(agent._workflow("failed", "context_budget") or {}).get("steps"))
        return JSONResponse(status_code=422, content={
            "detail": str(exc), "workflow": agent._workflow("failed", "context_budget"),
            "run_record_id": actual_run_id,
        })
    except ModelUnavailable as exc:
        # Keep the legacy string detail while adding structured run state.
        content = {"detail": str(exc), "run_record_id": actual_run_id}
        if agent._ctx is not None:
            content["workflow"] = agent._workflow("failed", "model_unavailable")
        run_store.finish_run(req.user_id, actual_run_id, "failed",
                             stop_reason="model_unavailable",
                             steps=(content.get("workflow") or {}).get("steps"))
        return JSONResponse(status_code=503, content=content)
    except RunTimedOut as exc:
        # 同步入口：超时沿用 HTTP 错误语义，不伪装成 200 成功
        run_store.finish_run(req.user_id, actual_run_id, "timed_out",
                             stop_reason=exc.reason,
                             steps=(agent._workflow("timed_out", exc.reason) or {}).get("steps"))
        raise HTTPException(
            status_code=504,
            detail={"message": "执行超过请求时间预算已停止；请缩小任务范围后重试。",
                    "workflow": agent._workflow("timed_out", exc.reason),
                    "run_record_id": actual_run_id},
        ) from exc
    except RunAborted as exc:
        # 取消贯通（TASK-022 复核项）：取消入口对活跃 RunContext 发协作取消，
        # 下一步骤启动边界抛出 RunAborted——落 cancelled 终态并如实返回
        run_store.finish_run(req.user_id, actual_run_id, "cancelled",
                             stop_reason=exc.reason or "user_stop",
                             steps=(agent._workflow("cancelled", exc.reason) or {}).get("steps"))
        return JSONResponse(status_code=409, content={
            "detail": "运行已取消；已开始的步骤可能完成，请同步确认结果。",
            "run_record_id": actual_run_id, "cancelled": True,
            "workflow": agent._workflow("cancelled", exc.reason),
        })
    except Exception:
        run_store.finish_run(req.user_id, actual_run_id, "failed", stop_reason="runtime_error")
        raise
    finally:
        active_runs().unregister(actual_run_id)
    _finalize_session_turn(req, result, history_memory_ids)
    return result


_RUN_STATUS_MAP = {"needs_clarification": "partial"}

def _run_status(status: str) -> str:
    """将正常的澄清结果映射为记录库支持的终态。"""
    return _RUN_STATUS_MAP.get(status, status)


def _finalize_session_turn(req: ChatRequest, terminal: dict,
                           history_memory_ids: set[str] | None = None) -> None:
    """Persist a completed turn and suppress forgotten memory across the user's sessions."""
    if req.session_id and terminal.get("type", "done") == "done":
        session_store.record_completed_turn(
            req.user_id, req.session_id, req.message, terminal,
            history_memory_ids=history_memory_ids,
        )
    deleted_ids = terminal.get("deleted_ids") or []
    if deleted_ids:
        session_store.forget_memories(req.user_id, deleted_ids)


async def _record_session_stream(gen, req: ChatRequest,
                                 history_memory_ids: set[str] | None = None,
                                 record_terminal=None):
    """Complete session writes before sending the SSE terminal event.

    record_terminal：本请求的运行记录终态钩子（闭包注入、随请求传递——
    并发请求互不影响；修复「全局钩子在双流下互相覆盖」）。
    """
    async with aclosing(gen):
        async for chunk in gen:
            event = None
            if isinstance(chunk, str) and chunk.startswith("data: "):
                try:
                    event = json.loads(chunk[6:].strip())
                except (ValueError, TypeError):
                    event = None
            if isinstance(event, dict) and event.get("type") in ("done", "error"):
                if record_terminal is not None:
                    # 终态落盘先于终态帧发出：客户端此后断开也不丢运行结果
                    await asyncio.to_thread(record_terminal, event)
                if (req.session_id or event.get("deleted_ids")):
                    await asyncio.to_thread(_finalize_session_turn, req, event, history_memory_ids)
            yield chunk


@app.post("/agent/chat/stream")
async def agent_chat_stream(req: ChatRequest, request: Request):
    """SSE 流式对话：逐事件推送 token、工具调用开始/结果与最终答案。

    并发上限在开始输出 SSE 前检查（进程内约束，非分布式限流）；
    达到上限直接 429 + Retry-After，不创建无界等候线程。槽位由执行
    worker 在真实退出时释放——未退出的调用继续占用额度。
    """
    if agentarts_runtime is not None:
        raise HTTPException(status_code=409, detail='AgentArts 模式请从项目资料打开订单核验练习。')
    history_memory_ids = await asyncio.to_thread(_restore_session, req) if req.session_id else None
    slots = get_stream_slots()
    if not slots.try_acquire():
        raise HTTPException(
            status_code=429,
            detail="当前流式执行数已达上限，请稍后重试。",
            headers={"Retry-After": "2"},
        )
    try:
        agent = MemoryAgent(orchestrator, stream=True)
        # 运行记录（TASK-022 / 复核整改）：终态钩子与运行记录按请求闭包绑定，
        # 经参数传入包装器——并发请求互不影响（原全局钩子在双流下互相覆盖）。
        run_record, dup = _begin_chat_run(req, request)
        stream_run_id = run_record["id"]
        if dup:
            slots.release()
            return _duplicate_chat_run(run_record)
        recorded: list = []

        def _record_stream_terminal(event: dict) -> None:
            # 只记一次；worker 的终态事件是权威结果；终态后禁止回写
            if recorded:
                return
            workflow = event.get("workflow") or {}
            fallback = "failed" if event.get("type") == "error" else "completed"
            run_store.finish_run(
                req.user_id, stream_run_id, _run_status(workflow.get("status", fallback)),
                stop_reason=workflow.get("stop_reason") or ("stream_error" if fallback == "failed" else None),
                latency_ms=event.get("latency_ms"), steps=workflow.get("steps"),
                artifacts=workflow.get("artifacts"))
            recorded.append(True)

        class RunResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    if agent._ctx:
                        agent._ctx.cancel("client_disconnected")
                    if not agent._worker_started:
                        slots.release()
                    # 未收到 worker 终态（客户端断线/提前退出）→ interrupted；
                    # 已收到终态则不得覆盖（recorded 保证只落一次）
                    if not recorded:
                        run_store.finish_run(
                            req.user_id, stream_run_id, "interrupted",
                            stop_reason="client_disconnected_or_worker_exit")
                    active_runs().unregister(stream_run_id)
        gen = agent.chat_stream(req, on_finished=slots.release,
                                on_ctx_ready=lambda ctx: _activate_chat_run(req.user_id, stream_run_id, ctx))
        # 包装器总是启用：遗忘抑制不依赖 session_id（前端仍会发无会话的
        # 遗忘请求），落库仍只在有 session_id 时发生（见 _finalize_session_turn）
        gen = _record_session_stream(gen, req, history_memory_ids, _record_stream_terminal)
        return RunResponse(gen,
                           media_type="text/event-stream",
                           headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                    "X-Run-Record-ID": stream_run_id})
    except Exception:
        # 响应未能建立时立即归还；正常路径由 worker 退出时释放
        slots.release()
        raise


# ---------------------------------------------------------------------------
# Agent 本地会话（TASK-018 / Issue #23）：会话列表/详情/删除（展示与恢复口径）。
# 会话记录与 Memory Orchestrator 长期记忆生命周期独立；设计见 docs/AGENT_SESSIONS.md。
# ---------------------------------------------------------------------------

@app.post("/agent/sessions")
def create_agent_session(req: SessionCreateRequest) -> dict[str, Any]:
    session = session_store.create_session(req.user_id, title=req.title)
    return {"user_id": req.user_id, "session": session}


# ---------------------------------------------------------------------------
# Agent 运行记录（TASK-022 / Issue #30）：两用户仅可读自己的运行；
# 中断恢复：重启后把遗留活跃运行标注 interrupted，不冒充成功。
# ---------------------------------------------------------------------------

@app.get("/agent/runs/{user_id}")
def list_agent_runs(
    user_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """按更新时间倒序列出本用户的运行记录（严格用户隔离）。"""
    return {"user_id": user_id,
            **run_store.list_runs(user_id, offset=offset, limit=limit)}


@app.get("/agent/runs/{user_id}/{run_id}")
def get_agent_run(user_id: str, run_id: str) -> dict[str, Any]:
    """单条运行记录（步骤/工件为最小结果）；跨用户 → 404。"""
    record = run_store.get_run(user_id, run_id)
    if record is None:
        raise HTTPException(status_code=404, detail="run not found")
    return record


@app.post("/agent/runs/{user_id}/{run_id}/cancel")
def cancel_agent_run(user_id: str, run_id: str) -> dict[str, Any]:
    """取消入口（TASK-022 复核项）：活跃运行 → cancelled，不启动新步骤；
    已终态返回当前状态不可取消；跨用户 → 404。"""
    record = run_store.get_run(user_id, run_id)
    if (record is not None and record["status"] in {"pending", "running"}
            and record["owner_pid"] != os.getpid()):
        raise HTTPException(status_code=409, detail="当前进程不负责此运行，请在运行宿主取消或先查询恢复状态。")
    result = run_store.cancel_run(user_id, run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="run not found")
    if result["cancelled"]:
        # 向正在执行的 RunContext 发协作取消：下一步骤启动边界即停
        active_runs().cancel(run_id, reason="user_stop")
    return result


@app.post("/agent/runs/{user_id}/{run_id}/review")
def mark_run_needs_review(user_id: str, run_id: str) -> dict[str, Any]:
    """外部提交结果未知 → 人工核对状态（不冒充成功/失败）。"""
    record = run_store.get_run(user_id, run_id)
    if record is None:
        raise HTTPException(status_code=404, detail="run not found")
    if record["route"] == "chat" or not run_store.mark_needs_review(user_id, run_id):
        raise HTTPException(status_code=409, detail="仅外部工作流的活跃运行可转入人工核对。")
    return {"run_id": run_id, "status": "needs_review"}


@app.post("/agent/runs/{user_id}/recover")
def recover_agent_runs(user_id: str) -> dict[str, Any]:
    """重启/断线后恢复：把该用户遗留的 pending/running 标注 interrupted，
    并返回**本次标注的候选记录**（修「标了却返回空」）。"""
    candidates = run_store.passivate_incomplete(user_id)
    return {"user_id": user_id, "interrupted": len(candidates),
            "candidates": candidates}


@app.get("/agent/capabilities")
def agent_capabilities() -> dict[str, Any]:
    """能力清单（TASK-025 / Issue #33）：逐项可用性、后端与降级说明。

    由真实配置与组件状态推导；断网档（OS_AGENT_OFFLINE_MODE=1）下
    非回环出站类目显示停用。前端据此渲染功能可用性面板。
    """
    from src.common.offline_profile import capability_report
    try:
        plugins = plugin_host.list_installed()
    except Exception:  # noqa: BLE001 —— 插件库暂不可用时仍返回其余能力
        plugins = None
    return capability_report(plugins)


# ---------------------------------------------------------------------------
# 本地定时任务（TASK-031 / Issue #39）：一次/周期/每日，暂停删除，下次执行
# 预览与触发历史（错过/等待/实际结果）。调度触发在宿主进程内（run_forever）。
# ---------------------------------------------------------------------------

def _scheduler_action_binding(action: str) -> tuple[Any, str | None]:
    """校验动作存在，并返回插件动作创建时绑定的版本（内置动作 None）。"""
    from src.agent.actions import get_action
    from src.agent.scheduler import resolve_plugin_action
    module_action = get_action(action)
    if module_action is None:
        raise HTTPException(status_code=422, detail=f"动作不存在或当前不可用：{action}")
    if not action.startswith("plugin."):
        return module_action, None
    row = resolve_plugin_action(action, plugin_host)
    if row is None or not row.get("enabled") or not row.get("executable"):
        raise HTTPException(status_code=422, detail="插件未安装、已停用或不可执行")
    return module_action, str(row.get("version") or "")


def _scheduler_runner():
    return partial(default_runner, run_store=run_store, plugin_host=plugin_host,
                   authorization_check=scheduler_store.is_authorized)


@app.post("/agent/scheduler/tasks")
def create_scheduler_task(req: SchedulerTaskCreate) -> dict[str, Any]:
    """新建任务（严格用户隔离；schedule 语义见 docs/AGENT_SCHEDULER.md）。"""
    _, action_version = _scheduler_action_binding(req.action)
    try:
        task = scheduler_store.create_task(
            req.user_id, req.action, req.arguments,
            schedule_kind=req.schedule_kind, schedule=req.schedule,
            action_version=action_version)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return task


@app.get("/agent/scheduler/tasks/{user_id}")
def list_scheduler_tasks(user_id: str) -> dict[str, Any]:
    return {"user_id": user_id, "tasks": scheduler_store.list_tasks(user_id)}


@app.get("/agent/scheduler/authorizations/{user_id}")
def list_scheduler_authorizations(user_id: str) -> dict[str, Any]:
    """无人值守授权清单：默认项 + 用户显式授权/撤销。"""
    return {"user_id": user_id,
            "authorizations": scheduler_store.list_authorizations(user_id)}


@app.post("/agent/scheduler/authorizations/{user_id}/{action}")
def set_scheduler_authorization(user_id: str, action: str,
                                req: SchedulerAuthorizationRequest) -> dict[str, Any]:
    """授权/撤销无人值守动作；撤销会暂停使用该动作的任务。"""
    _scheduler_action_binding(action)
    return scheduler_store.set_authorization(user_id, action, req.granted)


@app.get("/agent/scheduler/tasks/{user_id}/{task_id}/preview")
def preview_scheduler_task(user_id: str, task_id: str) -> dict[str, Any]:
    """下次执行预览（暂停/不存在 → None）。"""
    scheduler = LocalScheduler(scheduler_store)
    task = scheduler_store.get_task(user_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": task_id, "enabled": task["enabled"],
            "next_fire_at": scheduler.preview(user_id, task_id)}


@app.post("/agent/scheduler/tasks/{user_id}/{task_id}/pause")
def pause_scheduler_task(user_id: str, task_id: str) -> dict[str, Any]:
    if not scheduler_store.set_enabled(user_id, task_id, False):
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": task_id, "enabled": False}


@app.post("/agent/scheduler/tasks/{user_id}/{task_id}/resume")
def resume_scheduler_task(user_id: str, task_id: str) -> dict[str, Any]:
    if not scheduler_store.set_enabled(user_id, task_id, True):
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": task_id, "enabled": True}


@app.delete("/agent/scheduler/tasks/{user_id}/{task_id}")
def delete_scheduler_task(user_id: str, task_id: str) -> dict[str, Any]:
    if not scheduler_store.delete_task(user_id, task_id):
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": task_id, "deleted": True}


@app.get("/agent/scheduler/tasks/{user_id}/{task_id}/history")
def scheduler_task_history(
    user_id: str,
    task_id: str,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """触发历史：错过（missed）/无人确认等待（waiting_confirmation）/
    实际结果（executed/failed）——界面据此显示错过、等待与实际结果。"""
    if scheduler_store.get_task(user_id, task_id) is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": task_id,
            "history": scheduler_store.fire_history(user_id, task_id, limit=limit)}


@app.get("/agent/scheduler/tasks/{user_id}/{task_id}/confirmation-token",
         dependencies=[Depends(require_action_host)])
def scheduler_confirmation_token(
    user_id: str,
    task_id: str,
    fire_key: str = Query(min_length=1, max_length=200),
) -> dict[str, Any]:
    """向已验证的宿主下发某一等待触发的一次性决定凭据（TASK-020 语义）。

    凭据不出现在触发历史中；未配置/未通过宿主 API 令牌的调用方在上面的
    依赖处直接 401，无法仅凭 user/task/fire_key 代投确认。
    """
    task = scheduler_store.get_task(user_id, task_id)
    fire = scheduler_store.get_fire(user_id, task_id, fire_key)
    if task is None or fire is None:
        raise HTTPException(status_code=404, detail="task or fire not found")
    if not task["enabled"]:
        raise HTTPException(status_code=409, detail="任务已暂停，不能确认旧触发")
    if fire["outcome"] != "waiting_confirmation":
        raise HTTPException(status_code=409, detail="该触发不在待确认状态")
    token = scheduler_store.get_confirmation_token(user_id, task_id, fire_key)
    if not token:
        raise HTTPException(status_code=409, detail="该触发缺少确认凭据，不能执行")
    return {"task_id": task_id, "fire_key": fire_key, "decision_token": token}


@app.post("/agent/scheduler/tasks/{user_id}/{task_id}/confirm",
          dependencies=[Depends(require_action_host)])
def confirm_scheduler_fire(user_id: str, task_id: str,
                           req: SchedulerConfirmRequest) -> dict[str, Any]:
    """待确认入口：已验证宿主 + 本触发的一次性凭据才能确认执行。

    确认即人工授权本次执行：先校验宿主 API 令牌（依赖）与 fire 绑定的
    decision_token，再原子领取；并发/重放只有一个请求能进入执行。
    """
    task = scheduler_store.get_task(user_id, task_id)
    fire = scheduler_store.get_fire(user_id, task_id, req.fire_key)
    if task is None or fire is None:
        raise HTTPException(status_code=404, detail="task or fire not found")
    if not task["enabled"]:
        raise HTTPException(status_code=409, detail="任务已暂停，不能确认旧触发")
    if fire["outcome"] != "waiting_confirmation":
        raise HTTPException(status_code=409, detail="该触发不在待确认状态")
    stored_token = scheduler_store.get_confirmation_token(user_id, task_id, req.fire_key)
    if (not stored_token
            or not secrets.compare_digest(stored_token.encode("utf-8"),
                                          req.decision_token.encode("utf-8"))):
        raise HTTPException(status_code=403, detail="确认凭据无效，未执行本次触发")
    # 执行前原子领取：并发确认只有一个进入执行，回执不会被后到请求覆盖。
    if not scheduler_store.claim_confirmation(
            user_id, task_id, req.fire_key, decision_token=req.decision_token):
        raise HTTPException(status_code=409, detail="该触发已在确认执行或状态已变化")
    try:
        outcome, run_id, detail = default_runner(
            task, req.fire_key, run_store=run_store, plugin_host=plugin_host,
            authorization_check=scheduler_store.is_authorized, confirmed=True,
            confirmation=fire.get("confirmation"))
    except Exception:  # noqa: BLE001 —— 失败如实落历史
        outcome, run_id, detail = "failed", None, "确认执行异常"
    if outcome == "waiting_confirmation":
        outcome, detail = "failed", "确认后仍未执行"
    if not scheduler_store.resolve_fire(
            user_id, task_id, req.fire_key, expected="confirming",
            outcome=outcome, run_id=run_id, detail=detail):
        raise HTTPException(status_code=409, detail="触发状态已变化")
    return {"task_id": task_id, "fire_key": req.fire_key,
            "outcome": outcome, "run_id": run_id, "detail": detail}


# 受限插件宿主（TASK-024 / Issue #32）：安装/启用/停用/升级/回滚（可审计）
# 与插件动作列表。插件动作经统一动作目录暴露（聊天与桌面同一入口）。
# ---------------------------------------------------------------------------

class PluginInstallRequest(BaseModel):
    package_path: str = Field(min_length=1, max_length=1000)


@app.post("/agent/plugins/install")
def install_plugin(req: PluginInstallRequest) -> dict[str, Any]:
    try:
        return plugin_host.install(req.package_path)
    except PluginHostError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/agent/plugins")
def list_plugins() -> dict[str, Any]:
    return {"plugins": plugin_host.list_installed()}


@app.post("/agent/plugins/{plugin_id}/enable")
def enable_plugin(plugin_id: str) -> dict[str, Any]:
    try:
        return plugin_host.set_enabled(plugin_id, True)
    except PluginHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/agent/plugins/{plugin_id}/disable")
def disable_plugin(plugin_id: str) -> dict[str, Any]:
    try:
        return plugin_host.set_enabled(plugin_id, False)
    except PluginHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/agent/plugins/upgrade")
def upgrade_plugin(req: PluginInstallRequest) -> dict[str, Any]:
    try:
        return plugin_host.upgrade(req.package_path)
    except PluginHostError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/agent/plugins/{plugin_id}/rollback")
def rollback_plugin(plugin_id: str) -> dict[str, Any]:
    try:
        return plugin_host.rollback(plugin_id)
    except PluginHostError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/agent/plugins/audit")
def plugin_audit(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"audit": plugin_host.audit_log(limit=limit)}


@app.post("/agent/confirmations/{confirm_id}")
def decide_confirmation(confirm_id: str, req: ConfirmationDecision) -> dict[str, Any]:
    """一次性确认决定（TASK-020）：携带 SSE 下发的宿主凭据（token）。

    首次生效并唤醒等待的执行轮次；重复提交幂等返回首个决定；
    未知/已失效 id → 404；token 不匹配（第三方拿到 confirm_id 也无法代投）→ 403。
    """
    from src.agent import confirmations

    result, error = confirmations.registry().decide(confirm_id, req.decision, req.token)
    if error == "unknown":
        raise HTTPException(status_code=404, detail="确认请求不存在或已失效。")
    if error == confirmations.BAD_TOKEN:
        raise HTTPException(status_code=403, detail="宿主凭据无效，决定未接受。")
    return result


@app.get("/agent/sessions/{user_id}")
def list_agent_sessions(
    user_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """按更新时间倒序分页列出用户会话（严格用户隔离）。"""
    return {
        "user_id": user_id,
        **session_store.list_sessions(user_id, offset=offset, limit=limit),
    }


@app.get("/agent/sessions/{user_id}/{session_id}")
def get_agent_session(user_id: str, session_id: str) -> dict[str, Any]:
    """会话详情（消息为展示口径：被遗忘消息显示占位）。跨用户/不存在 → 404。"""
    session = session_store.get_session(user_id, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    return {"user_id": user_id, "session": session}


@app.delete("/agent/sessions/{user_id}/{session_id}")
def delete_agent_session(user_id: str, session_id: str) -> dict[str, Any]:
    """删除会话（级联物理删除消息）。跨用户/不存在 → 404。"""
    deleted = session_store.delete_session(user_id, session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="session not found")
    return {"user_id": user_id, "session_id": session_id, "deleted": True}


# ---------------------------------------------------------------------------
# 通用任务（TASK-042 / Issue #62）：无需选岗位即可发起；计划/授权范围/实际
# 结果可见；暂停、接管、补充信息；外发单独确认；unknown 不得自动重发。
# ---------------------------------------------------------------------------

@app.get("/agent/tasks/templates")
def list_task_templates() -> dict[str, Any]:
    """任务模板（计划步骤与是否外发）——前端创建 delegate 时预填授权范围。"""
    from src.agent.task_runner import TEMPLATES

    return {"templates": {
        kind: {
            "goal_hint": tpl["goal_hint"],
            "steps": [
                {"step_id": s["step_id"], "name": s["name"],
                 "external": bool(s.get("external"))}
                for s in tpl["steps"]
            ],
        }
        for kind, tpl in TEMPLATES.items()
    }}


@app.post("/agent/tasks")
def create_agent_task(req: TaskCreateRequest) -> dict[str, Any]:
    """创建任务：按样例模板生成计划（两类流走同一状态机与接管机制）。"""
    try:
        plan = build_plan(req.kind, req.payload)
    except TaskStepError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from exc
    try:
        task = task_store.create_task(
            req.user_id, kind=req.kind, goal=req.goal, mode=req.mode,
            steps=plan, draft={"payload": req.payload}, scope=req.scope)
    except TaskStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"user_id": req.user_id, "task": task}


@app.get("/agent/tasks/{user_id}")
def list_agent_tasks(
    user_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return {"user_id": user_id,
            **task_store.list_tasks(user_id, offset=offset, limit=limit)}


@app.get("/agent/tasks/{user_id}/{task_id}")
def get_agent_task(user_id: str, task_id: str) -> dict[str, Any]:
    task = task_store.get_task(user_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"user_id": user_id, "task": task}


@app.post("/agent/tasks/{user_id}/{task_id}/draft")
def update_agent_task_draft(user_id: str, task_id: str,
                            req: TaskDraftUpdate) -> dict[str, Any]:
    """补充信息/编辑草稿（用户可随时更新，不受状态限制）。"""
    if req.user_id != user_id:
        raise HTTPException(status_code=403, detail="用户不匹配")
    task = task_store.update_draft(user_id, task_id, req.draft)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"user_id": user_id, "task": task}


@app.post("/agent/tasks/{user_id}/{task_id}/suspend")
def suspend_agent_task(user_id: str, task_id: str) -> dict[str, Any]:
    """暂停（不允许对已终态任务暂停）；恢复 = 显式继续执行步骤。"""
    try:
        task = task_store.set_task_status(
            user_id, task_id, "suspended", detail="用户暂停",
            expect=("ready", "running", "waiting_user"))
    except TaskStoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"user_id": user_id, "task": task}


@app.post("/agent/tasks/{user_id}/{task_id}/resume")
def resume_agent_task(user_id: str, task_id: str) -> dict[str, Any]:
    """恢复暂停的任务 → waiting_user（等待用户下一步指示，不自动执行）。"""
    try:
        task = task_store.set_task_status(
            user_id, task_id, "waiting_user", detail="已恢复，等待指示",
            expect=("suspended",))
    except TaskStoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"user_id": user_id, "task": task}


@app.post("/agent/tasks/{user_id}/{task_id}/takeover")
def takeover_agent_task(user_id: str, task_id: str) -> dict[str, Any]:
    """接管：协助程度切 assist、转等待用户；终态任务拒绝。"""
    try:
        task = task_store.takeover(user_id, task_id)
    except TaskStoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"user_id": user_id, "task": task}


@app.post("/agent/tasks/{user_id}/{task_id}/run-all")
def run_agent_task_all(user_id: str, task_id: str) -> dict[str, Any]:
    """授权代办：按顺序执行全部待执行的非外发步骤；外发/未知/失败即停。"""
    try:
        return {"user_id": user_id, "task": task_runner.run_all(user_id, task_id)}
    except TaskStepError as exc:
        status = 404 if exc.code.endswith("not_found") else 409
        raise HTTPException(status_code=status, detail={
            "code": exc.code, "message": exc.message}) from exc
    except TaskStoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/agent/tasks/{user_id}/{task_id}/steps/{step_id}/run")
def run_agent_task_step(user_id: str, task_id: str, step_id: str) -> dict[str, Any]:
    """显式执行一个步骤（assist 模式返回提示不执行；外发先确认；
    unknown 先核对；暂停/终态拒绝）。"""
    try:
        return {"user_id": user_id,
                "step": task_runner.run_step(user_id, task_id, step_id)}
    except TaskStepError as exc:
        status = 404 if exc.code.endswith("not_found") else 409
        raise HTTPException(status_code=status, detail={
            "code": exc.code, "message": exc.message}) from exc
    except TaskStoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/agent/tasks/{user_id}/{task_id}/steps/{step_id}/confirm")
def confirm_agent_task_step(user_id: str, task_id: str, step_id: str) -> dict[str, Any]:
    """外发步骤单独确认（绑定参数指纹；内容变化即作废）。"""
    try:
        return {"user_id": user_id,
                "step": task_runner.confirm_external(user_id, task_id, step_id)}
    except TaskStepError as exc:
        status = 404 if exc.code.endswith("not_found") else 409
        raise HTTPException(status_code=status, detail={
            "code": exc.code, "message": exc.message}) from exc


@app.post("/agent/tasks/{user_id}/{task_id}/steps/{step_id}/review")
def review_agent_task_step(user_id: str, task_id: str, step_id: str) -> dict[str, Any]:
    """核对结果未知的步骤（回到 pending，可显式重试；不自动重发）。"""
    try:
        return {"user_id": user_id,
                "step": task_runner.review_unknown(user_id, task_id, step_id)}
    except TaskStepError as exc:
        status = 404 if exc.code.endswith("not_found") else 409
        raise HTTPException(status_code=status, detail={
            "code": exc.code, "message": exc.message}) from exc


@app.post("/agent/tasks/{user_id}/recover")
def recover_agent_tasks(user_id: str) -> dict[str, Any]:
    """重启恢复：遗留 running 任务 → suspended、未决步骤 → unknown。

    跳过当前进程仍活跃执行的 (user, task)——同进程执行不是"遗留"。
    """
    from src.agent.task_runner import active_task_keys

    return {"user_id": user_id,
            "recovered": task_store.passivate_running(
                user_id,
                # 活检查而非快照：快照读取后新开始的执行不得被误标 unknown
                is_active=lambda u, t: (u, t) in active_task_keys())}


# CORS：绝不将 allow_origins 设为 "*" 同时 allow_credentials=True（无效且不安全的组合）。
# 来源由 API_CORS_ORIGINS 显式配置（逗号分隔）；未配置时仅放行本地前端，且不开凭证。
_api_cors_origins = os.getenv("API_CORS_ORIGINS", "").strip()
if _api_cors_origins:
    _allow_origins = [o.strip() for o in _api_cors_origins.split(",") if o.strip()]
    _allow_credentials = True
else:
    _allow_origins = ["http://127.0.0.1:8000", "http://localhost:8000"]
    _allow_credentials = False

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Run-Record-ID"],
)

# ---------------------------------------------------------------------------
# 可选 API 鉴权：仅在 API_AUTH_TOKEN 已配置时启用。启用后所有端点（/health 除外）
# 必须携带 Authorization: Bearer <token>，否则返回 401。未配置时保持本地开发兼容，
# 不阻断既有前端/脚本。鉴权中间件注册在防御中间件之外层，未通过鉴权即不计入限流。
# ---------------------------------------------------------------------------
_API_AUTH_TOKEN = os.getenv("API_AUTH_TOKEN", "").strip()


# ---------------------------------------------------------------------------
# 本地调度循环（TASK-031 / Issue #39）：服务启动即接入桌面宿主——
# 宿主进程活着时触发；关停释放租约（另一实例可接管）。
# ---------------------------------------------------------------------------

_scheduler_loop: LocalScheduler | None = None
_scheduler_thread: threading.Thread | None = None


@app.on_event("startup")
async def start_scheduler_loop() -> None:
    """服务启动：后台线程运行调度循环（错过执行在 tick 中处理）。"""
    global _scheduler_loop, _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return  # 测试中多次 startup 防重入
    _scheduler_loop = LocalScheduler(scheduler_store, runner=_scheduler_runner())
    _scheduler_thread = threading.Thread(
        target=_scheduler_loop.run_forever, daemon=True, name="mokoa-scheduler")
    _scheduler_thread.start()


@app.on_event("shutdown")
async def stop_scheduler_loop() -> None:
    """服务关停：停止循环并释放租约（另一实例可接管触发）。"""
    global _scheduler_loop, _scheduler_thread
    if _scheduler_loop is not None:
        _scheduler_loop.stop()
    if _scheduler_thread is not None:
        await asyncio.to_thread(_scheduler_thread.join, 2.0)
        if _scheduler_thread.is_alive():
            return  # 工作线程退出后自行释放租约
    _scheduler_thread = None
    _scheduler_loop = None


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if not _API_AUTH_TOKEN:
        return await call_next(request)
    if request.url.path == "/health":
        return await call_next(request)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[len("Bearer ") :].strip()
        if token and token == _API_AUTH_TOKEN:
            request.state.api_authenticated = True
            return await call_next(request)
    return JSONResponse(
        status_code=401,
        content={"detail": "未授权：缺少或无效的 API 令牌（Authorization: Bearer）"},
    )


# ---------------------------------------------------------------------------
# 基础防御中间件：请求体大小上限 + 按 IP 限流 + 处理超时守卫。
# 纯标准库实现，不引入新依赖；目标是挡住“超大 body 被完整读进内存”与“单 IP 高频”
# 两类最易触发的 DoS，以及单请求长时间挂起拖垮线程池。
# 注：限流为进程内滑动窗口，单实例足够；多实例需外接共享限流（如 Redis）。
# ---------------------------------------------------------------------------
MAX_BODY_BYTES = int(os.getenv("API_MAX_BODY_BYTES", "8_000_000"))            # 普通 JSON 8 MB
MAX_FILE_BODY_BYTES = int(os.getenv("API_MAX_FILE_BODY_BYTES", "50_000_000"))  # 文件上传 50 MB
REQUEST_TIMEOUT_SECONDS = float(os.getenv("API_REQUEST_TIMEOUT", "180"))
RATE_LIMIT_MAX = int(os.getenv("API_RATE_LIMIT_MAX", "120"))
RATE_LIMIT_WINDOW = float(os.getenv("API_RATE_LIMIT_WINDOW", "60"))

_rate_state: dict[str, deque] = defaultdict(deque)


@app.middleware("http")
async def defense_middleware(request: Request, call_next):
    client_ip = request.client.host if request.client else "unknown"

    # 1) 限流：滑动窗口内超过阈值直接拒绝（先清理过期计数再判断）
    now = time.monotonic()
    bucket = _rate_state[client_ip]
    while bucket and now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX:
        return JSONResponse(status_code=429, content={"detail": "请求过于频繁，请稍后再试"})
    bucket.append(now)

    # 2) 请求体大小上限（基于 Content-Length 头；分块上传无该头时由端点读取兜底）
    if request.method in ("POST", "PUT", "PATCH"):
        limit = (
            MAX_FILE_BODY_BYTES
            if request.url.path.endswith("/ingest/file")
            else MAX_BODY_BYTES
        )
        raw_cl = request.headers.get("content-length")
        if raw_cl and raw_cl.isdigit() and int(raw_cl) > limit:
            return JSONResponse(
                status_code=413,
                content={"detail": f"请求体过大（上限 {limit} 字节）"},
            )

    # 3) 处理超时守卫（流式端点除外，避免打断 SSE 长连接）
    if request.url.path.endswith("/agent/chat/stream"):
        return await call_next(request)
    try:
        return await asyncio.wait_for(call_next(request), timeout=REQUEST_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return JSONResponse(status_code=504, content={"detail": "请求处理超时"})


async def _read_upload_bounded(file: UploadFile, limit: int) -> bytes:
    """有界分块读取上传文件，累计超过 limit 字节即拒绝，避免无限占用内存。"""

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail=f"上传文件超过上限（{limit} 字节）",
            )
    return b"".join(chunks)


class IngestRequest(BaseModel):
    user_id: str
    source: str
    payload: dict[str, Any] = Field(default_factory=dict)
    scene_id: str | None = None


class RecallRequest(BaseModel):
    user_id: str
    query: str = ""
    top_k: int = Field(default=5, ge=1, le=100)
    memory_type: MemoryType | None = None
    scene_id: str | None = None
    filters: dict[str, Any] = Field(default_factory=dict)
    retrieval_mode: str = Field(default="auto", pattern="^(auto|semantic|hybrid)$")


class StoreEntryRequest(BaseModel):
    entry: MemoryEntry


class ForgetRequest(BaseModel):
    user_id: str
    instruction: str


class PreferenceExtractRequest(BaseModel):
    user_id: str
    text: str
    scene_id: str | None = None
    source: str = "conversation"


class StagingPurgeRequest(BaseModel):
    raw_retention_days: int | None = Field(default=None, ge=0)
    audit_retention_days: int | None = Field(default=None, ge=0)


def _serialize_process_result(result: ProcessInputResult) -> dict[str, Any]:
    record = result.record.model_dump(mode="json") if result.record else None
    return {
        "accepted": result.accepted,
        "memory_id": result.memory_id,
        "memory_type": result.memory_type,
        "reject_code": result.reject_code,
        "reasons": result.reasons,
        "quality_score": result.quality_score,
        "fingerprint": result.fingerprint,
        "evicted_memory_id": result.evicted_memory_id,
        "updated_existing": result.updated_existing,
        "processing_ms": result.processing_ms,
        "stage_ms": result.stage_ms,
        "preference_extracted": result.preference_extracted,
        "preference_stored_ids": result.preference_stored_ids,
        "preference_keys": result.preference_keys,
        "record": record,
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "memory_backend": os.getenv("OS_AGENT_RESOLVED_MEMORY_BACKEND", ""),
        "embedding_backend": os.getenv(
            "OS_AGENT_EMBEDDING_BACKEND",
            os.getenv("EMBEDDING_BACKEND", ""),
        ),
    }


def _serialize_layer_snapshot(snapshot, *, role: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "count": snapshot.count,
        "capacity": snapshot.capacity,
        "preference_count": snapshot.preference_count,
        "knowledge_count": snapshot.knowledge_count,
    }
    if snapshot.avg_heat is not None:
        payload["avg_heat"] = snapshot.avg_heat
    if role is not None:
        payload["role"] = role
    return payload


@app.get("/stats/{user_id}")
def memory_stats(user_id: str) -> dict[str, Any]:
    stats = orchestrator.memory_stats(user_id)
    return {
        "user_id": stats.user_id,
        "total_count": stats.total_count,
        "total_preference_count": stats.total_preference_count,
        "total_knowledge_count": stats.total_knowledge_count,
        "layers": {
            "short": _serialize_layer_snapshot(stats.short),
            "mid": _serialize_layer_snapshot(stats.mid),
            "long": _serialize_layer_snapshot(stats.long, role="pending_persist"),
            "milvus": _serialize_layer_snapshot(stats.milvus, role="authoritative"),
        },
    }


@app.post("/ingest")
def ingest(req: IngestRequest) -> dict[str, Any]:
    result = orchestrator.process_input(
        req.payload,
        req.source,
        user_id=req.user_id,
        scene_id=req.scene_id,
    )
    body = _serialize_process_result(result)
    body["user_id"] = req.user_id
    body["status"] = "accepted" if result.accepted else "rejected"
    return body


@app.post("/ingest/file")
async def ingest_file(
    file: UploadFile = File(...),
    user_id: str = Form(...),
    scene_id: str | None = Form(default=None),
    caption: str | None = Form(default=None),
) -> dict[str, Any]:
    """上传 PDF / Word / 图片，解析后走与 ``/ingest`` 相同的记忆写入链。"""

    from src.ingestion.file_extract import FileExtractionError, extract_document

    filename = file.filename or "upload.bin"
    # 有界分块读取：无论客户端是否带 Content-Length，都不允许超出上限地读入内存
    # （防御中间件仅基于 Content-Length 头判断，分块上传会绕过该守卫，需在端点兜底）。
    data = await _read_upload_bounded(file, MAX_FILE_BODY_BYTES)
    try:
        payload = extract_document(filename, data, caption=caption)
    except FileExtractionError as exc:
        return {
            "accepted": False,
            "status": "rejected",
            "user_id": user_id,
            "filename": filename,
            "memory_id": None,
            "reject_code": (
                "invalid_source" if exc.code == "unsupported_file" else "invalid_payload"
            ),
            "reasons": [str(exc)],
            "record": None,
        }
    result = orchestrator.process_input(
        payload,
        "document",
        user_id=user_id,
        scene_id=scene_id,
    )
    body = _serialize_process_result(result)
    body["user_id"] = user_id
    body["status"] = "accepted" if result.accepted else "rejected"
    body["filename"] = filename
    return body


@app.get("/short-term/{user_id}")
def list_short_term(
    user_id: str,
    limit: int = Query(default=10, ge=1, le=100),
    scene_id: str | None = None,
    memory_type: MemoryType | None = None,
) -> dict[str, Any]:
    parsed_type = MemoryType(memory_type) if memory_type is not None else None
    items = orchestrator.list_short_term(
        user_id,
        limit=limit,
        scene_id=scene_id,
        memory_type=parsed_type,
    )
    stats = orchestrator.short_term_stats(user_id)
    return {
        "user_id": user_id,
        "count": len(items),
        "capacity": stats.capacity,
        "preference_count": stats.preference_count,
        "knowledge_count": stats.knowledge_count,
        "items": [item.model_dump(mode="json") for item in items],
    }


@app.post("/short-term/{user_id}/{memory_id}/touch")
def touch_short_term(user_id: str, memory_id: str) -> dict[str, Any]:
    """记录记忆被 Agent 实际使用一次，为 short → mid 晋升提供热度信号。"""

    item = orchestrator.touch_short_term_item(user_id, memory_id)
    return {
        "user_id": user_id,
        "memory_id": memory_id,
        "touched": item is not None,
        "access_count": item.metadata.get("access_count") if item else None,
        "heat": item.metadata.get("heat") if item else None,
    }


@app.get("/mid-term/{user_id}")
def list_mid_term(
    user_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    scene_id: str | None = None,
    memory_type: MemoryType | None = None,
) -> dict[str, Any]:
    parsed_type = MemoryType(memory_type) if memory_type is not None else None
    items = orchestrator.list_mid_term(
        user_id,
        limit=limit,
        scene_id=scene_id,
        memory_type=parsed_type,
    )
    stats = orchestrator.mid_term_stats(user_id)
    return {
        "user_id": user_id,
        "count": len(items),
        "capacity": stats.capacity,
        "preference_count": stats.preference_count,
        "knowledge_count": stats.knowledge_count,
        "avg_heat": stats.avg_heat,
        "items": [item.model_dump(mode="json") for item in items],
    }


@app.post("/consolidate/{user_id}/mid")
def consolidate_mid(user_id: str) -> dict[str, Any]:
    result = orchestrator.consolidate_mid(user_id)
    return {
        "user_id": result.user_id,
        "promoted_to_mid": result.promoted_to_mid,
        "short_remaining": result.short_remaining,
        "mid_remaining": result.mid_remaining,
    }


@app.post("/consolidate/{user_id}")
def consolidate(user_id: str) -> dict[str, Any]:
    result = orchestrator.consolidate(user_id)
    return {
        "user_id": result.user_id,
        "promoted_to_mid": result.promoted_to_mid,
        "promoted_to_long": result.promoted_to_long,
        "retained_in_mid": result.retained_in_mid,
        "short_remaining": result.short_remaining,
        "mid_remaining": result.mid_remaining,
        "stored_memory_ids": result.stored_memory_ids,
    }


@app.post("/store-entry")
def store_entry(req: StoreEntryRequest) -> dict[str, Any]:
    result = orchestrator.store_memory_entry(req.entry)
    return {
        "memory_id": result.memory_id,
        "created": result.created,
        "reason": result.reason,
        "superseded_memory_id": result.superseded_memory_id,
    }


@app.get("/preferences/{user_id}")
def list_preferences(
    user_id: str,
    preference_key: str | None = None,
    latest_only: bool = True,
    top_k: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    result = orchestrator.list_preferences(
        user_id,
        preference_key=preference_key,
        latest_only=latest_only,
        top_k=top_k,
    )
    return {
        "user_id": user_id,
        "count": len(result.items),
        "latency_ms": result.latency_ms,
        "items": [item.model_dump(mode="json") for item in result.items],
    }


@app.post("/preferences/extract")
def extract_preferences(req: PreferenceExtractRequest) -> dict[str, Any]:
    """从文本自动提取偏好并写入权威存储（含版本历史）。"""

    result = orchestrator.extract_preferences_from_text(
        req.text,
        user_id=req.user_id,
        scene_id=req.scene_id,
        source=req.source,
    )
    return {
        "user_id": result.user_id,
        "extracted_count": result.extracted_count,
        "mode": result.mode,
        "degraded_to_rules": result.degraded_to_rules,
        "entries": [entry.model_dump(mode="json") for entry in result.entries],
        "stored": [
            {
                "memory_id": item.memory_id,
                "created": item.created,
                "reason": item.reason,
                "superseded_memory_id": item.superseded_memory_id,
            }
            for item in result.stored
        ],
    }


@app.get("/preferences/{user_id}/profile")
def preference_profile(
    user_id: str,
    scene_id: str | None = None,
    global_only: bool = False,
) -> dict[str, Any]:
    """结构化偏好画像（以权威长期存储为准）。"""

    profile = orchestrator.get_preference_profile(
        user_id,
        scene_id=scene_id,
        global_only=global_only,
    )
    return {
        "user_id": user_id,
        "scene_id": scene_id,
        "global_only": global_only,
        "profile": profile,
    }


@app.get("/preferences/{user_id}/history")
def preference_history(
    user_id: str,
    preference_key: str = Query(..., min_length=1),
) -> dict[str, Any]:
    """权威长期存储版本链。"""

    items = orchestrator.get_preference_history(user_id, preference_key)
    return {
        "user_id": user_id,
        "preference_key": preference_key,
        "count": len(items),
        "items": [item.model_dump(mode="json") for item in items],
    }


@app.get("/memories/{user_id}")
def list_memories(
    user_id: str,
    memory_type: str | None = None,
    source: str | None = None,
    scene_id: str | None = None,
    include_superseded: bool = False,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """只读分页浏览已保存长期记忆（TASK-014，独立于本轮聊天召回）。

    稳定排序（创建时间倒序）、类型/来源/场景筛选；items 无 embedding，
    content 为入库时已脱敏文本。匹配总数超浏览上限时报 400 要求细化筛选。
    """
    try:
        page = orchestrator.list_memories_page(
            user_id,
            memory_type=memory_type,
            source=source,
            scene_id=scene_id,
            include_superseded=include_superseded,
            offset=offset,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "user_id": user_id,
        "filters": {
            "memory_type": memory_type,
            "source": source,
            "scene_id": scene_id,
            "include_superseded": include_superseded,
        },
        **page,
    }


@app.get("/memories/{user_id}/{memory_id}")
def memory_detail(user_id: str, memory_id: str) -> dict[str, Any]:
    """单条记忆详情；跨用户或不存在一律 404（不泄露存在性）。"""
    record = orchestrator.get_memory_detail(user_id, memory_id)
    if record is None:
        raise HTTPException(status_code=404, detail="memory not found")
    return {"user_id": user_id, "memory": record}


@app.post("/recall")
def recall(req: RecallRequest) -> dict[str, Any]:
    parsed_type = MemoryType(req.memory_type) if req.memory_type is not None else None
    result = orchestrator.recall(
        RetrievalQuery(
            query=req.query,
            user_id=req.user_id,
            memory_type=parsed_type,
            scene_id=req.scene_id,
            top_k=req.top_k,
            retrieval_mode=req.retrieval_mode,
        ),
        filters=req.filters,
    )
    return {
        "user_id": req.user_id,
        "count": len(result.items),
        "latency_ms": result.latency_ms,
        "strategy": result.strategy,
        "items": [item.model_dump(mode="json") for item in result.items],
    }


@app.post("/forget")
def forget(req: ForgetRequest) -> dict[str, Any]:
    deleted_ids = orchestrator.forget(req.user_id, req.instruction)
    # 遗忘联动（TASK-018 / Issue #23）：写墓碑 + 抑制引用这些记忆的会话消息
    # （正文替换为占位），保证相关文本不经恢复、下次请求或**晚到的回合**
    # 重新送给模型（幂等）
    session_store.forget_memories(req.user_id, deleted_ids)
    return {
        "user_id": req.user_id,
        "instruction": req.instruction,
        "count": len(deleted_ids),
        "deleted_ids": deleted_ids,
    }


@app.get("/staging/stats")
def staging_stats(user_id: str | None = None) -> dict[str, Any]:
    """ingestion 拒绝码分布与处理耗时分位数。"""

    body = orchestrator.staging_stats(user_id)
    if user_id is not None:
        body["user_id"] = user_id
    return body


@app.post("/staging/purge")
def purge_staging(req: StagingPurgeRequest) -> dict[str, Any]:
    """手动执行 ingestion raw/audit 保留期清理；自动 purge 由配置间隔触发。"""

    return orchestrator.purge_staging(
        raw_retention_days=req.raw_retention_days,
        audit_retention_days=req.audit_retention_days,
    )


# ---------------------------------------------------------------------------
# TASK-026：U 盘便携包模式——由 FastAPI 同时托管前端 dist（无需 Node）。
# 启动器设置 OS_AGENT_SERVE_FRONTEND=1 时启用；开发/测试默认关闭。
# 前端请求前缀 /api 与 vite 代理一致在此剥离（/api/agent/... → /agent/...）。
# ---------------------------------------------------------------------------
_frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
if os.getenv("OS_AGENT_SERVE_FRONTEND", "0") == "1" and _frontend_dist.is_dir():
    from fastapi.staticfiles import StaticFiles
    from starlette.requests import Request

    @app.middleware("http")
    async def _strip_api_prefix(request: Request, call_next):
        if request.scope["path"].startswith("/api/"):
            request.scope["path"] = request.scope["path"][4:]
        return await call_next(request)

    app.mount("/", StaticFiles(directory=str(_frontend_dist), html=True),
              name="frontend")
