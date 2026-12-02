"""通用任务存储、执行门控与 API 集成回归（TASK-042 / Issue #62）.

Module: agent | 覆盖验收口径：
  - 无需选岗位发起两类样例任务（生活通知日程草稿 / 工作资料字段核验），
    走同一状态机与接管机制
  - 提示协助（assist 不执行）、分步协作、授权代办（external 仍单独确认）
  - 计划、授权范围、实际结果可查；补充信息、暂停、接管
  - 异常停下；unknown 步骤禁止自动重发，核对后才可显式重试
  - 重启恢复：遗留 running → suspended + unknown（不冒充成功）
  - 运行记录关联（route=task，run_record_id 回填步骤）
"""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

import api.server as server
from api.server import app, run_store, task_store
from src.agent.run_store import RunStore
from src.agent.task_runner import TaskRunner, TaskStepError, build_plan
from src.agent.task_store import TaskStore, TaskStoreError

client = TestClient(app)


@pytest.fixture()
def stores(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    runs = RunStore(tmp_path / "runs.db")
    yield store, runs
    store.close()
    runs.close()


def _make_life_task(store, user="alice", mode="delegate") -> str:
    plan = build_plan("life_schedule", {"text": "周一 09:00 例会\n周三 14:30 复诊"})
    task = store.create_task(user, kind="life_schedule", goal="整理日程草稿",
                             mode=mode, steps=plan,
                             draft={"payload": {"text": "周一 09:00 例会"}})
    return task["id"]


def _make_verify_task(store, user="alice", mode="delegate") -> str:
    plan = build_plan("work_verify", {
        "text": "订单号: A1024\n数量: 3",
        "expected": {"订单号": "A1024", "数量": "5"},
    })
    task = store.create_task(user, kind="work_verify", goal="核验字段",
                             mode=mode, steps=plan, draft={})
    return task["id"]


# ---------------------------------------------------------------------------
# 存储与隔离
# ---------------------------------------------------------------------------

def test_create_and_user_isolation(stores):
    store, _ = stores
    task_id = _make_life_task(store, user="alice")
    task = store.get_task("alice", task_id)
    assert task is not None and task["status"] == "ready"
    assert [s["step_id"] for s in task["steps"]] == ["collect", "organize", "push"]
    assert task["steps"][2]["external"] is True
    assert store.get_task("bob", task_id) is None, "跨用户必须隔离"
    assert store.list_tasks("bob")["total"] == 0
    with pytest.raises(TaskStoreError):
        _make_life_task(store, user="")


def test_invalid_mode_and_empty_plan_rejected(stores):
    store, _ = stores
    with pytest.raises(TaskStoreError):
        store.create_task("alice", kind="x", goal="g", mode="auto",
                          steps=build_plan("life_schedule", {}))
    with pytest.raises(TaskStoreError):
        store.create_task("alice", kind="x", goal="g", mode="step", steps=[])


# ---------------------------------------------------------------------------
# 执行门控
# ---------------------------------------------------------------------------

def test_assist_mode_returns_guidance_without_execution(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_life_task(store, mode="assist")
    task = store.get_task("alice", task_id)
    step_id = task["steps"][0]["step_id"]
    with pytest.raises(TaskStepError) as exc:
        runner.run_step("alice", task_id, step_id)
    assert exc.value.code == "assist_mode"
    assert store.get_step("alice", task_id, step_id)["status"] == "pending"


def test_external_step_requires_confirmation_then_runs(stores):
    store, runs = stores
    runner = TaskRunner(store, run_store=runs)
    task_id = _make_life_task(store)
    push = store.get_task("alice", task_id)["steps"][2]["step_id"]
    with pytest.raises(TaskStepError) as exc:
        runner.run_step("alice", task_id, push)
    assert exc.value.code == "external_confirmation_required"
    assert store.get_task("alice", task_id)["status"] == "waiting_user"
    runner.confirm_external("alice", task_id, push)
    step = runner.run_step("alice", task_id, push)
    assert step["status"] == "done"
    draft = store.get_task("alice", task_id)["draft"]
    assert draft["outbox"]["note"].startswith("本地留痕")


def test_confirmation_invalidated_when_args_change(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_life_task(store)
    push = store.get_task("alice", task_id)["steps"][2]["step_id"]
    runner.confirm_external("alice", task_id, push)
    # 内容变化：作废确认（重放不能继承上次批准）
    store.reset_external_confirm("alice", task_id, push)
    with pytest.raises(TaskStepError) as exc:
        runner.run_step("alice", task_id, push)
    assert exc.value.code == "external_confirmation_required"


def test_unknown_step_blocks_retry_until_review(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_life_task(store)
    organize = store.get_task("alice", task_id)["steps"][1]["step_id"]
    store.mark_step_running("alice", task_id, organize)
    # 模拟中断：步骤置 unknown、任务停 waiting_user（passivate 语义）
    store.finish_step("alice", task_id, organize, status="unknown",
                      error_code="interrupted")
    assert store.get_task("alice", task_id)["status"] == "waiting_user"
    with pytest.raises(TaskStepError) as exc:
        runner.run_step("alice", task_id, organize)
    assert exc.value.code == "review_required"
    runner.review_unknown("alice", task_id, organize)
    assert store.get_step("alice", task_id, organize)["status"] == "pending"
    step = runner.run_step("alice", task_id, organize)
    assert step["status"] == "done"


def test_concurrent_step_requests_claim_once(stores, monkeypatch):
    from src.agent import task_runner

    store, runs = stores
    task_id = _make_life_task(store)
    other = TaskStore(store.path)
    gate = Barrier(2)
    calls = []
    real_action = task_runner._run_local

    def count_action(*args):
        calls.append(args[0])
        return real_action(*args)

    monkeypatch.setattr(task_runner, "_run_local", count_action)

    def request(connection):
        original = connection.mark_step_running

        def claim(*args, **kwargs):
            gate.wait(timeout=5)
            return original(*args, **kwargs)

        monkeypatch.setattr(connection, "mark_step_running", claim)
        try:
            return TaskRunner(connection, runs).run_step("alice", task_id, "push")["status"]
        except TaskStepError as exc:
            return exc.code

    try:
        runner = TaskRunner(store, runs)
        runner.confirm_external("alice", task_id, "push")
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(request, (store, other))) == ["done", "task_not_runnable"]
        assert calls == ["record_submission"]
        assert runner.run_step("alice", task_id, "push")["status"] == "done"
        assert calls == ["record_submission"]
        assert runs.list_runs("alice")["total"] == 1
    finally:
        other.close()


@pytest.mark.parametrize("takeover", [False, True])
def test_late_result_preserves_pause_or_takeover(stores, monkeypatch, takeover):
    from src.agent import task_runner

    store, runs = stores
    task_id = _make_life_task(store)
    real_action = task_runner._run_local

    def interrupt_task(*args):
        if takeover:
            store.takeover("alice", task_id)
        else:
            store.set_task_status("alice", task_id, "suspended", expect=("running",))
        return real_action(*args)

    monkeypatch.setattr(task_runner, "_run_local", interrupt_task)
    assert TaskRunner(store, runs).run_step("alice", task_id, "organize")["status"] == "done"
    task = store.get_task("alice", task_id)
    assert task["status"] == ("waiting_user" if takeover else "suspended")
    assert "schedule" not in task["draft"]


def test_recovery_fences_late_attempt(stores):
    store, _ = stores
    task_id = _make_life_task(store)
    previous = store.mark_step_running("alice", task_id, "organize")
    store.passivate_running("alice")
    store.confirm_step("alice", task_id, "organize", review=True)
    store.set_task_status("alice", task_id, "waiting_user", expect=("suspended",))
    current = store.mark_step_running("alice", task_id, "organize")
    assert store.finish_step("alice", task_id, "organize", status="done",
                             attempt=previous["updated_at"], draft_update={"schedule": ["old"]}) is None
    assert store.get_step("alice", task_id, "organize")["status"] == "running"
    store.finish_step("alice", task_id, "organize", status="done",
                      attempt=current["updated_at"], draft_update={"schedule": ["new"]})
    assert store.get_task("alice", task_id)["draft"]["schedule"] == ["new"]


def test_suspend_blocks_execution_and_resume_waits(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_life_task(store)
    store.set_task_status("alice", task_id, "suspended", detail="暂停")
    with pytest.raises(TaskStoreError):
        store.mark_step_running("alice", task_id, "collect")
    with pytest.raises(TaskStepError) as exc:
        runner.run_step("alice", task_id, "collect")
    assert exc.value.code == "task_not_found" or "不允许执行" in str(exc.value)
    store.set_task_status("alice", task_id, "waiting_user", expect=("suspended",))
    assert store.get_task("alice", task_id)["status"] == "waiting_user"


def test_takeover_switches_to_assist_and_rejects_final(stores):
    store, _ = stores
    task_id = _make_life_task(store)
    task = store.takeover("alice", task_id)
    assert task["mode"] == "assist" and task["status"] == "waiting_user"
    store.set_task_status("alice", task_id, "completed")
    with pytest.raises(TaskStoreError):
        store.takeover("alice", task_id)


# ---------------------------------------------------------------------------
# 两类样例流走同一机制
# ---------------------------------------------------------------------------

def test_life_schedule_flow_reaches_completed(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_life_task(store)
    runner.run_step("alice", task_id, "collect")
    runner.run_step("alice", task_id, "organize")
    draft = store.get_task("alice", task_id)["draft"]
    assert draft["schedule"][0]["time"] == "09:00"
    push = store.get_task("alice", task_id)["steps"][2]["step_id"]
    runner.confirm_external("alice", task_id, push)
    runner.run_step("alice", task_id, push)
    assert store.get_task("alice", task_id)["status"] == "completed"


def test_work_verify_flow_reports_field_diff(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task_id = _make_verify_task(store)
    runner.run_step("alice", task_id, "parse")
    step = runner.run_step("alice", task_id, "verify")
    assert "数量" in (step["result"] or "")
    draft = store.get_task("alice", task_id)["draft"]
    assert draft["verify"]["diffs"][0]["field"] == "数量"


def test_failed_catalog_step_parks_waiting_user(stores):
    store, _ = stores
    runner = TaskRunner(store)
    plan = [{"step_id": "bad", "name": "不可用动作", "action": "web_fetch",
             "args": {"url": "https://example.invalid"}}]
    task = store.create_task("alice", kind="generic", goal="联网步骤",
                             mode="delegate", steps=plan)
    step = runner.run_step("alice", task["id"], "bad")
    assert step["status"] == "failed"
    assert store.get_task("alice", task["id"])["status"] == "waiting_user"


# ---------------------------------------------------------------------------
# 重启恢复与运行记录关联
# ---------------------------------------------------------------------------

def test_passivate_marks_running_step_unknown(stores):
    store, _ = stores
    task_id = _make_life_task(store)
    store.mark_step_running("alice", task_id, "collect")
    affected = store.passivate_running("alice")
    assert [t["id"] for t in affected] == [task_id]
    task = store.get_task("alice", task_id)
    assert task["status"] == "suspended"
    assert task["steps"][0]["status"] == "unknown"
    assert task["steps"][0]["error_code"] == "interrupted"


def test_step_links_run_record(stores):
    store, runs = stores
    runner = TaskRunner(store, run_store=runs)
    task_id = _make_life_task(store)
    step = runner.run_step("alice", task_id, "collect")
    assert step["run_record_id"]
    record = runs.get_run("alice", step["run_record_id"])
    assert record is not None and record["status"] == "completed"
    assert record["route"] == "task"


# ---------------------------------------------------------------------------
# API 集成（TestClient；与 sessions 测试同款临时库注入）
# ---------------------------------------------------------------------------

def setup_function() -> None:
    fresh = TaskStore(tempfile.mkdtemp(prefix="agent_tasks_") + "/tasks.db")
    task_store._conn.close()
    task_store._conn = fresh._conn
    task_store.path = fresh.path
    fresh_runs = RunStore(tempfile.mkdtemp(prefix="agent_task_runs_") + "/runs.db")
    run_store._conn.close()
    run_store._conn = fresh_runs._conn
    run_store.path = fresh_runs.path
    server.task_runner.store = task_store
    server.task_runner.run_store = run_store


def test_api_create_detail_and_happy_path():
    resp = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "life_schedule", "goal": "整理日程",
        "mode": "delegate", "payload": {"text": "周一 09:00 例会"}})
    assert resp.status_code == 200
    task = resp.json()["task"]
    task_id = task["id"]
    assert [s["step_id"] for s in task["steps"]][0] == "collect"

    detail = client.get(f"/agent/tasks/alice/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["task"]["status"] == "ready"
    assert client.get(f"/agent/tasks/bob/{task_id}").status_code == 404

    push = [s for s in detail.json()["task"]["steps"] if s["external"]][0]["step_id"]
    # 外发未确认 → 409 且任务停等待用户
    blocked = client.post(f"/agent/tasks/alice/{task_id}/steps/{push}/run")
    assert blocked.status_code == 409
    assert client.get(f"/agent/tasks/alice/{task_id}").json()["task"]["status"] == "waiting_user"

    confirmed = client.post(f"/agent/tasks/alice/{task_id}/steps/{push}/confirm")
    assert confirmed.status_code == 200
    done = client.post(f"/agent/tasks/alice/{task_id}/steps/{push}/run")
    assert done.status_code == 200
    assert done.json()["step"]["status"] == "done"
    # 其余步骤仍 pending → ready；全部跑完 → completed
    assert client.get(f"/agent/tasks/alice/{task_id}").json()["task"]["status"] == "ready"
    for sid in ("collect", "organize"):
        step = client.post(f"/agent/tasks/alice/{task_id}/steps/{sid}/run")
        assert step.status_code == 200
        assert step.json()["step"]["status"] == "done"
    assert client.get(f"/agent/tasks/alice/{task_id}").json()["task"]["status"] == "completed"


def test_api_suspend_resume_takeover_and_draft():
    task_id = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "work_verify", "goal": "核验字段",
        "mode": "delegate",
        "payload": {"text": "订单号: A1024", "expected": {"订单号": "A1024"}},
    }).json()["task"]["id"]

    assert client.post(f"/agent/tasks/alice/{task_id}/suspend").status_code == 200
    run_while_suspended = client.post(
        f"/agent/tasks/alice/{task_id}/steps/parse/run")
    assert run_while_suspended.status_code == 409
    assert client.post(f"/agent/tasks/alice/{task_id}/resume").status_code == 200
    assert client.post(f"/agent/tasks/alice/{task_id}/takeover").status_code == 200
    task = client.get(f"/agent/tasks/alice/{task_id}").json()["task"]
    assert task["mode"] == "assist" and task["status"] == "waiting_user"

    draft = client.post(f"/agent/tasks/alice/{task_id}/draft",
                        json={"user_id": "alice", "draft": {"note": "补充说明"}})
    assert draft.status_code == 200
    assert draft.json()["task"]["draft"]["note"] == "补充说明"


def test_api_unknown_review_and_retry():
    task_id = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "life_schedule", "goal": "整理日程",
        "mode": "delegate", "payload": {"text": "周一 09:00 例会"},
    }).json()["task"]["id"]
    # 模拟中断 → unknown
    task_store.mark_step_running("alice", task_id, "organize")
    task_store.finish_step("alice", task_id, "organize", status="unknown",
                           error_code="interrupted")
    run_unknown = client.post(f"/agent/tasks/alice/{task_id}/steps/organize/run")
    assert run_unknown.status_code == 409
    assert run_unknown.json()["detail"]["code"] == "review_required"
    assert client.post(
        f"/agent/tasks/alice/{task_id}/steps/organize/review").status_code == 200
    retried = client.post(f"/agent/tasks/alice/{task_id}/steps/organize/run")
    assert retried.status_code == 200
    assert retried.json()["step"]["status"] == "done"


def test_api_recover_after_restart():
    task_id = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "life_schedule", "goal": "整理日程",
        "mode": "delegate", "payload": {"text": "周一 09:00 例会"},
    }).json()["task"]["id"]
    task_store.mark_step_running("alice", task_id, "collect")
    recovered = client.post("/agent/tasks/alice/recover")
    assert recovered.status_code == 200
    task = recovered.json()["recovered"][0]
    assert task["status"] == "suspended"
    assert task["steps"][0]["status"] == "unknown"


