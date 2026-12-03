"""已保存长期记忆分页浏览 API 的正确性回归（TASK-014 / Issue #13）.

Module: testing | Requirement: (7) 量化评测

API 部分验收口径：
  - 用户隔离：列表 user_id 强制注入；详情跨用户一律 404（不泄露存在性）
  - 稳定排序/分页：跨页无重复漏项（本地后端以插入序等价创建序精确保证）
  - 类型/来源/场景筛选；默认只看最新（is_latest），include_superseded 展示版本链
  - items 无 embedding；content 为入库时已脱敏文本
  - 删除后刷新立即一致；匹配总数超浏览上限报 400（不静默漏数）

默认使用 InMemory。Windows 已安装 Milvus Lite 时，设置
OS_AGENT_TEST_MILVUS_BROWSE=1，以独立的临时文件库复验同一套 API 契约。
"""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

from api.server import app, orchestrator
from src.knowledge.memory_service.in_memory_client import InMemoryMilvusClient
from src.knowledge.memory_service.milvus_client import MilvusClient

client = TestClient(app)


@pytest.fixture(autouse=True)
def memory_backend(tmp_path, monkeypatch):
    if os.environ.get("OS_AGENT_TEST_MILVUS_BROWSE") == "1":
        backend = MilvusClient(uri=str(tmp_path / "memory_browse.db"), vector_dim=48)
    else:
        backend = InMemoryMilvusClient()
    monkeypatch.setattr(orchestrator, "_milvus", backend)
    try:
        yield
    finally:
        if isinstance(backend, MilvusClient) and backend.client is not None:
            backend.client.close()


def _insert(
    memory_id: str,
    *,
    user_id: str,
    memory_type: str = "tool_call",
    source: str = "manual",
    scene_id: str | None = None,
    is_latest: bool = True,
    version: int = 1,
    content: str = "记忆正文",
) -> None:
    orchestrator._milvus.insert(
        memory_id=memory_id,
        content=content,
        embedding=[0.0] * 48,
        metadata={
            "user_id": user_id,
            "memory_type": memory_type,
            "source": source,
            "scene_id": scene_id,
            "is_latest": is_latest,
            "version": version,
        },
    )


def _fetch_all_pages(user_id: str, *, limit: int = 10, **params) -> tuple[list[dict], int]:
    items: list[dict] = []
    offset = 0
    total = None
    while True:
        response = client.get(
            f"/memories/{user_id}",
            params={"offset": offset, "limit": limit, **params},
        )
        assert response.status_code == 200
        body = response.json()
        total = body["total"]
        items.extend(body["items"])
        offset += body["returned"]
        if body["returned"] == 0 or offset >= total:
            break
    return items, total


def test_browse_pages_cover_all_without_duplicates() -> None:
    """跨页无重复漏项：页序遍历并集 == 全集；顺序为创建时间倒序。"""
    ids = [f"page-{i:02d}" for i in range(25)]
    for memory_id in ids:
        _insert(memory_id, user_id="page_user", content=f"正文 {memory_id}")

    items, total = _fetch_all_pages("page_user", limit=10)

    assert total == 25
    got_ids = [item["memory_id"] for item in items]
    assert len(got_ids) == len(set(got_ids)), "跨页不得出现重复条目"
    assert set(got_ids) == set(ids), "跨页不得漏项"
    assert got_ids == list(reversed(ids)), "排序应为创建时间倒序（新→旧）"


def test_browse_filters_by_type_source_scene() -> None:
    """类型（含 knowledge 聚合）/来源/场景筛选正确，非法值报 400。"""
    _insert("f-pref", user_id="filter_user", memory_type="preference", source="chat")
    _insert("f-tool-1", user_id="filter_user", memory_type="tool_call", source="manual")
    _insert("f-tool-2", user_id="filter_user", memory_type="tool_call", source="chat")
    _insert("f-doc", user_id="filter_user", memory_type="document_chunk",
            source="manual", scene_id="office")

    knowledge = client.get("/memories/filter_user", params={"memory_type": "knowledge"})
    assert knowledge.status_code == 200
    assert {item["memory_id"] for item in knowledge.json()["items"]} == {"f-tool-1", "f-tool-2", "f-doc"}

    tool = client.get("/memories/filter_user", params={"memory_type": "tool_call"})
    assert tool.json()["total"] == 2
    pref = client.get("/memories/filter_user", params={"memory_type": "preference"})
    assert pref.json()["total"] == 1

    chat = client.get("/memories/filter_user", params={"source": "chat"})
    assert chat.json()["total"] == 2
    pdf = client.get("/memories/filter_user", params={"source": "pdf"})
    assert pdf.status_code == 200 and pdf.json()["total"] == 0

    office = client.get("/memories/filter_user", params={"scene_id": "office"})
    assert office.json()["total"] == 1
    lab = client.get("/memories/filter_user", params={"scene_id": "lab"})
    assert lab.json()["total"] == 0

    bad_type = client.get("/memories/filter_user", params={"memory_type": "nope"})
    assert bad_type.status_code == 400
    bad_source = client.get("/memories/filter_user", params={"source": "nope"})
    assert bad_source.status_code == 400


