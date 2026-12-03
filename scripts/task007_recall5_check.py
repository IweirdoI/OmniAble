#!/usr/bin/env python3
"""TASK-007 复审：候选上限（LEXICAL_HIT_LIMIT）调参后的 Recall@5 同口径复测。

同一固定金标与规模语料、同一 BGE-M3 编码、同一完整 recall 链路，仅切换
词面补召上限（40=当前默认 vs 10000=不限/原行为），比较 Recall@5 与 Hit@1，
验证"命中上限不降召回"。口径与 benchmarks.run_benchmarks._retrieval_recall
一致（top5 含金标内容即命中；首条相等即 Hit@1）。

运行：.venv/Scripts/python.exe scripts/task007_recall5_check.py --scale 1000
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=str, default="benchmarks/results")
    args = parser.parse_args()

    from src.core.factory import create_orchestrator
    from src.common.models import RetrievalQuery
    from src.knowledge.memory_service.create_memory import create_memory
    from src.knowledge.memory_service.embedding_client import EmbeddingClient
    from src.knowledge.memory_service.memory_schema import (
        CreateMemoryRequest, MemoryEntry, MemorySource, MemoryTypeTag, TaskType,
    )
    from benchmarks.run_benchmarks import _retrieval_corpus
    from scripts.windows_perf_acceptance import _FixedVectorEmbedding, _git_commit
    import src.core.recall_ranker as ranker

    print(f"[1/3] 构建 orchestrator（backend={os.getenv('OS_AGENT_MEMORY_BACKEND','auto')}）...",
          flush=True)
    orchestrator = create_orchestrator()
    embedding = EmbeddingClient()
    client = orchestrator._milvus

    documents, relevant = _retrieval_corpus()
    # 复审：金标与千条背景语料必须落在**同一用户**下，才能覆盖候选竞争。
    # 分开用户时规模语料被 user_id 过滤掉，等于没测候选截断的影响。
    user_id = f"recall5_same_user_{os.getpid()}"
    rng = random.Random(args.seed)
    fillers = ["项目操作案例", "终端命令输出", "文档片段摘要", "工具调用结果",
               "系统配置快照", "办公助手上下文", "服务日志片段", "用户操作行为"]
    docs = [f"规模语料第 {i} 号：" + "；".join(rng.choice(fillers)
                                                for _ in range(rng.randint(8, 20)))
            for i in range(args.scale)]

    print(f"[2/3] 批量编码并播种（同一用户）：金标 {len(documents)} + 规模 {args.scale} ...",
          flush=True)
    gold_vectors = embedding._provider.embed(documents)
    scale_vectors = embedding._provider.embed(docs)
    for doc, vec in zip(documents, gold_vectors, strict=True):
        create_memory(CreateMemoryRequest(entry=MemoryEntry(
            content=doc, memory_type=MemoryTypeTag.TOOL_CALL, task_type=TaskType.CODING,
            source=MemorySource.MANUAL, user_id=user_id, confidence=0.9,
        )), milvus=client, embedding=_FixedVectorEmbedding([vec]))
    scale_embedding = _FixedVectorEmbedding(scale_vectors)
    for doc in docs:
        create_memory(CreateMemoryRequest(entry=MemoryEntry(
            content=doc, memory_type=MemoryTypeTag.DOCUMENT_CHUNK, task_type=TaskType.CODING,
            source=MemorySource.MANUAL, user_id=user_id, confidence=0.9,
        )), milvus=client, embedding=scale_embedding)

    def measure(cap: int) -> dict:
        ranker.LEXICAL_HIT_LIMIT = cap
        hits5 = hits1 = 0
        details = []
        for query, relevant_content in relevant:
            result = orchestrator.recall(RetrievalQuery(
                query=query, user_id=user_id, top_k=5))
            contents = [item.content for item in result.items]
            r5 = relevant_content in contents
            r1 = bool(contents) and contents[0] == relevant_content
            hits5 += 1 if r5 else 0
            hits1 += 1 if r1 else 0
            details.append({"query": query, "recall5": r5, "hit1": r1})
        n = len(relevant)
        return {"cap": cap, "recall_at_5": round(hits5 / n, 4),
                "hit_at_1": round(hits1 / n, 4), "sample_size": n,
                "details": details}

    print("[3/3] 同口径测量（cap=40 vs cap=10000）...", flush=True)
    capped = measure(ranker.LEXICAL_HIT_LIMIT if ranker.LEXICAL_HIT_LIMIT else 40)
    unlimited = measure(10_000)
    # 还原默认，避免影响同进程后续（脚本退出即结束）
    ranker.LEXICAL_HIT_LIMIT = capped["cap"]

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "git_commit": _git_commit(),
        "os": platform.platform(),
        "python_version": platform.python_version(),
        "scale": args.scale,
        "seed": args.seed,
        "same_user": True,
        "embedding_backend": "local",
        "capped": capped,
        "unlimited": unlimited,
        "recall_parity": (capped["recall_at_5"] == unlimited["recall_at_5"]
                          and capped["hit_at_1"] == unlimited["hit_at_1"]),
    }
    out_dir = _ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"task007_recall5_check_{ts}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"cap=40   : Recall@5={capped['recall_at_5']}  Hit@1={capped['hit_at_1']}")
    print(f"cap=10000: Recall@5={unlimited['recall_at_5']}  Hit@1={unlimited['hit_at_1']}")
    print("口径一致（不降召回）:", report["recall_parity"])
    print("报告：", path)
    return 0 if report["recall_parity"] else 1


if __name__ == "__main__":
    raise SystemExit(main())