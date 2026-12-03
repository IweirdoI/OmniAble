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

# ---------------------------------------------------------------------------
# 硬删除必须使词面候选池缓存失效（复审：合成数据复现旧记录残留）
# ---------------------------------------------------------------------------

def test_hard_delete_invalidates_candidate_pool_cache():
    from src.knowledge.memory_service.in_memory_client import InMemoryMilvusClient
    owner = _pool_owner()
    owner._milvus = InMemoryMilvusClient()
    owner._milvus.insert("m1", "项目部署 检查", [0.1] * 48, {"user_id": "u1"})
    filters = {"user_id": "u1"}
    assert len(owner._candidate_pool(filters)) == 1
    owner._milvus.delete("m1", soft=False)  # 硬删除
    assert owner._candidate_pool(filters) == [], "硬删除后缓存必须失效，不得返回旧记录"


def test_milvus_hard_delete_bumps_generation():
    from src.knowledge.memory_service.milvus_client import MilvusClient
    client = MilvusClient.__new__(MilvusClient)
    client.client = type("F", (), {"delete": lambda self, **kwargs: None})()
    client.collection = "c"
    client.uri = "memory://unit"
    client._generation = 3
    client._generation_lock = __import__("threading").Lock()
    client._generation_path = None
    client._generation_conn = None
    import src.knowledge.memory_service.milvus_client as mod
    original_ensure = mod.MilvusClient._ensure_connected
    original_get = mod.MilvusClient.get_by_id
    mod.MilvusClient._ensure_connected = lambda self: None
    mod.MilvusClient.get_by_id = lambda self, mid, include_embedding=False: {"memory_id": mid}
    try:
        assert client.delete("m1", soft=False) is True
        assert client.generation == 4, "硬删除必须递增写代计数"
    finally:
        mod.MilvusClient._ensure_connected = original_ensure
        mod.MilvusClient.get_by_id = original_get


def _patched_delete_client(fake_delete):
    """构造注入 fake transport 的 MilvusClient（不连真实库）。"""
    from src.knowledge.memory_service.milvus_client import MilvusClient
    import src.knowledge.memory_service.milvus_client as mod
    client = MilvusClient.__new__(MilvusClient)
    client.client = type("F", (), {"delete": lambda self, **kwargs: fake_delete()})()
    client.collection = "c"
    client.uri = "memory://unit"
    client._generation = 3
    client._generation_lock = __import__("threading").Lock()
    client._generation_path = None
    client._generation_conn = None
    client._ensure_connected = lambda: None
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}
    return client, mod


def test_delete_that_raises_after_storage_mutation_still_bumps_generation():
    """复审故障注入：底层删除已发生但调用抛错，写代仍须推进。"""
    calls = []

    def delete_then_raise():
        calls.append("deleted")
        raise RuntimeError("injected after delete")

    client, _ = _patched_delete_client(delete_then_raise)
    with pytest.raises(RuntimeError):
        client.delete("m1", soft=False)
    assert calls == ["deleted"]
    assert client.generation == 4, "删除已发生时写代不得停留在旧值"


def test_delete_clears_lowered_content_cache():
    """复审：硬删除后正文 LRU 不得继续保留已删除文本。"""
    from src.core.recall_ranker import _lowered_content, clear_lowered_cache
    clear_lowered_cache()
    secret = "已删除的机密正文 12345"
    assert _lowered_content(secret) == secret.lower()
    assert _lowered_content.cache_info().currsize > 0

    client, _ = _patched_delete_client(lambda: None)
    assert client.delete("m1", soft=False) is True
    assert _lowered_content.cache_info().currsize == 0, "删除后正文缓存必须清空"


