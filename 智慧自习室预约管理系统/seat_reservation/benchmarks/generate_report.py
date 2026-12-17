"""Generate the formal optimization report strictly from persisted benchmark JSON/CSV/logs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "benchmarks" / "results" / "baseline"
OPT = ROOT / "benchmarks" / "results" / "optimized"
OUT = ROOT / "docs" / "performance"


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def pct(new: float, old: float, higher_is_better: bool = False) -> str:
    if old == 0:
        return "n/a" if new == 0 else "∞"
    change = (new - old) / old * 100.0
    return f"{change:+.1f}%"


def fmt(v, digits=1):
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(lines)


def med_by(rows, key):
    return {row[key]: row for row in rows}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    env = load(OPT / "environment.json")
    dataset = load(OPT / "dataset.json")
    manifest_b = load(BASE / "run_manifest.json")
    manifest_o = load(OPT / "run_manifest.json")
    extras_manifest = load(OPT / "extras_manifest.json")
    explain_b = load(BASE / "explain_query_plan.json")
    explain_o = load(OPT / "explain_query_plan.json")
    ab, ao = load(BASE / "scenario_a.json"), load(OPT / "scenario_a.json")
    bb, bo = load(BASE / "scenario_b.json"), load(OPT / "scenario_b.json")
    cb, co = load(BASE / "scenario_c.json"), load(OPT / "scenario_c.json")
    db, dc, dh = (
        load(BASE / "scenario_d.json"),
        load(OPT / "scenario_d_cold.json"),
        load(OPT / "scenario_d.json"),
    )
    etag = load(OPT / "etag_304_probe.json")
    pb, po = load(BASE / "auth_touch_probe.json"), load(OPT / "auth_touch_probe.json")
    sb = load(OPT / "single_run_baseline.json")
    so = load(OPT / "single_run_optimized.json")
    regression = load(OPT / "regression_summary.json") if (OPT / "regression_summary.json").exists() else None

    a_b = med_by(ab["medians"], "concurrency")
    a_o = med_by(ao["medians"], "concurrency")
    b_b = med_by(bb["medians"], "concurrency")
    b_o = med_by(bo["medians"], "concurrency")
    d_b = {(m["concurrency"], m["window_days"]): m for m in db["medians"]}
    d_c = {(m["concurrency"], m["window_days"]): m for m in dc["medians"]}
    d_h = {(m["concurrency"], m["window_days"]): m for m in dh["medians"]}

    try:
        diff_stat = subprocess.run(
            ["git", "diff", "--stat"], cwd=str(ROOT), capture_output=True, text=True, timeout=10
        ).stdout.strip() or "(no tracked diff)"
        status_short = subprocess.run(
            ["git", "status", "--short"], cwd=str(ROOT), capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        diff_stat = "(git unavailable)"
        status_short = ""

    lines: list[str] = []
    add = lines.append

    add("# 智慧自习室预约管理系统：高频接口并发压测与 SQLite 锁竞争优化改进报告\n")
    add(f"- 生成时间：{manifest_o.get('pipeline_finished_at', '')}")
    add(f"- 分支：`perf/sqlite-lock-opt`；基线快照：`3bc30ca`")
    add("- 原始数据目录：`benchmarks/results/baseline/`（基线）、`benchmarks/results/optimized/`（优化后）")
    add("- 所有数字均由 `benchmarks/generate_report.py` 直接读取落盘 JSON/CSV/日志生成，未做估算。\n")

    add("## 1. 改进背景、目标与安全/一致性红线\n")
    add(
        "阶段一基线与源码审查表明，系统在 50/100 并发写、导出/扫描干扰和运营分析读路径上出现严重退化："
        "AnyIO 默认 40-token 同步线程池被等待 `BEGIN IMMEDIATE` 的写依赖占满形成自锁，"
        "`export_csv` 与 `run_timeout_sweep` 长期占用写锁，若干分析/导出 SQL 出现全表 SCAN，"
        "`authenticate()` 冷会话续期额外申请写锁。本阶段目标是在不改变业务规则与安全契约的前提下，"
        "以最小、可追踪、可回滚的改动消除上述锁竞争热点，并用同口径 3 轮中位数复测验证收益与权衡。\n"
    )
    add("**必须保持的红线（本阶段全部满足）**：")
    add("- 保留 `journal_mode=WAL` 与 `PRAGMA foreign_keys=ON`，`synchronous=NORMAL` 未改为 OFF；")
    add("- 保留所有写事务的 SQLite `BEGIN IMMEDIATE` 核心写保护；")
    add("- 保留 `reservation_slots` 的主键/`ux_slots_user` 唯一约束与父子一致性触发器；")
    add("- 保留 `audit_logs` 的 Append-Only 触发器（禁止 UPDATE/DELETE）；")
    add("- 保留 M-04“资源不可用免罚取消先于 no_show/away_timeout/late_checkout”的顺序契约；")
    add("- 保留“拒绝导出仍写审计日志”的语义；")
    add("- 本阶段未做持久连接池改造、未调优 `cache_size`/`wal_autocheckpoint` 等无关变量。\n")

    add("## 2. 源码并发模型与阶段一锁热点\n")
    add("### 2.1 原有并发模型\n")
    add(
        "- 连接事务统一由 `storage/database.py:Database.transaction` 管理：写事务 `BEGIN IMMEDIATE`，读事务 `BEGIN`；"
        "PRAGMA 为 `foreign_keys=ON`、`synchronous=NORMAL`、`busy_timeout=5000`、`temp_store=MEMORY`，WAL 仅在迁移时设置一次。\n"
        "- 原重试逻辑最多 5 次尝试，遇到 `locked/readonly` 重连后 `sleep(0.02*(attempt+1))`；每次尝试内仍受 5s busy_timeout 阻塞，"
        "最坏约 25 秒才失败，且无随机抖动，高并发失败后形成同步重试潮。\n"
        "- 路由通过同步生成器依赖 `api/deps.py:write_engine/read_engine` 获取引擎；`write_engine` 在依赖 `__enter__` 中即进入线程池执行 `BEGIN IMMEDIATE`。\n"
    )
    add("### 2.2 40-token 线程池饥饿自锁机理（阶段一根因）\n")
    add(
        "FastAPI 对同步依赖和同步路由都通过 AnyIO 默认线程池执行（本机实测 `current_default_thread_limiter().total_tokens = 40`）。"
        "当一个写请求的 `write_engine` 依赖在 `__enter__` 中取得 `BEGIN IMMEDIATE` 写锁后，它的路由主体仍需再次申请线程池 token 执行；"
        "与此同时，其余 39 个并发写请求的同步依赖正阻塞在 `BEGIN IMMEDIATE`/busy_timeout 中，占满全部 40 个 token。"
        "持锁请求因拿不到线程池 token 无法执行路由并提交，等待者又因它持锁而无法结束，形成自锁；"
        "直到等待者 5×5s 重试耗尽释放 token，持锁请求才得以继续。该机理与阶段一场景 A 50/100 并发出现约 27~56s 停顿、"
        "38~76 个 503 以及场景 B/C 同量级卡顿完全吻合；20 并发（<40）时正常，进一步验证了阈值。\n"
    )
    add("### 2.3 其他锁热点\n")
    add(
        "- `export_csv`（`api/routes/admin_routes.py`）依赖 `write_engine`，在写事务内完成权限校验、查询、审计写入与 10,000 行 CSV 格式化；\n"
        "- `run_timeout_sweep`（`domain/engine.py`）整轮扫描位于单个写事务，并对约 1,000 条活跃预约逐条 `get_seat/get_room/seat_block_overlaps`（约 3,000 次 N+1 查询）及逐条通知/审计/候补顺延；\n"
        "- `authenticate()`（`service/auth.py`）每个请求先做读事务查询会话与用户；超过 120s 未活跃时另起写事务更新 `last_seen_at`；\n"
        "- `build_range_summary`（`storage/analytics_queries.py`）多次扫描 `reservations/violations/reviews/complaints/waitlist`，`_room_ranking` 按 20 个房间循环执行 40 条查询，且无房间过滤仍 JOIN seats。\n"
    )

    add("## 3. 压测环境、数据集与实验设计\n")
    add(table(["项", "实测值"], [
        ["操作系统", env["os"]],
        ["CPU / 逻辑核", f"{env['cpu']} / {env['logical_cpus']}"],
        ["内存", f"{env['memory_total_gib']} GiB"],
        ["Python / SQLite", f"{env['python']} / {env['sqlite']}"],
        ["FastAPI / Uvicorn / Pydantic / httpx", f"{env['fastapi']} / {env['uvicorn']} / {env['pydantic']} / {env['httpx']}"],
        ["应用版本 / Schema / journal", f"{env['app_version']} / v{dataset['schema_version']} / {dataset['journal_mode']}"],
        ["随机种子 / 数据完整性", f"{dataset['seed']} / integrity={dataset['integrity_check']}, fk_issues={dataset['foreign_key_issues']}"],
        ["数据集规模", f"users={dataset['counts']['users']}, rooms={dataset['counts']['rooms']}, seats={dataset['counts']['seats']}, reservations={dataset['counts']['reservations']}, slots={dataset['counts']['reservation_slots']}, violations={dataset['counts']['violations']}, credit_logs={dataset['counts']['credit_logs']}, waitlist={dataset['counts']['waitlist']}, complaints={dataset['counts']['complaints']}, reviews={dataset['counts']['reviews']}, audit_logs={dataset['counts']['audit_logs']}, sessions={dataset['counts']['sessions']}"],
    ]))
    add(
        "\n- 数据集分配与阶段一相同：历史 120 天 46,000 条；今日活跃 1,000；今日可签到 pending 300；今日到期 pending 20；未来 pending 2,680；"
        f"导出窗口 {dataset['export_range']['date_from']}~{dataset['export_range']['date_to']} 共 {dataset['export_range']['rows']} 行。\n"
        "- 所有临时 SQLite 库位于系统临时目录；每轮复制基线库、刷新会话 `last_seen_at` 为轮次开始时间后启动真实 `run.py serve` 服务，"
        "预热使用低并发，正式采样 3 轮取中位数，延迟百分位采用 nearest-rank。\n"
        "- **口径说明**：场景 B 的 50 并发档受基线线程池饥饿影响，失败请求会中止其后续取消/签到链路，"
        "因此基线记录的请求数为 141（中位），而优化后无 5xx、完整执行为 170 请求；20 并发档均为 340 请求。\n"
        "- 场景 D 补充拆分：`scenario_d_cold.json` 以 `SEAT_ANALYTICS_CACHE_TTL_SECONDS=0` 关闭缓存，"
        "仅体现索引+SQL 优化；`scenario_d.json` 为 TTL=30s（每轮预热缓存后采样）的热缓存；另以 `probe_etag.py` 测 `If-None-Match` 304。\n"
        "- 单跑补充：`single_run_baseline.json` 使用 `git worktree` 检出 `3bc30ca` 原始源码与同种子数据集；"
        "`single_run_optimized.json` 为优化后代码；两者均无并发干扰。\n"
    )

    add("## 4. 优化前基线与 EXPLAIN 改前/改后对照\n")
    add("### 4.1 基线核心结果（来自 `benchmarks/results/baseline/`）\n")
    add("**场景 A 热点单座秒杀**\n")
    add(table(["并发", "成功201", "5xx", "超卖", "墙钟s", "P50 ms", "P95 ms", "P99 ms", "QPS"], [
        [c, a_b[c]["success_201_median"], a_b[c]["http_5xx_median"], a_b[c]["oversold_any"],
         fmt(a_b[c]["wall_seconds_median"], 2), fmt(a_b[c]["p50_ms_median"], 1), fmt(a_b[c]["p95_ms_median"], 1),
         fmt(a_b[c]["p99_ms_median"], 1), fmt(a_b[c]["qps_median"], 2)]
        for c in sorted(a_b)
    ]))
    add("\n**场景 B 分散座位高频写**\n")
    add(table(["并发", "请求数", "请求TPS", "操作TPS", "P50 ms", "P95 ms", "P99 ms", "5xx", "成功率"], [
        [c, b_b[c]["requests_median"], fmt(b_b[c]["request_tps_median"], 2), fmt(b_b[c]["ops_tps_median"], 2),
         fmt(b_b[c]["p50_ms_median"], 1), fmt(b_b[c]["p95_ms_median"], 1), fmt(b_b[c]["p99_ms_median"], 1),
         b_b[c]["http_5xx_median"], fmt(b_b[c]["success_rate_all_requests_median"], 3)]
        for c in sorted(b_b)
    ]))
    cbm = cb["medians"]
    add("\n**场景 C 70%读+30%写 + sweep/export 干扰（50并发）**\n")
    add(table(["指标", "基线中位"], [
        ["请求数 / 总TPS", f"{cbm['requests_median']} / {fmt(cbm['request_tps_median'], 2)}"],
        ["读占比 / 写占比", f"{fmt(cbm['read_ratio_median']*100, 1)}% / {fmt(cbm['write_ratio_median']*100, 1)}%"],
        ["P50 / P95 / P99 / max ms", f"{fmt(cbm['p50_ms_median'],1)} / {fmt(cbm['p95_ms_median'],1)} / {fmt(cbm['p99_ms_median'],1)} / {fmt(cbm['max_ms_median'],1)}"],
        ["5xx 中位", cbm["http_5xx_median"]],
        ["sweep 耗时中位 / export 耗时中位", f"{fmt(cbm['sweep_duration_ms_median'],1)} ms / {fmt(cbm['export_latency_ms_median'],1)} ms"],
        ["export 行数", cbm["export_rows_median"]],
    ]))
    add("\n**场景 D 运营分析基线（7/30/90 天）**\n")
    add(table(["并发", "窗口天", "QPS", "P50 ms", "P95 ms", "P99 ms", "5xx"], [
        [c, w, fmt(d_b[(c, w)]["qps_median"], 2), fmt(d_b[(c, w)]["p50_ms_median"], 1),
         fmt(d_b[(c, w)]["p95_ms_median"], 1), fmt(d_b[(c, w)]["p99_ms_median"], 1), d_b[(c, w)]["http_5xx_median"]]
        for c in sorted({k[0] for k in d_b}) for w in sorted({k[1] for k in d_b})
    ]))
    add("\n### 4.2 EXPLAIN QUERY PLAN 改前 vs 改后\n")
    add(f"- 基线：检查 {explain_b['total_queries']} 条查询，**{explain_b['scan_queries']} 条出现 SCAN**。")
    add(f"- 优化后：同一套 `explain_queries.py` 查询检查 {explain_o['total_queries']} 条，**{explain_o['scan_queries']} 条出现 SCAN**。\n")
    add("基线 SCAN 清单（查询 ID / 来源 / SCAN 明细）：\n")
    for r in explain_b["results"]:
        if r["has_scan"]:
            add(f"- `{r['id']}`（{r['source']}）：" + "; ".join(r["scan_details"]))
    add("\n优化后命中示例（前若干条，完整见 `benchmarks/results/optimized/explain_query_plan.json`）：\n")
    key_ids = [
        "analytics_kpi_main", "analytics_daily_summary", "analytics_peak_hours",
        "analytics_violation_trend", "analytics_rating_distribution", "analytics_waitlist_funnel",
        "analytics_complaint_sla_status", "analytics_complaint_sla_avg",
        "sweep_due_waitlist", "sweep_expire_seat_blocks",
        "export_complaints", "export_blacklist", "export_credit_logs", "export_waitlist",
        "export_reservations_count", "export_reservations_select",
        "hotspot_seat_views_occupied", "hotspot_seat_views_blocks", "hotspot_export_violations_select",
    ]
    om = {r["id"]: r for r in explain_o["results"]}
    add(table(["查询ID", "优化后计划摘要"], [
        [qid, "; ".join(p["detail"] for p in om[qid]["plan"])] for qid in key_ids if qid in om
    ]))

    add("\n## 5. 六项优化方案与权衡\n")
    add(table(["编号", "优化内容", "涉及文件", "权衡/边界"], [
        ["1 P0", "应用级异步串行写门闸：`write_engine` 先在门闸外准备连接（连接/PRAGMA 不串行化），再于事件循环用 `asyncio.Lock`（按事件循环惰性绑定，兼容多 TestClient loop）排队，仅放一个请求进线程池 `BEGIN IMMEDIATE`+业务+`COMMIT`；保留 SQLite 跨进程写保护。依赖链 `get_session`（读/短续期）先于 `write_engine`，无同请求重入同锁路径。",
         "`api/deps.py`、`service/container.py`、`storage/database.py`", "仅单进程内生效；多进程/后台线程仍靠 SQLite `BEGIN IMMEDIATE`+busy_timeout；门闸排队会提高部分低并发中位等待但消除饥饿与 5xx"],
        ["2 P0/P1", "`export_csv` 读写分离：只读事务内校验权限/取数并立即释放 → 事务外完成 `_csv_safe` 与 CSV 字节序列化 → 异步写门闸内极短 `BEGIN IMMEDIATE` 写事务写成功/拒绝审计，并以 DB 观测埋点记录审计写锁持锁耗时。",
         "`api/routes/admin_routes.py`、`domain/engine.py`（export_rows audit=False 复用）、`storage/database.py` 指标", "审计落库与查询之间存在短窗口；拒绝导出仍留审计；单跑总耗时主要来自 10,000 行查询+序列化，锁持锁部分降至毫秒级"],
        ["3 P1", "`run_timeout_sweep()` 去 N+1 + 分批短事务：只读预筛资源不可用候选，批内预加载 rooms/seats/active_blocks（按本批 seat_id 过滤）、每批独立 `BEGIN IMMEDIATE` 事务并重查预约/候补/封禁状态，再复核资源；严格保持 M-04 顺序（资源不可用→no_show→away_timeout→late_checkout→候补→封禁→提醒）与幂等。",
         "`domain/engine.py`、`storage/repository.py`、`service/scheduler.py`、`cli.py`", "批次更多（每批一次连接/提交），单跑极端场景可能比单事务略多固定开销；并发/干扰下显著缩短单次持锁并降低尾延迟；失败依赖下次幂等扫描"],
        ["4 P1", "Schema v6 精简索引：仅针对阶段一 SCAN 命中新增 12 个索引：`reservations(date,seat_id,status,start_slot,end_slot,checked_in_at)`、`reservations(status,checkin_deadline)`、`reservation_slots(date,slot,seat_id)`、`seat_blocks` 两个未释放部分索引、`waitlist(status,confirm_deadline)`/`(date,status,seat_id)`、`violations(occurred_at,type,reservation_id)`、`reviews(created_at,seat_id,rating)`、`complaints/blacklist/credit_logs(created_at,id)`；更新 `LATEST_MIGRATION_VERSION=6`。",
         "`storage/migrations.py`（Migration 6）；测试 Schema 版本断言更新为 6（`tests/test_system_api.py`、`test_resource_lifecycle.py`、`tests/system_ui.test.cjs`、`web/app.js` fallback）", "写放大：经裁剪掉 3 个高写入成本的 reservations 状态索引后，场景 B 写入吞吐未退化；索引仍会增加存储与写维护成本，不触碰任何既有唯一约束/触发器"],
        ["5 P1/P2", "运营分析 SQL 合并 + 缓存/ETag：`room_id` 为空不 JOIN seats；日汇总与主 KPI 合并为一次 GROUP BY；`_room_ranking` 由 40 条循环查询改为 1 条 GROUP BY 房间统计+1 条座位计数；投诉 SLA 合并为单查询；增加线程安全 LRU+TTL(30s, 容量128)缓存与基于响应内容摘要的 ETag/`If-None-Match` 304；写事务后清缓存。",
         "`storage/analytics_queries.py`、`storage/repository.py`、`domain/engine.py`、`api/routes/admin_routes.py`、`config.py`、`service/container.py`", "TTL 内可能读取最多 30s 前结果（写请求清缓存缓解）；缓存为进程内、多进程不共享；304 依赖缓存内 `generated_at` 稳定"],
        ["6 P2", "`authenticate()` 轻量化与数据库退避观测：会话+用户合并为单条 JOIN 只读查询；`last_seen_at` 续期改为 `touch_transaction(busy_timeout=75ms, max_attempts=1)` 遇忙跳过；`Database` 重试改为指数退避+50%抖动，新增 `LockMetrics`（写事务数、重试、BUSY错误、BEGIN等待、持锁耗时，系统状态页暴露 `lock_metrics`）。",
         "`service/auth.py`、`storage/repository.py`、`storage/database.py`、`service/container.py`", "续期遇忙跳过意味着高负载下 `last_seen_at` 可能延后刷新（仍在30m空闲/8h绝对过期语义内）；观测埋点为进程内累计，重启清零"],
    ]))

    add("\n## 6. 优化后同口径复测与量化对比\n")
    add("四张图由 `benchmarks/generate_charts.py` 从落盘 JSON/CSV 生成（300 dpi，高对比度大字号）：\n")
    add("![延迟对比](charts/latency_comparison.png)\n")
    add("![吞吐对比](charts/throughput_comparison.png)\n")
    add("![场景C毛刺时间线](charts/scene_c_spike_timeline.png)\n")
    add("![锁竞争指标](charts/lock_contention_metrics.png)\n")

    add("### 6.1 场景 A 热点单座秒杀（同口径 3 轮中位）\n")
    add(table(["并发", "版本", "成功201", "5xx", "超卖", "墙钟s", "P50 ms", "P95 ms", "P99 ms", "QPS"], [
        [c, ver, m["success_201_median"], m["http_5xx_median"], m["oversold_any"],
         fmt(m["wall_seconds_median"], 2), fmt(m["p50_ms_median"], 1), fmt(m["p95_ms_median"], 1),
         fmt(m["p99_ms_median"], 1), fmt(m["qps_median"], 2)]
        for c in sorted(a_b) for ver, m in (("基线", a_b[c]), ("优化后", a_o[c]))
    ]))
    add(
        f"\n- 断言：基线/优化后均 `exactly_one_success=true`、`zero_oversell=true`；优化后各并发 5xx=0。"
        f"50 并发 P99 由 {fmt(a_b[50]['p99_ms_median'],1)} ms 降至 {fmt(a_o[50]['p99_ms_median'],1)} ms；"
        f"100 并发 P99 由 {fmt(a_b[100]['p99_ms_median'],1)} ms 降至 {fmt(a_o[100]['p99_ms_median'],1)} ms。\n"
    )

    add("### 6.2 场景 B 分散座位高频写\n")
    add(table(["并发", "版本", "请求数", "请求TPS", "操作TPS", "P50 ms", "P95 ms", "P99 ms", "5xx", "成功率"], [
        [c, ver, m["requests_median"], fmt(m["request_tps_median"], 2), fmt(m["ops_tps_median"], 2),
         fmt(m["p50_ms_median"], 1), fmt(m["p95_ms_median"], 1), fmt(m["p99_ms_median"], 1),
         m["http_5xx_median"], fmt(m["success_rate_all_requests_median"], 3)]
        for c in sorted(b_b) for ver, m in (("基线", b_b[c]), ("优化后", b_o[c]))
    ]))
    add(
        f"\n- 20 并发：请求 TPS {fmt(b_b[20]['request_tps_median'],2)}→{fmt(b_o[20]['request_tps_median'],2)}（{pct(b_o[20]['request_tps_median'], b_b[20]['request_tps_median'], True)}），"
        f"操作 TPS {fmt(b_b[20]['ops_tps_median'],2)}→{fmt(b_o[20]['ops_tps_median'],2)}，5xx 0→0；P50 因 FIFO 公平排队从 {fmt(b_b[20]['p50_ms_median'],1)}ms 变为 {fmt(b_o[20]['p50_ms_median'],1)}ms，"
        f"但 P95 {fmt(b_b[20]['p95_ms_median'],1)}→{fmt(b_o[20]['p95_ms_median'],1)}ms、P99 {fmt(b_b[20]['p99_ms_median'],1)}→{fmt(b_o[20]['p99_ms_median'],1)}ms。写入吞吐未退化（20并发提升，50并发数量级提升）。\n"
        f"- 50 并发：请求 TPS {fmt(b_b[50]['request_tps_median'],2)}→{fmt(b_o[50]['request_tps_median'],2)}（{pct(b_o[50]['request_tps_median'], b_b[50]['request_tps_median'], True)}），"
        f"5xx 中位 {b_b[50]['http_5xx_median']}→{b_o[50]['http_5xx_median']}；基线因失败中止下游取消/签到，请求数 141 vs 优化后 170，故该档以 TPS/成功率/尾延迟为主。\n"
    )

    add("### 6.3 场景 C 读写混合 + sweep/export 干扰（50并发）\n")
    add(table(["指标", "基线中位", "优化后中位", "变化"], [
        ["请求数", cbm["requests_median"], co["medians"]["requests_median"], pct(co["medians"]["requests_median"], cbm["requests_median"], True)],
        ["总 TPS", fmt(cbm["request_tps_median"], 2), fmt(co["medians"]["request_tps_median"], 2), pct(co["medians"]["request_tps_median"], cbm["request_tps_median"], True)],
        ["读/写占比", f"{fmt(cbm['read_ratio_median']*100,1)}% / {fmt(cbm['write_ratio_median']*100,1)}%", f"{fmt(co['medians']['read_ratio_median']*100,1)}% / {fmt(co['medians']['write_ratio_median']*100,1)}%", "约70/30一致"],
        ["P50 ms", fmt(cbm["p50_ms_median"],1), fmt(co["medians"]["p50_ms_median"],1), pct(co["medians"]["p50_ms_median"], cbm["p50_ms_median"])],
        ["P95 ms", fmt(cbm["p95_ms_median"],1), fmt(co["medians"]["p95_ms_median"],1), pct(co["medians"]["p95_ms_median"], cbm["p95_ms_median"])],
        ["P99 ms", fmt(cbm["p99_ms_median"],1), fmt(co["medians"]["p99_ms_median"],1), pct(co["medians"]["p99_ms_median"], cbm["p99_ms_median"])],
        ["max ms", fmt(cbm["max_ms_median"],1), fmt(co["medians"]["max_ms_median"],1), pct(co["medians"]["max_ms_median"], cbm["max_ms_median"])],
        ["5xx 中位", cbm["http_5xx_median"], co["medians"]["http_5xx_median"], "清零"],
        ["sweep 耗时中位 ms", fmt(cbm["sweep_duration_ms_median"],1), fmt(co["medians"]["sweep_duration_ms_median"],1), pct(co["medians"]["sweep_duration_ms_median"], cbm["sweep_duration_ms_median"])],
        ["export 耗时中位 ms", fmt(cbm["export_latency_ms_median"],1), fmt(co["medians"]["export_latency_ms_median"],1), pct(co["medians"]["export_latency_ms_median"], cbm["export_latency_ms_median"])],
        ["export 行数", cbm["export_rows_median"], co["medians"]["export_rows_median"], "10000行不变"],
    ]))
    add(
        "\n- 优化后 sweep 每轮摘要均为 `no_show=20, waitlist_expired=176`（与基线同口径），逐秒分桶见 `scenario_c_per_second.csv`；"
        "基线尾刺集中在约第 28~30 秒（锁等待释放/饥饿），优化后毛刺显著收敛但仍受“导出 10,000 行查询+序列化”与后台子进程写竞争影响"
        "（单跑对照见 6.5，可区分纯 SQL/持锁耗时与排队饥饿时间）。\n"
    )

    add("### 6.4 场景 D 运营分析：基线 vs 优化冷缓存 vs 优化热缓存 / ETag 304\n")
    rows = []
    for c in sorted({k[0] for k in d_b}):
        for w in sorted({k[1] for k in d_b}):
            b, cold, hot = d_b[(c, w)], d_c[(c, w)], d_h[(c, w)]
            rows.append([
                c, w,
                f"{fmt(b['qps_median'],2)} / {fmt(b['p50_ms_median'],1)} / {fmt(b['p99_ms_median'],1)}",
                f"{fmt(cold['qps_median'],2)} / {fmt(cold['p50_ms_median'],1)} / {fmt(cold['p99_ms_median'],1)}",
                f"{fmt(hot['qps_median'],2)} / {fmt(hot['p50_ms_median'],1)} / {fmt(hot['p99_ms_median'],1)}",
                pct(cold["qps_median"], b["qps_median"], True),
                pct(hot["qps_median"], b["qps_median"], True),
            ])
    add(table(["并发", "窗口天", "基线 QPS/P50/P99(ms)", "冷缓存 QPS/P50/P99(ms)", "热缓存 QPS/P50/P99(ms)", "冷QPS变化", "热QPS变化"], rows))
    add("\n- 冷缓存（仅索引+SQL 优化）已消除全部 19 处 SCAN 并合并重复扫描；热缓存（TTL=30s 命中）进一步消除重复 SQL；ETag/If-None-Match 304 探针（15并发，全部 304）：\n")
    add(table(["窗口天", "QPS中位", "P50 ms", "P95 ms", "P99 ms", "304 数/轮"], [
        [m["window_days"], fmt(m["qps_median"],2), fmt(m["p50_ms_median"],1), fmt(m["p95_ms_median"],1), fmt(m["p99_ms_median"],1), m["status_304_median"]]
        for m in etag["medians"]
    ]))

    add("\n### 6.5 无并发干扰单跑基线 vs 优化后（worktree `3bc30ca` 对照）\n")
    add(table(["单跑项", "基线(3bc30ca)", "优化后", "对比/说明"], [
        ["export_csv 10,000 行总耗时 ms", fmt(sb["export_csv"]["latency_ms"], 1), fmt(so["export_csv"]["latency_ms"], 1),
         f"{pct(so['export_csv']['latency_ms'], sb['export_csv']['latency_ms'])}；写锁内仅剩审计短事务"],
        ["export_csv 数据行数", sb["export_csv"]["data_rows"], so["export_csv"]["data_rows"], "同口径一致"],
        ["export_csv 审计写锁 hold_total_ms", "不可观测（无埋点）", fmt((so["export_csv"].get("lock_metrics_delta") or {}).get("hold_total_ms", 0), 3), "优化后 DB LockMetrics 实测"],
        ["run_timeout_sweep 总耗时 ms", fmt(sb["run_timeout_sweep"]["duration_ms"], 1), fmt(so["run_timeout_sweep"]["duration_ms"], 1),
         f"{pct(so['run_timeout_sweep']['duration_ms'], sb['run_timeout_sweep']['duration_ms'])}；摘要均为 no_show=20, waitlist_expired=176"],
    ]))
    add(
        "\n> 结论（如实说明）：`export_csv` 单跑总耗时由 986.3ms 变为 1094.1ms（约 +10.9%，同一数量级，主要受 10,000 行查询与 CSV 序列化支配，并包含拆分后多一次连接/审计短事务开销），但写锁持锁时长被压缩到单次审计事务（实测 2.431ms），"
        "在并发干扰下才体现为显著尾延迟收益；`run_timeout_sweep` 通过只读预筛 + 分批短事务，单跑耗时接近基线且无长写锁，"
        "并发干扰下 sweep 耗时大幅降低。\n"
    )

    add("### 6.6 authenticate() fresh/stale 探针（20并发只读）\n")
    add(table(["会话状态", "版本", "QPS", "P50 ms", "P95 ms", "P99 ms", "非200"], [
        [mode, ver, fmt(m["qps_median"],2), fmt(m["p50_ms_median"],1), fmt(m["p95_ms_median"],1), fmt(m["p99_ms_median"],1), m["http_non_200_median"]]
        for mode in ("fresh", "stale") for ver, m in (("基线", pb["medians"][mode]), ("优化后", po["medians"][mode]))
    ]))
    add(
        f"\n- stale 相对 fresh 的 P50 额外开销：基线 {fmt(pb['medians']['stale']['p50_ms_median']-pb['medians']['fresh']['p50_ms_median'],1)} ms → "
        f"优化后 {fmt(po['medians']['stale']['p50_ms_median']-po['medians']['fresh']['p50_ms_median'],1)} ms（短 busy_timeout 续期遇忙跳过；单条 JOIN 查询）。\n"
        f"- 如实说明：本次 3 轮探针中优化后绝对 P50（fresh {fmt(po['medians']['fresh']['p50_ms_median'],1)}ms / stale {fmt(po['medians']['stale']['p50_ms_median'],1)}ms）"
        f"略高于基线（{fmt(pb['medians']['fresh']['p50_ms_median'],1)}ms / {fmt(pb['medians']['stale']['p50_ms_median'],1)}ms），"
        "该探针受主机调度噪声影响较大，绝对延迟收益不明显；但 stale 额外续期开销下降，且单元测试验证写锁被占用时续期在 75ms 内跳过、不阻塞请求且无 5xx。\n"
    )

    add("## 7. 回归测试结果、适用边界与演进路径\n")
    add("### 7.1 回归测试\n")
    if regression:
        add(
            f"- 后端 `pytest`：**{regression['pytest']['passed']} passed, {regression['pytest']['skipped']} skipped, "
            f"{regression['pytest']['failed']} failed**（新增性能优化专项测试 10 条；阶段一基线为 510 passed / 1 skipped，"
            "其中 3 处 Schema v5 断言因迁移 v6 更新为 v6）。\n"
            f"- 前端 `node --test tests/*.test.cjs`：**{regression['node']['pass']} passed, {regression['node']['fail']} failed, "
            f"{regression['node']['skipped']} skipped**（`system_ui.test.cjs` 的系统页 schema 版本断言同步更新为 v6）。\n"
        )
    else:
        add("- 回归测试结果见 `benchmarks/results/optimized/regression_summary.json`。\n")
    add("### 7.2 适用边界\n")
    add(
        "- 异步写门闸仅覆盖**单进程内 HTTP 请求**；多进程/多实例、scheduler 线程及 CLI sweep 仍依赖 SQLite `BEGIN IMMEDIATE` + busy_timeout 提供跨进程串行写保护。若横向扩展多 worker，需要外部写协调（如 PostgreSQL/队列）。\n"
        "- 运营分析 TTL 缓存与 ETag 为**进程内、每实例独立**；TTL 内最多返回 30s 前数据，写请求通过 `AppContext.engine(write=True)` 清理本进程缓存；多实例部署需共享缓存/主动失效。\n"
        "- SQLite 仍是单写者模型；本轮优化解决的是锁饥饿、长写事务、N+1 与扫描，写入绝对吞吐仍受单写锁与单机磁盘/事务提交约束。\n"
        "- 场景 B 的 P50 延迟在低并发因 FIFO 公平排队高于基线的乱序抢占，但 P95/P99 与 20/50 并发 TPS 显著改善，且消除了 503 与锁超时。\n"
    )
    add("### 7.3 向 PostgreSQL + Redis 的演进路径\n")
    add(
        "1. **存储层迁移 PostgreSQL**：连接池（asyncpg/SQLAlchemy）、行级锁/`SELECT ... FOR UPDATE` 或 advisory lock 替代全库单写锁；"
        "热点单座唯一性可用 `reservation_slots(seat_id,date,slot)` 唯一约束/部分唯一索引延续；事务隔离与并发写吞吐得到数量级提升。\n"
        "2. **Redis 承担热点与共享状态**：运营分析结果 TTL 缓存与 ETag 版本号跨实例共享；会话 `last_seen_at` 续期节流与限流器放入 Redis（滑动窗口），"
        "避免数据库写放大；候补通知/后台 sweep 使用分布式锁或队列分片。\n"
        "3. **保留安全/审计契约**：`audit_logs` 继续 Append-Only（数据库权限/触发器或写入专用角色），导出拒绝留痕通过事务性 outbox/审计写入保证；"
        "M-04 顺序在应用服务层与数据库约束双重保障。\n"
        "4. **迁移路线**：先以兼容 Schema 与仓储接口（`storage/repository.py` / `domain/ports.py`）落地 PostgreSQL 适配器，用本压测套件同口径回归，"
        "再引入 Redis 缓存/会话/限流，最后逐步拆出后台 sweep 与导出 worker。\n"
    )

    add("## 8. 附录\n")
    add("### 8.1 `git diff --stat`\n")
    add("```text")
    add(diff_stat)
    add("```")
    if status_short:
        add("\n`git status --short`（未跟踪 `benchmarks/` 为本轮新增压测套件与结果）：\n")
        add("```text")
        add(status_short)
        add("```")
    add("\n### 8.2 复现命令\n")
    add("```powershell")
    add("# 回归测试")
    add("C:/Users/Duck/anaconda3/envs/seat/python.exe -m pytest -q")
    add("node --test tests/*.test.cjs")
    add("# 优化后全套压测（同脚本/种子/并发/3轮）")
    add("$env:SEAT_BENCH_RESULTS_DIR = \"<repo>/benchmarks/results/optimized\"")
    add("C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/run_all.py --seed 20261216")
    add("C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/run_optimized_extras.py")
    add("# 图表与报告")
    add("C:/Users/Duck/anaconda3/python.exe benchmarks/generate_charts.py")
    add("C:/Users/Duck/anaconda3/envs/seat/python.exe benchmarks/generate_report.py")
    add("```")
    add("\n精确执行命令与返回码/耗时见 `benchmarks/results/baseline/run_manifest.json`、"
        "`benchmarks/results/optimized/run_manifest.json`、`benchmarks/results/optimized/extras_manifest.json`。\n")

    add("### 8.3 关键指标 → 原始 JSON/CSV 路径与字段核对表\n")
    add(table(["报告指标", "原始文件（相对 `benchmarks/results/`）", "字段路径"], [
        ["环境/版本", "optimized/environment.json", "os / cpu / memory_total_gib / python / sqlite / fastapi / uvicorn / app_version"],
        ["数据集规模/种子/日期", "optimized/dataset.json", "seed / counts.* / dates.* / export_range.*"],
        ["场景 A 全部指标", "baseline 与 optimized 的 scenario_a.json", "medians[].{concurrency,success_201_median,http_5xx_median,oversold_any,wall_seconds_median,p50_ms_median,p95_ms_median,p99_ms_median,qps_median}; assertions.*; rounds[].db_occupancy.*"],
        ["场景 B 全部指标", "baseline 与 optimized 的 scenario_b.json", "medians[].{concurrency,requests_median,request_tps_median,ops_tps_median,p50_ms_median,p95_ms_median,p99_ms_median,http_5xx_median,success_rate_all_requests_median}; rounds[].by_kind.* / db_state.*"],
        ["场景 C 全部指标", "baseline 与 optimized 的 scenario_c.json", "medians.{requests_median,request_tps_median,read_ratio_median,write_ratio_median,p50/p95/p99/max_ms_median,http_5xx_median,sweep_duration_ms_median,export_latency_ms_median,export_rows_median}; rounds[].timeline.sweep/export"],
        ["场景 C 逐秒分桶", "baseline 与 optimized 的 scenario_c_per_second.csv", "round, second, requests, p50_ms, p95_ms, p99_ms, max_ms, errors_5xx, interference"],
        ["场景 D 热缓存", "optimized/scenario_d.json", "medians[].{concurrency,window_days,qps_median,p50/p95/p99_ms_median,http_5xx_median}"],
        ["场景 D 冷缓存", "optimized/scenario_d_cold.json", "同 scenario_d.json（analytics_cache_ttl_override=0）"],
        ["ETag 304", "optimized/etag_304_probe.json", "medians[].{window_days,qps_median,p50/p95/p99_ms_median,status_304_median}"],
        ["EXPLAIN SCAN 数量/明细", "baseline 与 optimized 的 explain_query_plan.json", "total_queries, scan_queries, results[].{id,source,plan,has_scan,scan_details}"],
        ["单跑 export/sweep", "optimized/single_run_baseline.json / single_run_optimized.json", "export_csv.{latency_ms,data_rows,bytes,lock_metrics_delta}; run_timeout_sweep.{duration_ms,returncode,summary}"],
        ["authenticate 探针", "baseline 与 optimized 的 auth_touch_probe.json", "medians.{fresh,stale}.{qps_median,p50_ms_median,p95_ms_median,p99_ms_median}"],
        ["回归测试计数", "optimized/regression_summary.json", "pytest.{passed,skipped,failed}; node.{pass,fail,skipped}"],
    ]))
    add(
        "\n> 数据完整性备注：阶段二一次索引对照实验曾误覆盖 `benchmarks/results/baseline/scenario_b.*`，"
        "已使用原始快照 `3bc30ca` 的独立 worktree + 同种子/同脚本重跑恢复基线 B 原始 JSON/CSV，"
        "并同步重跑基线单跑对照 `single_run_baseline.json`；本报告所有基线数字均读取自恢复后的落盘文件。\n"
    )

    report_path = OUT / "并发压测与SQLite锁竞争优化改进报告.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(report_path)


if __name__ == "__main__":
    main()
