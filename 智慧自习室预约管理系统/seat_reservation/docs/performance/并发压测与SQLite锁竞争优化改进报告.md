# 智慧自习室预约管理系统：高频接口并发压测与 SQLite 锁竞争优化改进报告

- 生成时间：2026-12-17T15:35:28
- 分支：`perf/sqlite-lock-opt`；基线快照：`3bc30ca`
- 原始数据目录：`benchmarks/results/baseline/`（基线）、`benchmarks/results/optimized/`（优化后）
- 所有数字均由 `benchmarks/generate_report.py` 直接读取落盘 JSON/CSV/日志生成，未做估算。

## 1. 改进背景、目标与安全/一致性红线

阶段一基线与源码审查表明，系统在 50/100 并发写、导出/扫描干扰和运营分析读路径上出现严重退化：AnyIO 默认 40-token 同步线程池被等待 `BEGIN IMMEDIATE` 的写依赖占满形成自锁，`export_csv` 与 `run_timeout_sweep` 长期占用写锁，若干分析/导出 SQL 出现全表 SCAN，`authenticate()` 冷会话续期额外申请写锁。本阶段目标是在不改变业务规则与安全契约的前提下，以最小、可追踪、可回滚的改动消除上述锁竞争热点，并用同口径 3 轮中位数复测验证收益与权衡。

**必须保持的红线（本阶段全部满足）**：
- 保留 `journal_mode=WAL` 与 `PRAGMA foreign_keys=ON`，`synchronous=NORMAL` 未改为 OFF；
- 保留所有写事务的 SQLite `BEGIN IMMEDIATE` 核心写保护；
- 保留 `reservation_slots` 的主键/`ux_slots_user` 唯一约束与父子一致性触发器；
- 保留 `audit_logs` 的 Append-Only 触发器（禁止 UPDATE/DELETE）；
- 保留 M-04“资源不可用免罚取消先于 no_show/away_timeout/late_checkout”的顺序契约；
- 保留“拒绝导出仍写审计日志”的语义；
- 本阶段未做持久连接池改造、未调优 `cache_size`/`wal_autocheckpoint` 等无关变量。

## 2. 源码并发模型与阶段一锁热点

### 2.1 原有并发模型

- 连接事务统一由 `storage/database.py:Database.transaction` 管理：写事务 `BEGIN IMMEDIATE`，读事务 `BEGIN`；PRAGMA 为 `foreign_keys=ON`、`synchronous=NORMAL`、`busy_timeout=5000`、`temp_store=MEMORY`，WAL 仅在迁移时设置一次。
- 原重试逻辑最多 5 次尝试，遇到 `locked/readonly` 重连后 `sleep(0.02*(attempt+1))`；每次尝试内仍受 5s busy_timeout 阻塞，最坏约 25 秒才失败，且无随机抖动，高并发失败后形成同步重试潮。
- 路由通过同步生成器依赖 `api/deps.py:write_engine/read_engine` 获取引擎；`write_engine` 在依赖 `__enter__` 中即进入线程池执行 `BEGIN IMMEDIATE`。

### 2.2 40-token 线程池饥饿自锁机理（阶段一根因）

FastAPI 对同步依赖和同步路由都通过 AnyIO 默认线程池执行（本机实测 `current_default_thread_limiter().total_tokens = 40`）。当一个写请求的 `write_engine` 依赖在 `__enter__` 中取得 `BEGIN IMMEDIATE` 写锁后，它的路由主体仍需再次申请线程池 token 执行；与此同时，其余 39 个并发写请求的同步依赖正阻塞在 `BEGIN IMMEDIATE`/busy_timeout 中，占满全部 40 个 token。持锁请求因拿不到线程池 token 无法执行路由并提交，等待者又因它持锁而无法结束，形成自锁；直到等待者 5×5s 重试耗尽释放 token，持锁请求才得以继续。该机理与阶段一场景 A 50/100 并发出现约 27~56s 停顿、38~76 个 503 以及场景 B/C 同量级卡顿完全吻合；20 并发（<40）时正常，进一步验证了阈值。

### 2.3 其他锁热点

- `export_csv`（`api/routes/admin_routes.py`）依赖 `write_engine`，在写事务内完成权限校验、查询、审计写入与 10,000 行 CSV 格式化；
- `run_timeout_sweep`（`domain/engine.py`）整轮扫描位于单个写事务，并对约 1,000 条活跃预约逐条 `get_seat/get_room/seat_block_overlaps`（约 3,000 次 N+1 查询）及逐条通知/审计/候补顺延；
- `authenticate()`（`service/auth.py`）每个请求先做读事务查询会话与用户；超过 120s 未活跃时另起写事务更新 `last_seen_at`；
- `build_range_summary`（`storage/analytics_queries.py`）多次扫描 `reservations/violations/reviews/complaints/waitlist`，`_room_ranking` 按 20 个房间循环执行 40 条查询，且无房间过滤仍 JOIN seats。

## 3. 压测环境、数据集与实验设计