def test_browse_default_latest_only_and_include_superseded() -> None:
    """默认只看最新（is_latest=true）；include_superseded 展示版本链。"""
    _insert("ver-v1", user_id="ver_user", memory_type="document_chunk",
            is_latest=False, version=1, content="旧版事实")
    _insert("ver-v2", user_id="ver_user", memory_type="document_chunk",
            is_latest=True, version=2, content="新版事实")

    default_page = client.get("/memories/ver_user")
    assert default_page.json()["total"] == 1
    assert default_page.json()["items"][0]["memory_id"] == "ver-v2"
    assert default_page.json()["items"][0]["version"] == 2

    all_versions = client.get("/memories/ver_user", params={"include_superseded": "true"})
    assert all_versions.json()["total"] == 2
    assert {item["memory_id"] for item in all_versions.json()["items"]} == {"ver-v1", "ver-v2"}


def test_browse_items_have_no_embedding() -> None:
    """items 不得携带 embedding；content 为入库脱敏文本。"""
    _insert("emb-1", user_id="emb_user", content="这是入库时的脱敏正文")
    response = client.get("/memories/emb_user")
    item = response.json()["items"][0]
    assert "embedding" not in item
    assert item["content"] == "这是入库时的脱敏正文"


def test_browse_after_delete_refreshes() -> None:
    """软删（遗忘路径同款删除）后，列表与总数立即一致。"""
    for memory_id in ("del-1", "del-2", "del-3"):
        _insert(memory_id, user_id="del_user")
    orchestrator._milvus.delete("del-2", soft=True)

    response = client.get("/memories/del_user")
    body = response.json()
    assert body["total"] == 2
    assert {item["memory_id"] for item in body["items"]} == {"del-1", "del-3"}


def test_browse_cross_user_isolation_and_detail_404() -> None:
    """列表按用户隔离；详情跨用户/不存在一律 404。"""
    _insert("iso-a", user_id="user_a", content="user_a 的记忆")
    _insert("iso-b", user_id="user_b", content="user_b 的记忆")

    only_a = client.get("/memories/user_a")
    assert only_a.json()["total"] == 1
    assert only_a.json()["items"][0]["memory_id"] == "iso-a"

    own = client.get("/memories/user_a/iso-a")
    assert own.status_code == 200
    assert own.json()["memory"]["content"] == "user_a 的记忆"

    leaked = client.get("/memories/user_b/iso-a")
    assert leaked.status_code == 404
    missing = client.get("/memories/user_a/does-not-exist")
    assert missing.status_code == 404


def test_browse_forget_uses_exact_owned_id_without_text_fallback() -> None:
    _insert("sample-1", user_id="exact_owner", content="sample 会议纪要")
    _insert("sample-2", user_id="exact_owner", content="sample 项目计划")
    _insert("sample-3", user_id="exact_other", content="sample 另一用户记录")

    for unavailable_id in ("sample-3", "sample-unknown", "sample-1 或 sample-2"):
        rejected = client.post("/forget", json={
            "user_id": "exact_owner", "instruction": f"忘掉记忆 {unavailable_id}",
        })
        assert rejected.status_code == 200
        assert rejected.json()["deleted_ids"] == []

    response = client.post("/forget", json={
        "user_id": "exact_owner", "instruction": "忘掉记忆 sample-1",
    })
    assert response.status_code == 200
    assert response.json()["deleted_ids"] == ["sample-1"]
    assert client.get("/memories/exact_owner/sample-1").status_code == 404
    assert client.get("/memories/exact_owner/sample-2").status_code == 200
    assert client.get("/memories/exact_other/sample-3").status_code == 200


