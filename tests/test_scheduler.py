"""TASK-031 / Issue #39 本地调度器回归。

对应验收：
- 可控时钟测睡眠唤醒、重启、夏令时重复/跳时及两个调度实例竞争
- 单次时点只创建一条运行（幂等去重）
- 高影响写入无人确认不执行（waiting_confirmation）
- 错过执行在重启后可见（fire_log 记录 missed）
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from src.agent.scheduler import (
    LocalScheduler,
    TaskStore,
    missed_fires,
    next_fire_after,
)


class FakeClock:
    """可控时钟：测试推进时间驱动调度。"""

    def __init__(self, start: datetime) -> None:
        self.ts = start.timestamp()

    def __call__(self) -> float:
        return self.ts

    def advance(self, seconds: float) -> None:
        self.ts += seconds

    def iso(self) -> str:
        return datetime.fromtimestamp(self.ts, tz=timezone.utc).astimezone().isoformat(
            timespec="seconds")


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "scheduler.db")
    yield s
    s.close()


def _runner_records(calls: list):
    def runner(task, fire_key):
        calls.append((task["id"], fire_key))
        return "executed", f"run-{len(calls)}", None
    return runner


# ---------------------------------------------------------------------------
# 触发计算：一次/周期/每日 + 预览
# ---------------------------------------------------------------------------

def test_once_and_interval_and_preview(store) -> None:
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {"expression": "1+1"},
                             schedule_kind="once",
                             schedule={"at": "2026-11-26T18:00:00+08:00"},
                             now=clock.iso())
    assert next_fire_after(task, clock.iso()) is not None
    # 预览
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records([]))
    assert sched.preview("u_a", task["id"])

    # interval：每 60 秒
    t2 = store.create_task("u_a", "calculate", {"expression": "2+2"},
                           schedule_kind="interval",
                           schedule={"every_seconds": 60, "start": clock.iso()},
                           now=clock.iso())
    nxt = next_fire_after(t2, clock.iso())
    assert nxt is not None
    delta = datetime.fromisoformat(nxt).timestamp() - clock.ts
    assert 0 < delta <= 60


def test_dst_spring_forward_shifts_and_fall_back_fires_once() -> None:
    """夏令时：跳时顺延到有效时刻；重复时刻只触发一次。"""
    # spring-forward：2026-03-08 02:30 America/New_York 不存在 → 03:30
    task = {"schedule_kind": "daily",
            "schedule": {"time": "02:30", "tz": "America/New_York"}}
    nxt = next_fire_after(task, "2026-03-08T00:00:00-05:00")
    assert nxt == "2026-03-08T03:30:00-04:00", "跳时应顺延到下一有效时刻"

    # fall-back：2026-11-01 01:30 出现两次 → 只取第一次（EDT）
    task2 = {"schedule_kind": "daily",
             "schedule": {"time": "01:30", "tz": "America/New_York"}}
    first = next_fire_after(task2, "2026-11-01T00:00:00-04:00")
    assert first == "2026-11-01T01:30:00-04:00"
    # 第一次之后直接到次日（第二次 01:30 EST 不重复触发）
    nxt2 = next_fire_after(task2, first)
    assert nxt2 == "2026-11-02T01:30:00-05:00", "重复时刻不得双触发"


# ---------------------------------------------------------------------------
# 可控时钟：睡眠唤醒 / 重启 / 错过执行
# ---------------------------------------------------------------------------

def test_sleep_wake_catches_up_latest_missed_once(store) -> None:
    """睡眠唤醒：错过多个时点 → 最近一次补发执行、更早仅记录 missed。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {"expression": "1+1"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60, "start": clock.iso()},
                             now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    sched.tick()  # 初始化 last_fired
    clock.advance(300)  # 睡眠 5 分钟：错过 5 个时点
    fired = sched.tick()
    missed = [f for f in fired if f["missed"]]
    assert len(missed) >= 4, f"应记录多个错过时点：{fired}"
    executed = [f for f in missed if f["outcome"] == "executed"]
    assert len(executed) == 1, "仅最近一次错过补发执行（不风暴）"
    assert len(calls) == 1
    history = store.fire_history("u_a", task["id"])
    assert sum(1 for h in history if h["outcome"] == "missed") >= 3


