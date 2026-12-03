# TASK-007 完整 recall 延迟优化复测（2026-12-01）

以下为 PR 分支实验记录，主线仅合入候选上限与 Lite 定期 flush。见文末「主线合入范围」。

## 背景与目标

TASK-007 验收要求：固定版本与数据，在目标 Windows 机器记录环境与
「编码 / 存储 / 重排 / 完整 recall」分项耗时；完整 recall **P95 ≤ 500ms**；
按瓶颈优化并用同数据复测，不改金标。

前一轮（TASK-038 复测，`docs/evidence/task-038-retest`）在本机测得：
memory 后端预热 P95 537.9ms、Milvus Lite 预热 P95 962.7ms——均超 500ms。
阶段探针显示三大头：编码约 440ms、重排约 260ms、Milvus Lite 词面查库约
310ms（1,000 条规模语料）。

## 本轮优化（分支 `hxf/task-007-perf`）

1. **词面候选池只读缓存**（`src/core/orchestrator.py::_candidate_pool`）
   - 1,000 条规模语料此前**每个查询都全量扫库**（`search(None, top_k=10_000)`）；
   - 现按「过滤条件签名 + 底层写代计数」缓存候选池：任意写入（insert/
     update/delete）使 `milvus.generation` 递增即失效，TTL 15s 兜底跨进程
     写入；缓存只存公开记录（无向量）。主要收益在 Milvus Lite（该步约
     310ms → 命中后仅采样）。
2. **词面补召命中上限**（`src/core/recall_ranker.py::LEXICAL_HIT_LIMIT`，
   默认 40，可 `OS_AGENT_LEXICAL_HIT_LIMIT` 覆盖）
   - 此前词面命中**全部**并入候选（数百条），拖慢合并与重排（重排 P95
     曾达 459ms）；现按重叠分排序后只取前 40 条。
3. **正文小写缓存**（`recall_ranker._lowered_content`，LRU 4096）
   - 词面匹配与重排对同一正文重复调用 `lower()`；按正文内容键缓存，
     内容变更自然失效（无业务状态）。

正确性防线：缓存键含写代计数——新增单测覆盖「写入后缓存必须失效且新
记录可见」「不同用户/过滤不共享缓存」「TTL 过期刷新」「命中上限截断且
保序」。

## 复测口径

- 同一脚本 `scripts/recall_stage_profile.py --scale 1000 --reps 30 --seed 42`，
  同机对照：`wt-master`（基线 56458a3）与本分支（含上述优化）。
- 本机：Windows 10.0.19044、AMD Ryzen 7 7840H、Python 3.12、
  BGE-M3 CPU（权重版本同 TASK-038 证据）、1,024 维、`fallback=False`；
  模型加载与文档播种在计时前完成；查询经正常 recall 路径（含词面补召）。
- 每轮 15 条查询（10 条金标知识问句 + 5 条规模语料截断），30 轮共 450 次
  采样；P95 为统一线性插值。编码阶段命中查询向量缓存后接近 0，属预热口径。

## 结果（memory 后端）

| 指标 | 基线（56458a3） | 优化后 | 变化 |
| --- | ---: | ---: | ---: |
| 完整 recall P50 | 211.65 ms | 193.98 ms | -8.3% |
| **完整 recall P95** | **685.81 ms** | **355.01 ms** | **-48.2%** |
| rerank P50 / P95 | 138.06 / 459.04 | 115.31 / 136.79 | P95 -70.2% |
| lexical_match P50 / P95 | 35.46 / 174.99 | 36.56 / 174.94 | 基本持平 |
| lexical_fetch P50 / P95 | 23.24 / 27.06 | 21.09 / 24.64 | -9% |
| vector_query P50 / P95 | 13.13 / 16.57 | 14.35 / 18.70 | 持平 |

**完整 recall P95 355.01 ms，首次达到 ≤500ms 验收口径（memory 后端）。**

## 结果（Milvus Lite 后端）

