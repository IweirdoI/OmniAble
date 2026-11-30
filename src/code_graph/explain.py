"""Read-only explanations over the static code graph (TASK-033).

在 TASK-032 解析器之上生成含来源的局部解释：

- 解析事实：每条带 ``path/line/end_line`` 锚点，可点回正确代码行；
- 模型推断：可选注入的本地模型客户端，默认不可用；提示词只包含事实摘要，
  **不含源码文本**——断网时静态说明照常可用，源码不出网；
- 显式未知：动态调用、越界相对导入、仓库外依赖不冒充已解析；
- 跨文件问题：循环导入、模块名冲突等锚到真实 import/定义行；
- 过期判定：记录涉及文件的 SHA-256 与节点行号，源文件变化后旧解释判过期，
  重新生成即对齐新图；
- 预算截断：事实与问题数量超预算时可见截断（含省略计数）。

本模块与 :mod:`src.code_graph.graph` 一样只读：不 import、不执行、不写目标
项目，不建立任何网络连接。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .graph import CodeGraph, CodeGraphSession, GraphRefresh, Node

EXPLAIN_SCHEMA = "mokoa.code-explain/v1"

DEFAULT_BUDGET = {"maxFacts": 12, "maxIssues": 20}

# 事实展示顺序：定义最前，其后按关系类别稳定排序。
_FACT_ORDER = {"definition": 0, "contained_by": 1, "imports_out": 2, "calls_out": 3, "called_by": 4, "imported_by": 5}


@dataclass(frozen=True)
class ExplainBudget:
    max_facts: int = 12
    max_issues: int = 20


def _budget(budget: dict[str, int] | None) -> ExplainBudget:
    merged = dict(DEFAULT_BUDGET)
    if budget:
        for key, value in budget.items():
            if key in merged:
                merged[key] = max(1, int(value))
    return ExplainBudget(merged["maxFacts"], merged["maxIssues"])


def _anchor(path: str | None, line: int | None, *, end_line: int | None = None, label: str = "") -> dict[str, Any]:
    return {"path": path, "line": line, **({"endLine": end_line} if end_line else {}), "label": label}


def _node_path(graph: CodeGraph, node_id: str) -> str | None:
    node = graph.node(node_id)
    return node.path if node else None


def _module_import_edges(graph: CodeGraph) -> list[tuple[str, str, Any]]:
    """模块 → 模块的导入边（跨文件问题的主体）。"""

    result = []
    kinds = {node.id: node.kind for node in graph.nodes}
    for edge in graph.edges:
        if edge.kind != "imports":
            continue
        if kinds.get(edge.source) == "module" and kinds.get(edge.target) == "module":
            result.append((edge.source, edge.target, edge))
    return result


def _import_cycles(graph: CodeGraph) -> list[set[str]]:
    """迭代式 Tarjan，找出模块导入子图里所有规模 ≥ 2 的强连通分量。"""

    adjacency: dict[str, list[str]] = {}
    for source, target, _edge in _module_import_edges(graph):
        adjacency.setdefault(source, []).append(target)

    index_counter = 0
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[set[str]] = []

    for root in sorted(adjacency):
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            node, pointer = work.pop()
            if pointer == 0:
                index[node] = index_counter
                low[node] = index_counter
                index_counter += 1
                stack.append(node)
                on_stack.add(node)
            neighbors = sorted(set(adjacency.get(node, ())))
            advanced = False
            while pointer < len(neighbors):
                nxt = neighbors[pointer]
                pointer += 1
                if nxt not in index:
                    work.append((node, pointer))
                    work.append((nxt, 0))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            if low[node] == index[node]:
                component: set[str] = set()
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.add(member)
                    if member == node:
                        break
                if len(component) >= 2:
                    components.append(component)
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return components


def collect_issues(graph: CodeGraph, *, budget: dict[str, int] | None = None) -> dict[str, Any]:
    """汇总图里的跨文件问题，每条锚到真实代码行。"""
    return _collect_issues(graph, limit=_budget(budget).max_issues)


def _collect_issues(graph: CodeGraph, *, limit: int, paths: set[str] | None = None) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []

    for component in sorted(_import_cycles(graph), key=lambda item: sorted(item)):
        members = sorted(component)
        anchors = []
        for source, target, edge in _module_import_edges(graph):
            if source in component and target in component:
                anchors.append(_anchor(_node_path(graph, source), edge.line, label=edge.label))
        anchors.sort(key=lambda item: (item["path"] or "", item["line"] or 0))
        issues.append({
            "code": "import_cycle",
            "title": "循环导入",
            "detail": "模块 {" + ", ".join(members) + "} 互相导入；解析顺序不稳定，边界改动会互相牵连。",
            "modules": members,
            "anchors": anchors,
        })

    by_name: dict[str, list[Node]] = {}
    for node in graph.nodes:
        if node.kind == "module":
            by_name.setdefault(node.name, []).append(node)
    for name, nodes in sorted(by_name.items()):
        if len(nodes) < 2:
            continue
        ordered = sorted(nodes, key=lambda item: item.path or "")
        issues.append({
            "code": "module_name_collision",
            "title": "模块名冲突",
            "detail": f"模块名 {name} 同时映射到 {', '.join(item.path or '' for item in ordered)}；按名字解析会命中其一。",
            "modules": [item.id for item in ordered],
            "anchors": [_anchor(item.path, 1, label=name) for item in ordered],
        })

    for diag in graph.diagnostics:
        if diag.code == "dynamic_call":
            issues.append({
                "code": "dynamic_call",
                "title": "动态调用无法静态解析",
                "detail": diag.message,
                "anchors": [_anchor(diag.path, diag.line, label=diag.symbol or "")],
            })
        elif diag.code == "syntax_error":
            issues.append({
                "code": "syntax_error",
                "title": "语法错误",
                "detail": diag.message,
                "anchors": [_anchor(diag.path, diag.line)],
            })
        elif diag.code == "invalid_relative_import":
            issues.append({
                "code": "invalid_relative_import",
                "title": "相对导入越界",
                "detail": diag.message,
                "anchors": [_anchor(diag.path, diag.line)],
            })

    if paths is not None:
        issues = [
            item for item in issues
            if any(anchor["path"] in paths for anchor in item["anchors"])
        ]
    issues.sort(key=lambda item: (
        item["code"],
        item["anchors"][0]["path"] or "" if item["anchors"] else "",
        item["anchors"][0]["line"] or 0 if item["anchors"] else 0,
    ))
    included = issues[:limit]
    return {
        "issues": included,
        "total": len(issues),
        "omitted": len(issues) - len(included),
        "truncated": len(issues) > len(included),
    }


def _related_edges(graph: CodeGraph, node_id: str) -> tuple[list[Any], list[Any]]:
    outgoing = [edge for edge in graph.edges if edge.source == node_id]
    incoming = [edge for edge in graph.edges if edge.target == node_id]
    return outgoing, incoming


def _unknowns_for(graph: CodeGraph, node: Node) -> list[dict[str, Any]]:
    unknowns: list[dict[str, Any]] = []
    in_range = (
        (lambda line: True) if node.kind == "module"
        else (lambda line: node.line is not None and node.line <= (line or 0) <= (node.end_line or node.line or 0))
    )
    for diag in graph.diagnostics:
        if diag.path != node.path:
            continue
        if diag.code == "dynamic_call" and in_range(diag.line):
            unknowns.append({
                "kind": "dynamic_call",
                "detail": diag.message,
                "anchors": [_anchor(diag.path, diag.line, label=diag.symbol or "")],
            })
        elif diag.code == "invalid_relative_import":
            unknowns.append({
                "kind": "invalid_relative_import",
                "detail": diag.message,
                "anchors": [_anchor(diag.path, diag.line)],
            })
    outgoing, _incoming = _related_edges(graph, node.id)
    for edge in outgoing:
        if edge.kind == "imports":
            target = graph.node(edge.target)
            if target is not None and target.kind == "external":
                unknowns.append({
                    "kind": "external_target",
                    "detail": f"依赖仓库外模块 {edge.label}；不在本仓解析范围内。",
                    "anchors": [_anchor(node.path, edge.line, label=edge.label)],
                })
    unknowns.sort(key=lambda item: (item["kind"], item["anchors"][0]["line"] or 0))
    return unknowns


def explain_node(
    graph: CodeGraph,
    node_id: str,
    *,
    model: Callable[[str], str] | None = None,
    budget: dict[str, int] | None = None,
) -> dict[str, Any]:
    """为一个函数/类/模块生成含来源的局部解释。

    ``model`` 是可注入的本地模型客户端（接收事实摘要、返回文本）。
    不传模型时推断标记为不可用——静态说明照常可用，且全程不外发源码。
    """

    node = graph.node(node_id)
    if node is None:
        raise ValueError(f"图中没有节点 {node_id}；请基于最新图重新选择。")
    limits = _budget(budget)

    involved: set[str] = set()
    if node.path:
        involved.add(node.path)
    outgoing, incoming = _related_edges(graph, node_id)
    for edge in (*outgoing, *incoming):
        other = graph.node(edge.target if edge.source == node_id else edge.source)
        if other is not None and other.path:
            involved.add(other.path)

    facts: list[dict[str, Any]] = []
    facts.append({
        "kind": "definition",
        "summary": f"定义 {node.kind} {node.name}（{node.path}:{node.line}）",
        "anchors": [_anchor(node.path, node.line, end_line=node.end_line, label=node.name)],
        "related": None,
    })
    for edge in incoming:
        if edge.kind == "contains":
            parent = graph.node(edge.source)
            facts.append({
                "kind": "contained_by",
                "summary": f"属于模块 {parent.name}（{parent.path}）",
                "anchors": [_anchor(parent.path, 1, label=parent.name)],
                "related": parent.id,
            })
            if parent.path:
                involved.add(parent.path)
        elif edge.kind == "calls":
            caller = graph.node(edge.source)
            facts.append({
                "kind": "called_by",
                "summary": f"被 {caller.name}（{caller.path}:{edge.line}）调用",
                "anchors": [_anchor(caller.path, edge.line, label=edge.label)],
                "related": caller.id,
            })
            if caller.path:
                involved.add(caller.path)
        elif edge.kind == "imports":
            importer = graph.node(edge.source)
            facts.append({
                "kind": "imported_by",
                "summary": f"被 {importer.name}（{importer.path}:{edge.line}）导入",
                "anchors": [_anchor(importer.path, edge.line, label=edge.label)],
                "related": importer.id,
            })
            if importer.path:
                involved.add(importer.path)
    for edge in outgoing:
        if edge.kind == "calls":
            target = graph.node(edge.target)
            target_text = f"{target.name}（{target.path}:{target.line}）" if target and target.kind != "external" else edge.target
            facts.append({
                "kind": "calls_out",
                "summary": f"调用 {edge.label} → {target_text}",
                "anchors": [_anchor(node.path, edge.line, label=edge.label)],
                "related": edge.target,
            })
        elif edge.kind == "imports":
            target = graph.node(edge.target)
            target_text = f"{target.name}（{target.path}）" if target and target.kind != "external" else f"外部模块 {edge.label}"
            facts.append({
                "kind": "imports_out",
                "summary": f"导入 {edge.label} → {target_text}",
                "anchors": [_anchor(node.path, edge.line, label=edge.label)],
                "related": edge.target,
            })

    facts.sort(key=lambda item: (_FACT_ORDER.get(item["kind"], 9), item["anchors"][0]["line"] or 0, item["summary"]))
    facts_included = facts[: limits.max_facts]

    issue_report = _collect_issues(graph, limit=limits.max_issues, paths=involved)
    issues_included = issue_report["issues"]
    involved.update(
        anchor["path"]
        for issue in issues_included
        for anchor in issue["anchors"]
        if anchor["path"]
    )

    unknowns = _unknowns_for(graph, node)

    if model is None:
        inference: dict[str, Any] = {
            "status": "unavailable",
            "message": "未接入本地模型；以下为无模型静态说明。断网可用，源码不出网。",
            "sourceIncluded": False,
        }
    else:
        prompt_lines = [
            f"节点: {node.kind} {node.name} ({node.path}:{node.line})",
            "事实（只含名称、关系与位置，不含源码文本）:",
            *[f"- {item['summary']}" for item in facts_included],
            *[f"- 未知类别: {kind}" for kind in sorted({item["kind"] for item in unknowns})],
        ]
        prompt = "\n".join(prompt_lines)
        try:
            summary = model(prompt)
            inference = {
                "status": "ok",
                "summary": str(summary),
                "promptFactCount": len(facts_included),
                "sourceIncluded": False,
            }
        except Exception as exc:  # noqa: BLE001 —— 模型失败降级为明确状态，不冒充结论
            inference = {"status": "model_error", "message": f"模型调用失败: {exc}", "sourceIncluded": False}

    return {
        "schema": EXPLAIN_SCHEMA,
        "node": {"id": node.id, "kind": node.kind, "name": node.name, "path": node.path, "line": node.line, "endLine": node.end_line},
        "facts": facts_included,
        "unknowns": unknowns,
        "inference": inference,
        "issues": issues_included,
        "freshness": {"files": {path: graph.files[path] for path in sorted(involved) if path in graph.files}},
        "budget": {
            "maxFacts": limits.max_facts,
            "factsTotal": len(facts),
            "factsIncluded": len(facts_included),
            "factsOmitted": len(facts) - len(facts_included),
            "factsTruncated": len(facts) > len(facts_included),
            "maxIssues": limits.max_issues,
            "issuesTotal": issue_report["total"],
            "issuesIncluded": len(issues_included),
            "issuesOmitted": issue_report["omitted"],
            "issuesTruncated": issue_report["truncated"],
        },
    }


def check_fresh(explanation: dict[str, Any], session: CodeGraphSession) -> dict[str, Any]:
    """对照当前源码检查旧解释是否过期；变化时刷新会话并重建图。"""

    refresh: GraphRefresh = session.refresh()
    watched = explanation.get("freshness", {}).get("files", {})
    node_id = explanation.get("node", {}).get("id")
    old_line = explanation.get("node", {}).get("line")
    graph = refresh.graph
    node = graph.node(node_id)
    node_missing = node is None
    node_moved = None if node_missing else node.line != old_line
    budget = explanation.get("budget", {})
    latest = (explain_node(graph, node_id, budget={
        key: budget[key] for key in DEFAULT_BUDGET if key in budget
    }) if node is not None else None)
    latest_watched = latest["freshness"]["files"] if latest is not None else {}
    changed = sorted(
        {path for path, digest in watched.items() if graph.files.get(path) != digest}
        | (latest_watched.keys() - watched.keys())
    )
    evidence_changed = latest is None or any(
        latest[key] != explanation.get(key) for key in ("facts", "issues", "unknowns", "budget")
    )
    return {
        "fresh": not changed and not node_missing and not node_moved and not evidence_changed,
        "changedFiles": changed,
        "nodeMissing": node_missing,
        "nodeMoved": node_moved,
        "graphRebuilt": bool(refresh.changed_files),
    }
