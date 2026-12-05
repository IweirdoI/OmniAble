"""本地定时任务与错过执行处理（TASK-031 / Issue #39）。

宿主运行期间触发的本地调度器；任务定义与触发历史持久化（SQLite
`data/scheduler.db`，与 agent_runs.db 同风格），重启后可见错过的时点。

核心设计：
- **可控时钟**：`clock` / `sleep` 可注入——测试用假时钟驱动睡眠唤醒、
  重启、夏令时（DST）重复/跳时与双实例竞争。
- **时区与预览**：daily 任务按 `zoneinfo` 解析本地时间；`preview()` 给出
  下次执行时刻。DST 语义：重复时刻（fall-back）只触发一次（按 UTC 时刻
  去重）；跳时（spring-forward）不存在的本地时刻顺延到下一有效时刻。
- **单次时点只创建一条运行**：`fire_log` 主键 (task_id, fire_key) 去重 +
  运行记录幂等键 `sched:{task_id}:{fire_key}`（对接 TASK-022），双实例
  竞争与重试下同一时点最多一条运行。
- **错过执行**：重启/睡眠后从 last_fired 到 now 之间错过的时点——
  最近一次补发执行（outcome=missed 标注），更早的仅记录 missed，
  不逐条补发风暴；界面据 fire_log 显示错过。
- **双实例互斥**：`leases` 表租约 + 心跳；持有租约的实例才触发，另一
  实例待命；持有者崩溃后租约过期由存活实例接管。
- **高影响写入无人确认不执行**：变更类动作（write/edit/delete_file）
  在调度触发时没有交互通道 → 不执行，记录 waiting_confirmation
  （「需人在场则等待」，复用 TASK-020 的受控文件变更集合）。
- **无人值守权限**：触发时检查归属标识和动作开关。仅自动执行计算和
  读取当前时间。工作区、网络、记忆和插件动作等待相应权限接入。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.common.data_paths import resolve_data_path

if TYPE_CHECKING:
    from src.agent.run_store import RunStore

DEFAULT_DB_PATH = "data/scheduler.db"
DEFAULT_LEASE_TTL = 30.0
DEFAULT_TICK_INTERVAL = 1.0
_LOG = logging.getLogger(__name__)
_UNATTENDED_ACTIONS = frozenset({"calculate", "get_current_datetime"})
# 显式授权表：默认只允许计算与读取时间；其余动作（含插件只读动作）必须
# 由用户逐项授权，撤销后立即停用使用该动作的任务（TASK-031 复审）。
_DEFAULT_AUTHORIZED_ACTIONS = _UNATTENDED_ACTIONS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    args_json TEXT NOT NULL DEFAULT '{}',
    schedule_kind TEXT NOT NULL,
    schedule_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_fired_at TEXT,
    next_fire_at TEXT,
    action_version TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS leases (
    name TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fire_log (
    task_id TEXT NOT NULL,
    fire_key TEXT NOT NULL,
    fired_at TEXT NOT NULL,
    run_id TEXT,
    outcome TEXT NOT NULL,
    detail TEXT,
    confirmation_json TEXT,
    confirming_at TEXT,
    decision_token TEXT,
    PRIMARY KEY (task_id, fire_key)
);
CREATE TABLE IF NOT EXISTS authorizations (
    user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    granted INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, action)
);
"""

def _now_iso(clock: Callable[[], float]) -> str:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _validate_schedule(*, kind: str, schedule: dict) -> None:
    """保存前校验 schedule 内容（复核项：无效任务不得入库中断循环）。"""
    if kind == "once":
        try:
            _parse_iso(str(schedule.get("at") or ""))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"once 任务需要合法的 at 时刻：{exc}") from exc
    elif kind == "interval":
        every = schedule.get("every_seconds")
        if (not isinstance(every, (int, float)) or isinstance(every, bool)
                or not 1 <= every <= timedelta.max.total_seconds() or int(every) != every):
            raise ValueError("interval 任务需要整秒且大于等于 1 的 every_seconds")
        if "start" in schedule:
            _parse_iso(str(schedule["start"]))
    elif kind == "daily":
        time_spec = str(schedule.get("time") or "")
        if not re.fullmatch(r"\d{1,2}:\d{2}", time_spec):
            raise ValueError('daily 任务需要 "HH:MM" 格式的 time')
        hh, mm = (int(x) for x in time_spec.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"time 时刻非法：{time_spec}")
        tz = schedule.get("tz")
        if tz is not None and not isinstance(tz, str):
            raise ValueError("tz 必须是时区名称")
        try:
            _zone(tz)
        except ValueError as exc:
            raise ValueError(f"时区非法：{exc}") from exc


