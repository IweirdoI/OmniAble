# TASK-007 Windows 桌面应用目标后端性能验收

- 生成时间：2026-12-03T23:20:00 ｜ 提交：3ef75166b02a6ec7ded935a0cd22b9cacebcb71c
- 运行类型：**正式验收**
- 环境：Windows 10.0.19044 / AMD64 / AMD64 Family 25 Model 117 Stepping 2, AuthenticAMD / RAM 31.3GB
- 配置：embedding=local（BAAI/bge-m3，1024 维，fallback=False）｜ memory=milvus
- 模型加载：38.7s ｜ 规模编码：143.91s ｜ 插入：2.87s
- 数据集：金标 14 docs / 10 queries（run_benchmarks._retrieval_corpus（内置 + knowledge_retrieval.jsonl 扩展））；规模语料 1000/1000 条

## 分阶段耗时（warm，P95 与全仓 _percentile 统一）

| 阶段 | P50(ms) | P95(ms) | 均值(ms) |
|---|---|---|---|
| 编码（embedding，直测） | 113.666 | 126.789 | 114.688 |
| 存储检索（向量检索直测） | 9.937 | 11.177 | 9.955 |
| 词面补召拉取（标量 query 直测，金标范围） | 10.916 | 12.365 | 11.016 |
| 词面补召拉取（规模 1000 条） | 129.078 | 141.239 | 131.004 |
| 重排合并与其他（估算=recall−encode−storage） | 0.0 | 0.0 | 0.0 |
| 完整 recall 全链路（金标范围） | 36.723 | 41.601 | 37.518 |
| 完整 recall 全链路（规模 1000 条） | 277.564 | 312.076 | 285.797 |
| 聊天（chat） | status=ran {"http_status": 200, "latency_ms": 6629.0} | | |

- **完整 recall P95（scale_user（1000 条语料）） = 312.076ms（预算 ≤500ms，PASS；max=522.282ms）**，样本 30
- Recall@5 = 0.9 / Hit@1 = 0.9 （目标 ≥0.85，金标 10 条，达标判定：PASS，与 --real 同计分）
- 并发 4 线程 × 5 轮：20 ops，2.17 ops/s，P50=1821.393ms / P95=2251.226ms（max=2456.271ms），失败率 0.0
- 冷启动：模型加载 38.7s；检索链路首次 recall 305.796ms（1 条结果）

> 词面补召拉取（lexical_fetch）为直测；重排合并与其他环节为估算残差（recall_total − encode − lexical_fetch − storage）
> chat 需要可用模型服务，缺测时单列
> memory 后端为进程内接线对照；milvus 模式单独验证持久化
