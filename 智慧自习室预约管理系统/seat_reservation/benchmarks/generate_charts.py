"""Generate 4 high-contrast performance charts from persisted baseline/optimized JSON & CSV."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "benchmarks" / "results" / "baseline"
OPT = ROOT / "benchmarks" / "results" / "optimized"
OUT = ROOT / "docs" / "performance" / "charts"
OUT.mkdir(parents=True, exist_ok=True)

plt.rcParams.update(
    {
        "font.size": 16,
        "axes.titlesize": 20,
        "axes.labelsize": 22,
        "legend.fontsize": 24,
        "axes.unicode_minus": False,
        "font.sans-serif": ["Microsoft YaHei", "SimHei", "Arial Unicode MS", "DejaVu Sans"],
        "axes.linewidth": 1.8,
        "lines.linewidth": 3.0,
        "lines.markersize": 10,
        "savefig.dpi": 300,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
    }
)


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def medians_by(rows, key, value):
    out = {}
    for row in rows:
        out.setdefault(row[key], []).append(row[value])
    return {k: median(v) for k, v in out.items()}


def style_axes(ax, *, log_y=False):
    ax.grid(True, which="both", linestyle="--", alpha=0.35)
    if log_y:
        ax.set_yscale("log")
    ax.tick_params(labelsize=15)
    for spine in ax.spines.values():
        spine.set_linewidth(1.8)


def chart_latency():
    ab = load(BASE / "scenario_a.json")
    ao = load(OPT / "scenario_a.json")
    bb = load(BASE / "scenario_b.json")
    bo = load(OPT / "scenario_b.json")
    cb = load(BASE / "scenario_c.json")
    co = load(OPT / "scenario_c.json")
    db = load(BASE / "scenario_d.json")
    dc = load(OPT / "scenario_d_cold.json")
    dh = load(OPT / "scenario_d.json")

    colors = {"p50_ms_median": "#1f77b4", "p95_ms_median": "#ff7f0e", "p99_ms_median": "#d62728"}
    labels = {"p50_ms_median": "P50", "p95_ms_median": "P95", "p99_ms_median": "P99"}

    fig, axes = plt.subplots(2, 2, figsize=(28, 21), constrained_layout=True)

    # A
    ax = axes[0][0]
    x = [m["concurrency"] for m in ab["medians"]]
    ob = {m["concurrency"]: m for m in ab["medians"]}
    oo = {m["concurrency"]: m for m in ao["medians"]}
    for key, color in colors.items():
        ax.plot(x, [ob[c][key] for c in x], linestyle="--", marker="o", color=color,
                markerfacecolor="white", label=f"基线 {labels[key]}")
        ax.plot(x, [oo[c][key] for c in x], linestyle="-", marker="s", color=color,
                label=f"优化 {labels[key]}")
    style_axes(ax, log_y=True)
    ax.set_xticks(x)
    ax.set_xlabel("并发线程数")
    ax.set_ylabel("延迟 (ms, 对数坐标)")
    ax.set_title("场景 A 热点单座秒杀（对数坐标）")
    ax.legend(loc="upper left", ncol=2, fontsize=14, framealpha=0.95)
    ax.annotate("优化后各并发 5xx=0、恰好1条成功/零超卖", xy=(0.03, 0.04), xycoords="axes fraction",
                fontsize=15, color="#145a32", bbox=dict(boxstyle="round", fc="#eafaf1", ec="#145a32"))

    # B
    ax = axes[0][1]
    x = [m["concurrency"] for m in bb["medians"]]
    ob = {m["concurrency"]: m for m in bb["medians"]}
    oo = {m["concurrency"]: m for m in bo["medians"]}
    for key, color in colors.items():
        ax.plot(x, [ob[c][key] for c in x], linestyle="--", marker="o", color=color,
                markerfacecolor="white", label=f"基线 {labels[key]}")
        ax.plot(x, [oo[c][key] for c in x], linestyle="-", marker="s", color=color,
                label=f"优化 {labels[key]}")
    style_axes(ax, log_y=True)
    ax.set_xticks(x)
    ax.set_xlabel("并发线程数")
    ax.set_ylabel("延迟 (ms, 对数坐标)")
    ax.set_title("场景 B 分散座位高频写（对数坐标）")
    ax.legend(loc="upper left", ncol=2, fontsize=14, framealpha=0.95)
    ax.annotate("基线 50 并发 5xx 中位 78；优化后 0", xy=(0.03, 0.04), xycoords="axes fraction",
                fontsize=15, color="#145a32", bbox=dict(boxstyle="round", fc="#eafaf1", ec="#145a32"))

    # C
    ax = axes[1][0]
    metrics = ["p50_ms_median", "p95_ms_median", "p99_ms_median"]
    xs = range(len(metrics))
    width = 0.36
    base_vals = [cb["medians"][m] for m in metrics]
    opt_vals = [co["medians"][m] for m in metrics]
    ax.bar([i - width / 2 for i in xs], base_vals, width, color="#b03a2e", label="基线")
    ax.bar([i + width / 2 for i in xs], opt_vals, width, color="#1e8449", label="优化")
    for i, (b, o) in enumerate(zip(base_vals, opt_vals)):
        ax.text(i - width / 2, b * 1.15, f"{b:.0f}", ha="center", fontsize=13)
        ax.text(i + width / 2, o * 1.15, f"{o:.0f}", ha="center", fontsize=13)
    style_axes(ax, log_y=True)
    ax.set_xticks(list(xs), ["P50", "P95", "P99"])
    ax.set_ylabel("延迟 (ms, 对数坐标)")
    ax.set_title("场景 C 读写混合+干扰（50并发）")
    ax.legend(fontsize=18)
    ax.annotate("优化后 5xx=0；基线中位40", xy=(0.03, 0.04), xycoords="axes fraction",
                fontsize=15, color="#145a32", bbox=dict(boxstyle="round", fc="#eafaf1", ec="#145a32"))

    # D worst window c15/90d; cold vs hot
    ax = axes[1][1]
    def pick(doc, c, w):
        return next(m for m in doc["medians"] if m["concurrency"] == c and m["window_days"] == w)
    b15 = pick(db, 15, 90)
    c15 = pick(dc, 15, 90)
    h15 = pick(dh, 15, 90)
    variants = ["基线", "优化冷缓存", "优化热缓存"]
    vals = {
        "p50_ms_median": [b15["p50_ms_median"], c15["p50_ms_median"], h15["p50_ms_median"]],
        "p95_ms_median": [b15["p95_ms_median"], c15["p95_ms_median"], h15["p95_ms_median"]],
        "p99_ms_median": [b15["p99_ms_median"], c15["p99_ms_median"], h15["p99_ms_median"]],
    }
    xs = range(len(variants))
    width = 0.25
    bar_colors = {"p50_ms_median": "#1f77b4", "p95_ms_median": "#ff7f0e", "p99_ms_median": "#d62728"}
    for idx, key in enumerate(("p50_ms_median", "p95_ms_median", "p99_ms_median")):
        offset = (idx - 1) * width
        ax.bar([i + offset for i in xs], vals[key], width, color=bar_colors[key], label=labels[key])
        for i, v in enumerate(vals[key]):
            ax.text(i + offset, v * 1.12, f"{v:.0f}", ha="center", fontsize=12)
    style_axes(ax, log_y=True)
    ax.set_xticks(list(xs), variants)
    ax.set_ylabel("延迟 (ms, 对数坐标)")
    ax.set_title("场景 D 15并发×90天（冷=仅索引/SQL，热=TTL/ETag）")
    ax.legend(fontsize=16)
    ax.annotate("D 其余窗口/并发见报告表；A/B/C 延迟量级差异大故采用对数坐标", xy=(0.02, 0.02),
                xycoords="axes fraction", fontsize=13)

    fig.suptitle("P50 / P95 / P99 延迟：基线 vs 优化后", fontsize=26, fontweight="bold")
    path = OUT / "latency_comparison.png"
    fig.savefig(path, dpi=300, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_throughput():
    bb = load(BASE / "scenario_b.json")
    bo = load(OPT / "scenario_b.json")
    db = load(BASE / "scenario_d.json")
    dc = load(OPT / "scenario_d_cold.json")
    dh = load(OPT / "scenario_d.json")

    def bmed(doc, c):
        return next(m for m in doc["medians"] if m["concurrency"] == c)

    b20b, b50b = bmed(bb, 20), bmed(bb, 50)
    b20o, b50o = bmed(bo, 20), bmed(bo, 50)

    fig, axes = plt.subplots(1, 2, figsize=(28, 12), constrained_layout=True)

    ax = axes[0]
    categories = ["20并发\n请求TPS", "20并发\n操作TPS", "50并发\n请求TPS", "50并发\n操作TPS"]
    base_vals = [b20b["request_tps_median"], b20b["ops_tps_median"], b50b["request_tps_median"], b50b["ops_tps_median"]]
    opt_vals = [b20o["request_tps_median"], b20o["ops_tps_median"], b50o["request_tps_median"], b50o["ops_tps_median"]]
    x = range(len(categories))
    w = 0.36
    ax.bar([i - w / 2 for i in x], base_vals, w, color="#b03a2e", label="基线")
    ax.bar([i + w / 2 for i in x], opt_vals, w, color="#1e8449", label="优化")
    for i, (b, o) in enumerate(zip(base_vals, opt_vals)):
        ax.text(i - w / 2, b * 1.15, f"{b:.1f}", ha="center", fontsize=13)
        ax.text(i + w / 2, o * 1.15, f"{o:.1f}", ha="center", fontsize=13)
    style_axes(ax, log_y=True)
    ax.set_xticks(list(x), categories)
    ax.set_ylabel("TPS（对数坐标）")
    ax.set_title("场景 B 写入吞吐对比")
    ax.legend(fontsize=20)

    ax = axes[1]
    def keyfn(m):
        return (m["concurrency"], m["window_days"])
    base_map = {keyfn(m): m for m in db["medians"]}
    cold_map = {keyfn(m): m for m in dc["medians"]}
    hot_map = {keyfn(m): m for m in dh["medians"]}
    keys = sorted(base_map)
    labels = [f"{c}并发\n{w}天" for c, w in keys]
    base_q = [base_map[k]["qps_median"] for k in keys]
    cold_q = [cold_map[k]["qps_median"] for k in keys]
    hot_q = [hot_map[k]["qps_median"] for k in keys]
    x = range(len(keys))
    w = 0.27
    ax.bar([i - w for i in x], base_q, w, color="#b03a2e", label="基线")
    ax.bar(list(x), cold_q, w, color="#2e86c1", label="优化-冷缓存")
    ax.bar([i + w for i in x], hot_q, w, color="#1e8449", label="优化-热缓存")
    for i in x:
        ax.text(i - w, base_q[i] * 1.12, f"{base_q[i]:.1f}", ha="center", fontsize=10, rotation=90)
        ax.text(i, cold_q[i] * 1.12, f"{cold_q[i]:.1f}", ha="center", fontsize=10, rotation=90)
        ax.text(i + w, hot_q[i] * 1.12, f"{hot_q[i]:.1f}", ha="center", fontsize=10, rotation=90)
    style_axes(ax, log_y=True)
    ax.set_xticks(list(x), labels)
    ax.set_ylabel("QPS（对数坐标）")
    ax.set_title("场景 D 运营分析 QPS：冷/热缓存")
    ax.legend(fontsize=18)

    fig.suptitle("吞吐对比：场景 B TPS 与场景 D QPS", fontsize=26, fontweight="bold")
    path = OUT / "throughput_comparison.png"
    fig.savefig(path, dpi=300, bbox_inches="tight")
    plt.close(fig)
    return path


def _read_buckets(path: Path):
    """Median P99 per second across formal rounds, plus per-round peaks."""
    data = defaultdict(list)
    with path.open(encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if int(row["round"]) <= 0:
                continue
            data[int(row["second"])].append(float(row["p99_ms"]))
    return {sec: median(vals) for sec, vals in data.items()}


def chart_scene_c_spike():
    base = _read_buckets(BASE / "scenario_c_per_second.csv")
    opt = _read_buckets(OPT / "scenario_c_per_second.csv")
    max_sec = max(max(base), max(opt))
    xs = list(range(max_sec + 1))
    yb = [base.get(s, float("nan")) for s in xs]
    yo = [opt.get(s, float("nan")) for s in xs]

    fig, ax = plt.subplots(figsize=(22, 12), constrained_layout=True)
    ax.plot(xs, yb, marker="o", color="#b03a2e", linestyle="--", label="基线 P99（逐秒中位）")
    ax.plot(xs, yo, marker="s", color="#1e8449", linestyle="-", label="优化后 P99（逐秒中位）")
    ax.axvline(2, color="#7d3c98", linestyle=":", linewidth=3)
    ax.axvline(5, color="#b9770e", linestyle=":", linewidth=3)
    ax.text(2.15, max(max(yb), max(yo)) * 0.65, "sweep 触发 (2s)", fontsize=17, color="#7d3c98")
    ax.text(5.15, max(max(yb), max(yo)) * 0.45, "export_csv 触发 (5s)", fontsize=17, color="#b9770e")
    style_axes(ax, log_y=True)
    ax.set_xlabel("负载开始后秒数")
    ax.set_ylabel("P99 延迟 (ms, 对数坐标)")
    ax.set_title("场景 C 逐秒 P99 延迟毛刺（50并发，70%读+30%写）")
    ax.legend(fontsize=20)
    ax.annotate(
        f"基线最大逐秒中位 P99={max(base.values()):.0f} ms\n优化后最大逐秒中位 P99={max(opt.values()):.0f} ms\n"
        "基线尾部毛刺来自锁等待/线程池饥饿；优化后全程 5xx=0",
        xy=(0.03, 0.04), xycoords="axes fraction", fontsize=15,
        bbox=dict(boxstyle="round", fc="#fef9e7", ec="#b7950b"),
    )
    path = OUT / "scene_c_spike_timeline.png"
    fig.savefig(path, dpi=300, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_lock():
    ab = load(BASE / "scenario_a.json")
    ao = load(OPT / "scenario_a.json")
    bb = load(BASE / "scenario_b.json")
    bo = load(OPT / "scenario_b.json")
    cb = load(BASE / "scenario_c.json")
    co = load(OPT / "scenario_c.json")
    pb = load(BASE / "auth_touch_probe.json")
    po = load(OPT / "auth_touch_probe.json")
    sb = load(OPT / "single_run_baseline.json")
    so = load(OPT / "single_run_optimized.json")

    def med(doc, **kw):
        return next(m for m in doc["medians"] if all(m.get(k) == v for k, v in kw.items()))

    fig, axes = plt.subplots(2, 2, figsize=(28, 20), constrained_layout=True)

    # 5xx
    ax = axes[0][0]
    cats = ["A 50并发", "A 100并发", "B 50并发", "C 混合50并发"]
    base_5xx = [
        med(ab, concurrency=50)["http_5xx_median"],
        med(ab, concurrency=100)["http_5xx_median"],
        med(bb, concurrency=50)["http_5xx_median"],
        cb["medians"]["http_5xx_median"],
    ]
    opt_5xx = [
        med(ao, concurrency=50)["http_5xx_median"],
        med(ao, concurrency=100)["http_5xx_median"],
        med(bo, concurrency=50)["http_5xx_median"],
        co["medians"]["http_5xx_median"],
    ]
    x = range(len(cats))
    w = 0.36
    ax.bar([i - w / 2 for i in x], base_5xx, w, color="#b03a2e", label="基线")
    ax.bar([i + w / 2 for i in x], opt_5xx, w, color="#1e8449", label="优化后")
    for i, (b, o) in enumerate(zip(base_5xx, opt_5xx)):
        ax.text(i - w / 2, b + 1.5, f"{b:.0f}", ha="center", fontsize=14)
        ax.text(i + w / 2, o + 1.5, f"{o:.0f}", ha="center", fontsize=14)
    style_axes(ax)
    ax.set_xticks(list(x), cats)
    ax.set_ylabel("5xx / 锁超时次数（中位）")
    ax.set_title("5xx / STORAGE_UNAVAILABLE 计数")
    ax.legend(fontsize=18)

    # auth probe: stale-induced extra P50 overhead, annotate absolute fresh/stale
    ax = axes[0][1]
    base_overhead = pb["medians"]["stale"]["p50_ms_median"] - pb["medians"]["fresh"]["p50_ms_median"]
    opt_overhead = po["medians"]["stale"]["p50_ms_median"] - po["medians"]["fresh"]["p50_ms_median"]
    base_p = [base_overhead]
    opt_p = [opt_overhead]
    xs = [0]
    ax.bar([i - w / 2 for i in xs], base_p, w, color="#b03a2e", label="基线")
    ax.bar([i + w / 2 for i in xs], opt_p, w, color="#1e8449", label="优化后")
    ax.text(0 - w / 2, base_overhead + 2, f"{base_overhead:.1f}", ha="center", fontsize=16)
    ax.text(0 + w / 2, opt_overhead + 2, f"{opt_overhead:.1f}", ha="center", fontsize=16)
    style_axes(ax)
    ax.set_xticks(xs, ["stale 相对 fresh 的 P50 增量"])
    ax.set_ylabel("额外续期开销 (ms)")
    ax.set_title("authenticate() stale 续期额外开销（20并发只读）")
    ax.legend(fontsize=18)
    ax.annotate(
        "基线 fresh/stale P50: {:.1f}/{:.1f} ms\n优化后 fresh/stale P50: {:.1f}/{:.1f} ms\n".format(
            pb['medians']['fresh']['p50_ms_median'], pb['medians']['stale']['p50_ms_median'],
            po['medians']['fresh']['p50_ms_median'], po['medians']['stale']['p50_ms_median'],
        )
        + "绝对延迟受主机噪声影响，短 busy_timeout 主要保证遇忙跳过、不阻塞",
        xy=(0.02, 0.96), xycoords="axes fraction", va="top", fontsize=13,
        bbox=dict(boxstyle="round", fc="#fef9e7", ec="#b7950b"),
    )

    # single-run export/sweep
    ax = axes[1][0]
    cats = ["单跑 export_csv(10,000行)", "单跑 run_timeout_sweep"]
    base_single = [sb["export_csv"]["latency_ms"], sb["run_timeout_sweep"]["duration_ms"]]
    opt_single = [so["export_csv"]["latency_ms"], so["run_timeout_sweep"]["duration_ms"]]
    x = range(len(cats))
    ax.bar([i - w / 2 for i in x], base_single, w, color="#b03a2e", label="基线(3bc30ca)")
    ax.bar([i + w / 2 for i in x], opt_single, w, color="#1e8449", label="优化后")
    for i, (b, o) in enumerate(zip(base_single, opt_single)):
        ax.text(i - w / 2, b + 25, f"{b:.0f}", ha="center", fontsize=14)
        ax.text(i + w / 2, o + 25, f"{o:.0f}", ha="center", fontsize=14)
    style_axes(ax)
    ax.set_xticks(list(x), cats)
    ax.set_ylabel("耗时 (ms)")
    ax.set_title("无并发干扰单跑耗时（worktree 基线对照）")
    ax.legend(fontsize=16)
    delta = so["export_csv"].get("lock_metrics_delta") or {}
    hold = delta.get("hold_total_ms")
    if hold is not None:
        ax.annotate(
            f"优化后导出审计写锁持锁 {hold:.2f} ms\n导出总耗时主要来自 10,000 行查询+CSV序列化",
            xy=(0.02, 0.72), xycoords="axes fraction", fontsize=14,
            bbox=dict(boxstyle="round", fc="#eafaf1", ec="#145a32"),
        )

    # C interference sweep/export
    ax = axes[1][1]
    cats = ["sweep(场景C干扰)", "export_csv(场景C干扰)"]
    base_i = [cb["medians"]["sweep_duration_ms_median"], cb["medians"]["export_latency_ms_median"]]
    opt_i = [co["medians"]["sweep_duration_ms_median"], co["medians"]["export_latency_ms_median"]]
    x = range(len(cats))
    ax.bar([i - w / 2 for i in x], base_i, w, color="#b03a2e", label="基线")
    ax.bar([i + w / 2 for i in x], opt_i, w, color="#1e8449", label="优化后")
    for i, (b, o) in enumerate(zip(base_i, opt_i)):
        ax.text(i - w / 2, b * 1.08, f"{b:.0f}", ha="center", fontsize=13)
        ax.text(i + w / 2, o * 1.08, f"{o:.0f}", ha="center", fontsize=13)
    style_axes(ax, log_y=True)
    ax.set_xticks(list(x), cats)
    ax.set_ylabel("耗时 (ms, 对数坐标)")
    ax.set_title("场景 C 并发干扰下 sweep / export 耗时")
    ax.legend(fontsize=18)

    fig.suptitle("锁竞争指标：5xx、会话续期探针、单跑与并发干扰耗时", fontsize=26, fontweight="bold")
    path = OUT / "lock_contention_metrics.png"
    fig.savefig(path, dpi=300, bbox_inches="tight")
    plt.close(fig)
    return path


def main():
    paths = [
        chart_latency(),
        chart_throughput(),
        chart_scene_c_spike(),
        chart_lock(),
    ]
    for path in paths:
        print(path)


if __name__ == "__main__":
    main()