class TaskStore:
    """任务定义、租约与触发历史的持久层；线程安全。"""

    def __init__(self, db_path: str | Path | None = None, *,
                 project_root: str | None = None) -> None:
        configured = db_path or os.getenv("OS_AGENT_SCHEDULER_DB")
        resolved_path = Path(configured) if configured else resolve_data_path(DEFAULT_DB_PATH)
        if project_root and not resolved_path.is_absolute():
            resolved_path = Path(project_root) / resolved_path
        self.path = resolved_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        # 旧库迁移：action_version 为 TASK-031 复审新增的插件版本绑定列。
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)")}
        if "action_version" not in columns:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN action_version TEXT")
        fire_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(fire_log)")}
        if "confirmation_json" not in fire_columns:
            self._conn.execute("ALTER TABLE fire_log ADD COLUMN confirmation_json TEXT")
        if "confirming_at" not in fire_columns:
            self._conn.execute("ALTER TABLE fire_log ADD COLUMN confirming_at TEXT")
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- 任务 CRUD ----------------------------------------------------------

    def create_task(self, user_id: str, action: str, args: dict, *,
                    schedule_kind: str, schedule: dict,
                    now: str | None = None,
                    action_version: str | None = None) -> dict[str, Any]:
        """新建任务；schedule_kind ∈ once | interval | daily。

        schedule：
          once     {"at": ISO 本地时间}
          interval {"every_seconds": N, "start": ISO（可选，缺省 now）}
          daily    {"time": "HH:MM", "tz": "Asia/Shanghai"}

        action_version：插件动作在创建时绑定的版本；触发时与当前安装版本
        不一致 → needs_review，不执行（TASK-031 复审：插件版本复查）。
        """
        if schedule_kind not in {"once", "interval", "daily"}:
            raise ValueError(f"不支持的调度类型：{schedule_kind}")
        _validate_schedule(kind=schedule_kind, schedule=schedule)
        task_id = "task-" + uuid.uuid4().hex[:12]
        ts = now or datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            next_fire_after({"schedule_kind": schedule_kind, "schedule": schedule,
                             "created_at": ts}, ts)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("调度时间超出有效范围") from exc
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO tasks(id, user_id, action, args_json, schedule_kind,"
                " schedule_json, enabled, created_at, updated_at, action_version)"
                " VALUES(:id, :u, :a, :args, :kind, :sched, 1, :ts, :ts, :ver)",
                {"id": task_id, "u": user_id, "a": action,
                 "args": json.dumps(args, ensure_ascii=False),
                 "kind": schedule_kind,
                 "sched": json.dumps(schedule, ensure_ascii=False), "ts": ts,
                 "ver": action_version})
        return self.get_task(user_id, task_id)

    def get_task(self, user_id: str, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id=:id AND user_id=:u",
                {"id": task_id, "u": user_id}).fetchone()
        return self._expand(row) if row else None

    def list_tasks(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE user_id=:u ORDER BY updated_at DESC",
                {"u": user_id}).fetchall()
        return [self._expand(r) for r in rows]

    def set_enabled(self, user_id: str, task_id: str, enabled: bool) -> bool:
        """暂停/恢复任务。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE tasks SET enabled=:e, updated_at=:ts WHERE id=:id AND user_id=:u",
                {"e": 1 if enabled else 0, "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                 "id": task_id, "u": user_id})
            return cur.rowcount > 0

    def delete_task(self, user_id: str, task_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM tasks WHERE id=:id AND user_id=:u",
                {"id": task_id, "u": user_id})
            return cur.rowcount > 0

    # -- 无人值守授权（TASK-031 复审：授权撤销） ----------------------------

    def is_authorized(self, user_id: str, action: str) -> bool:
        """动作是否获准无人值守执行。

        默认仅 calculate / get_current_datetime；其余动作需显式授权。
        显式撤销（granted=0）优先于默认集合——撤销后立即拒绝。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT granted FROM authorizations WHERE user_id=:u AND action=:a",
                {"u": user_id, "a": action}).fetchone()
        if row is not None:
            return bool(row["granted"])
        return action in _DEFAULT_AUTHORIZED_ACTIONS

    def list_authorizations(self, user_id: str) -> list[dict[str, Any]]:
        """返回该用户的有效授权；默认项与显式覆盖合并，界面可直接渲染。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT action, granted, updated_at FROM authorizations"
                " WHERE user_id=:u ORDER BY action", {"u": user_id}).fetchall()
        explicit = {row["action"]: row for row in rows}
        actions = set(_DEFAULT_AUTHORIZED_ACTIONS) | set(explicit)
        result: list[dict[str, Any]] = []
        for action in sorted(actions):
            row = explicit.get(action)
            result.append({
                "action": action,
                "granted": bool(row["granted"]) if row else action in _DEFAULT_AUTHORIZED_ACTIONS,
                "source": "explicit" if row else "default",
                "updated_at": row["updated_at"] if row else None,
            })
        return result

    def set_authorization(self, user_id: str, action: str, granted: bool) -> dict[str, Any]:
        """授权/撤销；撤销同时停用使用该动作的任务（返回停用数量）。

        撤销是安全动作：不能让已登记的周期任务在撤销后继续触发，因此
        同一事务内暂停相关任务，用户需显式恢复。
        """
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO authorizations(user_id, action, granted, updated_at)"
                " VALUES(:u, :a, :g, :ts)"
                " ON CONFLICT(user_id, action) DO UPDATE SET"
                " granted=excluded.granted, updated_at=excluded.updated_at",
                {"u": user_id, "a": action, "g": 1 if granted else 0, "ts": ts})
            paused = 0
            if not granted:
                cur = self._conn.execute(
                    "UPDATE tasks SET enabled=0, updated_at=:ts"
                    " WHERE user_id=:u AND action=:a AND enabled=1",
                    {"ts": ts, "u": user_id, "a": action})
                paused = cur.rowcount
        return {"user_id": user_id, "action": action, "granted": granted,
                "paused_tasks": paused}

    def get_fire(self, user_id: str, task_id: str, fire_key: str) -> dict[str, Any] | None:
        """按归属用户读取一次触发记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT f.* FROM fire_log f JOIN tasks t ON t.id=f.task_id"
                " WHERE f.task_id=:tid AND f.fire_key=:key AND t.user_id=:u",
                {"tid": task_id, "key": fire_key, "u": user_id}).fetchone()
        return self._expand_fire(row) if row else None

    def resolve_fire(self, user_id: str, task_id: str, fire_key: str, *,
                     expected: str, outcome: str,
                     run_id: str | None = None,
                     detail: str | None = None) -> bool:
        """把指定状态的触发推进到新结果（确认入口用；跨用户不可改）。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET outcome=:o, run_id=:r, detail=:d"
                " WHERE task_id=:t AND fire_key=:k AND outcome=:expected"
                " AND EXISTS (SELECT 1 FROM tasks WHERE id=:t AND user_id=:u)",
                {"o": outcome, "r": run_id, "d": detail, "t": task_id,
                 "k": fire_key, "expected": expected, "u": user_id})
            return cur.rowcount > 0

    def set_fire_confirmation(self, task_id: str, fire_key: str,
                              confirmation: dict[str, Any] | None, *,
                              decision_token: str | None = None) -> bool:
        """登记触发时绑定的确认目标/版本与一次性宿主凭据。

        凭据只保存在 fire_log，历史接口不返回；可信宿主在确认前单独领取。
        """
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET confirmation_json=:c,"
                " decision_token=COALESCE(:tok, decision_token)"
                " WHERE task_id=:t AND fire_key=:k",
                {"c": json.dumps(confirmation, ensure_ascii=False) if confirmation else None,
                 "tok": decision_token, "t": task_id, "k": fire_key})
            return cur.rowcount > 0

    def get_confirmation_token(self, user_id: str, task_id: str,
                               fire_key: str) -> str | None:
        """仅对仍待确认且任务启用的触发返回宿主凭据（不对外展示）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT f.decision_token FROM fire_log f"
                " JOIN tasks t ON t.id=f.task_id"
                " WHERE f.task_id=:t AND f.fire_key=:k AND t.user_id=:u"
                " AND t.enabled=1 AND f.outcome='waiting_confirmation'",
                {"t": task_id, "k": fire_key, "u": user_id}).fetchone()
        if row is None or not row["decision_token"]:
            return None
        return str(row["decision_token"])

    def claim_confirmation(self, user_id: str, task_id: str, fire_key: str,
                           *, decision_token: str, now: str | None = None) -> bool:
        """原子领取一次等待中的确认；并发确认只有一个能进入执行。

        条件同时校验一次性宿主凭据与任务仍启用：凭证错误、旧确认或
        暂停后的确认都不能执行。
        """
        ts = now or datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET outcome='confirming', confirming_at=:now,"
                " detail='确认执行中', decision_token=NULL"
                " WHERE task_id=:t AND fire_key=:k"
                " AND outcome='waiting_confirmation'"
                " AND decision_token=:token"
                " AND EXISTS (SELECT 1 FROM tasks WHERE id=:t AND user_id=:u AND enabled=1)",
                {"t": task_id, "k": fire_key, "u": user_id, "now": ts,
                 "token": decision_token})
            return cur.rowcount > 0

    def mark_stale_confirmations(self, *, stale_seconds: float = 300,
                                 now: float | None = None) -> int:
        """确认执行进程崩溃后，超时的 confirming 转 needs_review。"""
        current = now if now is not None else time.time()
        cutoff = datetime.fromtimestamp(current - stale_seconds,
                                        tz=timezone.utc).astimezone().isoformat(
                                            timespec="seconds")
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET outcome='needs_review',"
                " detail='确认执行结果未确认' WHERE outcome='confirming'"
                " AND confirming_at IS NOT NULL"
                " AND julianday(confirming_at) < julianday(:cutoff)",
                {"cutoff": cutoff})
            return cur.rowcount

    def update_fire_state(self, task_id: str, *, last_fired_at: str,
                          next_fire_at: str | None, fire_key: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE tasks SET last_fired_at=:lf, next_fire_at=:nf, updated_at=:ts"
                " WHERE id=:id"
                " AND (last_fired_at IS NULL OR julianday(last_fired_at) <= julianday(:lf))"
                " AND (:key IS NULL OR EXISTS (SELECT 1 FROM fire_log"
                " WHERE task_id=:id AND fire_key=:key))",
                {"lf": last_fired_at, "nf": next_fire_at,
                 "ts": datetime.now().astimezone().isoformat(timespec="seconds"), "key": fire_key,
                 "id": task_id})

    # -- 触发历史（幂等去重） ------------------------------------------------

    def claim_fire(self, task_id: str, fire_key: str, *, fired_at: str,
                   outcome: str, run_id: str | None = None,
                   detail: str | None = None, owner: str | None = None,
                   now: float | None = None) -> bool:
        """登记一次触发；同 (task_id, fire_key) 已存在 → False（不重复执行）。

        主键去重保证「单次时点只创建一条运行」——双实例竞争与重试下
        同一时点最多一条。
        """
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO fire_log(task_id, fire_key, fired_at,"
                " run_id, outcome, detail) SELECT :t, :k, :at, :r, :o, :d"
                " WHERE EXISTS (SELECT 1 FROM tasks WHERE id=:t AND enabled=1)"
                " AND (:owner IS NULL OR EXISTS (SELECT 1 FROM leases"
                " WHERE name='scheduler' AND owner=:owner AND expires_at>:now))",
                {"t": task_id, "k": fire_key, "at": fired_at, "r": run_id,
                 "o": outcome, "d": detail, "owner": owner, "now": now})
            return cur.rowcount > 0

    def update_fire_outcome(self, task_id: str, fire_key: str, *,
                            outcome: str, run_id: str | None = None,
                            detail: str | None = None) -> bool:
        """触发完成后更新结果（executed/failed/waiting_confirmation 等）。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET outcome=:o, run_id=:r, detail=:d"
                " WHERE task_id=:t AND fire_key=:k AND outcome='pending'",
                {"o": outcome, "r": run_id, "d": detail,
                 "t": task_id, "k": fire_key})
            return cur.rowcount > 0

    def all_enabled_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE enabled=1").fetchall()
        return [self._expand(r) for r in rows]

    def mark_pending_fires_needs_review(self, owner: str, now: float) -> int:
        """把遗留 pending 的触发标为 needs_review（重启恢复：结果无法
        确认 → 待核对；正常流程 runner 完成即更新，pending 只在崩溃遗留）。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE fire_log SET outcome='needs_review',"
                " detail='触发结果未确认' WHERE outcome='pending'"
                " AND EXISTS (SELECT 1 FROM leases WHERE name='scheduler'"
                " AND owner=:owner AND expires_at>:now)", {"owner": owner, "now": now})
            return cur.rowcount

    def record_task_error(self, task_id: str, detail: str) -> None:
        """单任务调度异常留痕（不影响其它任务继续调度）。

        fire_key 带随机后缀 + OR IGNORE：多次记录同任务错误互不冲突，
        且留痕自身的失败绝不逃出调度循环（复核项：无效任务隔离）。
        """
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO fire_log(task_id, fire_key, fired_at,"
                " outcome, detail) VALUES(:t, :k, :at, 'scheduler_error', :d)",
                {"t": task_id,
                 "k": "error@" + uuid.uuid4().hex[:12],
                 "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                 "d": detail[:200]})

    def fire_history(self, user_id: str, task_id: str,
                     *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.* FROM fire_log f JOIN tasks t ON t.id = f.task_id"
                " WHERE f.task_id=:tid AND t.user_id=:u"
                " ORDER BY f.fired_at DESC LIMIT :l",
                {"tid": task_id, "u": user_id, "l": limit}).fetchall()
        return [self._expand_fire(r) for r in rows]

    # -- 租约（双实例互斥） --------------------------------------------------

    def acquire_lease(self, name: str, owner: str, *, ttl: float,
                      now: float) -> bool:
        """获取/续租；持有者崩溃（expires_at 过期）后由新实例接管。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO leases(name, owner, expires_at) VALUES(:n, :o, :e)"
                " ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,"
                " expires_at=excluded.expires_at"
                " WHERE leases.owner=:o OR leases.expires_at<=:now",
                {"n": name, "o": owner, "e": now + ttl, "now": now})
            return cur.rowcount > 0

    def release_lease(self, name: str, owner: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM leases WHERE name=:n AND owner=:o",
                {"n": name, "o": owner})

    # -- 内部 ---------------------------------------------------------------

    @staticmethod
    def _expand(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record["args"] = json.loads(record.pop("args_json") or "{}")
        record["schedule"] = json.loads(record.pop("schedule_json") or "{}")
        record["enabled"] = bool(record["enabled"])
        return record

    @staticmethod
    def _expand_fire(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        # 一次性宿主凭据不进入历史接口，避免等待卡片/日志泄漏。
        record.pop("decision_token", None)
        confirmation = record.pop("confirmation_json", None)
        try:
            record["confirmation"] = json.loads(confirmation) if confirmation else None
        except ValueError:
            record["confirmation"] = None
        return record


# ---------------------------------------------------------------------------
# 触发时刻计算（时区/DST 语义）
# ---------------------------------------------------------------------------

def _zone(tz_name: str | None) -> ZoneInfo:
    if not tz_name:
        return datetime.now().astimezone().tzinfo  # type: ignore[return-value]
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"未知时区：{tz_name}") from exc


def next_fire_after(task: dict[str, Any], after_iso: str) -> str | None:
    """计算 after 之后的下一次触发时刻（ISO 本地时间）；无后续返回 None。

    DST 语义：
    - 重复时刻（fall-back，同一本地时间出现两次）：按 UTC 时刻推进，
      同一 UTC 时刻只产生一次触发（不双触发）；
    - 跳时（spring-forward，本地时刻不存在）：顺延到下一有效时刻。
    """
    kind = task["schedule_kind"]
    sched = task["schedule"]
    after = _parse_iso(after_iso)
    if kind == "once":
        at = _parse_iso(sched["at"])
        # 统一秒精度后再比较：带微秒的 at 若保留微秒比较、返回值却截断，
        # 会出现“同一个时点被无限枚举/首次触发误判错过”的循环。
        at_second = at.replace(microsecond=0)
        after_second = after.replace(microsecond=0)
        return at_second.isoformat(timespec="seconds") if at_second > after_second else None
    if kind == "interval":
        every = float(sched["every_seconds"])
        if every <= 0:
            raise ValueError("interval 必须为正秒数")
        start = _parse_iso(sched.get("start") or task.get("created_at") or after_iso)
        # 按 UTC 时间戳推进：DST 切换不影响间隔计算
        base_ts = max(start.timestamp(), after.timestamp())
        steps = int((base_ts - start.timestamp()) // every) + 1
        nxt_ts = start.timestamp() + steps * every
        if nxt_ts <= after.timestamp():
            nxt_ts += every
        return datetime.fromtimestamp(nxt_ts, tz=after.tzinfo).isoformat(timespec="seconds")
    if kind == "daily":
        tz = _zone(sched.get("tz"))
        hh, mm = (int(x) for x in str(sched["time"]).split(":"))
        local_after = after.astimezone(tz)
        candidate = local_after.replace(hour=hh, minute=mm, second=0, microsecond=0, fold=0)
        if candidate <= local_after:
            candidate = (local_after + timedelta(days=1)).replace(
                hour=hh, minute=mm, second=0, microsecond=0, fold=0)
        # 跳时：不存在的本地时刻（spring-forward）→ 顺延到下一有效时刻。
        # zoneinfo 对 nonexistent time 的 fold=0 解析会映射到跳变后的
        # 有效时刻（如 02:30 → 03:30），该时刻即顺延结果。
        utc_ts = candidate.timestamp()
        resolved = datetime.fromtimestamp(utc_ts, tz=tz)
        if (resolved.hour, resolved.minute) != (hh, mm):
            # 解析结果已是跳变后的有效时刻；若仍早于 after 则再取次日
            if resolved <= local_after:
                resolved = (local_after + timedelta(days=1)).replace(
                    hour=hh, minute=mm, second=0, microsecond=0, fold=0)
                resolved = datetime.fromtimestamp(resolved.timestamp(), tz=tz)
        return resolved.isoformat(timespec="seconds")
    return None


def missed_fires(task: dict[str, Any], *, since_iso: str,
                 now_iso: str, cap: int = 100) -> list[str]:
    """列出 (since, now] 之间错过的触发时刻（升序，最多 cap 条）。"""
    fires: list[str] = []
    cursor = since_iso
    for _ in range(cap):
        nxt = next_fire_after(task, cursor)
        if nxt is None or _parse_iso(nxt) > _parse_iso(now_iso):
            break
        fires.append(nxt)
        cursor = nxt
    return fires


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------

class LocalScheduler:
    """宿主运行期间的本地调度器；clock/sleep 可注入（可控时钟）。

    runner：触发时的执行回调 `(task, fire_key) -> (outcome, run_id, detail)`；
    缺省用 `default_runner`（对接 TASK-022 运行记录 + TASK-021 动作目录）。
    """

    def __init__(self, store: TaskStore, *, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] | None = None,
                 runner: Callable[[dict, str], tuple[str, str | None, str | None]] | None = None,
                 instance_id: str | None = None,
                 lease_ttl: float = DEFAULT_LEASE_TTL,
                 tick_interval: float = DEFAULT_TICK_INTERVAL) -> None:
        self.store = store
        self._clock = clock
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self.runner = runner or default_runner
        self.instance_id = instance_id or ("sched-" + uuid.uuid4().hex[:8])
        self.lease_ttl = lease_ttl
        self.tick_interval = tick_interval
        self._tick_lock = threading.Lock()

    # -- 单次推进 -----------------------------------------------------------

    def tick(self, *, user_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """同一实例一次只推进一轮。"""
        with self._tick_lock:
            return self._tick(user_ids)

    def _tick(self, user_ids: list[str] | None) -> list[dict[str, Any]]:
        now_ts = self._clock()
        if self._stop.is_set() or not self.store.acquire_lease(
                "scheduler", self.instance_id, ttl=self.lease_ttl, now=now_ts):
            return []  # 另一实例持有：待命
        now_iso = _now_iso(self._clock)
        # 重启恢复（复核项）：上一进程崩溃遗留的 pending 触发——结果无法
        # 确认，明确标为 needs_review（待核对），不冒充成功/失败。
        self.store.mark_pending_fires_needs_review(self.instance_id, self._clock())
        self.store.mark_stale_confirmations(now=self._clock())
        fired: list[dict[str, Any]] = []
        for task in self._due_tasks(user_ids):
            if self._stop.is_set():
                break
            try:
                fired.extend(self._fire_task(task, now_iso))
            except Exception as exc:  # noqa: BLE001 —— 单任务失败不中断循环
                # 记录失败任务并继续（复核项：无效任务隔离）；留痕自身
                # 失败同样吞掉，绝不中断整个调度循环
                try:
                    self.store.record_task_error(
                        task["id"], f"调度异常：{type(exc).__name__}")
                except Exception:  # noqa: BLE001
                    pass
        return fired

    def _due_tasks(self, user_ids: list[str] | None) -> list[dict[str, Any]]:
        tasks = self.store.all_enabled_tasks()
        if user_ids is not None:
            tasks = [t for t in tasks if t["user_id"] in user_ids]
        return tasks

    def _fire_task(self, task: dict[str, Any], now_iso: str) -> list[dict[str, Any]]:
        """触发一个任务：统一处理 (last, now] 之间的全部时点。

        语义：
        - 恰一个时点 → 正常触发（missed=False）
        - 多个时点 → 更早的仅记录 missed（不执行），**最近一个补发执行**
          （missed=True，标注这是错过后的补发，不逐条回放风暴）
        """
        results: list[dict[str, Any]] = []
        last = task.get("last_fired_at") or task["created_at"]
        fires = missed_fires(task, since_iso=last, now_iso=now_iso)
        if not fires:
            return results
        following = next_fire_after(task, fires[-1])
        # once 只有单个时点；next_fire_after 对带微秒的 at 可能因 ISO 截断
        # 再次返回同一时点，不能据此把首次触发误判为“错过”。
        still_due = (task["schedule_kind"] != "once" and following is not None
                     and _parse_iso(following) <= _parse_iso(now_iso))
        multiple = len(fires) > 1 or still_due
        for i, fire_at in enumerate(fires):
            if self._stop.is_set():
                break
            is_latest = i == len(fires) - 1 and not still_due
            fire_key = f"{task['id']}@{fire_at}"
            if self.store.claim_fire(task["id"], fire_key, fired_at=now_iso,
                                     outcome="pending", owner=self.instance_id,
                                     now=self._clock()):
                if is_latest:
                    outcome, run_id, detail = self.runner(task, fire_key)
                else:
                    outcome, run_id, detail = "missed", None, "错过（仅记录，不补发）"
                if self.store.update_fire_outcome(
                        task["id"], fire_key, outcome=outcome, run_id=run_id, detail=detail):
                    if outcome == "waiting_confirmation":
                        self.store.set_fire_confirmation(
                            task["id"], fire_key, _confirmation_binding(task),
                            decision_token=secrets.token_urlsafe(32))
                    results.append({"task_id": task["id"], "fire_key": fire_key,
                                    "outcome": outcome, "run_id": run_id,
                                    "detail": detail, "missed": multiple})
            self.store.update_fire_state(
                task["id"], last_fired_at=fire_at,
                next_fire_at=next_fire_after(task, fire_at), fire_key=fire_key)
        return results

    # -- 循环与预览 ---------------------------------------------------------

    def run_forever(self, *, user_ids: list[str] | None = None) -> None:
        """宿主运行期间循环推进；stop() 或进程退出即停。"""
        try:
            while not self._stop.is_set():
                try:
                    self.tick(user_ids=user_ids)
                except sqlite3.OperationalError:
                    _LOG.exception("调度存储暂不可用")
                self._sleep(self.tick_interval)
        finally:
            self.store.release_lease("scheduler", self.instance_id)

    def stop(self) -> None:
        self._stop.set()

    def preview(self, user_id: str, task_id: str) -> str | None:
        """下次执行预览（界面用）。"""
        task = self.store.get_task(user_id, task_id)
        if task is None or not task["enabled"]:
            return None
        base = task.get("last_fired_at") or task["created_at"]
        return next_fire_after(task, base)


# ---------------------------------------------------------------------------
# 默认执行器：对接 TASK-022 运行记录 + TASK-021 动作目录
# ---------------------------------------------------------------------------

def resolve_plugin_action(action_name: str, plugin_host: Any | None) -> dict[str, Any] | None:
    """按宿主安装元数据解析点号插件动作的完整 ID。

    插件 ID 本身可含点号（如 `com.example.hostfixture`），不能
    `split(".", 2)`；用最长的 `plugin.{id}.` 前缀匹配。
    """
    if plugin_host is None:
        return None
    try:
        installed = plugin_host.list_installed()
    except Exception:  # noqa: BLE001
        return None
    candidates = [row for row in installed
                  if action_name.startswith(f"plugin.{row.get('plugin_id')}.")]
    if not candidates:
        return None
    return max(candidates, key=lambda row: len(str(row.get("plugin_id") or "")))


def _confirmation_binding(task: dict[str, Any]) -> dict[str, Any] | None:
    """触发时绑定高影响动作的目标/版本（不保存正文）。"""
    from src.agent.confirmations import CONFIRMABLE_ACTIONS
    from src.agent.workspace import WorkspaceError, get_workspace

    name = str(task.get("action") or "")
    args = task.get("args") or {}
    if name == "exec_terminal":
        return {"kind": "command", "action": name,
                "command": str(args.get("command") or "")[:200]}
    if name not in CONFIRMABLE_ACTIONS:
        return None
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return {"kind": "file", "action": name, "error": "缺少目标路径"}
    try:
        workspace = get_workspace()
        target = workspace.resolve(path)
        relative = workspace.relative(target)
        exists = target.exists()
        revision = workspace.read(relative)["revision"] if exists else None
    except (WorkspaceError, OSError):
        return {"kind": "file", "action": name, "error": "无法读取目标版本"}
    if name == "write_file":
        summary = f"写入 {len(str(args.get('content') or ''))} 字符"
    elif name == "edit_file":
        summary = "文本替换"
    else:
        summary = "删除文件"
    return {"kind": "file", "action": name, "path": relative,
            "target_exists": exists, "expected_revision": revision,
            "summary": summary}


def default_runner(task: dict[str, Any], fire_key: str, *,
                   run_store: RunStore | None = None,
                   plugin_host: Any | None = None,
                   authorization_check: Callable[[str, str], bool] | None = None,
                   confirmed: bool = False,
                   confirmation: dict[str, Any] | None = None) -> tuple[str, str | None, str | None]:
    """只自动运行明确定义的低影响内置动作。

    confirmed=True 表示用户在待确认入口刚刚确认了这次触发（人在场），
    可以执行变更类动作；无人值守路径仍只允许默认白名单或显式授权的动作。
    """
    from src.agent.actions import ActionContext, actions_available, get_action

    # 触发时权限检查（复核项）：归属用户身份缺失 → 拒绝执行
    if not str(task.get("user_id") or "").strip():
        return "skipped", None, "任务缺少归属用户身份，拒绝执行。"
    action = get_action(task["action"])
    if action is None:
        return "skipped", None, f"动作不存在：{task['action']}"
    ctx = ActionContext(
        tools_enabled=os.getenv("AGENT_ENABLE_TOOLS", "0") == "1",
        exec_enabled=os.getenv("AGENT_ENABLE_EXEC_TOOL", "0") == "1",
        web_enabled=os.getenv("AGENT_ENABLE_WEB_TOOL", "0") == "1",
    )
    if action not in actions_available(ctx):
        return "skipped", None, f"动作当前不可用（开关未开）：{task['action']}"
    # 插件版本复查：任务绑定版本与当前安装版本不一致 → 待核对，不执行。
    binding_error, binding_review = _plugin_binding_error(task, plugin_host)
    if binding_error:
        return ("needs_review" if binding_review else "skipped"), None, binding_error
    # 高影响写入：无人值守触发没有交互通道 → 等待人在场确认。
    # 这一步先于授权检查：即使该动作未获无人值守授权，也应把“等待确认”
    # 如实暴露给工作台，而不是静默跳过。
    if action.mutates and not confirmed:
        return "waiting_confirmation", None, "变更类动作需人在场确认，已等待"
    # 文件变更确认必须绑定触发时用户看到的目标/版本；缺失或目标已变化
    # 时不执行（复用 TASK-020 的批准版本写入语义）。
    from src.agent.confirmations import CONFIRMABLE_ACTIONS
    if confirmed and action.name in CONFIRMABLE_ACTIONS:
        if (not confirmation or confirmation.get("kind") != "file"
                or confirmation.get("error") or not confirmation.get("path")):
            return "skipped", None, "确认目标版本未绑定，拒绝执行"
    # 触发时权限复查（TASK-031 复审）：无人值守运行前检查授权；撤销后
    # 立即拒绝。confirmed=True 表示用户刚在待确认入口亲自确认本次执行。
    if not confirmed and authorization_check is not None and not authorization_check(
            task["user_id"], action.name):
        return "skipped", None, "无人值守授权已撤销或未授予，拒绝执行。"
    # 无人值守动作：默认白名单，或用户逐项显式授权（插件只读动作走这里）。
    if not confirmed and action.name not in _UNATTENDED_ACTIONS:
        explicitly_granted = (authorization_check is not None
                              and authorization_check(task["user_id"], action.name))
        if not explicitly_granted:
            return "skipped", None, "该动作尚未授权为无人值守运行"
    if action.name == "calculate":
        expression = task["args"].get("expression")
        if not isinstance(expression, str) or len(expression) > 64 or "**" in expression:
            return "skipped", None, "定时计算限 64 字符且禁用幂运算"
    # 运行记录对接：同 (task, fire_key) 幂等（TASK-022）
    run_id = None
    store = run_store
    prefix = "sched-confirm" if confirmed else "sched"
    try:
        from src.agent.run_store import RunStore
        # 路径：OS_AGENT_RUNS_DB 环境变量优先（测试注入），缺省项目根相对
        if store is None:
            store = RunStore()
        record, dup = store.begin_run(
            task["user_id"], "sched-" + uuid.uuid4().hex[:12], route="scheduler",
            idempotency_key=f"{prefix}:{task['id']}:{fire_key}")
        run_id = record["id"]
        if dup:
            outcome = {"completed": "executed", "failed": "failed"}.get(
                record["status"], "needs_review")
            return outcome, run_id, "同一时点已有运行"
        if not store.mark_running(task["user_id"], run_id):
            return "needs_review", run_id, "运行状态已变化"
        try:
            ok, _, error = _dispatch(
                task, confirmation=confirmation, run_id=run_id,
                fire_key=fire_key)
        except Exception:  # noqa: BLE001 —— 仅记录稳定错误码，不保存动作正文
            ok, error = False, "scheduler_dispatch_error"
        status = "completed" if ok else "failed"
        if not store.finish_run(task["user_id"], run_id, status, stop_reason=error, steps=[]):
            return "needs_review", run_id, "运行状态已变化"
        if error == "plugin_version_changed":
            # 检查后、选包前发生了升级：本次没有执行任何版本，需人工复查。
            return "needs_review", run_id, "插件版本在调度后变更，已拒绝执行"
        return ("executed" if ok else "failed"), run_id, error
    except Exception as exc:  # noqa: BLE001 —— 调度失败不拖垮循环
        return "failed", run_id, f"触发失败：{type(exc).__name__}"
    finally:
        if store is not None and run_store is None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


def _plugin_binding_error(task: dict[str, Any], plugin_host: Any | None) -> tuple[str | None, bool]:
    """插件动作触发前复查安装状态与版本绑定。

    Returns:
        (稳定错误文案, 是否 needs_review)。版本变化属于“需人工复查”，
        其余不可用情况按 skipped 处理；文案不含动作参数或输出。
    """
    action_name = str(task.get("action") or "")
    if not action_name.startswith("plugin."):
        return None, False
    if plugin_host is None:
        return "插件宿主未接入，无法复查版本", False
    row = resolve_plugin_action(action_name, plugin_host)
    if row is None:
        return "插件动作未注册或插件未安装", False
    if not row.get("enabled") or not row.get("executable"):
        return "插件未安装、已停用或不可执行", False
    bound = str(task.get("action_version") or "")
    current = str(row.get("version") or "")
    if not bound:
        return "任务未绑定插件版本，需重新创建", True
    if bound != current:
        return f"插件版本已变更（{bound}→{current}），需复查后重新授权", True
    return None, False


def _dispatch(task: dict[str, Any], *, confirmation: dict[str, Any] | None = None,
              run_id: str | None = None, fire_key: str | None = None):
    """经统一动作目录执行（TASK-021）。"""
    from src.agent.actions import ActionContext, dispatch_action
    from src.agent.confirmations import ConfirmationRequest

    confirm_callback = None
    if confirmation and confirmation.get("kind") == "file" and not confirmation.get("error"):
        bound = ConfirmationRequest(
            confirm_id="sched-" + uuid.uuid4().hex[:12],
            run_id=run_id or "",
            tool_call_id=fire_key or "",
            action=str(confirmation.get("action") or task["action"]),
            path=str(confirmation["path"]),
            target_exists=bool(confirmation.get("target_exists")),
            expected_revision=confirmation.get("expected_revision"),
            summary=str(confirmation.get("summary") or ""),
        )
        confirm_callback = lambda _name, _kwargs: bound
    ctx = ActionContext(
        tools_enabled=os.getenv("AGENT_ENABLE_TOOLS", "0") == "1",
        exec_enabled=os.getenv("AGENT_ENABLE_EXEC_TOOL", "0") == "1",
        web_enabled=os.getenv("AGENT_ENABLE_WEB_TOOL", "0") == "1",
        confirm_file_change=confirm_callback,
    )
    # 插件动作把绑定版本带入宿主：run_action 在最终选包的同一次加锁
    # 读取中复核，检查与执行之间发生升级也不会执行新版。
    if str(task.get("action") or "").startswith("plugin."):
        from src.agent.plugin_host import plugin_version_scope

        with plugin_version_scope(task.get("action_version")):
            ok, content, error = dispatch_action(task["action"], task["args"], ctx)
    else:
        ok, content, error = dispatch_action(task["action"], task["args"], ctx)
    if not ok and "插件版本已变更" in content:
        return ok, content, "plugin_version_changed"
    return ok, content, error
