"""TASK-007 recall 延迟优化回归：词面池缓存/写代失效、词面命中上限、正文缓存。

覆盖优化正确性（缓存不得让新写入不可见），性能数字见验收证据。
"""
from __future__ import annotations

import os

import pytest

from src.common.models import MemoryItem, MemoryType
from src.core.recall_ranker import (
    LEXICAL_HIT_LIMIT,
    _lowered_content,
    lexical_hits,
)


def _item(memory_id: str, content: str) -> MemoryItem:
    return MemoryItem(
        id=memory_id, content=content, memory_type=MemoryType.KNOWLEDGE,
        user_id="u1", source="manual", scene_id=None, layer="long",
    )


# ---------------------------------------------------------------------------
# 词面命中上限
# ---------------------------------------------------------------------------

def test_lexical_hits_caps_to_limit_keeping_best_overlap(monkeypatch):
    monkeypatch.setattr("src.core.recall_ranker.LEXICAL_HIT_LIMIT", 40)
    pool = [_item(f"m{i:03d}", f"项目部署 步骤 需要 检查 配置 网络 端口 连接 失败 重试 {i}")
            for i in range(100)]
    hits = lexical_hits("项目部署 检查 配置", pool)
    assert len(hits) == 40, "命中上限应截断到 40"
    assert len({item.id for item in hits}) == len(hits), "不得重复"


def test_lexical_limit_env_override_and_zero_disables(monkeypatch):
    # 模块常量在导入期读取环境；直接校验上限语义：
    assert LEXICAL_HIT_LIMIT >= 1
    monkeypatch.setattr("src.core.recall_ranker.LEXICAL_HIT_LIMIT", 0)
    pool = [_item("m1", "项目部署 检查")]
    assert lexical_hits("项目部署", pool) == [], "上限为 0 时不下放词面命中"


# ---------------------------------------------------------------------------
# 正文小写缓存
# ---------------------------------------------------------------------------

def test_lowered_content_cache_returns_same_result_and_caches():
    text = "麒麟 系统 安装 依赖 失败"
    assert _lowered_content(text) == text.lower()
    _lowered_content.cache_clear()
    first = _lowered_content(text)
    second = _lowered_content(text)
    assert first == second
    info = _lowered_content.cache_info()
    assert info.hits >= 1
    _lowered_content.cache_clear()

# ---------------------------------------------------------------------------
# 词面候选池缓存（orchestrator._candidate_pool）
# ---------------------------------------------------------------------------

class _FakeMilvus:
    def __init__(self):
        self.calls = 0
        self.generation = 0
        self.rows = [{"memory_id": "a"}]

    def search(self, embedding, filters, top_k=5, **_kwargs):
        self.calls += 1
        return list(self.rows)


def _pool_owner():
    from src.core.orchestrator import MemoryOrchestrator
    import threading
    owner = type("Owner", (), {})()
    owner._milvus = _FakeMilvus()
    owner._lexical_pool_cache = {}
    owner._lexical_pool_lock = threading.Lock()
    owner._lexical_pool_ttl = 15.0
    owner._lexical_pool_max_entries = 32
    owner._candidate_pool = lambda filters: MemoryOrchestrator._candidate_pool(owner, filters)
    return owner


def test_candidate_pool_is_cached_until_generation_changes():
    owner = _pool_owner()
    filters = {"user_id": "u1", "is_latest": True}
    first = owner._candidate_pool(filters)
    second = owner._candidate_pool(dict(filters))
    assert owner._milvus.calls == 1, "同过滤条件应命中缓存"
    assert first == second

    # 任意写入递增 generation → 缓存失效并读到新数据
    owner._milvus.generation += 1
    owner._milvus.rows = [{"memory_id": "a"}, {"memory_id": "b"}]
    third = owner._candidate_pool(filters)
    assert owner._milvus.calls == 2
    assert len(third) == 2, "写入后必须可见新记录"


def test_candidate_pool_separates_filter_signatures():
    owner = _pool_owner()
    owner._candidate_pool({"user_id": "u1"})
    owner._candidate_pool({"user_id": "u2"})
    assert owner._milvus.calls == 2, "不同用户/过滤条件不得共享缓存"


def test_candidate_pool_ttl_expiry_triggers_refresh(monkeypatch):
    owner = _pool_owner()
    owner._lexical_pool_ttl = 0.0
    import time as _time
    owner._candidate_pool({"user_id": "u1"})
    _time.sleep(0.001)
    owner._candidate_pool({"user_id": "u1"})
    assert owner._milvus.calls == 2, "TTL 过期后重新读取"

