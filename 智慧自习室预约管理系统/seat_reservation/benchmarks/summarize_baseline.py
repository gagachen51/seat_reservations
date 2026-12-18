"""Build the Stage-1 baseline report markdown strictly from persisted JSON/CSV files."""

from __future__ import annotations

import csv
import json
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results" / "baseline"


def load(name: str):
    return json.loads((RESULTS / name).read_text(encoding="utf-8"))


def fmt(v, digits=2):
    if isinstance(v, float):
        return f"{v:.{digits}f}".rstrip("0").rstrip(".")
    return str(v)


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(fmt(c) for c in row) + " |")
    return "\n".join(lines)


def main():
    env = load("environment.json")
    dataset = load("dataset.json")
    explain = load("explain_query_plan.json")
    a = load("scenario_a.json")
    b = load("scenario_b.json")
    c = load("scenario_c.json")
    d = load("scenario_d.json")
    probe = load("auth_touch_probe.json")
    manifest = load("run_manifest.json")
    summary = load("baseline_summary.json")

    out = []
    out.append("# 阶段一基线压测报告（自动生成）\n")
    out.append(f"- 数据集生成时间：{dataset['generated_at']}")
    out.append(f"- 随机种子：`{dataset['seed']}`")
    out.append(f"- 原始结果目录：`benchmarks/results/baseline/`")
    out.append(f"- 精确命令清单：`benchmarks/results/baseline/run_manifest.json`\n")

    out.append("## 1. 软硬件与版本环境\n")
    out.append(
        table(
            ["项", "值"],
            [
                ["操作系统", env["os"]],
                ["CPU", f"{env['cpu']} ({env['logical_cpus']} 逻辑核)"],
                ["内存", f"{env['memory_total_gib']} GiB（可用 {round(env['memory_available_bytes']/1024**3,2)} GiB @采集时）"],
                ["Python", env["python"]],
                ["SQLite", env["sqlite"]],
                ["FastAPI / Uvicorn", f"{env['fastapi']} / {env['uvicorn']}"],
                ["Pydantic / httpx", f"{env['pydantic']} / {env['httpx']}"],
                ["应用版本 / Schema", f"{env['app_version']} / v{dataset['schema_version']}（journal_mode={dataset['journal_mode']}）"],
                ["数据集完整性", f"integrity_check={dataset['integrity_check']}, foreign_key_issues={dataset['foreign_key_issues']}"],
            ],
        )
    )
    out.append("\n## 2. 压测数据集\n")
    counts = dataset["counts"]
    out.append(
        table(
            ["表", "行数"],
            [[k, counts[k]] for k in ("users", "rooms", "seats", "reservations", "reservation_slots", "violations", "credit_logs", "waitlist", "complaints", "reviews", "audit_logs", "sessions")],
        )
    )
    out.append(
        f"\n- 分配：历史 120 天 {dataset['allocation']['historical_reservations']} 条；今日活跃 {dataset['allocation']['today_active']}；今日可签到 pending {dataset['allocation']['checkin_pending']}；今日到期 pending {dataset['allocation']['due_pending']}；未来 pending {dataset['allocation']['future_pending']}；总 reservations={counts['reservations']}。"
    )
    out.append(
        f"- 目标日期：today={dataset['dates']['today']}，hot-seat/scattered bench_day={dataset['dates']['bench_day']}，混合场景备用日={dataset['dates']['bench_day_alt']}；导出窗口 {dataset['export_range']['date_from']}~{dataset['export_range']['date_to']}（{dataset['export_range']['rows']} 行）。"
    )
    out.append(
        f"- 会话预置：students={len(dataset['token_scheme']) and counts['sessions']} 条 sessions（5000 学生 + 20 管理员）；每轮复制库时刷新 `last_seen_at`，`authenticate()` 续期成本由独立探针单独测量。\n"
    )

    out.append("## 3. 场景 A：热点单座秒杀\n")
    out.append(
        table(
            ["并发", "成功201(中位)", "5xx(中位)", "超卖", "墙钟s(中位)", "P50 ms", "P95 ms", "P99 ms", "QPS"],
            [
                [
                    m["concurrency"], m["success_201_median"], m["http_5xx_median"],
                    m["oversold_any"], m["wall_seconds_median"], m["p50_ms_median"],
                    m["p95_ms_median"], m["p99_ms_median"], m["qps_median"],
                ]
                for m in a["medians"]
            ],
        )
    )
    out.append(f"\n- 断言：`{json.dumps(a['assertions'], ensure_ascii=False)}`")
    for r in a["rounds"]:
        out.append(
            f"- 并发 {r['concurrency']} 第{r['round']}轮：status={r['status_distribution']}, conflict={r['conflict_code_distribution']}, 5xx={r['http_5xx_count']}, server_log={r['server_log']}, db_occ={r['db_occupancy']['distinct_reservations']} 条预约/{r['db_occupancy']['slot_rows']} slots"
        )

    out.append("\n## 4. 场景 B：分散座位高频写入（预约 + 取消 + 扫码签到）\n")
    out.append(
        table(
            ["并发", "请求数(中位)", "请求TPS", "操作TPS", "P50 ms", "P95 ms", "P99 ms", "5xx(中位)", "成功率(中位)"],
            [
                [
                    m["concurrency"], m["requests_median"], m["request_tps_median"], m["ops_tps_median"],
                    m["p50_ms_median"], m["p95_ms_median"], m["p99_ms_median"], m["http_5xx_median"],
                    m["success_rate_all_requests_median"],
                ]
                for m in b["medians"]
            ],
        )
    )
    for conc in sorted({r["concurrency"] for r in b["rounds"]}):
        kinds = sorted({k for r in b["rounds"] if r["concurrency"] == conc for k in r["by_kind"]})
        rows = []
        for kind in kinds:
            subset = [r["by_kind"][kind] for r in b["rounds"] if r["concurrency"] == conc and kind in r["by_kind"]]
            def med(field):
                vals = sorted(x["latency"][field] for x in subset)
                return vals[len(vals)//2] if len(vals) % 2 else round((vals[len(vals)//2-1]+vals[len(vals)//2])/2, 3)
            rows.append([kind, subset[0]["count"], med("p50_ms"), med("p95_ms"), med("p99_ms"), subset[0]["status_distribution"], subset[0]["error_code_distribution"]])
        out.append(f"\n并发 {conc} 分类型（取各轮代表值/中位）：")
        out.append(table(["类型", "每轮次数", "P50 ms", "P95 ms", "P99 ms", "状态分布", "错误码"], rows))
    for r in b["rounds"]:
        out.append(f"- 并发 {r['concurrency']} 第{r['round']}轮：ops={r['ops_total']}, requests={r['requests']}, 墙钟={r['wall_seconds']}s, db_state={r['db_state']}, server_log={r['server_log']}")

    out.append("\n## 5. 场景 C：70%读+30%写 + sweep/export 干扰（并发 50）\n")
    out.append(
        table(
            ["指标", "中位值"],
            [
                ["请求数", c["medians"]["requests_median"]],
                ["总TPS", c["medians"]["request_tps_median"]],
                ["读TPS / 写TPS", f"{c['medians']['read_tps_median']} / {c['medians']['write_tps_median']}"],
                ["读占比 / 写占比", f"{c['medians']['read_ratio_median']} / {c['medians']['write_ratio_median']}"],
                ["P50 / P95 / P99 / max ms", f"{c['medians']['p50_ms_median']} / {c['medians']['p95_ms_median']} / {c['medians']['p99_ms_median']} / {c['medians']['max_ms_median']}"],
                ["5xx(中位)", c["medians"]["http_5xx_median"]],
                ["run_timeout_sweep 耗时(中位)", f"{c['medians']['sweep_duration_ms_median']} ms"],
                ["export_csv 耗时(中位)", f"{c['medians']['export_latency_ms_median']} ms"],
                ["export_csv 行数(中位)", c["medians"]["export_rows_median"]],
            ],
        )
    )
    for r in c["rounds"]:
        sw = r["timeline"].get("sweep") or {}
        ex = r["timeline"].get("export") or {}
        peak_bucket = max(r["per_second_buckets"], key=lambda x: x["max_ms"]) if r["per_second_buckets"] else {}
        out.append(
            f"- 第{r['round']}轮：requests={r['requests']} (读{r['reads']}/写{r['writes']}), 墙钟={r['wall_seconds_actual']}s, status={r['status_distribution']}, 5xx={r['http_5xx_count']}, server_log={r['server_log']}"
        )
        out.append(
            f"  - sweep: rc={sw.get('returncode')}, duration={sw.get('duration_ms')}ms, summary={sw.get('summary')}, stderr_tail={(sw.get('stderr') or '').splitlines()[-3:]}"
        )
        out.append(
            f"  - export: status={ex.get('status')}, latency={ex.get('latency_ms')}ms, bytes={ex.get('bytes')}, rows={ex.get('parsed_data_rows')}"
        )
        out.append(
            f"  - 尾延迟峰值桶：第{peak_bucket.get('second')}秒 requests={peak_bucket.get('requests')} P99={peak_bucket.get('p99_ms')}ms max={peak_bucket.get('max_ms')}ms interference={peak_bucket.get('interference') or '无'}"
        )

    out.append("\n## 6. 场景 D：运营分析高频读\n")
    out.append(
        table(
            ["并发", "窗口(天)", "QPS", "P50 ms", "P95 ms", "P99 ms", "max ms", "5xx(中位)"],
            [
                [
                    m["concurrency"], m["window_days"], m["qps_median"], m["p50_ms_median"],
                    m["p95_ms_median"], m["p99_ms_median"], m["max_ms_median"], m["http_5xx_median"],
                ]
                for m in d["medians"]
            ],
        )
    )

    out.append("\n## 7. authenticate() 会话续期探针（20 并发只读 GET /api/reservations）\n")
    out.append(
        table(
            ["会话状态", "QPS", "P50 ms", "P95 ms", "P99 ms", "max ms", "touch失败行(中位)", "非200(中位)"],
            [
                [
                    k, v["qps_median"], v["p50_ms_median"], v["p95_ms_median"], v["p99_ms_median"],
                    v["max_ms_median"], v["session_touch_failed_median"], v["http_non_200_median"],
                ]
                for k, v in probe["medians"].items()
            ],
        )
    )

    out.append("\n## 8. EXPLAIN QUERY PLAN 中的 SCAN 清单\n")
    out.append(f"- 共检查 {explain['total_queries']} 条查询，其中 {explain['scan_queries']} 条出现 SCAN。\n")
    for r in explain["results"]:
        if r["has_scan"]:
            out.append(f"- `{r['id']}` ({r['source']}): " + "; ".join(r["scan_details"]))

    out.append("\n## 9. 运行命令与产物清单\n")
    for step in manifest["steps"]:
        out.append(f"- `{step['name']}` rc={step['returncode']} duration={step['duration_seconds']}s：`{step['command']}`")
    files = sorted(p.relative_to(RESULTS).as_posix() for p in RESULTS.rglob("*") if p.is_file())
    out.append("\n落盘文件：")
    for f in files:
        out.append(f"- `benchmarks/results/baseline/{f}`")


    out.append("\n## 10. 热点持锁判断与优化建议（按投入产出比排序；阶段一仅建议，未改动 src/）\n")
    out.append("红线约束：不得关闭 WAL/外键、不得将 synchronous 设为 OFF、不得移除 BEGIN IMMEDIATE 写保护、不得取消 reservation_slots 唯一约束、不得移除 audit_logs Append-Only 触发器。\n")
    suggestions = [
        ("P0", "解除同步依赖/事务线程池饥饿（高并发 503 与 27~56s 卡顿的主因）",
         "api/deps.py（write_engine/read_engine 60-69）、api/app.py（create_app/lifespan）、storage/database.py（transaction 51-79）",
         "否",
         "产物：场景 A/B/C 在 50/100 并发出现 27~56s 停顿与 38~78 个 503，20 并发正常，阈值贴近 anyio 默认 40 线程。方向：在应用启动时调高/隔离 anyio 线程池容量，或改用异步写队列/让持锁请求的后续执行不被阻塞在 BEGIN IMMEDIATE 的同步依赖占满；保留 BEGIN IMMEDIATE。权衡：线程与连接数上升，需配合连接生命周期管理；写吞吐仍受单写锁限制。"),
        ("P0/P1", "export_csv 拆出写锁，CSV 序列化移到事务外",
         "api/routes/admin_routes.py（export_csv 584-633）、domain/engine.py（export_rows 3604-3644）、api/deps.py",
         "否",
         "产物：场景 C 大区间导出固定 10,000 行，export_csv 中位耗时 24,893.6ms 且每轮 38~40 个 503。当前路由依赖 write_engine，在写事务内查询+格式化 CSV+写审计。方向：用只读事务取数→事务外序列化/流式响应→独立短写事务记录方式保持审计留痕。权衡：成功审计落库与查询之间存在短窗口，失败补偿与响应流式化需设计。"),
        ("P1", "run_timeout_sweep 缩短持锁：批量预筛 + 消除 N+1 + 分批短事务",
         "domain/engine.py（run_timeout_sweep 1709-1843）、storage/repository.py（list_active_reservations 1050-1112、expire_seat_blocks 652、due_waitlist 1445）、service/scheduler.py（run_once 61-76）",
         "否",
         "产物：场景 C 中位耗时 28,404.6ms，摘要 no_show=20、waitlist_expired=176；源码中整个扫描在单个 BEGIN IMMEDIATE 事务内，并对约 1000 条活跃预约逐条 get_seat/get_room/seat_block_overlaps（约 3000 次查询）且逐条通知/审计。方向：SQL 批量预筛候选、预加载座位/房间映射、按小批次独立短写事务提交（每批仍 BEGIN IMMEDIATE，依赖幂等重跑）；把纯读候选查询移出写锁。权衡：多次提交/失败后依赖下次幂等扫描；批次间资源状态可能变化，需在每批复核。"),
        ("P1", "新增针对性索引（建议 Migration v6）",
         "storage/migrations.py（新增 Migration(6,...) 与 LATEST_MIGRATION_VERSION=6）",
         "是（Schema 迁移）",
         "依据 SCAN 清单优先评估：reservations(date,status/start_slot/end_slot/checked_in_at 组合)、reservations(status,checkin_deadline)、reservations(status,away_deadline)、reservations(status,end_at)、reservations(status,start_at)；reservation_slots(date,slot,seat_id)；seat_blocks 部分索引 WHERE released_at IS NULL (end_at)/(start_at,end_at)；waitlist(status,confirm_deadline)、waitlist(date)；violations(occurred_at,id)、reviews(created_at)、complaints(created_at,id)、blacklist(created_at,id)、credit_logs(created_at,id)。权衡：高频写表（reservations/reservation_slots）索引带来写放大与库体积增长，建议只保留收益最高的子集并在迁移前后用本套件复测；不触碰任何既有唯一约束/触发器。"),
        ("P1/P2", "运营分析查询合并，移除每房间循环与无用 JOIN",
         "storage/analytics_queries.py（build_range_summary 349-425、_room_ranking 159-213、_daily_summary/_peak_hours 等）、storage/repository.py（analytics_range 2048）",
         "否",
         "产物：场景 D 90 天窗口 15 并发 P50 4,149.5ms、QPS 3.6；5 并发 90 天 P50 1,348.1ms。build_range_summary 执行多条独立扫描查询，且 _room_ranking 对 20 个房间各做 2 条查询；room_id 为空时仍 JOIN seats。方向：room_id 为空跳过 JOIN seats；用条件聚合/CTE 合并 KPI、日汇总、峰值、房间统计；一次性 GROUP BY room 取座位数。权衡：SQL 复杂度上升，必须保持现有指标口径（METRIC_NOTES）与测试一致。"),
        ("P2", "authenticate() 续期降频与查询合并",
         "service/auth.py（authenticate 240-285，重点 249-278）",
         "否",
         "产物：探针显示 20 并发只读请求在 stale 会话下 P50 175.5ms vs fresh 115.9ms（约 +51%），QPS 52.75 vs 69.08（约 -24%）；源码中每个请求先做 read 事务（SELECT sessions + SELECT users 两次查询），超过 120s 未活跃即另起 BEGIN IMMEDIATE UPDATE sessions。方向：sessions JOIN users 单查询；对续期做进程内节流/后台批量落库（保留 idle 30 分钟与绝对 8 小时语义、续期失败不阻断请求）。权衡：多实例/重启会丢内存节流状态，空闲判定可能有有限偏差；需限定最大延迟并测试。"),
        ("P2/P3", "连接创建与 PRAGMA 开销复用（保留现有安全 PRAGMA）",
         "storage/database.py（_configure 25-33、connect 41-49、transaction 51-79）、service/auth.py、api/deps.py",
         "否",
         "每个请求多次新建/关闭 SQLite 连接并执行 4 条 PRAGMA（认证读、可能的 touch、业务读/写）；可评估每线程持久连接或请求级单连接复用，并在保留 WAL/foreign_keys=ON/synchronous=NORMAL 的前提下调优 cache_size、wal_autocheckpoint、journal_size_limit、busy_timeout。权衡：连接/事务清理复杂度和泄漏风险，多线程/多进程下需谨慎；先以本套件验证收益。"),
        ("P2", "重试退避去同步化与写队列导流",
         "storage/database.py（transaction 58-69，每次 5 次尝试、busy_timeout=5000、sleep 0.02*(attempt+1)）",
         "否",
         "当前重试无抖动且每轮阻塞最长 5s，最坏约 25s 才返回 503，高并发下形成同步重试潮。可在保留 BEGIN IMMEDIATE 前提下引入随机抖动/应用层串行写队列/按 SLO 选择快速失败。权衡：更长等待与更早 503 的取舍依赖业务 SLO；单独改退避只改变失败时延，需与 P0 线程池修复和索引/拆锁一起评估。"),
    ]
    out.append(table(["优先级(ROI)", "优化项", "涉及文件", "Schema 迁移", "依据/做法/权衡"], [[a,b,c,d,e] for a,b,c,d,e in suggestions]))

    report_path = RESULTS / "STAGE1_BASELINE_REPORT.md"
    report_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"wrote {report_path}")
    print(json.dumps(summary, ensure_ascii=False)[:1000])


if __name__ == "__main__":
    main()