| 项 | 实测值 |
| --- | --- |
| 操作系统 | Windows-11-10.0.26300-SP0 |
| CPU / 逻辑核 | Intel(R) Core(TM) i9-14900HX / 32 |
| 内存 | 31.8 GiB |
| Python / SQLite | 3.12.16 / 3.55.0 |
| FastAPI / Uvicorn / Pydantic / httpx | 0.115.6 / 0.34.0 / 2.10.4 / 0.28.1 |
| 应用版本 / Schema / journal | 3.1.0 / v6 / wal |
| 随机种子 / 数据完整性 | 20261216 / integrity=ok, fk_issues=0 |
| 数据集规模 | users=5026, rooms=20, seats=1000, reservations=50000, slots=8000, violations=1500, credit_logs=3000, waitlist=2000, complaints=600, reviews=4000, audit_logs=10000, sessions=5020 |

- 数据集分配与阶段一相同：历史 120 天 46,000 条；今日活跃 1,000；今日可签到 pending 300；今日到期 pending 20；未来 pending 2,680；导出窗口 2026-10-26~2026-11-20 共 10000 行。
- 所有临时 SQLite 库位于系统临时目录；每轮复制基线库、刷新会话 `last_seen_at` 为轮次开始时间后启动真实 `run.py serve` 服务，预热使用低并发，正式采样 3 轮取中位数，延迟百分位采用 nearest-rank。
- **口径说明**：场景 B 的 50 并发档受基线线程池饥饿影响，失败请求会中止其后续取消/签到链路，因此基线记录的请求数为 141（中位），而优化后无 5xx、完整执行为 170 请求；20 并发档均为 340 请求。
- 场景 D 补充拆分：`scenario_d_cold.json` 以 `SEAT_ANALYTICS_CACHE_TTL_SECONDS=0` 关闭缓存，仅体现索引+SQL 优化；`scenario_d.json` 为 TTL=30s（每轮预热缓存后采样）的热缓存；另以 `probe_etag.py` 测 `If-None-Match` 304。
- 单跑补充：`single_run_baseline.json` 使用 `git worktree` 检出 `3bc30ca` 原始源码与同种子数据集；`single_run_optimized.json` 为优化后代码；两者均无并发干扰。

## 4. 优化前基线与 EXPLAIN 改前/改后对照

### 4.1 基线核心结果（来自 `benchmarks/results/baseline/`）

**场景 A 热点单座秒杀**

| 并发 | 成功201 | 5xx | 超卖 | 墙钟s | P50 ms | P95 ms | P99 ms | QPS |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 1.0 | 0.0 | False | 0.53 | 149.5 | 325.2 | 358.3 | 37.57 |
| 50 | 1.0 | 38.0 | False | 27.74 | 27327.7 | 27444.2 | 27449.3 | 1.80 |
| 100 | 1.0 | 76.0 | False | 56.92 | 55532.9 | 55890.2 | 56131.8 | 1.76 |

**场景 B 分散座位高频写**

| 并发 | 请求数 | 请求TPS | 操作TPS | P50 ms | P95 ms | P99 ms | 5xx | 成功率 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 340.0 | 57.73 | 33.96 | 91.8 | 926.2 | 3009.1 | 0.0 | 1.000 |
| 50 | 141.0 | 2.50 | 1.76 | 27571.8 | 28223.6 | 55000.0 | 76.0 | 0.461 |

**场景 C 70%读+30%写 + sweep/export 干扰（50并发）**

| 指标 | 基线中位 |
| --- | --- |
| 请求数 / 总TPS | 155.0 / 5.06 |
| 读占比 / 写占比 | 67.7% / 32.3% |
| P50 / P95 / P99 / max ms | 545.9 / 27942.1 / 29081.8 / 29409.6 |
| 5xx 中位 | 40.0 |
| sweep 耗时中位 / export 耗时中位 | 28404.6 ms / 24893.6 ms |
| export 行数 | 10000.0 |

**场景 D 运营分析基线（7/30/90 天）**

| 并发 | 窗口天 | QPS | P50 ms | P95 ms | P99 ms | 5xx |
| --- | --- | --- | --- | --- | --- | --- |
| 5 | 7 | 22.95 | 200.4 | 218.5 | 222.8 | 0.0 |
| 5 | 30 | 9.52 | 508.3 | 549.2 | 550.4 | 0.0 |
| 5 | 90 | 3.70 | 1348.1 | 1480.5 | 1488.7 | 0.0 |
| 15 | 7 | 26.23 | 517.6 | 644.4 | 661.7 | 0.0 |
| 15 | 30 | 9.99 | 1457.8 | 1624.6 | 1668.1 | 0.0 |
| 15 | 90 | 3.60 | 4149.5 | 4504.9 | 4542.4 | 0.0 |

### 4.2 EXPLAIN QUERY PLAN 改前 vs 改后

- 基线：检查 31 条查询，**19 条出现 SCAN**。
- 优化后：同一套 `explain_queries.py` 查询检查 31 条，**0 条出现 SCAN**。

基线 SCAN 清单（查询 ID / 来源 / SCAN 明细）：

