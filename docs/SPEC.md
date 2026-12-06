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

## 4. 车队整批配舱裁决契约 (M8)

- **唯一裁决原子性**：一个 `FleetBatchRequest` 仅返回一份 `FleetStowageResult`，裁决取值 `BOOKABLE`（全部车辆落舱）或 `NOT_BOOKABLE`（整批隔离，零占用、零部分扣减）。任何单车无法满足约束都使整批不可成交，本地容量台账随失败尝试整体丢弃。
- **同航次甲板余位上限**：任一 `(sailing_id, deck_id)` 的累计占用 `occupied` 恒满足 `0 <= occupied <= berth_remainder_before`，且 `berth_remainder_after = berth_remainder_before - occupied >= 0`；容量台账在每次裁决前从 WAL `fleet_berth_occupancy` 的 `ACTIVE` 行重算，连续批次不得对同一甲板超扣。
- **拆船子批硬约束**：拆船（`kind="RECYCLE"`）车辆与普通车辆统一通过轴重 `axle_t <= max_axle_t`、净高 `height_m <= lane_height_m`、冷链 `require_reefer -> reefer_power`、危化 `require_hazmat -> hazmat_allowed` 过滤；拆船数量超过 `recycle_cap` 直接以 `ERR_RECYCLE_CAP_EXCEEDED` 隔离；车辆可接受到达时间以航次 `depart_end <= latest_acceptable_arrival` 裁决（缺省表示接受任意可行窗）。
- **整队同船与早班拆分**：`keep_together=True` 时全队锚定同一航次（按最早离港确定性选取首个可容纳航次），否则按最早离港优先贪心落舱；早于领队车辆航次离港的分配标记 `is_early_crossing=true`，表示拆船/可提前车辆搭早班船先过海。
- **确定性裁决**：车辆按“拆船优先、轴重/净高降序、到达截止升序、`vehicle_id`”排序，候选甲板按 `(depart_end, board_start, sailing_id, deck_id)` 排序，保证相同输入逐字段可复现。
- **幂等不重复扣减**：以 `(fleet_id, idempotency_key)` 去重，重放返回带 `reused=true` 的既有裁决，不再写入占用；WAL 层 `UNIQUE(fleet_id, idempotency_key)` 与内存缓存双重防护。
- **越界隔离与额定总量保护**：负占用、提交占用超过额定余位、超扣超还一律抛 `OverflowError` 并隔离，`berth_total` 仅在台账构建时写入一次且永不被覆写。
- **停航回滚联动**：台风回滚后 `reconcile_halt` 将停航航次上的 `ACTIVE` 占用置为 `RELEASED` 并签发 `ReleasedOccupancy`，余位由活跃快照与存活占用实时重算，`dangling_occupancy` 必须为 0；历史裁决作为不可变审计凭证保留。
