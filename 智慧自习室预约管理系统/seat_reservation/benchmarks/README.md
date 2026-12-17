# SQLite 并发压测套件（阶段一：基线）

本目录只放压测/诊断脚本，不修改 `src/` 与 `tests/`。所有临时 SQLite 数据库均由脚本创建在系统临时目录（`tempfile.mkdtemp(prefix="seat_perf_bench_")`），不会读写仓库内原有数据文件或 `var/` 数据。

## 文件

| 文件 | 作用 |
| --- | --- |
| `common.py` | 环境采集、临时库复制、真实 uvicorn 服务启动/停止、统计工具 |
| `generate_dataset.py` | 固定随机种子造数（默认 `20261216`），通过真实迁移建库 |
| `explain_queries.py` | 对运营分析、超时扫描、导出及热点查询执行 `EXPLAIN QUERY PLAN` |
| `probe_auth_touch.py` | 新鲜会话 vs 空闲 >120s 会话的 `authenticate()` 续期开销探针 |
| `scenario_a_hot_seat.py` | 场景 A：单座秒杀（20/50/100 并发，Barrier 同步） |
| `scenario_b_scattered_writes.py` | 场景 B：分散座位预约 + 取消 + 扫码签到（20/50 并发） |
| `scenario_c_mixed.py` | 场景 C：50 并发 70% 读 + 30% 写，期间触发 `run_timeout_sweep()` 与约 10,000 行 `export_csv` |
| `scenario_d_analytics.py` | 场景 D：`/api/admin/analytics` 5/15 并发 × 7/30/90 天窗口 |
| `run_all.py` | 串联完整流程并写 `run_manifest.json`（精确命令、耗时、返回码） |
| `summarize_baseline.py` | 仅从落盘 JSON/CSV 生成阶段一报告 Markdown |

## 复现命令

```powershell
# 在 seat_reservation/ 目录下
.\.venv\Scripts\python.exe benchmarks\run_all.py --seed 20261216
```

本机实际使用环境：

```powershell
C:\Users\Duck\anaconda3\envs\seat\python.exe benchmarks\run_all.py --seed 20261216
```

只跑单个场景示例：

```powershell
C:\Users\Duck\anaconda3\envs\seat\python.exe benchmarks\generate_dataset.py --seed 20261216 --meta-path benchmarks\results\baseline\dataset.json
C:\Users\Duck\anaconda3\envs\seat\python.exe benchmarks\explain_queries.py --db <temp\benchmark_base.db> --meta benchmarks\results\baseline\dataset.json
C:\Users\Duck\anaconda3\envs\seat\python.exe benchmarks\scenario_a_hot_seat.py --base-db <temp\benchmark_base.db> --work-dir <temp\work>
```

## 口径说明

- 真实服务链路：每个正式轮次将基线库复制到临时目录、启动 `run.py --db <temp.db> serve`（`SEAT_ENV=test`，调度器关闭），由 HTTP 客户端发压；3 轮独立采样取中位数。
- 预热：每个并发/组合先做轻量 warm-up（低并发），不写入正式中位数统计。
- 会话预置：造数时预置全部学生与 20 个管理员会话 Token，避免 PBKDF2 登录耗时进入业务压测；每轮复制时把 `last_seen_at` 刷新为轮次开始时间，业务路径与 `authenticate()` 续期路径分开测量（续期开销见 `auth_touch_probe.json`）。
- 延迟百分位：nearest-rank 方法（见 `common.py`）。
- 场景 C 统计全部实际上报请求；`run_timeout_sweep()` 以独立子进程执行 `run.py sweep` 连到同一临时库；`export_csv` 走真实 `GET /api/admin/export/reservations.csv`。
- 场景 B 的 50 并发因服务端同步依赖线程池饱和，采用高压档 `ops_per_worker=2`（每轮 100 个操作）以限制单轮墙钟；20 并发档 `ops_per_worker=10`。

## 产物

`benchmarks/results/baseline/` 下：

- `environment.json`、`dataset.json`、`run_manifest.json`
- `explain_query_plan.json` / `.csv`
- `scenario_{a,b,c,d}.json`、`scenario_{a,b,c,d}_requests.csv`、`scenario_c_per_second.csv`、各 `_summary.json`
- `auth_touch_probe.json` / `_requests.csv`
- `server_logs/*.log`
- `baseline_summary.json`、`STAGE1_BASELINE_REPORT.md`（由 `summarize_baseline.py` 自动生成）