def test_api_create_persists_delegation_scope():
    created = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "life_schedule", "goal": "整理日程",
        "mode": "delegate", "payload": {"text": "周一 09:00 例会"},
        "scope": ["生成日程草稿", "外发前单独确认"],
    })
    assert created.status_code == 200
    task = created.json()["task"]
    assert task["scope"] == ["生成日程草稿", "外发前单独确认"]
    fetched = client.get(f"/agent/tasks/alice/{task['id']}").json()["task"]
    assert fetched["scope"] == ["生成日程草稿", "外发前单独确认"]

# ---------------------------------------------------------------------------
# 复审补齐：授权代办连续执行（run-all）
# ---------------------------------------------------------------------------

def test_run_all_executes_until_external_and_parks(stores):
    store, _ = stores
    runner = TaskRunner(store)
    plan = build_plan("life_schedule", {"text": "周一 09:00 例会"})
    task = store.create_task("alice", kind="life_schedule", goal="整理日程",
                             mode="delegate", steps=plan,
                             scope=["collect", "organize"])
    final = runner.run_all("alice", task["id"])
    statuses = {s["step_id"]: s["status"] for s in final["steps"]}
    assert statuses["collect"] == "done" and statuses["organize"] == "done"
    assert statuses["push"] == "pending", "外发步骤不得被代办执行"
    assert final["stopped_reason"] == "external_confirmation_required"
    assert final["status"] == "waiting_user"


