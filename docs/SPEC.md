# 规格与不变量契约 (`SPEC.md`)

## 1. 双模索引与半开时窗契约

- **倒排 + 数值双模过滤**：离散字段（`route_code`、`deck_zone`、`reefer_power`、`hazmat_allowed`）采用倒排 DocID 集合求交；连续约束（`req_axle_t <= max_axle_t`、`req_height_m <= lane_height_m`）采用按值升序排列的 `(value, doc_id)` 索引配合 `bisect_left` 区间切片求交。
- **半开区间边界**：
  - 航次登船窗 `[board_start, depart_end)` 与查询窗 `[window_start, window_end)`、台风停航窗 `[alert_start, alert_end)`、世代生效窗 `[effective_from, effective_until)` 均统一转换至 UTC aware `datetime` 并严格按左闭右开语义判定相交（$s_1 < e_2 \land s_2 < e_1$）。
  - 过期水位线清扫以 `depart_end <= watermark_utc` 为条件，确保刚好于 `watermark_utc` 离港的航次即时退场且不误伤下一班 `[watermark_utc, ...)`。

## 2. 多路融合、稳定归一与批不变性

- **异构分数校准与 IPS 纠偏**：航线倾向通道按流行度幂次 `1 / (corridor_popularity ** ips_position_power)` 纠偏，舱位余量通道按轴重/净高裕度与空余率对数打分；两条通道先各自排序再通过 RRF 融合 `w_route / (k + rank_1) + w_cap / (k + rank_2)`，使任一通道原始分放大千倍不改变排序。
- **Max-Shifted Softmax**：所有 Logit 在指数运算前减去最大值 `peak`，保证 `±500` 极端输入不溢出或产生 `NaN`。
- **批不变性（Batch Invariance）**：`search_batch` 对批内每条查询独立构池、独立打分与独立归一化，不存在跨查询统计污染；`batch=1` 与多查询混批结果逐字段相等。
- **空集合安全语义**：无命中查询返回 `status="EMPTY_NO_HITS"` 与 `mean_utilization_ratio=0.0`；空相关性集或空段池返回显式状态码及 `0.0` 指标，杜绝 `0/0` 异常。

## 3. SQLite WAL 环形世代与车位守恒

- **乐观锁与环形淘汰**：`strait_epoch_table` 在 `BEGIN IMMEDIATE` 事务中校验 `expected_epoch == strait_active_pointer.epoch_id`，失配抛出 `EpochConflictError`（HTTP 409），并按 `epoch_ring_capacity` 将超限历史备胎标为 `RETIRED`。
- **缓存失效键**：所有新世代发布或台风回滚均更新 `(epoch_id, config_hash)`，`deck_dual_segments` 与 `crossing_query_exec` 检测到主键变化即清空缓存。
- **车位四账守恒不变量**：
  $$\text{ingested\_berths} - \text{halted\_berths} - \text{expired\_berths} = \text{active\_berths}, \quad \text{dangling\_count} = 0$$