| 指标 | 基线（56458a3） | 优化后 | 变化 |
| --- | ---: | ---: | ---: |
| 完整 recall P50 | 990.23 ms | 487.76 ms | -50.7% |
| **完整 recall P95** | **1300.76 ms** | **757.02 ms** | **-41.8%** |
| lexical_fetch P50 / P95 | 438.66 / 478.61 | 22.04 / 25.93 | **-95%** |
| rerank P50 / P95 | 139.47 / 466.68 | 117.07 / 141.48 | P95 -69.7% |
| vector_search P50 / P95 | 203.60 / 231.44 | 199.82 / 230.86 | 持平（lite 引擎成本） |

词面候选池缓存对该后端效果最直接：全量扫库 438.66ms → 22.04ms（命中后仅
采样）。剩余未达 500ms 的主因是 Milvus Lite **向量检索本身约 200ms/查询**
（1,000 行规模、lite 引擎固定成本，非本轮可调参数），加上长尾重排/词面
匹配叠加。

## 二轮整改（PR 复审，2026-12-01 补测）

复审提出三项：硬删除后词面候选池仍返回旧记录；Milvus Lite P95 757.02ms
超 500ms；候选上限调整后缺同口径 Recall@5。逐项处理：

### 1. 硬删除使词面候选池缓存失效

`MilvusClient.delete(soft=False)` 漏递增写代计数，候选池键（过滤签名 +
generation）不变而命中旧数据。已补 `_generation += 1`，并加两条回归：
`test_hard_delete_invalidates_candidate_pool_cache`（合成数据复现：删除后
池为空）、`test_milvus_hard_delete_bumps_generation`。

### 2. Milvus Lite P95：定位到 growing segment 堆积并修复

根因不是检索参数，而是 Milvus Lite 逐条 insert 后**未 flush 的 growing
segments 需逐段扫描**。隔离实测（1,000 行、同机、同一查询）：

| 策略 | 播种耗时 | 检索 P50 / P95 |
| --- | ---: | ---: |
| 不 flush | 2.46 s | 122.75 / 144.72 ms |
| 每 256 条 flush | 3.04 s | 44.41 / 58.67 ms |
| 每 128 条 flush | 3.08 s | 23.49 / 28.28 ms |
| **每 64 条 flush（默认）** | **3.32 s** | **16.79 / 19.88 ms** |

实现：`MilvusClient._after_write` 每累计 64 次 insert/upsert 调一次
`flush`（单次约 50ms，均摊约 1ms/条；失败不影响写入语义）。仅本地 Lite
默认开启，服务端 Milvus 保持 0（自带后台 flush/compaction）；
`OS_AGENT_MILVUS_FLUSH_EVERY` 可覆盖，0 关闭。

同一脚本同口径复测（`--scale 1000 --reps 30 --seed 42`，450 次采样）：

| 指标 | 二轮前（757.02ms 版） | 本轮 | 变化 |
| --- | ---: | ---: | ---: |
| **完整 recall P95** | **757.02 ms** | **368.53 ms** | **-51.3%** |
| 完整 recall P50 | 487.76 ms | 211.35 ms | -56.7% |
| vector_search P50 / P95 | 199.82 / 230.86 | 26.72 / 31.47 | **-87%** |
| lexical_fetch P50 / P95 | 22.04 / 25.93 | 23.09 / 30.84 | 持平 |
| rerank P50 / P95 | 117.07 / 141.48 | 108.01 / 128.41 | 持平略降 |

报告：`milvus-lite-flush-reps30.json`。**Milvus Lite 完整 recall P95
368.53ms ≤ 500ms 验收口径。**

### 3. 候选上限调参后的同口径 Recall@5（同用户候选竞争）

`scripts/task007_recall5_check.py`：固定金标（10 条查询）与 1,000 条背景
语料**播种在同一用户下**（复审：分开用户时规模语料被 `user_id` 过滤，
等于未覆盖候选竞争），同一 BGE-M3 编码与完整 recall 链路，仅切换
`LEXICAL_HIT_LIMIT`：

| 配置 | Recall@5 | Hit@1 |
| --- | ---: | ---: |
| cap=40（默认） | 0.9 | 0.9 |
| cap=10000（不限） | 0.9 | 0.9 |

口径一致（不降召回）：**True**。报告 `recall5-same-user-1000.json`。
此前分开用户的结果保留为 `recall5-separate-users-1000.json` 仅作对照。