def test_run_all_rejects_step_mode_and_terminal(stores):
    store, _ = stores
    runner = TaskRunner(store)
    plan = build_plan("life_schedule", {"text": "周一 09:00 例会"})
    stepped = store.create_task("alice", kind="life_schedule", goal="g",
                                mode="step", steps=plan, scope=[])
    with pytest.raises(TaskStepError) as exc:
        runner.run_all("alice", stepped["id"])
    assert exc.value.code == "not_delegate"
    delegated = store.create_task("alice", kind="life_schedule", goal="g",
                                  mode="delegate", steps=plan, scope=["organize"])
    store.set_task_status("alice", delegated["id"], "completed")
    with pytest.raises(TaskStepError) as exc:
        runner.run_all("alice", delegated["id"])
    assert exc.value.code == "task_not_runnable"


def test_api_run_all_endpoint_with_scope():
    created = client.post("/agent/tasks", json={
        "user_id": "alice", "kind": "work_verify", "goal": "核验字段",
        "mode": "delegate",
        "payload": {"text": "订单号: A1024", "expected": {"订单号": "A1024"}},
        "scope": ["parse", "verify"],
    }).json()["task"]
    run = client.post(f"/agent/tasks/alice/{created['id']}/run-all")
    assert run.status_code == 200
    task = run.json()["task"]
    statuses = {s["step_id"]: s["status"] for s in task["steps"]}
    assert statuses["parse"] == "done" and statuses["verify"] == "done"
    assert statuses["submit"] == "pending"
    assert task["stopped_reason"] == "external_confirmation_required"