- `analytics_kpi_main`（storage/analytics_queries.py:build_range_summary (main KPI)）：SCAN r
- `analytics_daily_summary`（storage/analytics_queries.py:_daily_summary）：SCAN r USING INDEX ix_reservations_seat_date
- `analytics_peak_hours`（storage/analytics_queries.py:_peak_hours）：SCAN r
- `analytics_violation_trend`（storage/analytics_queries.py:_violation_trend）：SCAN v
- `analytics_rating_distribution`（storage/analytics_queries.py:_rating_distribution）：SCAN rv
- `analytics_waitlist_funnel`（storage/analytics_queries.py:_waitlist_funnel）：SCAN w USING COVERING INDEX ix_waitlist_slot
- `analytics_complaint_sla_status`（storage/analytics_queries.py:_complaint_sla (status aggregation)）：SCAN c USING INDEX ix_complaints_status
- `analytics_complaint_sla_avg`（storage/analytics_queries.py:_complaint_sla (avg hours/rating)）：SCAN c
- `sweep_due_waitlist`（domain/engine.py:run_timeout_sweep -> repository.due_waitlist）：SCAN waitlist
- `sweep_expire_seat_blocks`（domain/engine.py:run_timeout_sweep -> repository.expire_seat_blocks）：SCAN seat_blocks
- `export_complaints`（storage/export_queries.py:complaint_rows）：SCAN c
- `export_blacklist`（storage/export_queries.py:blacklist_rows）：SCAN b
- `export_credit_logs`（storage/export_queries.py:credit_log_rows）：SCAN cl USING INDEX ix_credit_user_time
- `export_waitlist`（storage/export_queries.py:waitlist_rows）：SCAN w
- `export_reservations_count`（storage/repository.py:list_reservations (export count)）：SCAN r
- `export_reservations_select`（storage/repository.py:list_reservations (export rows + limit/offset)）：SCAN r USING INDEX ix_reservations_start
- `hotspot_seat_views_occupied`（storage/repository.py:seat_views (GET /api/seats occupancy lookup)）：SCAN sl
- `hotspot_seat_views_blocks`（storage/repository.py:seat_views (active seat blocks lookup)）：SCAN seat_blocks
- `hotspot_export_violations_select`（storage/repository.py:list_violations (violations export)）：SCAN v USING INDEX ix_violations_user

优化后命中示例（前若干条，完整见 `benchmarks/results/optimized/explain_query_plan.json`）：

| 查询ID | 优化后计划摘要 |
| --- | --- |
| analytics_kpi_main | SEARCH r USING COVERING INDEX ix_reservations_date_analytics (date>? AND date<?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) |
| analytics_daily_summary | SEARCH r USING COVERING INDEX ix_reservations_date_analytics (date>? AND date<?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) |
| analytics_peak_hours | SEARCH r USING COVERING INDEX ix_reservations_date_analytics (date>? AND date<?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?); USE TEMP B-TREE FOR GROUP BY |
| analytics_violation_trend | SEARCH v USING COVERING INDEX ix_violations_occurred (occurred_at>? AND occurred_at<?); SEARCH r USING INDEX sqlite_autoindex_reservations_1 (id=?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?); USE TEMP B-TREE FOR GROUP BY |
| analytics_rating_distribution | SEARCH rv USING COVERING INDEX ix_reviews_created (created_at>? AND created_at<?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?); USE TEMP B-TREE FOR GROUP BY |
| analytics_waitlist_funnel | SEARCH w USING COVERING INDEX ix_waitlist_date_status (date>? AND date<?); SEARCH s USING COVERING INDEX sqlite_autoindex_seats_1 (id=?); USE TEMP B-TREE FOR GROUP BY |
| analytics_complaint_sla_status | SEARCH c USING INDEX ix_complaints_created (created_at>? AND created_at<?); SEARCH cs USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) LEFT-JOIN; SEARCH cr USING INDEX sqlite_autoindex_reservations_1 (id=?) LEFT-JOIN; SEARCH rs USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) LEFT-JOIN; USE TEMP B-TREE FOR GROUP BY |
| analytics_complaint_sla_avg | SEARCH c USING INDEX ix_complaints_created (created_at>? AND created_at<?); SEARCH cs USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) LEFT-JOIN; SEARCH cr USING INDEX sqlite_autoindex_reservations_1 (id=?) LEFT-JOIN; SEARCH rs USING COVERING INDEX sqlite_autoindex_seats_1 (id=?) LEFT-JOIN |
| sweep_due_waitlist | SEARCH waitlist USING INDEX ix_waitlist_status_deadline (status=? AND confirm_deadline<?) |
| sweep_expire_seat_blocks | SEARCH seat_blocks USING INDEX ix_seat_blocks_active_end (end_at<?); USE TEMP B-TREE FOR LAST TERM OF ORDER BY |
| export_complaints | SEARCH c USING INDEX ix_complaints_created (created_at>? AND created_at<?); SEARCH u USING INDEX sqlite_autoindex_users_1 (id=?) |
| export_blacklist | SEARCH b USING INDEX ix_blacklist_created (created_at>? AND created_at<?); SEARCH u USING INDEX sqlite_autoindex_users_1 (id=?) |
| export_credit_logs | SEARCH cl USING INDEX ix_credit_created (created_at>? AND created_at<?); SEARCH u USING INDEX sqlite_autoindex_users_1 (id=?) |
| export_waitlist | SEARCH w USING INDEX ix_waitlist_date_status (date>? AND date<?); SEARCH u USING INDEX sqlite_autoindex_users_1 (id=?); SEARCH s USING INDEX sqlite_autoindex_seats_1 (id=?); SEARCH r USING INDEX sqlite_autoindex_rooms_1 (id=?); USE TEMP B-TREE FOR LAST 3 TERMS OF ORDER BY |
| export_reservations_count | SEARCH r USING INDEX ix_reservations_date_analytics (date>? AND date<?); SEARCH s USING INDEX sqlite_autoindex_seats_1 (id=?); SEARCH rm USING COVERING INDEX sqlite_autoindex_rooms_1 (id=?); SEARCH u USING COVERING INDEX sqlite_autoindex_users_1 (id=?); SEARCH rv USING COVERING INDEX sqlite_autoindex_reviews_2 (reservation_id=?) LEFT-JOIN |
| export_reservations_select | SEARCH r USING INDEX ix_reservations_date_analytics (date>? AND date<?); SEARCH s USING INDEX sqlite_autoindex_seats_1 (id=?); SEARCH rm USING INDEX sqlite_autoindex_rooms_1 (id=?); SEARCH u USING INDEX sqlite_autoindex_users_1 (id=?); SEARCH rv USING INDEX sqlite_autoindex_reviews_2 (reservation_id=?) LEFT-JOIN; USE TEMP B-TREE FOR ORDER BY |
| hotspot_seat_views_occupied | SEARCH sl USING INDEX ix_slots_date_slot_seat (date=? AND slot>? AND slot<?); SEARCH r USING INDEX sqlite_autoindex_reservations_1 (id=?) |
| hotspot_seat_views_blocks | SEARCH seat_blocks USING INDEX ix_seat_blocks_active_end (end_at>?) |
| hotspot_export_violations_select | SEARCH v USING INDEX ix_violations_occurred (occurred_at>? AND occurred_at<?); SEARCH u USING COVERING INDEX sqlite_autoindex_users_1 (id=?); USE TEMP B-TREE FOR LAST TERM OF ORDER BY |

