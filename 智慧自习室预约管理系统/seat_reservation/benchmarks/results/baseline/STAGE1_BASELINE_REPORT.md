# 阶段一基线压测报告（自动生成）

- 数据集生成时间：2026-12-17 14:32:43
- 随机种子：`20261216`
- 原始结果目录：`benchmarks/results/baseline/`
- 精确命令清单：`benchmarks/results/baseline/run_manifest.json`

## 1. 软硬件与版本环境

| 项 | 值 |
| --- | --- |
| 操作系统 | Windows-11-10.0.26300-SP0 |
| CPU | Intel(R) Core(TM) i9-14900HX (32 逻辑核) |
| 内存 | 31.8 GiB（可用 18.09 GiB @采集时） |
| Python | 3.12.16 |
| SQLite | 3.55.0 |
| FastAPI / Uvicorn | 0.115.6 / 0.34.0 |
| Pydantic / httpx | 2.10.4 / 0.28.1 |
| 应用版本 / Schema | 3.1.0 / v5（journal_mode=wal） |
| 数据集完整性 | integrity_check=ok, foreign_key_issues=0 |

## 2. 压测数据集

| 表 | 行数 |
| --- | --- |
| users | 5026 |
| rooms | 20 |
| seats | 1000 |
| reservations | 50000 |
| reservation_slots | 8000 |
| violations | 1500 |
| credit_logs | 3000 |
| waitlist | 2000 |
| complaints | 600 |
| reviews | 4000 |
| audit_logs | 10000 |
| sessions | 5020 |

- 分配：历史 120 天 46000 条；今日活跃 1000；今日可签到 pending 300；今日到期 pending 20；未来 pending 2680；总 reservations=50000。
- 目标日期：today=2026-12-17，hot-seat/scattered bench_day=2026-12-20，混合场景备用日=2026-12-21；导出窗口 2026-10-26~2026-11-20（10000 行）。
- 会话预置：students=5020 条 sessions（5000 学生 + 20 管理员）；每轮复制库时刷新 `last_seen_at`，`authenticate()` 续期成本由独立探针单独测量。

## 3. 场景 A：热点单座秒杀

| 并发 | 成功201(中位) | 5xx(中位) | 超卖 | 墙钟s(中位) | P50 ms | P95 ms | P99 ms | QPS |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 1 | 0 | False | 0.53 | 149.49 | 325.2 | 358.28 | 37.57 |
| 50 | 1 | 38 | False | 27.74 | 27327.69 | 27444.18 | 27449.28 | 1.8 |
| 100 | 1 | 76 | False | 56.92 | 55532.94 | 55890.22 | 56131.84 | 1.76 |

