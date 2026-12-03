# TASK-007 Windows 桌面应用目标后端性能验收

- 生成时间：2026-12-03T18:00:47 ｜ 提交：0bff3d5f8562d3a06c4b24821858a8ec91108b78
- 运行类型：**正式验收**
- 环境：Windows 10.0.19044 / AMD64 / AMD64 Family 25 Model 117 Stepping 2, AuthenticAMD / RAM 31.3GB
- 配置：embedding=local（BAAI/bge-m3，1024 维，fallback=False）｜ memory=milvus
- 模型加载：24.2s ｜ 规模编码：143.79s ｜ 插入：2.8s
- 数据集：金标 14 docs / 10 queries（run_benchmarks._retrieval_corpus（内置 + knowledge_retrieval.jsonl 扩展））；规模语料 1000/1000 条

## 分阶段耗时（warm，P95 与全仓 _percentile 统一）

| 阶段 | P50(ms) | P95(ms) | 均值(ms) |
|---|---|---|---|
| 编码（embedding，直测） | 109.938 | 118.543 | 109.21 |
| 存储检索（向量检索直测） | 10.178 | 11.818 | 10.068 |
| 词面补召拉取（标量 query 直测，金标范围） | 11.017 | 13.67 | 11.442 |
| 词面补召拉取（规模 1000 条） | 137.642 | 161.65 | 139.298 |
| 重排合并与其他（估算=recall−encode−storage） | 0.0 | 0.0 | 0.0 |
| 完整 recall 全链路（金标范围） | 36.765 | 40.228 | 37.737 |
| 完整 recall 全链路（规模 1000 条） | 285.953 | 308.636 | 290.239 |
| 聊天（chat） | status=failed {"http_status": 503} | | |

- **完整 recall P95（scale_user（1000 条语料）） = 308.636ms（预算 ≤500ms，PASS；max=492.095ms）**，样本 30
- Recall@5 = 0.9 / Hit@1 = 0.9 （目标 ≥0.85，金标 10 条，达标判定：PASS，与 --real 同计分）
- 并发 4 线程 × 5 轮：20 ops，2.1 ops/s，P50=1850.069ms / P95=2131.199ms（max=2133.536ms），失败率 0.0
- 冷启动：模型加载 24.2s；检索链路首次 recall 299.227ms（1 条结果）

> 词面补召拉取（lexical_fetch）为直测；重排合并与其他环节为估算残差（recall_total − encode − lexical_fetch − storage）
> chat 需要可用模型服务，缺测时单列
> memory 后端为进程内接线对照；milvus 模式单独验证持久化