## 5. 六项优化方案与权衡

| 编号 | 优化内容 | 涉及文件 | 权衡/边界 |
| --- | --- | --- | --- |
| 1 P0 | 应用级异步串行写门闸：`write_engine` 先在门闸外准备连接（连接/PRAGMA 不串行化），再于事件循环用 `asyncio.Lock`（按事件循环惰性绑定，兼容多 TestClient loop）排队，仅放一个请求进线程池 `BEGIN IMMEDIATE`+业务+`COMMIT`；保留 SQLite 跨进程写保护。依赖链 `get_session`（读/短续期）先于 `write_engine`，无同请求重入同锁路径。 | `api/deps.py`、`service/container.py`、`storage/database.py` | 仅单进程内生效；多进程/后台线程仍靠 SQLite `BEGIN IMMEDIATE`+busy_timeout；门闸排队会提高部分低并发中位等待但消除饥饿与 5xx |
| 2 P0/P1 | `export_csv` 读写分离：只读事务内校验权限/取数并立即释放 → 事务外完成 `_csv_safe` 与 CSV 字节序列化 → 异步写门闸内极短 `BEGIN IMMEDIATE` 写事务写成功/拒绝审计，并以 DB 观测埋点记录审计写锁持锁耗时。 | `api/routes/admin_routes.py`、`domain/engine.py`（export_rows audit=False 复用）、`storage/database.py` 指标 | 审计落库与查询之间存在短窗口；拒绝导出仍留审计；单跑总耗时主要来自 10,000 行查询+序列化，锁持锁部分降至毫秒级 |
| 3 P1 | `run_timeout_sweep()` 去 N+1 + 分批短事务：只读预筛资源不可用候选，批内预加载 rooms/seats/active_blocks（按本批 seat_id 过滤）、每批独立 `BEGIN IMMEDIATE` 事务并重查预约/候补/封禁状态，再复核资源；严格保持 M-04 顺序（资源不可用→no_show→away_timeout→late_checkout→候补→封禁→提醒）与幂等。 | `domain/engine.py`、`storage/repository.py`、`service/scheduler.py`、`cli.py` | 批次更多（每批一次连接/提交），单跑极端场景可能比单事务略多固定开销；并发/干扰下显著缩短单次持锁并降低尾延迟；失败依赖下次幂等扫描 |
| 4 P1 | Schema v6 精简索引：仅针对阶段一 SCAN 命中新增 12 个索引：`reservations(date,seat_id,status,start_slot,end_slot,checked_in_at)`、`reservations(status,checkin_deadline)`、`reservation_slots(date,slot,seat_id)`、`seat_blocks` 两个未释放部分索引、`waitlist(status,confirm_deadline)`/`(date,status,seat_id)`、`violations(occurred_at,type,reservation_id)`、`reviews(created_at,seat_id,rating)`、`complaints/blacklist/credit_logs(created_at,id)`；更新 `LATEST_MIGRATION_VERSION=6`。 | `storage/migrations.py`（Migration 6）；测试 Schema 版本断言更新为 6（`tests/test_system_api.py`、`test_resource_lifecycle.py`、`tests/system_ui.test.cjs`、`web/app.js` fallback） | 写放大：经裁剪掉 3 个高写入成本的 reservations 状态索引后，场景 B 写入吞吐未退化；索引仍会增加存储与写维护成本，不触碰任何既有唯一约束/触发器 |
| 5 P1/P2 | 运营分析 SQL 合并 + 缓存/ETag：`room_id` 为空不 JOIN seats；日汇总与主 KPI 合并为一次 GROUP BY；`_room_ranking` 由 40 条循环查询改为 1 条 GROUP BY 房间统计+1 条座位计数；投诉 SLA 合并为单查询；增加线程安全 LRU+TTL(30s, 容量128)缓存与基于响应内容摘要的 ETag/`If-None-Match` 304；写事务后清缓存。 | `storage/analytics_queries.py`、`storage/repository.py`、`domain/engine.py`、`api/routes/admin_routes.py`、`config.py`、`service/container.py` | TTL 内可能读取最多 30s 前结果（写请求清缓存缓解）；缓存为进程内、多进程不共享；304 依赖缓存内 `generated_at` 稳定 |
| 6 P2 | `authenticate()` 轻量化与数据库退避观测：会话+用户合并为单条 JOIN 只读查询；`last_seen_at` 续期改为 `touch_transaction(busy_timeout=75ms, max_attempts=1)` 遇忙跳过；`Database` 重试改为指数退避+50%抖动，新增 `LockMetrics`（写事务数、重试、BUSY错误、BEGIN等待、持锁耗时，系统状态页暴露 `lock_metrics`）。 | `service/auth.py`、`storage/repository.py`、`storage/database.py`、`service/container.py` | 续期遇忙跳过意味着高负载下 `last_seen_at` 可能延后刷新（仍在30m空闲/8h绝对过期语义内）；观测埋点为进程内累计，重启清零 |

