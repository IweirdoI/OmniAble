"""Sourced explanation regressions: anchors, staleness, budget, no network."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from src.code_graph import CodeGraphSession, build_graph, check_fresh, collect_issues, explain_node

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "code_graph.py"


def _write(project: Path, name: str, source: str) -> None:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _fixture(project: Path, marker: Path) -> None:
    # a.py: 1 import / 3 class / 4 def run / 5 call helper()
    _write(project, "pkg/__init__.py", "")
    _write(project, "pkg/a.py", "from .b import helper\n\nclass Process:\n    def run(self):\n        return helper()\n")
    # b.py: 1 import / 3 def helper / 6 def run_twice / 7 dynamic call
    _write(project, "pkg/b.py", "from .a import Process\n\ndef helper():\n    return 1\n\ndef run_twice(obj):\n    return obj.method()\n")
    # 两个文件映射到同一个模块名 util → module_name_collision
    _write(project, "util.py", "VALUE = 1\n")
    _write(project, "util/__init__.py", "VALUE = 2\n")
    _write(project, "broken.py", "def broken(:\n")
    _write(project, "external.py", "import json\n\ndef dump(value):\n    return json.dumps(value)\n")
    _write(project, "side_effect.py", f"open({str(marker)!r}, 'w', encoding='utf-8').write('executed')\n")


def test_collect_issues_anchors_two_cross_file_problems_to_real_lines(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    graph = build_graph(project)

    result = collect_issues(graph)
    codes = {issue["code"] for issue in result["issues"]}
    assert {"import_cycle", "module_name_collision", "dynamic_call", "syntax_error"} <= codes

    cycle = next(issue for issue in result["issues"] if issue["code"] == "import_cycle")
    assert set(cycle["modules"]) == {"module:pkg/a.py", "module:pkg/b.py"}
    assert {(item["path"], item["line"]) for item in cycle["anchors"]} == {("pkg/a.py", 1), ("pkg/b.py", 1)}

    collision = next(issue for issue in result["issues"] if issue["code"] == "module_name_collision")
    assert {(item["path"], item["line"]) for item in collision["anchors"]} == {("util.py", 1), ("util/__init__.py", 1)}

    dynamic = next(issue for issue in result["issues"] if issue["code"] == "dynamic_call")
    assert (dynamic["anchors"][0]["path"], dynamic["anchors"][0]["line"]) == ("pkg/b.py", 7)

    assert not (tmp_path / "executed.txt").exists()


def test_explain_node_facts_carry_cross_file_line_anchors(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    graph = build_graph(project)

    expl = explain_node(graph, "symbol:pkg/b.py:helper")
    assert expl["node"]["line"] == 3 and expl["node"]["endLine"] == 4

    definition = next(fact for fact in expl["facts"] if fact["kind"] == "definition")
    assert definition["anchors"][0] == {"path": "pkg/b.py", "line": 3, "endLine": 4, "label": "helper"}

    # 从边点回正确代码行：调用点在 pkg/a.py 第 5 行。
    called_by = next(fact for fact in expl["facts"] if fact["kind"] == "called_by")
    assert called_by["anchors"][0] == {"path": "pkg/a.py", "line": 5, "label": "helper"}
    assert called_by["related"] == "symbol:pkg/a.py:Process.run"

    imported_by = next(fact for fact in expl["facts"] if fact["kind"] == "imported_by")
    assert (imported_by["anchors"][0]["path"], imported_by["anchors"][0]["line"]) == ("pkg/a.py", 1)

    # 涉及文件跨 pkg/a.py 与 pkg/b.py，作为过期判定的观察范围。
    assert set(expl["freshness"]["files"]) == {"pkg/a.py", "pkg/b.py"}

    run_expl = explain_node(graph, "symbol:pkg/a.py:Process.run")
    calls_out = next(fact for fact in run_expl["facts"] if fact["kind"] == "calls_out")
    assert calls_out["anchors"][0]["line"] == 5
    assert calls_out["related"] == "symbol:pkg/b.py:helper"


def test_unknowns_are_explicit_and_inference_unavailable_without_model(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    graph = build_graph(project)

    expl = explain_node(graph, "symbol:pkg/b.py:run_twice")
    kinds = {item["kind"] for item in expl["unknowns"]}
    assert "dynamic_call" in kinds
    dynamic = next(item for item in expl["unknowns"] if item["kind"] == "dynamic_call")
    assert (dynamic["anchors"][0]["path"], dynamic["anchors"][0]["line"]) == ("pkg/b.py", 7)
    assert expl["inference"]["status"] == "unavailable"
    assert expl["inference"]["sourceIncluded"] is False

    module_expl = explain_node(graph, "module:external.py")
    assert "external_target" in {item["kind"] for item in module_expl["unknowns"]}
    assert any("json" in item["detail"] for item in module_expl["unknowns"])


def test_model_prompt_omits_dynamic_expression_literals(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text(
        "def run(pick):\n    return pick('LOCAL_FIXTURE_LITERAL')()\n", encoding="utf-8"
    )
    prompts = []
    result = explain_node(build_graph(tmp_path), "symbol:sample.py:run",
                          model=lambda prompt: prompts.append(prompt) or "fixture")
    assert any("LOCAL_FIXTURE_LITERAL" in item["detail"] for item in result["unknowns"])
    assert "LOCAL_FIXTURE_LITERAL" not in prompts[0]


def test_local_issue_budget_filters_unrelated_diagnostics_first(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def a(obj):\n    obj.one()\n", encoding="utf-8")
    (tmp_path / "z.py").write_text("def z(obj):\n    obj.two()\n    obj.three()\n", encoding="utf-8")
    result = explain_node(build_graph(tmp_path), "symbol:z.py:z", budget={"maxIssues": 1})
    assert result["issues"][0]["anchors"][0]["path"] == "z.py"
    assert result["budget"]["issuesTotal"] == 2
    assert result["budget"]["issuesOmitted"] == 1


def test_staleness_uses_explanation_digest_and_detects_new_callers(tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_text("def run():\n    return 1\n", encoding="utf-8")
    session = CodeGraphSession(tmp_path)
    node_id = "symbol:target.py:run"
    first = explain_node(session.build(), node_id)
    target.write_text("def run():\n    return 2\n", encoding="utf-8")
    session.refresh()
    assert check_fresh(first, session)["fresh"] is False
    latest = explain_node(session.graph, node_id)
    (tmp_path / "client.py").write_text("from target import run\nrun()\n", encoding="utf-8")
    assert check_fresh(latest, session)["changedFiles"] == ["client.py"]


def test_model_prompt_contains_facts_but_never_source_text(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    graph = build_graph(project)

    prompts: list[str] = []

    def fake_model(prompt: str) -> str:
        prompts.append(prompt)
        return "推断：helper 是无状态纯函数，调用面只有 Process.run。"

    expl = explain_node(graph, "symbol:pkg/b.py:helper", model=fake_model)
    assert expl["inference"]["status"] == "ok"
    assert expl["inference"]["sourceIncluded"] is False
    assert len(prompts) == 1

    prompt = prompts[0]
    # 事实摘要进提示词；源码文本不出网。
    assert "pkg/a.py:5" in prompt
    assert "helper" in prompt
    assert "return helper()" not in prompt
    assert "return 1" not in prompt
    assert "class Process" not in prompt


def test_budget_truncation_is_visible_for_facts_and_issues(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    calls = "\n".join(f"    h{index:02d}()" for index in range(1, 21))
    helpers = "\n".join(f"def h{index:02d}():\n    return {index}\n" for index in range(1, 21))
    _write(project, "big.py", f"{helpers}\n\ndef caller():\n{calls}\n")
    graph = build_graph(project)

    expl = explain_node(graph, "symbol:big.py:caller", budget={"maxFacts": 5})
    assert expl["budget"]["factsTruncated"] is True
    # 定义 + contained_by + 20 条调用 = 22 条事实。
    assert expl["budget"]["factsTotal"] == 22
    assert expl["budget"]["factsIncluded"] == 5
    assert expl["budget"]["factsOmitted"] == 17
    # 定义事实永远保留，截断可见。
    assert expl["facts"][0]["kind"] == "definition"

    issues = collect_issues(graph, budget={"maxIssues": 2})
    assert issues["truncated"] is True
    assert issues["omitted"] == issues["total"] - 2


def test_staleness_and_regeneration_realign_anchors(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")
    session = CodeGraphSession(project)
    session.build()
    expl = explain_node(session.graph, "symbol:pkg/b.py:helper")

    fresh = check_fresh(expl, session)
    assert fresh["fresh"] is True
    assert fresh["changedFiles"] == []
    assert fresh["graphRebuilt"] is False

    # 在 b.py 顶部加两行：helper 的定义行 3 → 5；a.py 的调用点不动。
    original = (project / "pkg" / "b.py").read_text(encoding="utf-8")
    _write(project, "pkg/b.py", '"""b 模块文档。"""\n\n' + original)

    stale = check_fresh(expl, session)
    assert stale["fresh"] is False
    assert stale["changedFiles"] == ["pkg/b.py"]
    assert stale["nodeMoved"] is True
    assert stale["graphRebuilt"] is True

    regenerated = explain_node(session.graph, "symbol:pkg/b.py:helper")
    assert regenerated["node"]["line"] == 5
    definition = next(fact for fact in regenerated["facts"] if fact["kind"] == "definition")
    assert definition["anchors"][0]["line"] == 5
    called_by = next(fact for fact in regenerated["facts"] if fact["kind"] == "called_by")
    assert (called_by["anchors"][0]["path"], called_by["anchors"][0]["line"]) == ("pkg/a.py", 5)
    assert regenerated["freshness"]["files"]["pkg/b.py"] != expl["freshness"]["files"]["pkg/b.py"]

    assert check_fresh(regenerated, session)["fresh"] is True


def test_explain_flow_never_opens_sockets_or_executes_code(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    marker = tmp_path / "executed.txt"
    _fixture(project, marker)

    def _no_socket(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("解释路径不得建立任何网络连接")

    monkeypatch.setattr(socket, "socket", _no_socket)
    session = CodeGraphSession(project)
    graph = session.build()
    collect_issues(graph)
    expl = explain_node(graph, "symbol:pkg/b.py:helper")
    check_fresh(expl, session)
    assert not marker.exists()


def test_cli_explains_nodes_and_lists_issues(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _fixture(project, tmp_path / "executed.txt")

    def run_cli(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(project), *argv],
            capture_output=True, text=True, encoding="utf-8",
            env={"PYTHONIOENCODING": "cp1252", "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")},
        )

    issues = run_cli("--issues")
    assert issues.returncode == 0
    payload = json.loads(issues.stdout)
    assert payload["ok"] is True
    assert {item["code"] for item in payload["issues"]} >= {"import_cycle", "module_name_collision"}

    explained = run_cli("--explain", "symbol:pkg/b.py:helper")
    assert explained.returncode == 0
    data = json.loads(explained.stdout)
    assert data["schema"] == "mokoa.code-explain/v1"
    assert data["node"]["id"] == "symbol:pkg/b.py:helper"

    missing = run_cli("--explain", "symbol:nowhere")
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["ok"] is False
