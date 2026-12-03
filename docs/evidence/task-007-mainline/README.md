# TASK-007 主线合入版性能复测（2026-12-03）

在主线 `0bff3d5`（PR #91 分阶段合入后）与基于同一提交的优化分支上，用
TASK-007 正式验收脚本和既有对照脚本复测。目标：确认移除跨请求缓存后的
合入版在目标规模下的串行完整 recall P95 ≤ 500 ms，并记录并发、混合查询
与聊天项。

本目录中 optimized 报告均由脚本在**干净提交
`3ef75166b02a6ec7ded935a0cd22b9cacebcb71c`**（PR #97）上生成，报告
`git_commit` / `commit` 字段即为该 SHA；baseline 报告对应 `0bff3d5`。

## 环境

- Windows 10.0.19044，AMD Ryzen 7 7840H（8C/16T），31.3 GiB
- Python 3.12.10、torch 2.15.0+cpu、sentence-transformers 6.0.1、
  pymilvus 2.6.17、Milvus Lite 3.2.2
- BAAI/bge-m3 revision `5617a9f61b028005a4858fdac845db406aefb181`，
  CPU 编码，1,024 维，`fallback=false`；模型加载在计时前完成
- 每轮使用新的 Milvus Lite 文件库；金标语料与 `run_benchmarks --real`
  同源，未改金标

## 复现命令

```powershell
# 正式验收（500ms 判定口径：scale_user 串行完整 recall 的 P95）
$env:OS_AGENT_EMBEDDING_BACKEND = "local"
$env:OS_AGENT_MEMORY_BACKEND = "milvus"
$env:OS_AGENT_MILVUS_URI = "<新库路径>.db"
python scripts/windows_perf_acceptance.py --scale 1000 --reps 30 --workers 4 --rounds 5

# 混合查询对照（450 样本）
python scripts/recall_stage_profile.py --scale 1000 --reps 30 --seed 42

# TASK-038 冷暖复测（warm 会先跑指定查询，属预热口径；首条单列）
python scripts/windows_recall_retest.py --workspace <checkout> --vectors <fixture.npz> \
  --model-revision 5617a9f61b028005a4858fdac845db406aefb181 \
  --backend milvus-lite --database <新库>.db --warm-cache --output <warm.json>
```

## 结果

### 1. 正式验收脚本（判定口径）

| 指标 | 基线 `0bff3d5` | 优化分支 |
| --- | ---: | ---: |
| **完整 recall P95（scale_user）** | **655.82 ms（FAIL）** | **312.08 ms（PASS）** |
| 完整 recall P50 | 612.46 ms | 277.56 ms |
| Recall@5 / Hit@1 | 0.9 / 0.9 | 0.9 / 0.9 |
| 4 并发 × 5 轮 P95 | 3050.27 ms | 2251.23 ms |
| 4 并发吞吐 / 失败率 | 1.37 req/s / 0 | 2.17 req/s / 0 |
| 聊天（/agent/chat） | 503 缺测 | **200，6629 ms** |

原始报告：`official-scale-baseline.json/.md`、`official-scale-optimized.json/.md`。
并发的 P95、吞吐与失败率按约定单列，不参与 500 ms 判定。

### 2. 混合查询 450 样本（对照，不用于 500 ms 判定）

`recall_stage_profile.py --scale 1000 --reps 30 --seed 42`：

| 指标 | 基线 `0bff3d5` | 优化分支 |
| --- | ---: | ---: |
| 完整 recall P50 | 268.54 ms | 203.61 ms |
| 完整 recall P95 | 372.45 ms | 315.71 ms |

报告：`profile-mixed-450-baseline.json`、`profile-mixed-450-optimized.json`。
该组为金标问句 + 规模前缀的混合负载，用于回答“移除跨请求缓存后混合负载
还能否压在 500 ms 内”，不能替代正式规模查询判定。

### 3. TASK-038 冷暖复测（基线与优化分支，单列记录）

| 场景 | 首条 | 串行 P50 / P95 | 4 并发 P95 | 并发吞吐 / 失败率 |
| --- | ---: | ---: | ---: | ---: |
| 基线 `0bff3d5` 预热 | 638.0 | 338.3 / 352.9 | — | — |
| 基线关闭 embedding cache | 598.9 | 641.6 / 684.2 | 2338.9 | 2.01 / 0 |
| **优化 `3ef7516` 预热** | **576.5** | **285.1 / 308.5** | **1300.5** | **3.94 / 0** |
| 优化关闭 embedding cache | 530.4 | 577.1 / 606.5 | 2259.8 | 2.40 / 0 |

预热（`--warm-cache` 会先跑指定查询）不代表冷查询，首条单独列出；关闭
embedding cache 为对照，不是目标配置（默认容量 1024）。
报告：`retest-warm-baseline.json`、`retest-off-baseline.json`、
`retest-warm-optimized.json`、`retest-off-optimized.json`。

### 4. 聊天项

本机没有可用的本地 LM Studio/Ollama。使用团队提供的 SiliconFlow 测试密钥
（运行时经环境变量注入，未写入仓库或报告），按队长口径用
`AGENT_BASE_URL=https://api.siliconflow.cn/v1`、
`AGENT_MODEL=Pro/deepseek-ai/DeepSeek-V3.2` 直接测 `/agent/chat`：

- HTTP 200，端到端 **6629 ms**（单次固定问句；含热态 recall 与云端模型耗时）
- 该值单列记录，不参与召回 500 ms 判定
- 若改用本地模型，可用 `AGENT_BASE_URL` / `AGENT_MODEL` 指向回环服务复测

## 优化内容（纯性能，语义等价）

1. `mentioned_project_aliases()`：没有任何别名被查询点名时直接返回。
   原实现此后仍会对全部候选（1k 规模语料）扫描正文提取双语标签，而
   `keys` 为空时该循环不可能新增别名。
2. `extract_project_tags()`：正文不含拉丁字母时直接返回空结果。三个项目
   标签正则都要求拉丁字母（`FACT project`、`Project:`、中文/英文双语名），
   纯中文正文不可能命中。

两处均不改变召回候选与排序；新增回归：
`test_project_alias_expansion_stops_when_none_mentioned`、
`test_project_tag_extraction_skips_pure_cjk_but_keeps_latin`。

分支全量 `pytest`：**1140 passed, 6 skipped**。

## 结论与遗留

- 正式规模查询的串行完整 recall P95 由 655.82 ms 降至 **312.08 ms**，
  达到 ≤500 ms 判定口径。
- 混合查询对照 372.45 → 315.71 ms；预热 352.9 / 308.5 ms、首条
  638.0 / 576.5 ms 按队长要求分别标注，不与正式判定混用。
- 聊天段已补测：SiliconFlow DeepSeek-V3.2，`/agent/chat` 200，
  端到端 6629 ms；云端耗时单列，不参与召回判定。