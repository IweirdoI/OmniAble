"""Regression tests for lexical candidate bounds and periodic Milvus Lite flushes."""

from src.common.models import MemoryItem, MemoryType
from src.core.recall_ranker import lexical_hits
from src.knowledge.memory_service.milvus_client import MilvusClient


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


def test_zero_lexical_limit_disables_lexical_supplement(monkeypatch):
    monkeypatch.setattr("src.core.recall_ranker.LEXICAL_HIT_LIMIT", 0)
    pool = [_item("m1", "项目部署 检查")]
    assert lexical_hits("项目部署", pool) == [], "上限为 0 时不下放词面命中"


class _FlushRecorder:
    def __init__(self):
        self.flushes: list[str] = []

    def insert(self, **_kwargs):
        return None

    def upsert(self, **_kwargs):
        return None

    def flush(self, collection_name):
        self.flushes.append(collection_name)


def _flush_client(every, monkeypatch):
    monkeypatch.setenv("OS_AGENT_MILVUS_FLUSH_EVERY", str(every))
    monkeypatch.setattr(MilvusClient, "_ensure_collection", lambda client: None)
    recorder = _FlushRecorder()
    client = MilvusClient(uri="fixture.db", collection="c", vector_dim=1, client=recorder)
    return client, recorder


def test_milvus_flushes_every_n_writes(monkeypatch):
    client, recorder = _flush_client(3, monkeypatch)
    for i in range(2):
        client.insert(f"m{i}", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == [], "未达阈值不 flush"
    client.insert("m2", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == ["c"], "第 3 次写入触发 flush"
    client.insert("m3", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == ["c"], "flush 后重新累计"


def test_milvus_flush_policy_disabled_and_failure_tolerated(monkeypatch):
    client, recorder = _flush_client(0, monkeypatch)
    for i in range(10):
        client.insert(f"m{i}", "内容", [0.1], {"user_id": "u1"})
    assert recorder.flushes == [], "0 表示关闭自动 flush"

    client, recorder = _flush_client(1, monkeypatch)

    def boom(collection_name):
        raise RuntimeError("flush unavailable")

    recorder.flush = boom
    client.insert("m1", "内容", [0.1], {"user_id": "u1"})
    # flush 失败不得影响写入结果，且不阻塞下一次写入
    assert client._pending_writes == 0
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}
    client.update("m1", {"content": "新内容"})


def test_milvus_update_also_counts_toward_flush(monkeypatch):
    client, recorder = _flush_client(1, monkeypatch)
    client.get_by_id = lambda mid, include_embedding=False: {"memory_id": mid}
    client.update("m1", {"content": "新内容"})
    assert recorder.flushes == ["c"], "upsert 同样产生 growing segment，需计数"


def test_periodic_flush_defaults_to_local_lite_only(monkeypatch):
    monkeypatch.delenv("OS_AGENT_MILVUS_FLUSH_EVERY", raising=False)
    assert MilvusClient(uri="fixture.db")._flush_every == 64
    assert MilvusClient(uri="http://127.0.0.1:19530")._flush_every == 0