### 4. 跨客户端写代可见（复审：两客户端连同一 Lite 库）

写代计数原先仅存进程内：客户端 A 删除记录后，客户端 B 在原生 TTL（15s）
内仍命中旧词面候选池。现 Lite 下写代持久化到库旁 `<uri>.gen.db` 边车
（SQLite 单行计数）：任一客户端 insert/update/delete 递增，其他客户端
读取 `generation` 时观察到变化并使缓存失效。服务端 Milvus 保持进程内
计数（无共享文件）。回归：`test_generation_is_shared_across_lite_clients`
（A 递增后 B 立即可见，重启后的新客户端仍读到持久值）。

故障注入（复审项）：
- 写代推进放在存储调用的 `finally`：底层 insert/upsert/delete 已生效后
  抛错时写代仍推进，另一客户端不会继续命中旧候选池；
- 边车写入失败重连重试一次，仍失败则静默降级（本地写代递增、调用语义
  不变，跨客户端由 15s TTL 兜底）；`generation` 读取同样容错；
- 删除（软/硬）后清空正文小写 LRU，已删除文本不再驻留进程内
  （`clear_lowered_cache`）。
回归：`test_delete_that_raises_after_storage_mutation_still_bumps_generation`、
`test_generation_sidecar_failure_does_not_fail_delete`、
`test_delete_clears_lowered_content_cache`。

### 5. 最终版本复测（边车写代 + 故障注入修复后）

同一脚本同口径（`--scale 1000 --reps 30 --seed 42`，450 次采样），在
最终代码（跨客户端边车写代、写失败仍推进写代、删除清正文 LRU）上重测：

| 指标 | 边车前（368.53ms 版） | 最终版本 | 变化 |
| --- | ---: | ---: | ---: |
| **完整 recall P95** | **368.53 ms** | **226.87 ms** | **-38.4%** |
| 完整 recall P50 | 211.35 ms | 131.10 ms | -38.0% |
| vector_search P50 / P95 | 26.72 / 31.47 | 16.70 / 21.59 | -37% |
| lexical_fetch P50 / P95 | 23.09 / 30.84 | 13.00 / 17.98 | -44% |
| rerank P50 / P95 | 108.01 / 128.41 | 65.33 / 87.85 | -40% |

报告：`milvus-lite-final-reps30.json`。边车读取为单行 SQLite SELECT，
对 P95 无可见影响；最终版本 **P95 226.87ms ≤ 500ms**。

## 结论与遗留

- memory 后端：P95 355.01ms ≤ 500ms ✓；主要收益来自词面命中上限
  （长尾重排从 459ms 降到 137ms）。
- 编码侧：查询向量 LRU 已生效（编码 P50≈0.04ms，P95 为冷启动首条）；
  冷启动单查询编码仍约 200-440ms，未做模型级优化（ONNX/量化属后续可选项，
  本轮不动模型与金标）。
- Milvus Lite：最终版本 P95 **226.87ms**（初测 757.02ms；边车前 368.53ms），
  **达到 ≤500ms 验收口径**。瓶颈不是 lite 引擎固定成本，而是逐条写入
  未 flush 的 growing segment 堆积；自动 flush 后 vector_search 由
  ~200ms 降至 ~17-27ms。跨客户端写代边车与删除清缓存不改变延迟量级。
- 金标未改：Recall@5 等语义指标口径与 TASK-038 证据一致（本轮脚本未重算
  金标召回，仅测延迟；回归测试保证相关性过滤行为不变）。

## 主线合入范围

本页的缓存与边车测试记录保留为 PR 分支的实验结果。维护者复审确认，边车写入持续失败时，
其他客户端仍会在 TTL 内使用已删除的候选；同进程清空正文 LRU 也无法清理其他进程。
主线合入版本保留词面候选上限与本地 Milvus Lite 定期 flush，每次词面补召从后端读取当前结果。
该版本不引入正文 LRU、跨请求候选缓存或写代边车。

`milvus-lite-final-reps30.json` 的 226.87 ms 是含缓存的实验版本实测值，
不计作主线性能验收。主线须在目标后端复测相同语料、Recall@5、完整 recall、并发与聊天指标。