## 6. 优化后同口径复测与量化对比

四张图由 `benchmarks/generate_charts.py` 从落盘 JSON/CSV 生成（300 dpi，高对比度大字号）：

![延迟对比](charts/latency_comparison.png)

![吞吐对比](charts/throughput_comparison.png)

![场景C毛刺时间线](charts/scene_c_spike_timeline.png)

![锁竞争指标](charts/lock_contention_metrics.png)

### 6.1 场景 A 热点单座秒杀（同口径 3 轮中位）

| 并发 | 版本 | 成功201 | 5xx | 超卖 | 墙钟s | P50 ms | P95 ms | P99 ms | QPS |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 基线 | 1.0 | 0.0 | False | 0.53 | 149.5 | 325.2 | 358.3 | 37.57 |
| 20 | 优化后 | 1.0 | 0.0 | False | 0.38 | 138.6 | 161.2 | 165.3 | 52.95 |
| 50 | 基线 | 1.0 | 38.0 | False | 27.74 | 27327.7 | 27444.2 | 27449.3 | 1.80 |
| 50 | 优化后 | 1.0 | 0.0 | False | 0.78 | 327.9 | 377.5 | 394.4 | 64.18 |
| 100 | 基线 | 1.0 | 76.0 | False | 56.92 | 55532.9 | 55890.2 | 56131.8 | 1.76 |
| 100 | 优化后 | 1.0 | 0.0 | False | 1.39 | 574.6 | 647.1 | 667.1 | 72.11 |

- 断言：基线/优化后均 `exactly_one_success=true`、`zero_oversell=true`；优化后各并发 5xx=0。50 并发 P99 由 27449.3 ms 降至 394.4 ms；100 并发 P99 由 56131.8 ms 降至 667.1 ms。

### 6.2 场景 B 分散座位高频写

| 并发 | 版本 | 请求数 | 请求TPS | 操作TPS | P50 ms | P95 ms | P99 ms | 5xx | 成功率 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 基线 | 340.0 | 57.73 | 33.96 | 91.8 | 926.2 | 3009.1 | 0.0 | 1.000 |
| 20 | 优化后 | 340.0 | 125.49 | 73.82 | 138.3 | 210.4 | 246.0 | 0.0 | 1.000 |
| 50 | 基线 | 141.0 | 2.50 | 1.76 | 27571.8 | 28223.6 | 55000.0 | 76.0 | 0.461 |
| 50 | 优化后 | 170.0 | 94.43 | 55.55 | 329.3 | 631.7 | 661.8 | 0.0 | 1.000 |

- 20 并发：请求 TPS 57.73→125.49（+117.4%），操作 TPS 33.96→73.82，5xx 0→0；P50 因 FIFO 公平排队从 91.8ms 变为 138.3ms，但 P95 926.2→210.4ms、P99 3009.1→246.0ms。写入吞吐未退化（20并发提升，50并发数量级提升）。
- 50 并发：请求 TPS 2.50→94.43（+3683.3%），5xx 中位 76.0→0.0；基线因失败中止下游取消/签到，请求数 141 vs 优化后 170，故该档以 TPS/成功率/尾延迟为主。

