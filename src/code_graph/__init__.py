"""Read-only static Python dependency and symbol graph.

This module parses source bytes with :mod:`ast`; it never imports, executes or
writes target project code. The parser core (TASK-032) plus sourced
explanations (TASK-033); not yet a TASK-024 host plugin.
"""

from .explain import check_fresh, collect_issues, explain_node
from .graph import (
    CodeGraph,
    CodeGraphSession,
    Diagnostic,
    Edge,
    GraphRefresh,
    Node,
    build_graph,
)

__all__ = [
    "CodeGraph",
    "CodeGraphSession",
    "Diagnostic",
    "Edge",
    "GraphRefresh",
    "Node",
    "build_graph",
    "check_fresh",
    "collect_issues",
    "explain_node",
]