> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `ferry_deck_index` — 跨海滚装渡轮舱位增量索引发布、车队整批配舱裁决与台风停航撤班回滚引擎

面向跨海滚装渡轮车位调度与货运订舱检索场景的纯 Python 3.11 标准库后端服务：将滚装甲板车位增量流编译为航线倒排 + 轴重/净高数值双模索引段，在 SQLite WAL 世代指针上原子发布与回滚台风停航班次，沿既有车辆检索入口对整批车队给出唯一可成交/不可成交配舱裁决，并严格核验零悬空舱位守恒。

## 核心模块概览

- **M1 `voyage_delta_feeder`**：校验增量甲板变更流（轴重、净高、空余舱位界限）、按 `(sailing_id, deck_id)` 单调序列水位线拒收迟到陈旧包，并实施半开登船窗 `[board_start, depart_end)` 检查。
- **M2 `deck_dual_segments`**：构建航线/甲板区/冷箱/危化品倒排段与 `bisect` 排序的轴重（`max_axle_t`）及净高（`lane_height_m`）数值范围段，支持墓碑隔离停航班次。
- **M3 `strait_epoch_table`**：基于 SQLite WAL 环形指针表（`core/strait_sqlite.py`）执行 `BEGIN IMMEDIATE` 乐观锁切换、半开生效窗重叠检测、SHA-256 `config_hash` 生成与回滚。
- **M4 `crossing_query_exec`**：联合双模过滤、RRF 秩融合与 IPS 逆倾向纠偏（缩放原始分不影响排序），支持极端 Logit 稳定 Softmax、零命中安全返回与批不变性执行。
- **M5 `typhoon_halt_revert`**：依据风力/浪高门限与半开告警时窗 `[alert_start, alert_end)` 锁定受影响航次，联动回滚 WAL 世代与甲板索引段、失效车队占用并重算余位，签发撤销凭证。
- **M6 `stale_sailing_gc`**：基于半开离港水位线清扫过期航次与停航墓碑，在空池下零除保护计算清扫率并验证零悬空舱位。
- **M7 `ferry_parity_log`**：核验入库总车位、停航撤位数、过期清扫数与活跃可搜车位四账守恒，计算空集合安全的 Precision/Recall/NDCG 指标并写入 WAL 对账日志。
- **M8 `fleet_stowage_planner`**：沿车辆检索入口提交整批车队并返回**唯一** `BOOKABLE`/`NOT_BOOKABLE` 配舱裁决；同航次甲板占用不得超过余位，拆船子批受轴重限高、冷链危化、登船/到达窗与拆船上限约束；支持整队同船等待与早班船拆分、幂等重放不重复扣减、越界超扣超还隔离，并在停航回滚后失效占用、重算余位且额定总量不可覆写。

## 快速启动

```bash
# 运行全部单元测试（纯 Python 3.11 标准库，无需安装第三方包）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常检索与守恒对账演示 / 台风停航回滚与脏数据隔离演示
PYTHONPATH=src python3 -m ferry_deck_index.cli demo
PYTHONPATH=src python3 -m ferry_deck_index.cli degraded

# 执行单条航线车位检索与台风撤班回滚
PYTHONPATH=src python3 -m ferry_deck_index.cli search --route YT-DL --axle-t 11.0 --height-m 4.1
PYTHONPATH=src python3 -m ferry_deck_index.cli typhoon-revert --corridor QH-HY --wind-force 10

# 提交整批车队配舱裁决（可成交/不可成交唯一结论，含拆分、隔离与停航回收）
PYTHONPATH=src python3 -m ferry_deck_index.cli fleet --fleet-id FLEET-QH-SPLIT-01

# 启动标准库 HTTP API（默认监听 127.0.0.1:18406）
PYTHONPATH=src python3 -m ferry_deck_index.server --host 127.0.0.1 --port 18406
```

## HTTP 路由表

- `GET /healthz`：健康检查与当前活跃 WAL 世代状态
- `GET /routes`：REST 路由元数据表
- `POST /api/delta/ingest`：增量甲板变更流校验与入库
- `POST /api/epoch/publish`：编译双模索引段并乐观锁切换活跃世代
- `POST /api/search`：双模检索、RRF+IPS 纠偏重排与缓存查询
- `POST /api/typhoon/revert`：台风停航评估、WAL 回滚与零悬空核验
- `POST /api/gc/sweep`：按水位线清扫过期航次并检测悬空舱位
- `POST /api/fleet/adjudicate`：整批车队唯一配舱裁决、占用台账扣减与脏批隔离
- `GET /api/fleet/history`：车队裁决与隔离台账历史
- `GET /api/parity/report`：执行车位守恒对账并读取 WAL 审计历史