### 6.3 场景 C 读写混合 + sweep/export 干扰（50并发）

| 指标 | 基线中位 | 优化后中位 | 变化 |
| --- | --- | --- | --- |
| 请求数 | 155.0 | 1330.0 | +758.1% |
| 总 TPS | 5.06 | 100.65 | +1890.8% |
| 读/写占比 | 67.7% / 32.3% | 70.8% / 29.2% | 约70/30一致 |
| P50 ms | 545.9 | 198.1 | -63.7% |
| P95 ms | 27942.1 | 1430.4 | -94.9% |
| P99 ms | 29081.8 | 1614.8 | -94.4% |
| max ms | 29409.6 | 1952.5 | -93.4% |
| 5xx 中位 | 40.0 | 0.0 | 清零 |
| sweep 耗时中位 ms | 28404.6 | 2117.8 | -92.5% |
| export 耗时中位 ms | 24893.6 | 8068.1 | -67.6% |
| export 行数 | 10000.0 | 10000.0 | 10000行不变 |

- 优化后 sweep 每轮摘要均为 `no_show=20, waitlist_expired=176`（与基线同口径），逐秒分桶见 `scenario_c_per_second.csv`；基线尾刺集中在约第 28~30 秒（锁等待释放/饥饿），优化后毛刺显著收敛但仍受“导出 10,000 行查询+序列化”与后台子进程写竞争影响（单跑对照见 6.5，可区分纯 SQL/持锁耗时与排队饥饿时间）。

### 6.4 场景 D 运营分析：基线 vs 优化冷缓存 vs 优化热缓存 / ETag 304

| 并发 | 窗口天 | 基线 QPS/P50/P99(ms) | 冷缓存 QPS/P50/P99(ms) | 热缓存 QPS/P50/P99(ms) | 冷QPS变化 | 热QPS变化 |
| --- | --- | --- | --- | --- | --- | --- |
| 5 | 7 | 22.95 / 200.4 / 222.8 | 80.16 / 48.6 / 62.6 | 102.67 / 30.4 / 58.2 | +249.3% | +347.4% |
| 5 | 30 | 9.52 / 508.3 / 550.4 | 38.11 / 115.7 / 146.4 | 95.34 / 36.8 / 59.2 | +300.3% | +901.5% |
| 5 | 90 | 3.70 / 1348.1 / 1488.7 | 18.49 / 253.3 / 278.3 | 80.86 / 43.0 / 75.6 | +399.5% | +2085.0% |
| 15 | 7 | 26.23 / 517.6 / 661.7 | 70.41 / 185.0 / 240.4 | 144.28 / 74.9 / 133.8 | +168.5% | +450.2% |
| 15 | 30 | 9.99 / 1457.8 / 1668.1 | 31.21 / 462.4 / 552.2 | 132.59 / 79.2 / 122.2 | +212.4% | +1227.1% |
| 15 | 90 | 3.60 / 4149.5 / 4542.4 | 12.50 / 1158.2 / 1402.8 | 99.46 / 111.2 / 201.1 | +247.2% | +2662.8% |

- 冷缓存（仅索引+SQL 优化）已消除全部 19 处 SCAN 并合并重复扫描；热缓存（TTL=30s 命中）进一步消除重复 SQL；ETag/If-None-Match 304 探针（15并发，全部 304）：

| 窗口天 | QPS中位 | P50 ms | P95 ms | P99 ms | 304 数/轮 |
| --- | --- | --- | --- | --- | --- |
| 7 | 146.33 | 77.4 | 136.3 | 139.5 | 90.0 |
| 30 | 142.70 | 90.8 | 141.3 | 152.6 | 90.0 |
| 90 | 119.10 | 108.9 | 158.2 | 184.2 | 90.0 |

### 6.5 无并发干扰单跑基线 vs 优化后（worktree `3bc30ca` 对照）

| 单跑项 | 基线(3bc30ca) | 优化后 | 对比/说明 |
| --- | --- | --- | --- |
| export_csv 10,000 行总耗时 ms | 986.3 | 1094.1 | +10.9%；写锁内仅剩审计短事务 |
| export_csv 数据行数 | 10000 | 10000 | 同口径一致 |
| export_csv 审计写锁 hold_total_ms | 不可观测（无埋点） | 2.431 | 优化后 DB LockMetrics 实测 |
| run_timeout_sweep 总耗时 ms | 781.2 | 734.1 | -6.0%；摘要均为 no_show=20, waitlist_expired=176 |

> 结论（如实说明）：`export_csv` 单跑总耗时由 986.3ms 变为 1094.1ms（约 +10.9%，同一数量级，主要受 10,000 行查询与 CSV 序列化支配，并包含拆分后多一次连接/审计短事务开销），但写锁持锁时长被压缩到单次审计事务（实测 2.431ms），在并发干扰下才体现为显著尾延迟收益；`run_timeout_sweep` 通过只读预筛 + 分批短事务，单跑耗时接近基线且无长写锁，并发干扰下 sweep 耗时大幅降低。