# ---------------------------------------------------------------------------
# 三轮复审：授权范围过滤、unknown/失败即停、状态保留、recover 区分活跃
# ---------------------------------------------------------------------------

def _delegate_task(store, scope, *, kind="life_schedule", user="alice"):
    plan = build_plan(kind, {"text": "周一 09:00 例会"})
    return store.create_task(user, kind=kind, goal="g", mode="delegate",
                             steps=plan, scope=scope)


def test_run_all_rejects_empty_scope_without_executing(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task = _delegate_task(store, [])
    with pytest.raises(TaskStepError) as exc:
        runner.run_all("alice", task["id"])
    assert exc.value.code == "scope_required"
    assert "获取当前时间基准" in exc.value.message, "错误应列出待授权步骤"
    statuses = {s["step_id"]: s["status"]
                for s in store.get_task("alice", task["id"])["steps"]}
    assert all(v == "pending" for v in statuses.values()), "空范围不得执行任何步骤"


def test_run_all_stops_at_step_out_of_scope(stores):
    store, _ = stores
    runner = TaskRunner(store)
    # 只授权第一步：第二步必须停住不执行
    task = _delegate_task(store, ["collect"])
    final = runner.run_all("alice", task["id"])
    statuses = {s["step_id"]: s["status"] for s in final["steps"]}
    assert statuses["collect"] == "done"
    assert statuses["organize"] == "pending", "范围外步骤不得执行"
    assert final["stopped_reason"] == "step_out_of_scope"
    assert final["status"] == "waiting_user"


def test_run_all_stops_when_step_fails(stores):
    store, _ = stores
    runner = TaskRunner(store)
    # 第一步用不可用动作（web_fetch 开关未开）→ failed；后续不得执行
    plan = [
        {"step_id": "s1", "name": "联网步骤", "action": "web_fetch",
         "args": {"url": "https://example.invalid"}},
        {"step_id": "s2", "name": "整理日程草稿", "action": "local:schedule_draft",
         "args": {"text": "周一"}},
    ]
    task = store.create_task("alice", kind="generic", goal="g", mode="delegate",
                             steps=plan, scope=["s1", "s2"])
    final = runner.run_all("alice", task["id"])
    statuses = {s["step_id"]: s["status"] for s in final["steps"]}
    assert statuses["s1"] == "failed"
    assert statuses["s2"] == "pending", "前一步失败后不得继续"
    assert final["stopped_reason"] == "step_failed"
    assert final["status"] == "waiting_user"


def test_run_all_stops_when_previous_step_unknown(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task = _delegate_task(store, ["获取当前时间基准", "整理日程草稿"])
    # 模拟中断：第一步 unknown、任务停 waiting_user（未 passivate 的任务级 unknown）
    store.mark_step_running("alice", task["id"], "collect")
    store.finish_step("alice", task["id"], "collect", status="unknown",
                      error_code="interrupted")
    with pytest.raises(TaskStepError) as exc:
        runner.run_all("alice", task["id"])
    assert exc.value.code == "review_required"
    assert "获取当前时间基准" in exc.value.message
    statuses = {s["step_id"]: s["status"]
                for s in store.get_task("alice", task["id"])["steps"]}
    assert statuses["collect"] == "unknown", "unknown 不得被代办跳过或重发"
    assert statuses["organize"] == "pending", "unknown 后不得继续后续步骤"


def test_external_gate_preserves_suspended(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task = _delegate_task(store, ["写入日历"])
    store.set_task_status("alice", task["id"], "suspended", detail="用户暂停")
    with pytest.raises(TaskStepError):
        runner.run_step("alice", task["id"], "push")
    assert store.get_task("alice", task["id"])["status"] == "suspended",         "外发门控不得把已暂停覆盖为等待用户"


def test_recover_skips_same_process_active_run(stores):
    store, _ = stores
    from src.agent.task_runner import _enter_active, _leave_active

    task = _delegate_task(store, ["获取当前时间基准"])
    store.mark_step_running("alice", task["id"], "collect")
    # 同进程活跃执行中：recover 不得误伤
    _enter_active("alice", task["id"])
    try:
        assert store.passivate_running(
            "alice", skip_keys={("alice", task["id"])}) == []
        assert store.get_task("alice", task["id"])["status"] == "running"
    finally:
        _leave_active("alice", task["id"])
    # 进程重启后（活跃集合为空）：遗留 running → suspended/unknown
    recovered = store.passivate_running("alice", skip_keys=set())
    assert [t["id"] for t in recovered] == [task["id"]]
    assert store.get_task("alice", task["id"])["status"] == "suspended"

# ---------------------------------------------------------------------------
# 四轮复审：严格步骤 ID 授权 + 被拒请求不得移除活跃登记
# ---------------------------------------------------------------------------

def test_fuzzy_name_scope_does_not_authorize_any_step(stores):
    store, _ = stores
    runner = TaskRunner(store)
    # 「整理」是 organize 名称的一部分；宽泛名称不得放行（复审实测点）
    task = _delegate_task(store, ["整理"])
    final = runner.run_all("alice", task["id"])
    statuses = {s["step_id"]: s["status"] for s in final["steps"]}
    assert all(v == "pending" for v in statuses.values()), "宽泛名称不得授权任何步骤"
    assert final["stopped_reason"] == "step_out_of_scope"


def test_explicit_step_id_scope_authorizes_exactly_that_step(stores):
    store, _ = stores
    runner = TaskRunner(store)
    task = _delegate_task(store, ["collect"])
    final = runner.run_all("alice", task["id"])
    statuses = {s["step_id"]: s["status"] for s in final["steps"]}
    assert statuses["collect"] == "done"
    assert statuses["organize"] == "pending", "未列出的步骤 ID 不得执行"
    assert final["stopped_reason"] == "step_out_of_scope"


def test_rejected_duplicate_request_keeps_active_registry(stores):
    """被门控拒绝的重复请求不得移除首个执行者的活跃登记（复审实测）。"""
    store, _ = stores
    from src.agent.task_runner import (_enter_active, _leave_active,
                                       active_task_keys)
    task = _delegate_task(store, ["collect"])
    # 模拟首个请求正在执行：已登记活跃且步骤处于 running
    _enter_active("alice", task["id"])
    try:
        store.mark_step_running("alice", task["id"], "collect")
        # 重复请求命中非 pending 门控被拒（不得进入执行、不得登记/清除）
        with pytest.raises(TaskStepError) as exc:
            TaskRunner(store).run_step("alice", task["id"], "collect")
        assert exc.value.code == "step_not_runnable"
        assert ("alice", task["id"]) in active_task_keys(),             "被拒请求不得清掉活跃登记"
        # 恢复流程（skip_keys=活跃）不得把仍在执行的任务标 unknown
        assert store.passivate_running(
            "alice", skip_keys=active_task_keys()) == []
        assert store.get_task("alice", task["id"])["status"] == "running"
    finally:
        _leave_active("alice", task["id"])


def test_claim_boundary_recover_keeps_active_step_running(stores):
    """步骤认领已提交的瞬间触发 recover，不得把仍在执行的步骤标 unknown。

    复审实测边界：认领与活跃登记若分两步，中间窗口内 recover 会把任务
    置 suspended/unknown，原请求随后因 claim_lost 回 409。修复后活跃登记
    先于认领提交，该窗口内 recover 必须跳过（skip_keys 命中）。
    """
    store, _ = stores
    from src.agent.task_runner import active_task_keys

    task = _delegate_task(store, ["collect"])
    original = store.mark_step_running
    recovered_at_boundary = []

    def claim_then_recover(*args, **kwargs):
        result = original(*args, **kwargs)
        # 认领事务已提交、执行尚未开始：此刻首个请求触发恢复扫描
        recovered_at_boundary.append(
            store.passivate_running("alice", skip_keys=active_task_keys()))
        return result

    store.mark_step_running = claim_then_recover
    step = TaskRunner(store).run_step("alice", task["id"], "collect")
    assert step["status"] == "done"
    assert recovered_at_boundary == [[]], "认领边界上的 recover 不得误伤活跃步骤"
    final = store.get_task("alice", task["id"])
    assert final["status"] == "ready"
    assert store.get_step("alice", task["id"], "collect")["status"] == "done"


def test_stale_active_snapshot_recover_still_skips_new_run(stores):
    """恢复先拍活跃快照、执行随后开始：旧快照不得把新步骤标 unknown。

    复审竞态序列：recover 读取 active_task_keys()（空）→ 另一个请求开始
    执行并提交认领 → recover 用旧快照扫描，把 running 步骤标 unknown，
    原请求回 409。修复后 recover 传 is_active 活检查，逐行重新判断。
    """
    store, _ = stores
    from src.agent.task_runner import active_task_keys

    task = _delegate_task(store, ["collect"])
    stale_snapshot = active_task_keys()  # recover 在执行开始前读取
    recovered_in_window = []

    original = store.mark_step_running

    def claim_then_recover(*args, **kwargs):
        result = original(*args, **kwargs)
        # 认领已提交；恢复此时才真正扫描（使用过期的空快照）
        recovered_in_window.append(store.passivate_running(
            "alice", skip_keys=stale_snapshot,
            is_active=lambda u, t: (u, t) in active_task_keys()))
        return result

    store.mark_step_running = claim_then_recover
    step = TaskRunner(store).run_step("alice", task["id"], "collect")
    assert step["status"] == "done"
    assert recovered_in_window == [[]], "旧快照不得覆盖活检查结果"
    assert store.get_task("alice", task["id"])["status"] == "ready"
    assert store.get_step("alice", task["id"], "collect")["status"] == "done"

