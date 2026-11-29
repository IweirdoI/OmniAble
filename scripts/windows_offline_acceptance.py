"""Run synthetic offline desktop acceptance cases and print a sanitized JSON report."""

from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
USER = "offline-acceptance"


class CheckFailed(Exception):
    """A failed check with a predetermined message suitable for evidence."""


def require(condition, detail):
    if not condition:
        raise CheckFailed(detail)


def create_task(store, kind, payload):
    from src.agent.task_runner import build_plan

    return store.create_task(
        USER, kind=kind, goal="核对虚构办公资料", mode="step",
        steps=build_plan(kind, payload), draft={"payload": payload},
    )["id"]


def expect_blocked(runner, task_id, step_id, code):
    from src.agent.task_runner import TaskStepError

    try:
        runner.run_step(USER, task_id, step_id)
    except TaskStepError as exc:
        require(exc.code == code, f"{step_id} must report {code}")
    else:
        raise CheckFailed(f"{step_id} was not blocked")


def local_actions(root):
    from src.agent.actions import ActionContext, dispatch_action
    from src.common.offline_profile import capability_report, outbound_audit

    report = capability_report()
    require(report["offline_mode"] and report["profile"] == "basic", "basic offline profile expected")
    require(report["capabilities"]["chat"]["status"] == "unavailable", "cloud chat must be unavailable")
    require(report["capabilities"]["embedding"]["status"] == "degraded", "hash must report degradation")
    (root / "notice.txt").write_text("虚构通知：周二 09:15 例会。", encoding="utf-8")
    context = ActionContext(tools_enabled=True, web_enabled=True)
    ok, content, error = dispatch_action("read_file", {"path": "notice.txt"}, context)
    require(ok and error is None and "09:15" in content, "local file must be readable")
    ok, content, error = dispatch_action("calculate", {"expression": "6*7"}, context)
    require(ok and error is None and content.endswith("= 42"), "local calculation must succeed")

    with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")) as dns:
        with patch("socket.socket.connect", side_effect=AssertionError("unexpected connect")) as connect:
            ok, detail, _ = dispatch_action("web_fetch", {"url": "https://example.invalid"}, context)
    require(not ok and "离线" in detail, "offline web action must report offline refusal")
    require(not dns.called and not connect.called, "web refusal must precede DNS and connect")
    require(any(event["category"] == "web_fetch" and not event["allowed"]
                for event in outbound_audit()), "web refusal should be audited")


def schedule_draft(root):
    from src.agent.run_store import RunStore
    from src.agent.task_runner import TaskRunner
    from src.agent.task_store import TaskStore

    with (closing(TaskStore(root / "schedule-tasks.db")) as tasks,
          closing(RunStore(root / "schedule-runs.db")) as runs):
        runner = TaskRunner(tasks, runs)
        task_id = create_task(tasks, "life_schedule", {"text": "周二 09:15 例会\n周四 14:30 培训"})
        for step_id in ("collect", "organize"):
            require(runner.run_step(USER, task_id, step_id)["status"] == "done", f"{step_id} must finish")
        expect_blocked(runner, task_id, "push", "external_confirmation_required")
        draft = tasks.get_task(USER, task_id)["draft"]
        require([item["time"] for item in draft["schedule"]] == ["09:15", "14:30"],
                "draft must contain both notice times")
        tasks.set_task_status(USER, task_id, "suspended", expect=("waiting_user",))
        tasks.takeover(USER, task_id)
        expect_blocked(runner, task_id, "push", "assist_mode")
        require("outbox" not in tasks.get_task(USER, task_id)["draft"], "no submission should be recorded")
        require(runs.list_runs(USER)["total"] == 2, "only the two local steps should have run records")