- 断言：`{"all_rounds_exactly_one_success": true, "all_rounds_zero_oversell": true, "any_oversold": false}`
- 并发 20 第1轮：status={'201': 1, '409': 19}, conflict={'SEAT_OCCUPIED/BR-11': 19}, 5xx=0, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 20 第2轮：status={'201': 1, '409': 19}, conflict={'SEAT_OCCUPIED/BR-11': 19}, 5xx=0, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 20 第3轮：status={'201': 1, '409': 19}, conflict={'SEAT_OCCUPIED/BR-11': 19}, 5xx=0, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 50 第1轮：status={'201': 1, '409': 11, '503': 38}, conflict={'SEAT_OCCUPIED/BR-11': 11, 'STORAGE_UNAVAILABLE': 38}, 5xx=38, server_log={'database_is_locked_log_lines': 38, 'storage_unavailable_log_lines': 38, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 50 第2轮：status={'201': 1, '409': 12, '503': 37}, conflict={'SEAT_OCCUPIED/BR-11': 12, 'STORAGE_UNAVAILABLE': 37}, 5xx=37, server_log={'database_is_locked_log_lines': 37, 'storage_unavailable_log_lines': 37, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 50 第3轮：status={'201': 1, '409': 10, '503': 39}, conflict={'SEAT_OCCUPIED/BR-11': 10, 'STORAGE_UNAVAILABLE': 39}, 5xx=39, server_log={'database_is_locked_log_lines': 39, 'storage_unavailable_log_lines': 39, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 100 第1轮：status={'201': 1, '409': 23, '503': 76}, conflict={'SEAT_OCCUPIED/BR-11': 23, 'STORAGE_UNAVAILABLE': 76}, 5xx=76, server_log={'database_is_locked_log_lines': 76, 'storage_unavailable_log_lines': 76, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 100 第2轮：status={'201': 1, '409': 24, '503': 75}, conflict={'SEAT_OCCUPIED/BR-11': 24, 'STORAGE_UNAVAILABLE': 75}, 5xx=75, server_log={'database_is_locked_log_lines': 75, 'storage_unavailable_log_lines': 75, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots
- 并发 100 第3轮：status={'201': 1, '409': 22, '503': 77}, conflict={'SEAT_OCCUPIED/BR-11': 22, 'STORAGE_UNAVAILABLE': 77}, 5xx=77, server_log={'database_is_locked_log_lines': 77, 'storage_unavailable_log_lines': 77, 'status_500_log_lines': 0, 'status_503_log_lines': 0}, db_occ=1 条预约/2 slots

## 4. 场景 B：分散座位高频写入（预约 + 取消 + 扫码签到）

| 并发 | 请求数(中位) | 请求TPS | 操作TPS | P50 ms | P95 ms | P99 ms | 5xx(中位) | 成功率(中位) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | 340 | 57.73 | 33.96 | 91.77 | 926.19 | 3009.12 | 0 | 1 |
| 50 | 141 | 2.5 | 1.76 | 27571.83 | 28223.59 | 54999.96 | 76 | 0.46 |

并发 20 分类型（取各轮代表值/中位）：
| 类型 | 每轮次数 | P50 ms | P95 ms | P99 ms | 状态分布 | 错误码 |
| --- | --- | --- | --- | --- | --- | --- |
| cancel_reservation | 80 | 88.71 | 214.19 | 1368.34 | {'200': 80} | {} |
| check_in_qr | 60 | 85.73 | 369.41 | 933.5 | {'200': 60} | {} |
| create_reservation | 200 | 94.89 | 1323.66 | 3130.88 | {'201': 200} | {} |

并发 50 分类型（取各轮代表值/中位）：
| 类型 | 每轮次数 | P50 ms | P95 ms | P99 ms | 状态分布 | 错误码 |
| --- | --- | --- | --- | --- | --- | --- |
| cancel_reservation | 11 | 340.11 | 28045.62 | 28045.62 | {'200': 10, '503': 1} | {'STORAGE_UNAVAILABLE': 1} |
| check_in_qr | 30 | 27479.12 | 27937.79 | 54853 | {'200': 18, '503': 12} | {'STORAGE_UNAVAILABLE': 12} |
| create_reservation | 100 | 27607.62 | 28223.59 | 54999.96 | {'201': 35, '503': 65} | {'STORAGE_UNAVAILABLE': 65} |
- 并发 20 第1轮：ops=200, requests=340, 墙钟=5.1519s, db_state={'bench_day_reservations': 200, 'bench_day_slot_rows': 240, 'today_in_use_after_checkins': 760}, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
- 并发 20 第2轮：ops=200, requests=340, 墙钟=6.2235s, db_state={'bench_day_reservations': 200, 'bench_day_slot_rows': 240, 'today_in_use_after_checkins': 760}, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
- 并发 20 第3轮：ops=200, requests=340, 墙钟=5.8897s, db_state={'bench_day_reservations': 200, 'bench_day_slot_rows': 240, 'today_in_use_after_checkins': 760}, server_log={'database_is_locked_log_lines': 0, 'storage_unavailable_log_lines': 0, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
- 并发 50 第1轮：ops=100, requests=141, 墙钟=56.4878s, db_state={'bench_day_reservations': 35, 'bench_day_slot_rows': 50, 'today_in_use_after_checkins': 718}, server_log={'database_is_locked_log_lines': 78, 'storage_unavailable_log_lines': 78, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
- 并发 50 第2轮：ops=100, requests=146, 墙钟=57.1473s, db_state={'bench_day_reservations': 43, 'bench_day_slot_rows': 60, 'today_in_use_after_checkins': 719}, server_log={'database_is_locked_log_lines': 71, 'storage_unavailable_log_lines': 71, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
- 并发 50 第3轮：ops=100, requests=141, 墙钟=56.8612s, db_state={'bench_day_reservations': 41, 'bench_day_slot_rows': 62, 'today_in_use_after_checkins': 714}, server_log={'database_is_locked_log_lines': 76, 'storage_unavailable_log_lines': 76, 'status_500_log_lines': 0, 'status_503_log_lines': 0}

## 5. 场景 C：70%读+30%写 + sweep/export 干扰（并发 50）

| 指标 | 中位值 |
| --- | --- |
| 请求数 | 155 |
| 总TPS | 5.06 |
| 读TPS / 写TPS | 3.419 / 1.636 |
| 读占比 / 写占比 | 0.6774 / 0.3226 |
| P50 / P95 / P99 / max ms | 545.888 / 27942.097 / 29081.785 / 29409.643 |
| 5xx(中位) | 40 |
| run_timeout_sweep 耗时(中位) | 28404.632 ms |
| export_csv 耗时(中位) | 24893.612 ms |
| export_csv 行数(中位) | 10000 |
- 第1轮：requests=155 (读105/写50), 墙钟=30.7105s, status={'200': 105, '201': 10, '503': 40}, 5xx=40, server_log={'database_is_locked_log_lines': 40, 'storage_unavailable_log_lines': 40, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
  - sweep: rc=0, duration=28670.814ms, summary={'no_show': 20, 'away_timeout': 0, 'late_checkout': 0, 'waitlist_expired': 176, 'seat_blocks_expired': 0, 'resource_unavailable': 0, 'reminders': 0}, stderr_tail=[]
  - export: status=200, latency=25005.374ms, bytes=1089547, rows=10000
  - 尾延迟峰值桶：第30秒 requests=3 P99=29627.589ms max=29627.589ms interference=sweep+export
- 第2轮：requests=155 (读105/写50), 墙钟=30.5607s, status={'200': 105, '201': 10, '503': 40}, 5xx=40, server_log={'database_is_locked_log_lines': 40, 'storage_unavailable_log_lines': 40, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
  - sweep: rc=0, duration=28311.499ms, summary={'no_show': 20, 'away_timeout': 0, 'late_checkout': 0, 'waitlist_expired': 176, 'seat_blocks_expired': 0, 'resource_unavailable': 0, 'reminders': 0}, stderr_tail=[]
  - export: status=200, latency=24809.545ms, bytes=1089547, rows=10000
  - 尾延迟峰值桶：第30秒 requests=3 P99=29409.643ms max=29409.643ms interference=sweep
- 第3轮：requests=154 (读104/写50), 墙钟=30.4601s, status={'200': 104, '201': 12, '503': 38}, 5xx=38, server_log={'database_is_locked_log_lines': 38, 'storage_unavailable_log_lines': 38, 'status_500_log_lines': 0, 'status_503_log_lines': 0}
  - sweep: rc=0, duration=28404.632ms, summary={'no_show': 20, 'away_timeout': 0, 'late_checkout': 0, 'waitlist_expired': 176, 'seat_blocks_expired': 0, 'resource_unavailable': 0, 'reminders': 0}, stderr_tail=[]
  - export: status=200, latency=24893.612ms, bytes=1089547, rows=10000
  - 尾延迟峰值桶：第30秒 requests=1 P99=29359.818ms max=29359.818ms interference=sweep

## 6. 场景 D：运营分析高频读

| 并发 | 窗口(天) | QPS | P50 ms | P95 ms | P99 ms | max ms | 5xx(中位) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 5 | 7 | 22.95 | 200.41 | 218.53 | 222.79 | 222.79 | 0 |
| 5 | 30 | 9.52 | 508.25 | 549.2 | 550.37 | 550.37 | 0 |
| 5 | 90 | 3.7 | 1348.08 | 1480.46 | 1488.65 | 1488.65 | 0 |
| 15 | 7 | 26.23 | 517.59 | 644.36 | 661.66 | 661.66 | 0 |
| 15 | 30 | 9.99 | 1457.84 | 1624.56 | 1668.06 | 1668.06 | 0 |
| 15 | 90 | 3.6 | 4149.54 | 4504.88 | 4542.45 | 4542.45 | 0 |

## 7. authenticate() 会话续期探针（20 并发只读 GET /api/reservations）

| 会话状态 | QPS | P50 ms | P95 ms | P99 ms | max ms | touch失败行(中位) | 非200(中位) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| fresh | 69.08 | 115.88 | 138.17 | 143.68 | 143.68 | 0 | 0 |
| stale | 52.75 | 175.48 | 208.81 | 217.85 | 217.85 | 0 | 0 |

## 8. EXPLAIN QUERY PLAN 中的 SCAN 清单

- 共检查 31 条查询，其中 19 条出现 SCAN。

- `analytics_kpi_main` (storage/analytics_queries.py:build_range_summary (main KPI)): SCAN r
- `analytics_daily_summary` (storage/analytics_queries.py:_daily_summary): SCAN r USING INDEX ix_reservations_seat_date
- `analytics_peak_hours` (storage/analytics_queries.py:_peak_hours): SCAN r
- `analytics_violation_trend` (storage/analytics_queries.py:_violation_trend): SCAN v
- `analytics_rating_distribution` (storage/analytics_queries.py:_rating_distribution): SCAN rv
- `analytics_waitlist_funnel` (storage/analytics_queries.py:_waitlist_funnel): SCAN w USING COVERING INDEX ix_waitlist_slot
- `analytics_complaint_sla_status` (storage/analytics_queries.py:_complaint_sla (status aggregation)): SCAN c USING INDEX ix_complaints_status
- `analytics_complaint_sla_avg` (storage/analytics_queries.py:_complaint_sla (avg hours/rating)): SCAN c
- `sweep_due_waitlist` (domain/engine.py:run_timeout_sweep -> repository.due_waitlist): SCAN waitlist
- `sweep_expire_seat_blocks` (domain/engine.py:run_timeout_sweep -> repository.expire_seat_blocks): SCAN seat_blocks
- `export_complaints` (storage/export_queries.py:complaint_rows): SCAN c
- `export_blacklist` (storage/export_queries.py:blacklist_rows): SCAN b
- `export_credit_logs` (storage/export_queries.py:credit_log_rows): SCAN cl USING INDEX ix_credit_user_time
- `export_waitlist` (storage/export_queries.py:waitlist_rows): SCAN w
- `export_reservations_count` (storage/repository.py:list_reservations (export count)): SCAN r
- `export_reservations_select` (storage/repository.py:list_reservations (export rows + limit/offset)): SCAN r USING INDEX ix_reservations_start
- `hotspot_seat_views_occupied` (storage/repository.py:seat_views (GET /api/seats occupancy lookup)): SCAN sl
- `hotspot_seat_views_blocks` (storage/repository.py:seat_views (active seat blocks lookup)): SCAN seat_blocks
- `hotspot_export_violations_select` (storage/repository.py:list_violations (violations export)): SCAN v USING INDEX ix_violations_user

## 9. 运行命令与产物清单

- `generate_dataset` rc=0 duration=4.928s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\generate_dataset.py --seed 20261216 --meta-path C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json`
- `explain_query_plan` rc=0 duration=0.167s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\explain_queries.py --db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json`
- `auth_touch_probe` rc=0 duration=12.333s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\probe_auth_touch.py --base-db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json --work-dir C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\work\auth_touch_probe`
- `scenario_a_hot_seat` rc=0 duration=274.789s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\scenario_a_hot_seat.py --base-db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json --work-dir C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\work`
- `scenario_b_scattered_writes` rc=0 duration=197.323s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\scenario_b_scattered_writes.py --base-db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json --work-dir C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\work`
- `scenario_c_mixed_interference` rc=0 duration=103.754s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\scenario_c_mixed.py --base-db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json --work-dir C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\work`
- `scenario_d_analytics_reads` rc=0 duration=199.813s：`C:\Users\Duck\anaconda3\envs\seat\python.exe C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\scenario_d_analytics.py --base-db C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\benchmark_base.db --meta C:\Users\Duck\Downloads\seat_reservations-main\seat_reservations-main\智慧自习室预约管理系统\seat_reservation\benchmarks\results\baseline\dataset.json --work-dir C:\Users\Duck\AppData\Local\Temp\seat_perf_bench_4mgn4lfd\work`

落盘文件：
- `benchmarks/results/baseline/STAGE1_BASELINE_REPORT.md`
- `benchmarks/results/baseline/auth_touch_probe.json`
- `benchmarks/results/baseline/auth_touch_probe_requests.csv`
- `benchmarks/results/baseline/auth_touch_probe_summary.json`
- `benchmarks/results/baseline/baseline_summary.json`
- `benchmarks/results/baseline/dataset.json`
- `benchmarks/results/baseline/environment.json`
- `benchmarks/results/baseline/explain_query_plan.csv`
- `benchmarks/results/baseline/explain_query_plan.json`
- `benchmarks/results/baseline/run_manifest.json`
- `benchmarks/results/baseline/scenario_a.json`
- `benchmarks/results/baseline/scenario_a_requests.csv`
- `benchmarks/results/baseline/scenario_a_summary.json`
- `benchmarks/results/baseline/scenario_b.json`
- `benchmarks/results/baseline/scenario_b_requests.csv`
- `benchmarks/results/baseline/scenario_b_summary.json`
- `benchmarks/results/baseline/scenario_c.json`
- `benchmarks/results/baseline/scenario_c_per_second.csv`
- `benchmarks/results/baseline/scenario_c_requests.csv`
- `benchmarks/results/baseline/scenario_c_summary.json`
- `benchmarks/results/baseline/scenario_d.json`
- `benchmarks/results/baseline/scenario_d_requests.csv`
- `benchmarks/results/baseline/scenario_d_summary.json`
- `benchmarks/results/baseline/server_logs/auth_touch_fresh_r0.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_fresh_r1.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_fresh_r2.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_fresh_r3.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_stale_r1.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_stale_r2.server.log`
- `benchmarks/results/baseline/server_logs/auth_touch_stale_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c100_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c100_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c100_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c20_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c20_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c20_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c50_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c50_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_c50_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_warmup_100_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_warmup_20_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_a_warmup_50_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c20_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c20_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c20_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c50_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c50_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_c50_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_warmup_20_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_b_warmup_50_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_c_formal_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_c_formal_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_c_formal_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_c_warmup_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w30_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w30_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w30_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w7_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w7_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w7_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w90_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w90_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c15_w90_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w30_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w30_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w30_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w7_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w7_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w7_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w90_r1.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w90_r2.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_formal_c5_w90_r3.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_warmup_c5_w30_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_warmup_c5_w7_r0.server.log`
- `benchmarks/results/baseline/server_logs/scenario_d_warmup_c5_w90_r0.server.log`

## 10. 热点持锁判断与优化建议（按投入产出比排序；阶段一仅建议，未改动 src/）

红线约束：不得关闭 WAL/外键、不得将 synchronous 设为 OFF、不得移除 BEGIN IMMEDIATE 写保护、不得取消 reservation_slots 唯一约束、不得移除 audit_logs Append-Only 触发器。

| 优先级(ROI) | 优化项 | 涉及文件 | Schema 迁移 | 依据/做法/权衡 |
| --- | --- | --- | --- | --- |
| P0 | 解除同步依赖/事务线程池饥饿（高并发 503 与 27~56s 卡顿的主因） | api/deps.py（write_engine/read_engine 60-69）、api/app.py（create_app/lifespan）、storage/database.py（transaction 51-79） | 否 | 产物：场景 A/B/C 在 50/100 并发出现 27~56s 停顿与 38~78 个 503，20 并发正常，阈值贴近 anyio 默认 40 线程。方向：在应用启动时调高/隔离 anyio 线程池容量，或改用异步写队列/让持锁请求的后续执行不被阻塞在 BEGIN IMMEDIATE 的同步依赖占满；保留 BEGIN IMMEDIATE。权衡：线程与连接数上升，需配合连接生命周期管理；写吞吐仍受单写锁限制。 |
| P0/P1 | export_csv 拆出写锁，CSV 序列化移到事务外 | api/routes/admin_routes.py（export_csv 584-633）、domain/engine.py（export_rows 3604-3644）、api/deps.py | 否 | 产物：场景 C 大区间导出固定 10,000 行，export_csv 中位耗时 24,893.6ms 且每轮 38~40 个 503。当前路由依赖 write_engine，在写事务内查询+格式化 CSV+写审计。方向：用只读事务取数→事务外序列化/流式响应→独立短写事务记录方式保持审计留痕。权衡：成功审计落库与查询之间存在短窗口，失败补偿与响应流式化需设计。 |
| P1 | run_timeout_sweep 缩短持锁：批量预筛 + 消除 N+1 + 分批短事务 | domain/engine.py（run_timeout_sweep 1709-1843）、storage/repository.py（list_active_reservations 1050-1112、expire_seat_blocks 652、due_waitlist 1445）、service/scheduler.py（run_once 61-76） | 否 | 产物：场景 C 中位耗时 28,404.6ms，摘要 no_show=20、waitlist_expired=176；源码中整个扫描在单个 BEGIN IMMEDIATE 事务内，并对约 1000 条活跃预约逐条 get_seat/get_room/seat_block_overlaps（约 3000 次查询）且逐条通知/审计。方向：SQL 批量预筛候选、预加载座位/房间映射、按小批次独立短写事务提交（每批仍 BEGIN IMMEDIATE，依赖幂等重跑）；把纯读候选查询移出写锁。权衡：多次提交/失败后依赖下次幂等扫描；批次间资源状态可能变化，需在每批复核。 |
| P1 | 新增针对性索引（建议 Migration v6） | storage/migrations.py（新增 Migration(6,...) 与 LATEST_MIGRATION_VERSION=6） | 是（Schema 迁移） | 依据 SCAN 清单优先评估：reservations(date,status/start_slot/end_slot/checked_in_at 组合)、reservations(status,checkin_deadline)、reservations(status,away_deadline)、reservations(status,end_at)、reservations(status,start_at)；reservation_slots(date,slot,seat_id)；seat_blocks 部分索引 WHERE released_at IS NULL (end_at)/(start_at,end_at)；waitlist(status,confirm_deadline)、waitlist(date)；violations(occurred_at,id)、reviews(created_at)、complaints(created_at,id)、blacklist(created_at,id)、credit_logs(created_at,id)。权衡：高频写表（reservations/reservation_slots）索引带来写放大与库体积增长，建议只保留收益最高的子集并在迁移前后用本套件复测；不触碰任何既有唯一约束/触发器。 |
| P1/P2 | 运营分析查询合并，移除每房间循环与无用 JOIN | storage/analytics_queries.py（build_range_summary 349-425、_room_ranking 159-213、_daily_summary/_peak_hours 等）、storage/repository.py（analytics_range 2048） | 否 | 产物：场景 D 90 天窗口 15 并发 P50 4,149.5ms、QPS 3.6；5 并发 90 天 P50 1,348.1ms。build_range_summary 执行多条独立扫描查询，且 _room_ranking 对 20 个房间各做 2 条查询；room_id 为空时仍 JOIN seats。方向：room_id 为空跳过 JOIN seats；用条件聚合/CTE 合并 KPI、日汇总、峰值、房间统计；一次性 GROUP BY room 取座位数。权衡：SQL 复杂度上升，必须保持现有指标口径（METRIC_NOTES）与测试一致。 |
| P2 | authenticate() 续期降频与查询合并 | service/auth.py（authenticate 240-285，重点 249-278） | 否 | 产物：探针显示 20 并发只读请求在 stale 会话下 P50 175.5ms vs fresh 115.9ms（约 +51%），QPS 52.75 vs 69.08（约 -24%）；源码中每个请求先做 read 事务（SELECT sessions + SELECT users 两次查询），超过 120s 未活跃即另起 BEGIN IMMEDIATE UPDATE sessions。方向：sessions JOIN users 单查询；对续期做进程内节流/后台批量落库（保留 idle 30 分钟与绝对 8 小时语义、续期失败不阻断请求）。权衡：多实例/重启会丢内存节流状态，空闲判定可能有有限偏差；需限定最大延迟并测试。 |
| P2/P3 | 连接创建与 PRAGMA 开销复用（保留现有安全 PRAGMA） | storage/database.py（_configure 25-33、connect 41-49、transaction 51-79）、service/auth.py、api/deps.py | 否 | 每个请求多次新建/关闭 SQLite 连接并执行 4 条 PRAGMA（认证读、可能的 touch、业务读/写）；可评估每线程持久连接或请求级单连接复用，并在保留 WAL/foreign_keys=ON/synchronous=NORMAL 的前提下调优 cache_size、wal_autocheckpoint、journal_size_limit、busy_timeout。权衡：连接/事务清理复杂度和泄漏风险，多线程/多进程下需谨慎；先以本套件验证收益。 |
| P2 | 重试退避去同步化与写队列导流 | storage/database.py（transaction 58-69，每次 5 次尝试、busy_timeout=5000、sleep 0.02*(attempt+1)） | 否 | 当前重试无抖动且每轮阻塞最长 5s，最坏约 25s 才返回 503，高并发下形成同步重试潮。可在保留 BEGIN IMMEDIATE 前提下引入随机抖动/应用层串行写队列/按 SLO 选择快速失败。权衡：更长等待与更早 503 的取舍依赖业务 SLO；单独改退避只改变失败时延，需与 P0 线程池修复和索引/拆锁一起评估。 |