def test_restart_sees_missed_and_does_not_duplicate(store) -> None:
    """重启：新实例（同库）可见错过并补发；同一时点不重复执行。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "calculate", {"expression": "1+1"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    calls1: list = []
    sched1 = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                            runner=_runner_records(calls1), instance_id="s1")
    sched1.tick()
    clock.advance(180)  # 宿主退出期间错过 3 个时点

    # 重启：新实例接管（同 store）
    calls2: list = []
    sched2 = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                            runner=_runner_records(calls2), instance_id="s2")
    fired = sched2.tick()
    assert any(f["missed"] for f in fired), "重启后应可见错过"
    assert len(calls2) == 1, "补发最近一次"
    # 再次 tick：同一时点不重复
    again = sched2.tick()
    assert [f for f in again if not f["missed"]] == [], "同刻不重复触发"


def test_single_fire_creates_one_run_per_timepoint(store) -> None:
    """单次时点只创建一条运行：重复 tick 与双实例竞争下均幂等。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "calculate", {"expression": "1+1"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    sched.tick()
    clock.advance(60)
    first = sched.tick()
    second = sched.tick()  # 同时刻重复推进
    assert len([f for f in first if not f["missed"]]) == 1
    assert second == [], "同一时点重复 tick 不得再触发"
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 双实例竞争（租约）
# ---------------------------------------------------------------------------

def test_two_instances_compete_via_lease(store) -> None:
    """两个调度实例：仅租约持有者触发；过期后另一实例接管。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "calculate", {"expression": "1+1"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    calls_a: list = []
    calls_b: list = []
    a = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                       runner=_runner_records(calls_a), instance_id="A",
                       lease_ttl=300)
    b = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                       runner=_runner_records(calls_b), instance_id="B",
                       lease_ttl=300)
    a.tick()  # A 获得租约（初始化 last_fired）
    clock.advance(60)
    a.tick()  # A 触发到期时点
    assert len(calls_a) == 1
    b.tick()  # B 无租约（A 的租约未过期）→ 待命
    assert calls_b == [], "非持有者不得触发"

    # A 崩溃：租约过期后 B 接管
    clock.advance(400)  # 超过 lease_ttl
    fired_b = b.tick()
    assert fired_b, "租约过期后 B 应接管触发"
    assert calls_b, "B 接管后执行"


# ---------------------------------------------------------------------------
# 高影响写入无人确认不执行 / 暂停删除 / 运行对接
# ---------------------------------------------------------------------------

def test_high_impact_write_waits_without_confirmation(store, monkeypatch) -> None:
    """变更类动作在调度触发（无交互通道）→ waiting_confirmation 不执行。"""
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_EXEC_CWD", str(store.path.parent))
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "write_file", {"path": "out.txt", "content": "x"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    from src.agent.scheduler import default_runner
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=default_runner)
    sched.tick()
    clock.advance(60)
    fired = sched.tick()
    outcomes = [f["outcome"] for f in fired if not f["missed"]]
    assert outcomes == ["waiting_confirmation"], f"无人确认不得执行：{fired}"
    assert not (store.path.parent / "out.txt").exists()


def test_default_runner_executes_readonly_and_records_run(store, monkeypatch) -> None:
    """只读动作经默认执行器执行，并对接 TASK-022 运行记录（幂等键）。"""
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(store.path.parent / "runs.db"))
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "calculate", {"expression": "6*7"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    from src.agent.scheduler import default_runner
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=default_runner)
    sched.tick()
    clock.advance(60)
    fired = sched.tick()
    executed = [f for f in fired if f["outcome"] == "executed"]
    assert executed and executed[0]["run_id"], "应创建运行记录"
    # 运行记录可查（TASK-022）
    from src.agent.run_store import RunStore
    runs = RunStore(project_root=str(store.path.parent))
    record = runs.get_run("u_a", executed[0]["run_id"])
    assert record is not None and record["route"] == "scheduler"
    assert record["status"] == "completed"
    runs.close()


def test_pause_resume_delete(store) -> None:
    """暂停后不触发；恢复后继续；删除后消失。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {"expression": "1"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60, "start": clock.iso()},
                             now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    sched.tick()
    assert store.set_enabled("u_a", task["id"], False) is True
    clock.advance(120)
    assert sched.tick() == [], "暂停任务不触发"
    store.set_enabled("u_a", task["id"], True)
    clock.advance(60)
    assert sched.tick(), "恢复后继续触发"
    assert store.delete_task("u_a", task["id"]) is True
    assert store.get_task("u_a", task["id"]) is None
    assert store.delete_task("u_b", task["id"]) is False  # 跨用户不可删


def test_user_isolation(store) -> None:
    """任务按用户隔离：跨用户读/删不可见。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {"expression": "1"},
                             schedule_kind="once",
                             schedule={"at": "2026-11-27T09:00:00+08:00"},
                             now=clock.iso())
    assert store.get_task("u_b", task["id"]) is None
    assert store.list_tasks("u_b") == []
    assert store.fire_history("u_b", task["id"]) == []


# ---------------------------------------------------------------------------
# 复核整改：终端动作无人确认不执行；调度循环接入服务
# ---------------------------------------------------------------------------

def test_exec_terminal_waits_without_confirmation(store, monkeypatch) -> None:
    """终端动作属变更类：调度触发无交互通道 → waiting_confirmation 不执行。"""
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_ENABLE_EXEC_TOOL", "1")
    monkeypatch.setenv("AGENT_EXEC_ALLOWED_COMMANDS", '["echo hi"]')
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "exec_terminal", {"command": "echo hi"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 60, "start": clock.iso()},
                      now=clock.iso())
    from src.agent.scheduler import default_runner
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=default_runner)
    sched.tick()
    clock.advance(60)
    fired = sched.tick()
    outcomes = [f["outcome"] for f in fired if not f["missed"]]
    assert outcomes == ["waiting_confirmation"], f"终端动作无人确认不得执行：{fired}"


def test_runner_rejects_missing_user_identity() -> None:
    """触发时权限检查：归属用户缺失 → skipped（不执行）。"""
    from src.agent.scheduler import default_runner
    outcome, run_id, detail = default_runner(
        {"user_id": "", "action": "calculate",
         "args": {"expression": "1"}, "id": "t-x"}, "t-x@2026")
    assert outcome == "skipped" and run_id is None
    assert "身份" in detail


def test_scheduler_loop_integrates_with_server(store, monkeypatch) -> None:
    """调度循环接入服务：startup 启动线程、shutdown 释放租约。"""
    import api.server as server
    from src.agent.scheduler import LocalScheduler

    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    monkeypatch.setenv("OS_AGENT_SCHEDULER_DB", str(store.path))
    store.create_task("u_a", "calculate", {"expression": "9*9"},
                      schedule_kind="interval",
                      schedule={"every_seconds": 1, "start": clock.iso()},
                      now=clock.iso())
    # 替换服务端 store/clock：替换 loop 构造参数不易，验证 startup/shutdown 生命周期
    original_loop = server._scheduler_loop
    original_thread = server._scheduler_thread
    try:
        server._scheduler_loop = None
        server._scheduler_thread = None
        import asyncio
        asyncio.run(server.start_scheduler_loop())
        assert server._scheduler_thread is not None and server._scheduler_thread.is_alive()
        assert server._scheduler_loop is not None
        asyncio.run(server.stop_scheduler_loop())
        assert server._scheduler_thread is None
        # 租约已释放
        assert store.acquire_lease("scheduler", "reclaim-test", ttl=30,
                                   now=clock.ts) is True
    finally:
        server._scheduler_loop = original_loop
        server._scheduler_thread = original_thread


# ---------------------------------------------------------------------------
# 复核二轮：无效任务隔离 / 重启 pending 待核对 / 插件版本重查
# ---------------------------------------------------------------------------

def test_invalid_schedule_rejected_before_save(store) -> None:
    """缺 every_seconds 的 interval 任务保存即拒绝（不入库）。"""
    with pytest.raises(ValueError):
        store.create_task("u_a", "calculate", {"expression": "1"},
                          schedule_kind="interval", schedule={},
                          now="2026-11-26T09:00:00+08:00")
    assert store.list_tasks("u_a") == [], "无效任务不得入库"


def test_single_bad_task_does_not_break_tick(store) -> None:
    """单任务调度异常被隔离：其它任务继续触发，失败任务留痕。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    # 直接往库里写一条缺 every_seconds 的坏任务（绕过校验，模拟历史脏数据）
    import sqlite3 as _sq
    with store._lock, store._conn:
        store._conn.execute(
            "INSERT INTO tasks(id, user_id, action, args_json, schedule_kind,"
            " schedule_json, enabled, created_at, updated_at)"
            " VALUES('bad-1', 'u_a', 'calculate', '{}', 'interval', '{}', 1, 't', 't')")
    good = store.create_task("u_a", "calculate", {"expression": "1"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60, "start": clock.iso()},
                             now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    sched.tick()  # 初始轮：登记 last_fired（不触发）
    clock.advance(60)
    fired = sched.tick()
    # 好任务照常触发（未被坏任务中断）
    assert [f["task_id"] for f in fired] == [good["id"]]
    assert calls, "好任务必须照常执行"
    # 坏任务留痕（scheduler_error）
    history = store.fire_history("u_a", "bad-1")
    assert any(h["outcome"] == "scheduler_error" for h in history)


def test_pending_fires_marked_needs_review_on_restart(store) -> None:
    """触发登记后进程退出 → 重启后 pending 标为 needs_review（待核对）。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {"expression": "1"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60, "start": clock.iso()},
                             now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    # 模拟：触发已登记但 runner 未完成即退出——直接造一条 pending
    fire_at = next_fire_after(store.get_task("u_a", task["id"]), clock.iso())
    store.claim_fire(task["id"], f"{task['id']}@{fire_at}", fired_at=clock.iso(),
                     outcome="pending")
    # 重启：新实例 tick 开头把遗留 pending 标为 needs_review
    sched2 = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                            runner=_runner_records(calls))
    sched2.tick()
    history = store.fire_history("u_a", task["id"])
    assert history and history[0]["outcome"] == "needs_review"
    assert "未确认" in history[0]["detail"]


def test_plugin_action_recheck_note() -> None:
    """插件动作触发时重查：default_runner 经 get_action 查统一目录——
    插件停用/注销后动作消失 → skipped（机制天然成立）。
    TASK-024（PR #73）合入后在此补端到端回归（安装→定时触发→停用）。
    """
    from src.agent.actions import get_action
    assert get_action("plugin.nonexistent.echo") is None


def test_lease_claim_is_atomic_across_connections(store) -> None:
    from concurrent.futures import ThreadPoolExecutor

    other = TaskStore(store.path)
    start = threading.Barrier(2)

    def try_claim(task_store: TaskStore, owner: str) -> bool:
        start.wait(timeout=5)
        return task_store.acquire_lease("scheduler", owner, ttl=30, now=100)

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(try_claim, store, "one")
            second = workers.submit(try_claim, other, "two")
            assert [first.result(), second.result()].count(True) == 1
    finally:
        other.close()


def test_takeover_preserves_unknown_result_and_advances_cursor(store) -> None:
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    task = store.create_task("u_a", "calculate", {}, schedule_kind="interval",
                             schedule={"every_seconds": 60}, now=clock.iso())
    other = TaskStore(store.path)
    other_calls: list = []
    successor = LocalScheduler(other, clock=clock, runner=_runner_records(other_calls))

    def finish_after_takeover(task, fire_key):
        clock.advance(10)
        assert successor.tick() == []
        return "executed", "late-result", None

    first = LocalScheduler(store, clock=clock, lease_ttl=5, runner=finish_after_takeover)
    try:
        clock.advance(60)
        due = clock.iso()
        assert first.tick() == []
        assert not other_calls
        assert other.fire_history("u_a", task["id"])[0]["outcome"] == "needs_review"
        assert other.get_task("u_a", task["id"])["last_fired_at"] == due
    finally:
        other.close()


def test_large_backlog_executes_only_the_latest_occurrence(store) -> None:
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    store.create_task("u_a", "calculate", {}, schedule_kind="interval",
                      schedule={"every_seconds": 5}, now=clock.iso())
    calls: list = []
    scheduler = LocalScheduler(store, clock=clock, runner=_runner_records(calls))
    clock.advance(505)
    assert {item["outcome"] for item in scheduler.tick()} == {"missed"}
    assert not calls
    assert [item["outcome"] for item in scheduler.tick()] == ["executed"]
    assert len(calls) == 1


def test_unattended_runner_blocks_access_and_omits_output(store, monkeypatch) -> None:
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(store.path.parent / "runs.db"))
    calls = []

    def dispatch(task, **_kwargs):
        calls.append(task["action"])
        return True, "fixture confidential output", None

    monkeypatch.setattr(scheduler, "_dispatch", dispatch)
    task = {"id": "fixture", "user_id": "u_a", "action": "read_file", "args": {}}
    assert scheduler.default_runner(task, "one")[0] == "skipped"
    assert not calls
    task["action"] = "calculate"
    task["args"] = {"expression": "2**8"}
    assert scheduler.default_runner(task, "one")[0] == "skipped"
    task["args"] = {"expression": "2 * 8"}
    outcome, run_id, detail = scheduler.default_runner(task, "one")
    assert outcome == "executed" and run_id
    assert detail is None
    assert calls == ["calculate"]


# ---------------------------------------------------------------------------
# 复核三项：授权撤销 / 插件版本复查 / 待确认入口
# ---------------------------------------------------------------------------

def test_revocation_blocks_default_action_and_pauses_tasks(store, monkeypatch) -> None:
    """撤销授权后：触发立即拒绝，并暂停使用该动作的任务。"""
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    task = store.create_task("u_a", "calculate", {"expression": "1+1"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60})
    assert store.is_authorized("u_a", "calculate") is True
    result = store.set_authorization("u_a", "calculate", False)
    assert result["paused_tasks"] == 1
    assert store.get_task("u_a", task["id"])["enabled"] is False
    assert store.is_authorized("u_a", "calculate") is False
    outcome, run_id, detail = scheduler.default_runner(
        store.get_task("u_a", task["id"]) | {"enabled": True},
        "fire-1", authorization_check=store.is_authorized)
    assert outcome == "skipped" and run_id is None
    assert "授权" in detail


def test_explicit_grant_allows_other_readonly_action(store, monkeypatch) -> None:
    """显式授权把无人值守范围扩到具体只读动作；未授权仍拒绝。"""
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(store.path.parent / "runs.db"))
    calls = []
    monkeypatch.setattr(scheduler, "_dispatch",
                        lambda task, **kwargs: (calls.append(task["action"]), (True, "", None))[1])
    task = {"id": "granted", "user_id": "u_a", "action": "read_file",
            "args": {"path": "x.txt"}, "action_version": None}
    assert scheduler.default_runner(
        task, "one", authorization_check=store.is_authorized)[0] == "skipped"
    assert not calls
    store.set_authorization("u_a", "read_file", True)
    outcome, run_id, _ = scheduler.default_runner(
        task, "two", authorization_check=store.is_authorized)
    assert outcome == "executed" and run_id
    assert calls == ["read_file"]


class _FakePluginHost:
    def __init__(self, version: str, *, enabled: bool = True, executable: bool = True):
        self.version = version
        self.enabled = enabled
        self.executable = executable

    def list_installed(self):
        return [{"plugin_id": "demo", "version": self.version,
                 "enabled": self.enabled, "executable": self.executable}]


def _register_demo_plugin_action(monkeypatch):
    from src.agent.actions import Action, register_action, unregister_action

    def execute(**_kwargs):
        return True, "demo"

    action = Action(name="plugin.demo.echo", schema={}, validate=lambda args: args,
                    execute=execute)
    register_action(action)
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    return action, unregister_action


def test_plugin_version_change_requires_review(monkeypatch, tmp_path) -> None:
    """插件版本与任务绑定不一致 → needs_review，且不执行。"""
    from src.agent import scheduler

    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(tmp_path / "runs.db"))
    _action, unregister = _register_demo_plugin_action(monkeypatch)
    calls = []
    monkeypatch.setattr(scheduler, "_dispatch",
                        lambda task, **kwargs: (calls.append(task["action"]), (True, "", None))[1])
    task = {"id": "p1", "user_id": "u_a", "action": "plugin.demo.echo",
            "args": {}, "action_version": "1.0"}
    try:
        outcome, run_id, detail = scheduler.default_runner(
            task, "one", plugin_host=_FakePluginHost("2.0"))
        assert outcome == "needs_review" and run_id is None
        assert "版本已变更" in detail and "1.0" in detail and "2.0" in detail
        assert not calls
        # 版本一致且显式授权 → 可执行
        outcome, run_id, _ = scheduler.default_runner(
            task, "two", plugin_host=_FakePluginHost("1.0"),
            authorization_check=lambda user, action: True)
        assert outcome == "executed" and run_id
        assert calls == ["plugin.demo.echo"]
    finally:
        unregister("plugin.demo.echo")


def test_confirm_executes_waiting_write(store, monkeypatch, tmp_path) -> None:
    """人在场确认后可执行变更类触发；确认记录与运行记录落盘。"""
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_EXEC_CWD", str(tmp_path))
    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(tmp_path / "runs.db"))
    task = store.create_task("u_a", "write_file",
                             {"path": "confirmed.txt", "content": "ok"},
                             schedule_kind="interval",
                             schedule={"every_seconds": 60})
    waiting = scheduler.default_runner(task, "fire-1")
    assert waiting[0] == "waiting_confirmation"
    assert not (tmp_path / "confirmed.txt").exists()
    binding = scheduler._confirmation_binding(task)
    assert binding and binding["kind"] == "file" and binding["target_exists"] is False
    assert scheduler.default_runner(
        task, "fire-1", confirmed=True)[0] == "skipped", "缺少目标版本不得执行"
    outcome, run_id, _ = scheduler.default_runner(
        task, "fire-1", run_store=None, confirmed=True, confirmation=binding)
    assert outcome == "executed" and run_id
    assert (tmp_path / "confirmed.txt").read_text(encoding="utf-8") == "ok"


def test_confirm_rejects_target_changed_after_binding(store, monkeypatch, tmp_path) -> None:
    """确认绑定的目标版本在等待期间变化 → 拒绝写入，不覆盖新内容。"""
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_EXEC_CWD", str(tmp_path))
    target = tmp_path / "bound.txt"
    target.write_text("original", encoding="utf-8")
    task = store.create_task("u_a", "write_file",
                             {"path": "bound.txt", "content": "new", "overwrite": True},
                             schedule_kind="interval", schedule={"every_seconds": 60})
    assert scheduler.default_runner(task, "fire-1")[0] == "waiting_confirmation"
    binding = scheduler._confirmation_binding(task)
    assert binding and binding["path"] == "bound.txt" and binding["expected_revision"]
    target.write_text("changed elsewhere", encoding="utf-8")
    outcome, run_id, detail = scheduler.default_runner(
        task, "fire-1", confirmed=True, confirmation=binding)
    assert outcome == "failed" and run_id
    assert detail == "confirmation_revision_changed"
    assert target.read_text(encoding="utf-8") == "changed elsewhere"


def test_confirm_rejects_target_created_after_binding(store, monkeypatch, tmp_path) -> None:
    """确认时目标从“不存在”变为存在 → 同样拒绝。"""
    from src.agent import scheduler

    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_EXEC_CWD", str(tmp_path))
    task = store.create_task("u_a", "write_file",
                             {"path": "appeared.txt", "content": "new"},
                             schedule_kind="interval", schedule={"every_seconds": 60})
    assert scheduler.default_runner(task, "fire-1")[0] == "waiting_confirmation"
    binding = scheduler._confirmation_binding(task)
    assert binding and binding["target_exists"] is False
    (tmp_path / "appeared.txt").write_text("raced", encoding="utf-8")
    outcome, _run_id, detail = scheduler.default_runner(
        task, "fire-1", confirmed=True, confirmation=binding)
    assert outcome == "failed" and detail == "confirmation_revision_changed"
    assert (tmp_path / "appeared.txt").read_text(encoding="utf-8") == "raced"


def test_confirm_claim_is_atomic_and_rejects_paused_task(store) -> None:
    """并发确认只有一个领取成功；暂停任务不能确认旧触发。"""
    task = store.create_task("u_a", "write_file",
                             {"path": "claim.txt", "content": "x"},
                             schedule_kind="interval", schedule={"every_seconds": 60})
    fire_key = f"{task['id']}@2026-12-04T10:00:00+08:00"
    store.claim_fire(task["id"], fire_key, fired_at="2026-12-04T10:00:00+08:00",
                     outcome="waiting_confirmation")
    store.set_fire_confirmation(task["id"], fire_key, None, decision_token="tok-claim")
    assert "decision_token" not in store.get_fire(
        "u_a", task["id"], fire_key), "历史/查询接口不得回传宿主凭据"
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _i: store.claim_confirmation(
                "u_a", task["id"], fire_key, decision_token="tok-claim"), range(2)))
    assert results.count(True) == 1 and results.count(False) == 1
    # 错误凭据不能领取（即使 fire_key/user 正确）
    assert store.claim_confirmation("u_a", task["id"], fire_key,
                                    decision_token="wrong") is False
    # 已领取的确认可以被恢复逻辑标为待核对（模拟进程崩溃）
    assert store.mark_stale_confirmations(stale_seconds=0,
                                          now=time.time() + 1) == 1
    assert store.get_fire("u_a", task["id"], fire_key)["outcome"] == "needs_review"

    other = store.create_task("u_a", "write_file",
                              {"path": "paused.txt", "content": "x"},
                              schedule_kind="interval", schedule={"every_seconds": 60})
    other_key = f"{other['id']}@2026-12-04T11:00:00+08:00"
    store.claim_fire(other["id"], other_key, fired_at="2026-12-04T11:00:00+08:00",
                     outcome="waiting_confirmation")
    store.set_fire_confirmation(other["id"], other_key, None, decision_token="tok-paused")
    store.set_enabled("u_a", other["id"], False)
    assert store.claim_confirmation("u_a", other["id"], other_key,
                                    decision_token="tok-paused") is False


def test_plugin_action_resolves_full_dotted_plugin_id() -> None:
    """真实插件 ID 含点号时，不能用 split('.', 2) 截断。"""
    from src.agent import scheduler

    class Host:
        def list_installed(self):
            return [{"plugin_id": "com.example.hostfixture", "version": "1.0.0",
                     "enabled": True, "executable": True}]

    action = "plugin.com.example.hostfixture.echo"
    row = scheduler.resolve_plugin_action(action, Host())
    assert row and row["plugin_id"] == "com.example.hostfixture"
    task = {"action": action, "action_version": "1.0.0"}
    assert scheduler._plugin_binding_error(task, Host()) == (None, False)
    task["action_version"] = "0.9.0"
    error, review = scheduler._plugin_binding_error(task, Host())
    assert review and "版本已变更" in error


def test_once_with_subsecond_at_is_not_marked_missed(store) -> None:
    """带微秒的一次性 at：首次到点必须执行，不能被误判为错过。"""
    clock = FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc))
    at = datetime.fromtimestamp(clock.ts + 2.5, tz=timezone.utc).isoformat()
    store.create_task("u_a", "calculate", {"expression": "1"},
                      schedule_kind="once", schedule={"at": at}, now=clock.iso())
    calls: list = []
    sched = LocalScheduler(store, clock=clock, sleep=lambda s: None,
                           runner=_runner_records(calls))
    sched.tick()
    clock.advance(3)
    fired = sched.tick()
    assert [f["outcome"] for f in fired] == ["executed"], fired
    assert len(calls) == 1


def test_authorization_listing_merges_defaults_and_explicit_overrides(store) -> None:
    """授权清单：默认项可见；显式撤销/授权覆盖默认且标注来源。"""
    store.set_authorization("u_a", "read_file", True)
    store.set_authorization("u_a", "calculate", False)
    rows = {row["action"]: row for row in store.list_authorizations("u_a")}
    assert rows["calculate"]["granted"] is False
    assert rows["calculate"]["source"] == "explicit"
    assert rows["get_current_datetime"]["granted"] is True
    assert rows["get_current_datetime"]["source"] == "default"
    assert rows["read_file"]["granted"] is True
    # 另一用户不受影响
    other = {row["action"]: row for row in store.list_authorizations("u_b")}
    assert other["calculate"]["granted"] is True


def test_confirm_endpoint_claims_before_execution(tmp_path, monkeypatch) -> None:
    """确认接口先原子领取再执行：并发第二请求 409，不覆盖首个回执。"""
    from fastapi import HTTPException
    import api.server as server
    from src.agent.scheduler import TaskStore

    store = TaskStore(tmp_path / "scheduler.db")
    monkeypatch.setattr(server, "scheduler_store", store)
    task = store.create_task("u_a", "write_file",
                             {"path": "endpoint.txt", "content": "x"},
                             schedule_kind="interval", schedule={"every_seconds": 60})
    fire_key = f"{task['id']}@2026-12-04T12:00:00+08:00"
    store.claim_fire(task["id"], fire_key, fired_at="2026-12-04T12:00:00+08:00",
                     outcome="waiting_confirmation")
    store.set_fire_confirmation(task["id"], fire_key, {
        "kind": "file", "action": "write_file", "path": "endpoint.txt",
        "target_exists": False, "expected_revision": None, "summary": "写入 1 字符"},
        decision_token="tok-endpoint")
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def fake_runner(_task, key, **_kwargs):
        calls.append(key)
        started.set()
        release.wait(3)
        return "executed", "run-1", None

    monkeypatch.setattr(server, "default_runner", fake_runner)
    results: list[dict] = []
    errors: list[int] = []

    def invoke():
        try:
            results.append(server.confirm_scheduler_fire(
                "u_a", task["id"],
                server.SchedulerConfirmRequest(fire_key=fire_key,
                                               decision_token="tok-endpoint")))
        except HTTPException as exc:
            errors.append(exc.status_code)

    first = threading.Thread(target=invoke)
    first.start()
    assert started.wait(2), "首个确认未进入执行"
    second = threading.Thread(target=invoke)
    second.start()
    second.join(3)
    release.set()
    first.join(3)
    assert calls == [fire_key], "同一火次只能执行一次"
    assert len(results) == 1 and errors == [409]
    assert store.get_fire("u_a", task["id"], fire_key)["outcome"] == "executed"
    store.close()


def test_confirm_endpoint_requires_verified_host_and_bound_token(tmp_path, monkeypatch) -> None:
    """确认入口：未验证宿主 401，错误凭据 403，合法确认只执行一次。"""
    from fastapi.testclient import TestClient
    import api.server as server
    from src.agent.scheduler import TaskStore

    store = TaskStore(tmp_path / "scheduler.db")
    monkeypatch.setattr(server, "scheduler_store", store)
    task = store.create_task("u_a", "write_file",
                             {"path": "host-auth.txt", "content": "x"},
                             schedule_kind="interval", schedule={"every_seconds": 60})
    fire_key = f"{task['id']}@2026-12-04T13:00:00+08:00"
    store.claim_fire(task["id"], fire_key, fired_at="2026-12-04T13:00:00+08:00",
                     outcome="waiting_confirmation")
    store.set_fire_confirmation(task["id"], fire_key, {
        "kind": "file", "action": "write_file", "path": "host-auth.txt",
        "target_exists": False, "expected_revision": None, "summary": "写入 1 字符"},
        decision_token="tok-host")
    calls: list[str] = []

    def fake_runner(_task, key, **_kwargs):
        calls.append(key)
        return "executed", "run-1", None

    monkeypatch.setattr(server, "default_runner", fake_runner)
    monkeypatch.setattr(server, "_API_AUTH_TOKEN", "host-token")
    path = f"/agent/scheduler/tasks/u_a/{task['id']}"
    payload = {"fire_key": fire_key, "decision_token": "tok-host"}
    with TestClient(server.app) as client:
        # 未携带宿主 API 令牌：领取凭据与提交决定都在依赖处 401。
        assert client.get(f"{path}/confirmation-token",
                          params={"fire_key": fire_key}).status_code == 401
        assert client.post(f"{path}/confirm", json=payload).status_code == 401
        assert calls == []

        client.headers["Authorization"] = "Bearer host-token"
        issued = client.get(f"{path}/confirmation-token",
                            params={"fire_key": fire_key})
        assert issued.status_code == 200
        assert issued.json()["decision_token"] == "tok-host"
        # 已验证宿主但凭据不匹配：403，不领取、不执行。
        assert client.post(f"{path}/confirm", json={
            **payload, "decision_token": "wrong"}).status_code == 403
        assert calls == []
        # 合法确认执行一次；重复提交拿不到第二次执行。
        first = client.post(f"{path}/confirm", json=payload)
        assert first.status_code == 200
        assert first.json()["outcome"] == "executed"
        second = client.post(f"{path}/confirm", json=payload)
        assert second.status_code == 409
        assert calls == [fire_key]
        assert store.get_fire("u_a", task["id"], fire_key)["outcome"] == "executed"
    store.close()