### 6.6 authenticate() fresh/stale 探针（20并发只读）

| 会话状态 | 版本 | QPS | P50 ms | P95 ms | P99 ms | 非200 |
| --- | --- | --- | --- | --- | --- | --- |
| fresh | 基线 | 69.08 | 115.9 | 138.2 | 143.7 | 0.0 |
| fresh | 优化后 | 65.47 | 133.3 | 153.7 | 155.9 | 0.0 |
| stale | 基线 | 52.75 | 175.5 | 208.8 | 217.9 | 0.0 |
| stale | 优化后 | 50.79 | 180.1 | 219.1 | 232.2 | 0.0 |

- stale 相对 fresh 的 P50 额外开销：基线 59.6 ms → 优化后 46.8 ms（短 busy_timeout 续期遇忙跳过；单条 JOIN 查询）。
- 如实说明：本次 3 轮探针中优化后绝对 P50（fresh 133.3ms / stale 180.1ms）略高于基线（115.9ms / 175.5ms），该探针受主机调度噪声影响较大，绝对延迟收益不明显；但 stale 额外续期开销下降，且单元测试验证写锁被占用时续期在 75ms 内跳过、不阻塞请求且无 5xx。

## 7. 回归测试结果、适用边界与演进路径

### 7.1 回归测试

- 后端 `pytest`：**520 passed, 1 skipped, 0 failed**（新增性能优化专项测试 10 条；阶段一基线为 510 passed / 1 skipped，其中 3 处 Schema v5 断言因迁移 v6 更新为 v6）。
- 前端 `node --test tests/*.test.cjs`：**39 passed, 0 failed, 0 skipped**（`system_ui.test.cjs` 的系统页 schema 版本断言同步更新为 v6）。

### 7.2 适用边界

- 异步写门闸仅覆盖**单进程内 HTTP 请求**；多进程/多实例、scheduler 线程及 CLI sweep 仍依赖 SQLite `BEGIN IMMEDIATE` + busy_timeout 提供跨进程串行写保护。若横向扩展多 worker，需要外部写协调（如 PostgreSQL/队列）。
- 运营分析 TTL 缓存与 ETag 为**进程内、每实例独立**；TTL 内最多返回 30s 前数据，写请求通过 `AppContext.engine(write=True)` 清理本进程缓存；多实例部署需共享缓存/主动失效。
- SQLite 仍是单写者模型；本轮优化解决的是锁饥饿、长写事务、N+1 与扫描，写入绝对吞吐仍受单写锁与单机磁盘/事务提交约束。
- 场景 B 的 P50 延迟在低并发因 FIFO 公平排队高于基线的乱序抢占，但 P95/P99 与 20/50 并发 TPS 显著改善，且消除了 503 与锁超时。

### 7.3 向 PostgreSQL + Redis 的演进路径

1. **存储层迁移 PostgreSQL**：连接池（asyncpg/SQLAlchemy）、行级锁/`SELECT ... FOR UPDATE` 或 advisory lock 替代全库单写锁；热点单座唯一性可用 `reservation_slots(seat_id,date,slot)` 唯一约束/部分唯一索引延续；事务隔离与并发写吞吐得到数量级提升。
2. **Redis 承担热点与共享状态**：运营分析结果 TTL 缓存与 ETag 版本号跨实例共享；会话 `last_seen_at` 续期节流与限流器放入 Redis（滑动窗口），避免数据库写放大；候补通知/后台 sweep 使用分布式锁或队列分片。
3. **保留安全/审计契约**：`audit_logs` 继续 Append-Only（数据库权限/触发器或写入专用角色），导出拒绝留痕通过事务性 outbox/审计写入保证；M-04 顺序在应用服务层与数据库约束双重保障。
4. **迁移路线**：先以兼容 Schema 与仓储接口（`storage/repository.py` / `domain/ports.py`）落地 PostgreSQL 适配器，用本压测套件同口径回归，再引入 Redis 缓存/会话/限流，最后逐步拆出后台 sweep 与导出 worker。

## 8. 附录

### 8.1 `git diff --stat`

```text
src/seat_reservation/api/deps.py                  |  30 +-
 src/seat_reservation/api/routes/admin_routes.py   | 172 +++++++--
 src/seat_reservation/cli.py                       |   5 +-
 src/seat_reservation/config.py                    |   4 +
 src/seat_reservation/domain/engine.py             | 417 +++++++++++++++++++---
 src/seat_reservation/service/auth.py              |  33 +-
 src/seat_reservation/service/container.py         |  65 +++-
 src/seat_reservation/service/scheduler.py         |  16 +-
 src/seat_reservation/storage/analytics_queries.py | 275 +++++++++-----
 src/seat_reservation/storage/database.py          | 169 ++++++++-
 src/seat_reservation/storage/migrations.py        |  29 +-
 src/seat_reservation/storage/repository.py        | 111 ++++++
 src/seat_reservation/web/app.js                   |   2 +-
 tests/system_ui.test.cjs                          |  12 +-
 tests/test_resource_lifecycle.py                  |  10 +-
 tests/test_system_api.py                          |   6 +-
 16 files changed, 1138 insertions(+), 218 deletions(-)
```

