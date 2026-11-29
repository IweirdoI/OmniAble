"""Read-only CLI for the TASK-032 static code graph and TASK-033 explanations."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.code_graph import CodeGraphSession, collect_issues, explain_node


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MOKOA read-only Python code graph")
    parser.add_argument("--root", default=str(ROOT), help="project directory to parse")
    parser.add_argument("--out", default=None, help="optional JSON output path")
    parser.add_argument("--max-files", type=int, default=5000)
    parser.add_argument("--refresh", action="store_true", help="build twice and report changed edges")
    parser.add_argument("--issues", action="store_true", help="list cross-file issues with line anchors")
    parser.add_argument("--explain", default=None, help="explain one node id with sourced facts")
    args = parser.parse_args(argv)

    session = CodeGraphSession(args.root, max_files=args.max_files)
    output = Path(args.out).resolve() if args.out else None
    if output is not None and output.is_relative_to(session.root):
        parser.error("--out must be outside the directory passed to --root")
    graph = session.build()

    if args.explain:
        try:
            payload: dict = explain_node(graph, args.explain)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        payload["freshness"]["nodeId"] = args.explain
    elif args.issues:
        payload = {"ok": True, **collect_issues(graph)}
    else:
        payload = graph.as_dict()

    if args.refresh and not (args.explain or args.issues):
        refresh = session.refresh()
        payload["refresh"] = {
            "changed_files": list(refresh.changed_files),
            "added_edges": [item.as_dict() for item in refresh.added_edges],
            "removed_edges": [item.as_dict() for item in refresh.removed_edges],
        }
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if output is not None:
        output.write_text(rendered + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "out": args.out, "nodes": len(graph.nodes), "edges": len(graph.edges)}, ensure_ascii=False))
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
