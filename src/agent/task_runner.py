"""通用任务执行器（TASK-042）：门控、统一动作目录分发与运行记录关联。

门控优先级（任何一步不满足即停 waiting_user，不启动被拦截的动作）：
  1. 任务暂停/终态 → 拒绝（store 层守卫）
  2. assist 模式 → 不执行，返回提示文本（提示协助口径）
  3. unknown 步骤 → 拒绝；须用户核对（review）回 pending 后显式重试
  4. external 步骤 → 必须已有确认且参数指纹一致；内容变化即作废确认
  5. 互斥写动作（mutates）在任务通道暂不开放（走聊天确认通道）

执行走 TASK-021 目录 dispatch_action 或确定性本地步骤（local:*，纯本
地计算/留痕，无外部业务写入）；每次执行经 RunStore 记录（幂等键含步
骤 updated_at，核对重试产生新键），run_record_id 回填到步骤。
"""

from __future__ import annotations

import hashlib
import json
import os
from uuid import uuid4

from src.agent.task_store import TaskStoreError
from typing import Any

# 同进程活跃执行登记：recover 只处理遗留（上一进程）running 任务，
# 不误伤当前进程仍在执行的步骤（复审项：首次查询触发 recover 需区分）。
# 引用计数：run_all 与单步执行可能重叠；被门控拒绝的重复请求不得移除
# 首个执行者的登记（复审实测：并发重复请求被拒后恢复流程误标 unknown）。
_ACTIVE_TASK_KEYS: dict[tuple[str, str], int] = {}
_ACTIVE_LOCK = __import__("threading").Lock()


def active_task_keys() -> set[tuple[str, str]]:
    with _ACTIVE_LOCK:
        return {key for key, count in _ACTIVE_TASK_KEYS.items() if count > 0}


def _enter_active(user_id: str, task_id: str) -> None:
    with _ACTIVE_LOCK:
        key = (user_id, task_id)
        _ACTIVE_TASK_KEYS[key] = _ACTIVE_TASK_KEYS.get(key, 0) + 1


def _leave_active(user_id: str, task_id: str) -> None:
    with _ACTIVE_LOCK:
        key = (user_id, task_id)
        count = _ACTIVE_TASK_KEYS.get(key, 0) - 1
        if count > 0:
            _ACTIVE_TASK_KEYS[key] = count
        else:
            _ACTIVE_TASK_KEYS.pop(key, None)


def _norm(text: str) -> str:
    return "".join(str(text or "").split()).lower()


def _step_authorized(step: dict[str, Any], scope: list[str]) -> bool:
    """授权范围过滤：**按明确的步骤 ID 授权**。

    复审实测：宽泛名称（如「整理」）经互相包含匹配会放行多个步骤。
    现要求授权范围条目与 step_id 严格相等（忽略大小写与空白）；名称与
    动作文本不再作为授权依据。
    """
    step_id = _norm(step.get("step_id"))
    if not step_id:
        return False
    return any(_norm(item) == step_id for item in scope if _norm(item))


GUIDE = {
    "assist": "提示协助模式：以下步骤由你亲自操作，Agent 提供说明。",
}


