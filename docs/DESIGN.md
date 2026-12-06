# 系统设计文档 · 跨海滚装渡轮舱位增量索引与停航回滚（`ferry_deck_index`）

## 1. 系统定位与架构概览

- 领域方向：`AI/ML - 搜索与推荐`
- 项目主题：跨海滚装渡轮舱位增量索引发布与台风停航撤班回滚（`ferry_deck_index`）
- 工程形态：纯 Python 3.11 标准库后端（命令行 CLI + 声明式 REST 路由表 `ThreadingHTTPServer` + SQLite WAL 环形指针表）
- 主业务对象与交付产物：滚装渡轮车位甲板增量流与航线双模索引段 → 零失效航次活跃检索视图与恶劣海况停航回滚凭证
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 航次甲板增量接入 | 甲板车位变更帧数值校验、`(sailing_id, deck_id)` 单调序列水位线去重与半开登船窗核验 | 模块门面 `service.py` | `src/ferry_deck_index/voyage_delta_feeder/contracts.py`, `src/ferry_deck_index/voyage_delta_feeder/delta_feeder.py`, `src/ferry_deck_index/voyage_delta_feeder/service.py` | `tests/test_voyage_delta_feeder.py` |
| 双模甲板索引段 | 构建航线/区位/冷箱/危化倒排表与 `bisect` 轴重/净高数值范围索引，支持回滚墓碑隔离 | 模块门面 `service.py` | `src/ferry_deck_index/deck_dual_segments/contracts.py`, `src/ferry_deck_index/deck_dual_segments/dual_index.py`, `src/ferry_deck_index/deck_dual_segments/service.py` | `tests/test_deck_dual_segments.py` |
| 海峡世代 WAL 指针表 | SQLite WAL 环形世代切换、乐观锁 CAS 防覆盖、半开生效窗重叠检测与配置摘要计算 | 模块门面 `service.py` | `src/ferry_deck_index/strait_epoch_table/contracts.py`, `src/ferry_deck_index/strait_epoch_table/epoch_ring.py`, `src/ferry_deck_index/strait_epoch_table/service.py` | `tests/test_strait_epoch_table.py` |
| 过海查询双模执行器 | 倒排与数值交集检索、RRF 尺度不变融合、IPS 偏置纠偏、稳定 Softmax 与批不变执行 | 模块门面 `service.py` | `src/ferry_deck_index/crossing_query_exec/contracts.py`, `src/ferry_deck_index/crossing_query_exec/query_executor.py`, `src/ferry_deck_index/crossing_query_exec/service.py` | `tests/test_crossing_query_exec.py` |
| 台风停航撤班回滚 | 风力浪高阈值判定、半开停航时窗相交计算、联动回滚 WAL 世代与甲板段并签发凭证 | 模块门面 `service.py` | `src/ferry_deck_index/typhoon_halt_revert/contracts.py`, `src/ferry_deck_index/typhoon_halt_revert/halt_rollback.py`, `src/ferry_deck_index/typhoon_halt_revert/service.py` | `tests/test_typhoon_halt_revert.py` |
| 过期航次清扫器 | 按半开离港水位线清扫过期航次、空池零除保护清扫率与活跃索引零悬空舱位校验 | 模块门面 `service.py` | `src/ferry_deck_index/stale_sailing_gc/contracts.py`, `src/ferry_deck_index/stale_sailing_gc/sailing_gc.py`, `src/ferry_deck_index/stale_sailing_gc/service.py` | `tests/test_stale_sailing_gc.py` |
| 渡轮守恒对账台账 | 入库/停航/过期/活跃四账守恒核验、空集安全 NDCG/PR 评估、WAL 落盘与原子 JSON 导出 | 模块门面 `service.py` | `src/ferry_deck_index/ferry_parity_log/contracts.py`, `src/ferry_deck_index/ferry_parity_log/parity_ledger.py`, `src/ferry_deck_index/ferry_parity_log/service.py` | `tests/test_ferry_parity_log.py` |
| 车队整批配舱裁决器 | 整批车队唯一配舱结论、硬约束过滤、同船/早班拆分、容量台账幂等扣减、脏批隔离与停航占用回收 | 模块门面 `service.py` | `src/ferry_deck_index/fleet_stowage_planner/contracts.py`, `src/ferry_deck_index/fleet_stowage_planner/stowage_planner.py`, `src/ferry_deck_index/fleet_stowage_planner/service.py` | `tests/test_fleet_stowage_planner.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 (M1 / M5 / M6) | 登船、台风告警与过期水位线采用闭区间端点比较，导致相邻班次在整点边界重复计入或误停航 | 统一采用 UTC 半开区间 `[start, end)` 与 `depart_end <= watermark` 判定边界归属 | `src/ferry_deck_index/voyage_delta_feeder/delta_feeder.py:22`, `src/ferry_deck_index/typhoon_halt_revert/halt_rollback.py:19`, `src/ferry_deck_index/stale_sailing_gc/sailing_gc.py:31` | `tests/test_voyage_delta_feeder.py::TestVoyageDeltaFeeder::test_half_open_boarding_window_boundary`, `tests/test_typhoon_halt_revert.py::TestTyphoonHaltRevert::test_half_open_alert_window_excludes_boundary_sailing`, `tests/test_stale_sailing_gc.py::TestStaleSailingGc::test_sweep_at_exact_depart_end_expires_sailing` |
| 版本生效时间窗重叠控制 (M3) | 多世代生效时间窗使用字符串直接比对或闭区间，无法检出两版活跃索引时间段冲突 | 在 `detect_window_overlaps` 中将 `[effective_from, effective_until)` 归一至 UTC 后检出并记录 `EpochOverlapNote` | `src/ferry_deck_index/strait_epoch_table/epoch_ring.py:27` | `tests/test_strait_epoch_table.py::TestStraitEpochTable::test_adjacent_half_open_epochs_zero_overlaps`, `tests/test_strait_epoch_table.py::TestStraitEpochTable::test_overlapping_epoch_windows_flagged` |
| 并发更新乐观锁冲突拦截 (M1 / M3 / M5) | 迟到增量包或并发发布/撤班请求缺少版本控制，导致陈旧提交覆盖最新世代或舱位数回退 | M1 校验 `(sailing_id, deck_id)` 单调 `seq_no`；M3 与 M5 在 WAL `BEGIN IMMEDIATE` 中比对 `expected_epoch` 失配抛 `EpochConflictError` | `src/ferry_deck_index/voyage_delta_feeder/delta_feeder.py:30`, `src/ferry_deck_index/strait_epoch_table/epoch_ring.py:82` | `tests/test_voyage_delta_feeder.py::TestVoyageDeltaFeeder::test_stale_seq_no_rejected_after_newer_commit`, `tests/test_strait_epoch_table.py::TestStraitEpochTable::test_optimistic_cas_rejects_stale_epoch_write`, `tests/test_typhoon_halt_revert.py::TestTyphoonHaltRevert::test_revert_rejects_stale_expected_epoch` |
| 极端得分数值溢出稳定性 (M4) | 极端打分 Logit（如 `±500`）直接求指数导致浮点溢出或 `NaN` 污染候选概率 | `stable_softmax_scores` 先减去局部峰值 `max(scaled)` 再指数归并，确保概率有限且和为 `1.0` | `src/ferry_deck_index/crossing_query_exec/query_executor.py:13` | `tests/test_crossing_query_exec.py::TestCrossingQueryExec::test_extreme_logit_softmax_stability` |
| 空集与零正样本安全评测 (M4 / M6 / M7) | 超限轴重/净高无命中、空段池清扫或空相关性集合时，直接计算均值/清扫率/NDCG 触发 `0/0` 崩溃 | M4 返回 `EMPTY_NO_HITS`；M6 返回空池标记与 `0.0` 清扫率；M7 返回 `EMPTY_RELEVANCE_POOL` 与 `0.0` 指标 | `src/ferry_deck_index/crossing_query_exec/query_executor.py:37`, `src/ferry_deck_index/stale_sailing_gc/sailing_gc.py:55`, `src/ferry_deck_index/ferry_parity_log/parity_ledger.py:17` | `tests/test_crossing_query_exec.py::TestCrossingQueryExec::test_zero_hit_query_returns_empty_status_without_zero_div`, `tests/test_stale_sailing_gc.py::TestStaleSailingGc::test_empty_segment_sweep_returns_zero_ratio_without_crash`, `tests/test_ferry_parity_log.py::TestFerryParityLog::test_empty_relevance_pool_ir_metrics_safe`, `tests/test_ferry_parity_log.py::TestFerryParityLog::test_empty_ranked_results_ir_metrics_safe` |
| 多路异构分数融合与位置纠偏 (M4) | 航线倾向分与舱位余量分直接相加导致高量纲通道垄断排序，且高热门航次曝光位置偏置未纠偏 | 采用 IPS 逆倾向加权抑制热门偏差，并用 RRF 秩融合使 `route_score_scale` 放大千倍不改变排序 | `src/ferry_deck_index/crossing_query_exec/query_executor.py:37` | `tests/test_crossing_query_exec.py::TestCrossingQueryExec::test_heterogeneous_score_scale_invariance_and_ips_debiasing` |
| 单条与拼批推理结果一致性 (M4) | 批查询与单条查询共享批内统计量或缓存键混串，造成混长短批推理与 `batch=1` 得分不一致 | `search_batch` 严格对每条查询独立执行过滤、打分与归一化，逐字段与单条执行等价 | `src/ferry_deck_index/crossing_query_exec/service.py:63` | `tests/test_crossing_query_exec.py::TestCrossingQueryExec::test_batch_invariance_matches_single_query_execution` |
| 整批配舱的原子裁决与余位上限 (M8) | 车队逐车订舱可能部分成交、同甲板被多批超扣，或额定总量被占用覆写 | 整批仅返回唯一 BOOKABLE/NOT_BOOKABLE；本地 CapacityLedger 失败即整体丢弃；每次裁决从 WAL ACTIVE 占用重算余位，`take` 越界即拒，`berth_total` 只写一次 | `src/ferry_deck_index/fleet_stowage_planner/stowage_planner.py:64`, `src/ferry_deck_index/fleet_stowage_planner/service.py:60` | `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_sailing_deck_total_never_exceeds_remainder_under_oversubscription`, `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_sequential_batches_cannot_oversubscribe_same_deck` |
| 拆船子批硬约束与确定性拆分 (M8) | 拆船车辆轴重限高/冷链危化/到达窗/拆船上限校验缺失，或贪心顺序不确定导致同输入不同配舱 | 统一硬约束过滤 + `recycle_cap` 前置隔离；车辆与候选甲板全序排序，`keep_together` 锚定单航次，早班船拆分按领队航次打 `is_early_crossing` 标记 | `src/ferry_deck_index/fleet_stowage_planner/stowage_planner.py:92`, `src/ferry_deck_index/fleet_stowage_planner/stowage_planner.py:179` | `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_axle_height_coldchain_hazmat_constraints_filter_decks`, `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_split_mode_allows_early_boat_crossing_flag` |
| 重放重复扣减与停航占用悬空 (M8 / M5) | 同一车队重试二次扣减，或停航回滚后旧占用仍挂在已撤航次上造成悬空舱位 | `(fleet_id, idempotency_key)` 内存+WAL 双重幂等；台风回滚联动 reconcile_halt 释放 ACTIVE 占用、重算余位并校验 `dangling_occupancy=0` | `src/ferry_deck_index/fleet_stowage_planner/service.py:42`, `src/ferry_deck_index/fleet_stowage_planner/service.py:118` | `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_rerun_same_fleet_does_not_double_deduct`, `tests/test_fleet_stowage_planner.py::TestFleetStowagePlanner::test_halt_rollback_invalidates_occupancy_and_recomputes_remainder` |
| 版本与参数变更缓存自动失效 (M3 / M2 / M4) | 台风撤班或新世代切换后，查询缓存或旧甲板段仍命中已停航班次产生悬空舱位 | `build_epoch_config_hash` 将 `halted_sailings` 与 `segment_digest` 纳入哈希，M2 与 M4 按 `(epoch_id, config_hash)` 自动失效重建 | `src/ferry_deck_index/strait_epoch_table/epoch_ring.py:12` | `tests/test_strait_epoch_table.py::TestStraitEpochTable::test_config_hash_sensitive_to_halted_sailings_and_policy`, `tests/test_deck_dual_segments.py::TestDeckDualSegments::test_epoch_switch_triggers_segment_invalidation`, `tests/test_crossing_query_exec.py::TestCrossingQueryExec::test_query_cache_invalidated_when_epoch_advances` |

## 4. 核心不变式与一致性约束

- 零悬空舱位不变量：台风撤班回滚与水位线清扫后，活跃索引视图内不得存在任何属于 `halted_sailings` 或 `expired_sailings` 的可订舱位；M8 进一步要求停航航次上不存在 `ACTIVE` 车队占用（`dangling_occupancy = 0`）。
- 四账守恒公式：`ingested_berths - halted_berths - expired_berths == active_berths` 且 `dangling_count == 0`，每次对账写入 SQLite WAL `ferry_parity_journal`。
- 车队配舱不变量：单批唯一裁决；任意航次甲板 `occupied <= berth_remainder_before` 且余位非负；额定 `berth_total` 不可覆写；同幂等键重放零增量扣减；隔离批不产生任何占用台账行。

## 5. 运行边界与非目标范围

- 当前索引引擎聚焦滚装车位甲板轴重/净高与航线时窗检索，不包含船体实时配载稳性力矩仿真与港口电子闸机硬件协议。
