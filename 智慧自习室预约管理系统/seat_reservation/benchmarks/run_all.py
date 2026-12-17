"""Run the complete Stage-1 baseline benchmark pipeline and record exact commands."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from common import (
    BENCH_DIR,
    RESULTS_DIR,
    collect_environment,
    ensure_dirs,
    write_json,
)


def run_step(name: str, cmd: list[str], manifest: list[dict], *, timeout: int = 1800) -> subprocess.CompletedProcess:
    started = datetime.now().isoformat(timespec="seconds")
    t0 = time.perf_counter()
    print(f"[bench] {name}: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(BENCH_DIR), text=True, capture_output=True, timeout=timeout)
    duration = time.perf_counter() - t0
    entry = {
        "name": name,
        "command": " ".join(cmd),
        "cwd": str(BENCH_DIR),
        "started_at": started,
        "duration_seconds": round(duration, 3),
        "returncode": proc.returncode,
        "stdout_tail": proc.stdout[-4000:],
        "stderr_tail": proc.stderr[-4000:],
    }
    manifest.append(entry)
    if proc.returncode != 0:
        print(proc.stdout[-4000:], flush=True)
        print(proc.stderr[-4000:], file=sys.stderr, flush=True)
        raise RuntimeError(f"step {name} failed rc={proc.returncode}")
    if proc.stdout.strip():
        print(proc.stdout.strip().splitlines()[-1], flush=True)
    return proc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=20261216)
    parser.add_argument("--skip-warmup", action="store_true")
    args = parser.parse_args()
    ensure_dirs()
    py = sys.executable
    manifest: list[dict] = []
    pipeline_started = datetime.now().isoformat(timespec="seconds")
    t_all = time.perf_counter()

    env = collect_environment()
    write_json(RESULTS_DIR / "environment.json", env)
    print(json.dumps({"environment": env}, ensure_ascii=False, indent=2), flush=True)

    # 1) Deterministic dataset in the system temp directory.
    proc = run_step(
        "generate_dataset",
        [
            py,
            str(BENCH_DIR / "generate_dataset.py"),
            "--seed", str(args.seed),
            "--meta-path", str(RESULTS_DIR / "dataset.json"),
        ],
        manifest,
    )
    dataset_line = json.loads(proc.stdout.strip().splitlines()[-1])
    base_db = dataset_line["db"]
    meta_path = str(RESULTS_DIR / "dataset.json")
    work_root = str(Path(base_db).parent / "work")

    # 2) EXPLAIN QUERY PLAN on the generated DB.
    run_step(
        "explain_query_plan",
        [
            py,
            str(BENCH_DIR / "explain_queries.py"),
            "--db", base_db,
            "--meta", meta_path,
        ],
        manifest,
    )

    # 2b) Controlled fresh-vs-stale session renewal probe.
    run_step(
        "auth_touch_probe",
        [
            py,
            str(BENCH_DIR / "probe_auth_touch.py"),
            "--base-db", base_db,
            "--meta", meta_path,
            "--work-dir", str(Path(work_root) / "auth_touch_probe"),
        ],
        manifest,
    )

    common_args = ["--meta", meta_path, "--work-dir", work_root]
    if args.skip_warmup:
        common_args.append("--skip-warmup")

    # 3) Four scenario scripts, each with warm-up + 3 formal rounds.
    run_step(
        "scenario_a_hot_seat",
        [py, str(BENCH_DIR / "scenario_a_hot_seat.py"), "--base-db", base_db, *common_args],
        manifest,
    )
    run_step(
        "scenario_b_scattered_writes",
        [py, str(BENCH_DIR / "scenario_b_scattered_writes.py"), "--base-db", base_db, *common_args],
        manifest,
    )
    run_step(
        "scenario_c_mixed_interference",
        [py, str(BENCH_DIR / "scenario_c_mixed.py"), "--base-db", base_db, *common_args],
        manifest,
    )
    run_step(
        "scenario_d_analytics_reads",
        [
            py, str(BENCH_DIR / "scenario_d_analytics.py"), "--base-db", base_db,
            *common_args, "--prime-cache", "--analytics-cache-ttl", "30",
        ],
        manifest,
    )

    # 4) Consolidate a compact summary file for reporting.
    def load(name: str):
        return json.loads((RESULTS_DIR / name).read_text(encoding="utf-8"))

    a = load("scenario_a_summary.json")
    b = load("scenario_b_summary.json")
    c = load("scenario_c_summary.json")
    d = load("scenario_d_summary.json")
    touch = load("auth_touch_probe_summary.json")
    explain = load("explain_query_plan.json")
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seed": args.seed,
        "environment": env,
        "dataset": {k: v for k, v in load("dataset.json").items() if k not in ("checkin_targets",)},
        "explain": {
            "total_queries": explain["total_queries"],
            "scan_queries": explain["scan_queries"],
            "scan_list": [
                {"id": r["id"], "source": r["source"], "scan_details": r["scan_details"]}
                for r in explain["results"]
                if r["has_scan"]
            ],
        },
        "scenario_a_medians": a["medians"],
        "scenario_a_assertions": a["assertions"],
        "scenario_b_medians": b["medians"],
        "scenario_c_medians": [c["medians"]],
        "scenario_d_medians": d["medians"],
        "auth_touch_probe_medians": touch["medians"],
    }
    write_json(RESULTS_DIR / "baseline_summary.json", summary)
    write_json(
        RESULTS_DIR / "run_manifest.json",
        {
            "pipeline_started_at": pipeline_started,
            "pipeline_finished_at": datetime.now().isoformat(timespec="seconds"),
            "pipeline_duration_seconds": round(time.perf_counter() - t_all, 3),
            "python_executable": py,
            "base_db_temp": base_db,
            "work_root_temp": work_root,
            "steps": manifest,
        },
    )
    print(json.dumps({"pipeline_done": True, "duration_s": round(time.perf_counter() - t_all, 2)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