def _fingerprint(args: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(args, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


class TaskStepError(RuntimeError):
    """步骤被门控拦截或参数非法；message 面向用户可读。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TaskRunner:
    """对 store 中任务的步骤执行门控与分发；无执行线程，全部显式触发。"""

    def __init__(self, store, run_store=None) -> None:
        self.store = store
        self.run_store = run_store

    # -- 入口 ---------------------------------------------------------------

    def run_step(self, user_id: str, task_id: str, step_id: str) -> dict[str, Any]:
        task = self.store.get_task(user_id, task_id)
        if task is None:
            raise TaskStepError("task_not_found", "任务不存在。")
        try:
            return self._run_step_checked(user_id, task_id, task, step_id)
        except TaskStoreError as exc:
            raise TaskStepError("task_not_runnable", str(exc)) from exc

    def _run_step_checked(self, user_id: str, task_id: str,
                          task: dict[str, Any], step_id: str) -> dict[str, Any]:
        if task["mode"] == "assist":
            raise TaskStepError("assist_mode", GUIDE["assist"] + self._plan_text(task))
        step = self.store.get_step(user_id, task_id, step_id)
        if step is None:
            raise TaskStepError("step_not_found", "步骤不存在。")
        if step["status"] == "unknown":
            self.store.set_task_status(user_id, task_id, "waiting_user",
                                       detail="结果未知，等待核对",
                                       expect=("ready", "waiting_user"))
            raise TaskStepError(
                "review_required", "该步骤结果未知，请先核对再显式重试。")
        if step["status"] == "done":
            return step
        if step["status"] != "pending":
            raise TaskStepError(
                "step_not_runnable", f"步骤当前状态 {step['status']}，不能执行。")
        if step["external"]:
            try:
                self._ensure_external_confirmed(step, task)
            except TaskStepError as exc:
                # 外发被拦：任务停在等待用户（异常/外发前停下确认）
                self.store.set_task_status(user_id, task_id, "waiting_user",
                                           detail=exc.message, expect=("ready", "waiting_user"))
                raise
        return self._execute(user_id, task_id, step)

    def confirm_external(self, user_id: str, task_id: str,
                         step_id: str) -> dict[str, Any]:
        task = self.store.get_task(user_id, task_id)
        if task is None:
            raise TaskStepError("task_not_found", "任务不存在。")
        step = self.store.get_step(user_id, task_id, step_id)
        if step is None:
            raise TaskStepError("step_not_found", "步骤不存在。")
        if not step["external"]:
            raise TaskStepError("not_external", "该步骤不是外发步骤。")
        self.store.confirm_step(user_id, task_id, step_id,
                                scope=_fingerprint(step["args"]))
        updated = self.store.get_step(user_id, task_id, step_id)
        assert updated is not None
        return updated

    def review_unknown(self, user_id: str, task_id: str,
                       step_id: str) -> dict[str, Any]:
        task = self.store.get_task(user_id, task_id)
        if task is None:
            raise TaskStepError("task_not_found", "任务不存在。")
        updated = self.store.confirm_step(user_id, task_id, step_id, review=True)
        if updated is None:
            raise TaskStepError("step_not_found", "步骤不存在。")
        return updated

    def run_all(self, user_id: str, task_id: str) -> dict[str, Any]:
        """授权代办执行：按顺序执行全部待执行的非外发步骤。

        - 仅 delegate 模式可用（assist 只提示、step 需逐步显式触发）；
        - 外发步骤（external）不自动执行——停下并置 waiting_user；
        - 结果未知/失败同样立即停下，不继续后续步骤；
        - 返回执行后的完整任务（父状态、步骤回执与计数一并刷新）。
        """
        task = self.store.get_task(user_id, task_id)
        if task is None:
            raise TaskStepError("task_not_found", "任务不存在。")
        if task["mode"] != "delegate":
            raise TaskStepError(
                "not_delegate",
                "只有授权代办模式可以连续执行；分步协作请逐步执行。")
        if task["status"] in ("suspended", "completed", "failed"):
            raise TaskStepError(
                "task_not_runnable",
                f"任务状态 {task['status']}，不能继续执行。")
        scope = [str(item) for item in (task.get("scope") or [])]
        if not scope:
            names = "；".join(s["name"] for s in task["steps"] if not s["external"])
            raise TaskStepError(
                "scope_required",
                "授权范围为空：代办执行必须按步骤 ID 列明允许的步骤"
                "（每行一个，例如 collect）。"
                f"待授权步骤：{names}")
        unknown = [s for s in task["steps"] if s["status"] == "unknown"]
        if unknown:
            names = "；".join(s["name"] for s in unknown)
            raise TaskStepError(
                "review_required",
                f"存在结果未知的步骤（{names}），请先核对再继续代办。")
        pending = [s for s in task["steps"] if s["status"] == "pending"]
        if not pending:
            raise TaskStepError("nothing_to_run", "没有待执行的步骤。")
        stopped = None
        _enter_active(user_id, task_id)
        try:
            for step in pending:
                # 外发步骤先停：无论是否在授权范围都要单独确认，不自动执行
                if step["external"]:
                    stopped = "external_confirmation_required"
                    try:
                        self.store.set_task_status(
                            user_id, task_id, "waiting_user",
                            detail="外发/正式提交步骤需单独确认，已停在等待用户",
                            expect=("ready", "running"))
                    except TaskStoreError:
                        pass
                    break
                # 授权范围过滤（服务端强制，前端填写不能绕过）
                if not _step_authorized(step, scope):
                    stopped = "step_out_of_scope"
                    self.store.set_task_status(
                        user_id, task_id, "waiting_user",
                        detail=(f"步骤「{step['name']}」（ID {step['step_id']}）"
                                "不在授权范围内，未执行；请按步骤 ID 补充授权范围"),
                        expect=("ready", "running"))
                    break
                try:
                    self.run_step(user_id, task_id, step["step_id"])
                except TaskStepError as exc:
                    stopped = exc.code
                    break
                except TaskStoreError:
                    stopped = "task_not_runnable"
                    break
                # 按完整顺序：本步未 done（failed/unknown）即停，不继续后续步骤
                latest = self.store.get_step(user_id, task_id, step["step_id"])
                if latest is None or latest["status"] != "done":
                    stopped = "step_" + (latest["status"] if latest else "missing")
                    break
                # 用户中途暂停/接管：保留状态并停止
                current = self.store.get_task(user_id, task_id)
                if current is None or current["status"] in ("suspended",):
                    stopped = "task_paused"
                    break
        finally:
            _leave_active(user_id, task_id)
        final = self.store.get_task(user_id, task_id)
        assert final is not None
        if stopped:
            final["stopped_reason"] = stopped
        return final

    # -- 门控 ---------------------------------------------------------------

    def _ensure_external_confirmed(self, step: dict[str, Any],
                                   task: dict[str, Any]) -> None:
        if not step["confirmed_at"]:
            raise TaskStepError(
                "external_confirmation_required",
                "外发/正式提交步骤需要单独确认；已停在等待用户。")
        if step["confirmed_scope"] != _fingerprint(step["args"]):
            # 参数/内容在确认后发生变化：作废确认（重放不能继承上次批准）
            self.store.reset_external_confirm(task["user_id"], task["id"],
                                              step["step_id"])
            raise TaskStepError(
                "confirmation_stale", "步骤内容已变化，原确认作废，请重新确认。")

    # -- 执行 ---------------------------------------------------------------

    def _execute(self, user_id: str, task_id: str,
                 step: dict[str, Any]) -> dict[str, Any]:
        task = self.store.get_task(user_id, task_id)
        assert task is not None
        # TASK-042 复审：活跃登记必须先于步骤认领提交。若先认领后登记，
        # “认领已提交、登记未写入”的窗口内 recover 会看到 running 任务却
        # 不在 skip_keys 中，把仍在执行的步骤误标 unknown（原请求随后
        # 因 claim_lost 回 409）。先登记后认领后，running 状态一出现就
        # 一定伴随活跃登记；被拒的重复请求在 finally 中自减，不影响
        # 首个执行者的计数。
        _enter_active(user_id, task_id)
        try:
            running = self.store.mark_step_running(
                user_id, task_id, step["step_id"], expected_step=step)
            if running is None:
                raise TaskStepError("step_not_found", "步骤不存在。")
            return self._execute_claimed(user_id, task_id, task, running)
        finally:
            _leave_active(user_id, task_id)

    def _execute_claimed(self, user_id: str, task_id: str,
                         task: dict[str, Any],
                         running: dict[str, Any]) -> dict[str, Any]:
        run_record_id = self._begin_run_record(task, running)
        action = running["action"]
        try:
            if action.startswith("local:"):
                result = _run_local(action[len("local:"):], task, running)
                ok, error = True, None
            else:
                ok, result, error = _dispatch_catalog(action, running["args"])
        except TaskStepError:
            self.store.finish_step(user_id, task_id, running["step_id"],
                                   status="failed", error_code="step_failed",
                                   run_record_id=run_record_id, attempt=running["updated_at"])
            self._finish_run_record(user_id, run_record_id, "failed",
                                    "step_failed")
            raise
        except Exception:
            self.store.finish_step(user_id, task_id, running["step_id"], status="unknown",
                                   error_code="execution_unknown", run_record_id=run_record_id,
                                   attempt=running["updated_at"])
            self._finish_run_record(user_id, run_record_id, "needs_review", "execution_unknown")
            raise
        status = "done" if ok else "failed"
        step = self.store.finish_step(
            user_id, task_id, running["step_id"], status=status, result=result,
            error_code=error, run_record_id=run_record_id, attempt=running["updated_at"],
            draft_update=_draft_update(result) if ok else None)
        if step is None:
            self._finish_run_record(user_id, run_record_id, "needs_review", "claim_lost")
            raise TaskStepError("review_required", "步骤状态已变化，请核对当前记录。")
        self._finish_run_record(user_id, run_record_id, "completed" if ok else "failed", error)
        return step

    def _begin_run_record(self, task: dict[str, Any],
                          step: dict[str, Any]) -> str | None:
        """步骤执行经 RunStore 记录（TASK-022）；幂等键含步骤 updated_at，
        核对重试产生新键。"""
        if self.run_store is None:
            return None
        try:
            record, dup = self.run_store.begin_run(
                task["user_id"], "task-" + uuid4().hex,
                route="task",
                idempotency_key=f"task:{task['id']}:{step['step_id']}:"
                                f"{step['updated_at']}")
            if not dup:
                self.run_store.mark_running(task["user_id"], record["id"])
            return record["id"]
        except Exception:  # noqa: BLE001 —— 记录失败不阻断执行，如实降级
            return None

    def _finish_run_record(self, user_id: str, run_record_id: str | None,
                           status: str, error: str | None) -> None:
        if self.run_store is None or run_record_id is None:
            return
        try:
            self.run_store.finish_run(user_id, run_record_id, status,
                                      stop_reason=error, steps=[])
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _plan_text(task: dict[str, Any]) -> str:
        lines = [f"{i + 1}. {s['name']}（{s['status']}）"
                 for i, s in enumerate(task["steps"])]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 目录动作分发（同调度器 default_runner 的权限口径）
# ---------------------------------------------------------------------------

def _dispatch_catalog(action_name: str, args: dict[str, Any]) -> tuple[bool, str | None, str | None]:
    """任务通道的动作权限口径：只读本地动作直接可用；联网/终端/记忆按
    开关；写动作一律拒绝（走聊天确认通道，任务通道不代替确认）。"""
    from src.agent.actions import ActionContext, get_action

    action = get_action(action_name)
    if action is None:
        return False, None, f"动作不存在：{action_name}"
    gated = {
        "web_fetch": os.getenv("AGENT_ENABLE_WEB_TOOL", "0") == "1",
        "exec_terminal": os.getenv("AGENT_ENABLE_EXEC_TOOL", "0") == "1",
        "search_memory": False,
    }
    if action_name in gated:
        if not gated[action_name]:
            return False, None, f"动作当前不可用（开关未开）：{action_name}"
    if action.mutates:
        return False, None, "变更类动作需在聊天中经确认卡执行，任务通道不代替确认"
    ctx = ActionContext(tools_enabled=True)
    ok, content, error = _dispatch_action(action_name, args, ctx)
    return ok, (content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)), error


def _dispatch_action(action_name: str, args: dict[str, Any], ctx):
    from src.agent.actions import dispatch_action
    return dispatch_action(action_name, args, ctx)


# ---------------------------------------------------------------------------
# 确定性本地步骤（纯本地计算/留痕；不产生外部业务写入）
# ---------------------------------------------------------------------------

def _run_local(name: str, task: dict[str, Any], step: dict[str, Any]) -> str:
    args = step["args"]
    if name == "schedule_draft":
        text = str(args.get("text") or "")
        items = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            items.append({"raw": line, "time": _extract_time(line)})
        return json.dumps({"schedule": items}, ensure_ascii=False)
    if name == "parse_fields":
        text = str(args.get("text") or "")
        fields = {}
        for line in text.splitlines():
            if ":" in line:
                key, _, value = line.partition(":")
                fields[key.strip()] = value.strip()
        return json.dumps({"fields": fields}, ensure_ascii=False)
    if name == "verify_fields":
        fields = (task.get("draft") or {}).get("fields") or {}
        expected = args.get("expected") or {}
        diffs = [
            {"field": key, "source": fields.get(key), "expected": expected[key]}
            for key in expected if fields.get(key) != expected[key]
        ]
        return json.dumps(
            {"verify": {"result": "pass" if not diffs else "diff",
                        "diffs": diffs}},
            ensure_ascii=False)
    if name == "record_submission":
        return json.dumps({
            "outbox": {
                "recorded_at": "local",
                "note": "本地留痕：未接外部系统，正式外发需另行接入",
                "summary": str(args.get("summary") or ""),
            }
        }, ensure_ascii=False)
    raise TaskStepError("unknown_local_step", f"未知本地步骤：{name}")


def _extract_time(line: str) -> str | None:
    import re
    match = re.search(r"(\d{1,2}[:：]\d{2})", line)
    return match.group(1).replace("：", ":") if match else None


def _draft_update(result: str | None) -> dict[str, Any]:
    if not result:
        return {}
    try:
        payload = json.loads(result)
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: payload[key] for key in ("schedule", "fields", "verify", "outbox") if key in payload}


# ---------------------------------------------------------------------------
# 样例流模板（两类任务走同一状态机与接管机制）
# ---------------------------------------------------------------------------

TEMPLATES: dict[str, dict[str, Any]] = {
    "life_schedule": {
        "goal_hint": "生活通知整理日程草稿",
        "steps": [
            {"step_id": "collect", "name": "获取当前时间基准",
             "action": "get_current_datetime", "arg_keys": []},
            {"step_id": "organize", "name": "整理日程草稿",
             "action": "local:schedule_draft", "arg_keys": ["text"]},
            {"step_id": "push", "name": "写入日历（外发）",
             "action": "local:record_submission", "arg_keys": ["summary"],
             "external": True},
        ],
    },
    "work_verify": {
        "goal_hint": "工作资料字段核验",
        "steps": [
            {"step_id": "parse", "name": "提取资料字段",
             "action": "local:parse_fields", "arg_keys": ["text"]},
            {"step_id": "verify", "name": "核对字段与预期",
             "action": "local:verify_fields", "arg_keys": ["expected"]},
            {"step_id": "submit", "name": "提交核验结果（外发）",
             "action": "local:record_submission", "arg_keys": ["summary"],
             "external": True},
        ],
    },
}


def build_plan(kind: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """按样例模板生成计划；payload 注入各步骤参数（来源文本/预期字段等）。"""
    template = TEMPLATES.get(kind)
    if template is None:
        raise TaskStepError("unknown_kind", f"未知任务类型：{kind}")
    steps = []
    for item in template["steps"]:
        step = dict(item)
        arg_keys = list(step.pop("arg_keys", []))
        extra = (payload.get("step_args") or {}).get(step["step_id"], {})
        args = {key: payload[key] for key in arg_keys if payload.get(key) is not None}
        args.update({k: v for k, v in extra.items() if v is not None})
        step["args"] = args
        steps.append(step)
    return steps