def test_browse_forget_superseded_preference_preserves_current_index(tmp_path, monkeypatch) -> None:
    from src.preference.version_index import PreferenceVersionIndex

    index = PreferenceVersionIndex(tmp_path)
    monkeypatch.setattr(orchestrator.preference, "index", index)
    user_id = "exact_preference"
    key = "habit.format"
    for version, value in enumerate(("表格", "列表"), start=1):
        memory_id = f"sample-preference-{version}"
        index.apply_value(user_id, key, value, scope="global", persist=True)
        orchestrator._milvus.insert(memory_id, value, [0.1] * 48, {
            "user_id": user_id, "memory_type": "preference", "source": "manual",
            "preference_key": key, "scope": "global",
            "is_latest": version == 2, "version": version,
        })

    result = client.post("/forget", json={"user_id": user_id, "instruction": "忘掉记忆 sample-preference-1"})
    assert result.status_code == 200
    assert result.json()["deleted_ids"] == ["sample-preference-1"]
    assert client.get(f"/memories/{user_id}/sample-preference-1").status_code == 404
    assert client.get(f"/memories/{user_id}/sample-preference-2").status_code == 200
    persisted = PreferenceVersionIndex(tmp_path).get_record(user_id, key, scope="global")
    assert persisted is not None
    assert persisted.value == "列表"
    assert [item.version for item in persisted.versions] == [2]


def test_hybrid_recall_after_forget_reads_current_backend_records() -> None:
    user_id = "recall_after_forget"
    _insert("recall-remove", user_id=user_id, content="莫兰迪蓝围巾展品配送说明")
    _insert("recall-keep", user_id=user_id, content="莫兰迪蓝围巾展品包装说明")
    query = {"user_id": user_id, "query": "莫兰迪蓝围巾展品", "retrieval_mode": "hybrid", "top_k": 10}

    before = client.post("/recall", json=query)
    assert before.status_code == 200
    assert "recall-remove" in {item["id"] for item in before.json()["items"]}

    response = client.post("/forget", json={"user_id": user_id, "instruction": "忘掉记忆 recall-remove"})
    assert response.status_code == 200
    assert response.json()["deleted_ids"] == ["recall-remove"]
    after = client.post("/recall", json=query)
    assert after.status_code == 200
    assert {item["id"] for item in after.json()["items"]} == {"recall-keep"}


def test_browse_offset_beyond_total_returns_empty_page() -> None:
    """offset 超出总数：空页 + total 保留（UI 据此判断翻到底）。"""
    _insert("edge-1", user_id="edge_user")
    response = client.get("/memories/edge_user", params={"offset": 5, "limit": 10})
    body = response.json()
    assert body["total"] == 1
    assert body["returned"] == 0
    assert body["items"] == []


def test_browse_limit_offset_out_of_range_rejected() -> None:
    """limit<1 / offset<0 由 Query 校验拒绝（422）。"""
    assert client.get("/memories/any_user", params={"limit": 0}).status_code == 422
    assert client.get("/memories/any_user", params={"limit": 101}).status_code == 422
    assert client.get("/memories/any_user", params={"offset": -1}).status_code == 422


def test_browse_total_cap_returns_400(monkeypatch) -> None:
    """匹配总数超浏览上限：orchestrator 统一口径显式 400（不静默漏数）。"""
    orchestrator._milvus = InMemoryMilvusClient()

    def _capped_list_page(filters, *, offset=0, limit=20, output_fields=None):
        return {"total": 20_000, "offset": offset, "limit": limit,
                "returned": 0, "items": [], "order": "created_desc"}

    monkeypatch.setattr(orchestrator._milvus, "list_page", _capped_list_page)
    response = client.get("/memories/cap_user")
    assert response.status_code == 400
    assert "浏览上限" in response.json()["detail"]


def test_browse_invalid_params_rejected_at_orchestrator() -> None:
    """非法分页参数在适配器层即拒绝（ValueError）。"""
    with pytest.raises(ValueError):
        orchestrator._milvus.list_page({"user_id": "x"}, offset=-1, limit=10)
    with pytest.raises(ValueError):
        orchestrator._milvus.list_page({"user_id": "x"}, offset=0, limit=0)