`git status --short`（未跟踪 `benchmarks/` 为本轮新增压测套件与结果）：

```text
M src/seat_reservation/api/deps.py
 M src/seat_reservation/api/routes/admin_routes.py
 M src/seat_reservation/cli.py
 M src/seat_reservation/config.py
 M src/seat_reservation/domain/engine.py
 M src/seat_reservation/service/auth.py
 M src/seat_reservation/service/container.py
 M src/seat_reservation/service/scheduler.py
 M src/seat_reservation/storage/analytics_queries.py
 M src/seat_reservation/storage/database.py
 M src/seat_reservation/storage/migrations.py
 M src/seat_reservation/storage/repository.py
 M src/seat_reservation/web/app.js
 M tests/system_ui.test.cjs
 M tests/test_resource_lifecycle.py
 M tests/test_system_api.py
?? benchmarks/
?? docs/performance/
?? tests/test_performance_optimizations.py
```

### 8.2 复现命令

```powershell
# 回归测试
C:/Users/Duck/anaconda3/envs/seat/python.exe -m pytest -q
node --test tests/*.test.cjs
# 优化后全套压测（同脚本/种子/并发/3轮）
$env:SEAT_BENCH_RESULTS_DIR = "<repo>/benchmarks/results/optimized"
C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/run_all.py --seed 20261216
C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/run_optimized_extras.py
# 图表与报告
C:/Users/Duck/anaconda3/python.exe benchmarks/generate_charts.py
C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/generate_report.py
```

精确执行命令与返回码/耗时见 `benchmarks/results/baseline/run_manifest.json`、`benchmarks/results/optimized/run_manifest.json`、`benchmarks/results/optimized/extras_manifest.json`。

### 8.3 关键指标 → 原始 JSON/CSV 路径与字段核对表

| 报告指标 | 原始文件（相对 `benchmarks/results/`） | 字段路径 |
| --- | --- | --- |
| 环境/版本 | optimized/environment.json | os / cpu / memory_total_gib / python / sqlite / fastapi / uvicorn / app_version |
| 数据集规模/种子/日期 | optimized/dataset.json | seed / counts.* / dates.* / export_range.* |
| 场景 A 全部指标 | baseline 与 optimized 的 scenario_a.json | medians[].{concurrency,success_201_median,http_5xx_median,oversold_any,wall_seconds_median,p50_ms_median,p95_ms_median,p99_ms_median,qps_median}; assertions.*; rounds[].db_occupancy.* |
| 场景 B 全部指标 | baseline 与 optimized 的 scenario_b.json | medians[].{concurrency,requests_median,request_tps_median,ops_tps_median,p50_ms_median,p95_ms_median,p99_ms_median,http_5xx_median,success_rate_all_requests_median}; rounds[].by_kind.* / db_state.* |
| 场景 C 全部指标 | baseline 与 optimized 的 scenario_c.json | medians.{requests_median,request_tps_median,read_ratio_median,write_ratio_median,p50/p95/p99/max_ms_median,http_5xx_median,sweep_duration_ms_median,export_latency_ms_median,export_rows_median}; rounds[].timeline.sweep/export |
| 场景 C 逐秒分桶 | baseline 与 optimized 的 scenario_c_per_second.csv | round, second, requests, p50_ms, p95_ms, p99_ms, max_ms, errors_5xx, interference |
| 场景 D 热缓存 | optimized/scenario_d.json | medians[].{concurrency,window_days,qps_median,p50/p95/p99_ms_median,http_5xx_median} |
| 场景 D 冷缓存 | optimized/scenario_d_cold.json | 同 scenario_d.json（analytics_cache_ttl_override=0） |
| ETag 304 | optimized/etag_304_probe.json | medians[].{window_days,qps_median,p50/p95/p99_ms_median,status_304_median} |
| EXPLAIN SCAN 数量/明细 | baseline 与 optimized 的 explain_query_plan.json | total_queries, scan_queries, results[].{id,source,plan,has_scan,scan_details} |
| 单跑 export/sweep | optimized/single_run_baseline.json / single_run_optimized.json | export_csv.{latency_ms,data_rows,bytes,lock_metrics_delta}; run_timeout_sweep.{duration_ms,returncode,summary} |
| authenticate 探针 | baseline 与 optimized 的 auth_touch_probe.json | medians.{fresh,stale}.{qps_median,p50_ms_median,p95_ms_median,p99_ms_median} |
| 回归测试计数 | optimized/regression_summary.json | pytest.{passed,skipped,failed}; node.{pass,fail,skipped} |

> 数据完整性备注：阶段二一次索引对照实验曾误覆盖 `benchmarks/results/baseline/scenario_b.*`，已使用原始快照 `3bc30ca` 的独立 worktree + 同种子/同脚本重跑恢复基线 B 原始 JSON/CSV，并同步重跑基线单跑对照 `single_run_baseline.json`；本报告所有基线数字均读取自恢复后的落盘文件。