def order_and_recovery(root):
    from src.agent.run_store import RunStore
    from src.agent.task_runner import TaskRunner
    from src.agent.task_store import TaskStore

    task_path, run_path = root / "order-tasks.db", root / "order-runs.db"
    payload = {"text": "订单号: DEMO-01\n数量: 2", "expected": {"订单号": "DEMO-01", "数量": "3"}}
    with closing(TaskStore(task_path)) as tasks, closing(RunStore(run_path)) as runs:
        runner = TaskRunner(tasks, runs)
        task_id = create_task(tasks, "work_verify", payload)
        require(runner.run_step(USER, task_id, "parse")["status"] == "done", "parse must finish")
        # Record an interrupted attempt before closing SQLite, without performing its action.
        require(tasks.mark_step_running(USER, task_id, "verify") is not None, "verify must be in flight")

    with closing(TaskStore(task_path)) as tasks, closing(RunStore(run_path)) as runs:
        runner = TaskRunner(tasks, runs)
        recovered = tasks.passivate_running(USER)
        require(len(recovered) == 1 and recovered[0]["status"] == "suspended", "reopen must suspend task")
        require(tasks.get_step(USER, task_id, "verify")["status"] == "unknown", "verify must become unknown")
        tasks.set_task_status(USER, task_id, "waiting_user", expect=("suspended",))
        expect_blocked(runner, task_id, "verify", "review_required")
        require(runs.list_runs(USER)["total"] == 1, "recovery must not issue another run")
        runner.review_unknown(USER, task_id, "verify")
        require(runner.run_step(USER, task_id, "verify")["status"] == "done", "reviewed retry must finish")
        diff = tasks.get_task(USER, task_id)["draft"]["verify"]
        require(diff == {"result": "diff", "diffs": [{"field": "数量", "source": "2", "expected": "3"}]},
                "order must report the expected quantity change")
        expect_blocked(runner, task_id, "submit", "external_confirmation_required")


def scheduler_catchup(root):
    from src.agent.run_store import RunStore
    from src.agent.scheduler import LocalScheduler, TaskStore, default_runner

    clock = datetime(2026, 11, 26, 9, tzinfo=timezone.utc).timestamp()
    now = datetime.fromtimestamp(clock, timezone.utc).isoformat()
    with (closing(TaskStore(root / "scheduler.db")) as tasks,
          closing(RunStore(root / "scheduler-runs.db")) as runs):
        tasks.create_task(USER, "calculate", {"expression": "6*7"}, schedule_kind="interval",
                          schedule={"start": now, "every_seconds": 60}, now=now)
        scheduler = LocalScheduler(tasks, clock=lambda: clock, runner=partial(default_runner, run_store=runs))
        scheduler.tick()
        clock += 300
        fired = scheduler.tick()
        require(any(item["outcome"] == "missed" for item in fired), "earlier missed triggers must be visible")
        executed = [item for item in fired if item["outcome"] == "executed"]
        require(len(executed) == 1, "only the latest trigger should run")
        record = runs.get_run(USER, executed[0]["run_id"])
        require(record["route"] == "scheduler" and record["status"] == "completed", "run must be traceable")
        total = runs.list_runs(USER)["total"]
        scheduler.tick()
        require(runs.list_runs(USER)["total"] == total, "same timepoint must not execute twice")


CASES = {
    "offline_actions": local_actions,
    "life_schedule_and_takeover": schedule_draft,
    "order_diff_after_interruption": order_and_recovery,
    "scheduler_missed_and_dedup": scheduler_catchup,
}


def git_value(*args):
    try:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main():
    report = {
        "schema": 1, "evidence_layer": "synthetic_component_probe",
        "revision": git_value("rev-parse", "HEAD"), "source_changes_present": None,
        "os": platform.system(), "os_release": platform.release(), "python": platform.python_version(),
        "offline_mode": True, "network_physically_disconnected": "not_measured",
        "manual_scenarios": "not_run", "cases": [],
    }
    changes = git_value("status", "--porcelain")
    if changes is not None:
        report["source_changes_present"] = bool(changes)
    with tempfile.TemporaryDirectory(prefix="omniable-offline-") as folder:
        root = Path(folder)
        with patch.dict(os.environ, {
            "PYTHON_DOTENV_DISABLED": "1", "AGENT_EXECUTION_PROFILE": "local",
            "OS_AGENT_OFFLINE_MODE": "1", "OS_AGENT_EMBEDDING_BACKEND": "hash",
            "OS_AGENT_MEMORY_BACKEND": "memory", "OS_AGENT_RESOLVED_MEMORY_BACKEND": "memory",
            "AGENT_EXEC_CWD": str(root), "AGENT_ENABLE_TOOLS": "1",
            "AGENT_BASE_URL": "https://example.invalid/v1", "AGENT_MODEL": "synthetic-model",
            "AGENT_API_KEY": "", "SILICONFLOW_API_KEY": "",
        }):
            for name, run in CASES.items():
                result = {"name": name, "status": "passed"}
                try:
                    run(root)
                except Exception as exc:
                    result = {"name": name, "status": "failed", "error": type(exc).__name__}
                    if isinstance(exc, CheckFailed):
                        result["detail"] = str(exc)
                report["cases"].append(result)
    report["passed"] = all(case["status"] == "passed" for case in report["cases"])
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