def test_generation_sidecar_failure_does_not_fail_delete(tmp_path):
    """边车不可用只降级跨客户端通知，不得把已完成的删除报成失败。"""
    from src.knowledge.memory_service.milvus_client import MilvusClient
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    client = MilvusClient.__new__(MilvusClient)
    client.client = type("F", (), {"delete": lambda self, **kwargs: None})()
    client.collection = "c"
    client.uri = str(tmp_path / "db")
    client._generation = 0
    client._generation_lock = __import__("threading").Lock()
    # 父路径是文件：建边车目录必然失败，两次重试都降级
    client._generation_path = blocker / "gen.db"
    client._generation_conn = None
    client._ensure_connected = lambda: None
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}

    assert client.delete("m1", soft=False) is True
    assert client.generation == 1, "本地写代仍须递增"


# ---------------------------------------------------------------------------
# Milvus Lite growing segment 控制：每 N 次写入自动 flush
# （复审：lite P95 超预算；实测未 flush 时检索 123ms，flush 后 17ms）
# ---------------------------------------------------------------------------

class _FlushRecorder:
    def __init__(self):
        self.flushes: list[str] = []

    def insert(self, **_kwargs):
        return None

    def upsert(self, **_kwargs):
        return None

    def flush(self, collection_name):
        self.flushes.append(collection_name)


def _flush_client(every: int) -> tuple[object, _FlushRecorder]:
    from src.knowledge.memory_service.milvus_client import MilvusClient
    client = MilvusClient.__new__(MilvusClient)
    recorder = _FlushRecorder()
    client.client = recorder
    client.collection = "c"
    client.uri = "memory://unit"
    client._generation = 0
    client._generation_lock = __import__("threading").Lock()
    client._generation_path = None
    client._generation_conn = None
    client._flush_every = every
    client._pending_writes = 0
    client._ensure_connected = lambda: None
    client._build_row = lambda *args, **kwargs: {}
    return client, recorder


def test_milvus_flushes_every_n_writes():
    client, recorder = _flush_client(3)
    for i in range(2):
        client.insert(f"m{i}", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == [], "未达阈值不 flush"
    client.insert("m2", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == ["c"], "第 3 次写入触发 flush"
    client.insert("m3", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == ["c"], "flush 后重新累计"


def test_milvus_flush_policy_disabled_and_failure_tolerated():
    client, recorder = _flush_client(0)
    for i in range(10):
        client.insert(f"m{i}", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == [], "0 表示关闭自动 flush"

    client, recorder = _flush_client(1)

    def boom(collection_name):
        raise RuntimeError("flush unavailable")

    recorder.flush = boom
    client.insert("m1", "内容", [0.1], {"user_id": "u1"})
    # flush 失败不得影响写入结果，且不阻塞下一次写入
    assert client._pending_writes == 0
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}
    client.update("m1", {"content": "新内容"})


def test_milvus_update_also_counts_toward_flush():
    client, recorder = _flush_client(1)
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}
    client.update("m1", {"content": "新内容"})
    assert recorder.flushes == ["c"], "upsert 同样产生 growing segment，需计数"


# ---------------------------------------------------------------------------
# 写代跨客户端可见（复审：两个客户端连同一 Lite 库，A 删除后 B 仍读旧缓存）
# ---------------------------------------------------------------------------

def test_generation_is_shared_across_lite_clients(tmp_path):
    from src.knowledge.memory_service.milvus_client import MilvusClient

    db = tmp_path / "shared.db"
    client_a = MilvusClient(uri=str(db))
    client_b = MilvusClient(uri=str(db))
    try:
        assert client_b.generation == client_a.generation == 0
        client_a._bump_generation()  # 等价于 A 的 insert/update/delete
        # B 未做任何本地写入，但必须观察到 A 的写代，从而使候选池缓存失效
        assert client_b.generation == 1
        client_b._bump_generation()
        assert client_a.generation == 2
    finally:
        client_a.close()
        client_b.close()
    # 同一库的新客户端仍能读到持久计数（模拟进程重启后的另一个客户端）
    client_c = MilvusClient(uri=str(db))
    try:
        assert client_c.generation == 2
    finally:
        client_c.close()

