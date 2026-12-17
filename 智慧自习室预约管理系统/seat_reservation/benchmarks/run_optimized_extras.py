"""Run optimized supplementary measurements: D cold cache, ETag 304 probe, single-run export/sweep."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from common import BENCH_DIR, RESULTS_DIR, collect_environment, ensure_dirs, write_json

PY = sys.executable


def main() -> int:
    ensure_dirs()
    meta = RESULTS_DIR / "dataset.json"
    dataset = json.loads(meta.read_text(encoding="utf-8"))
    base_db = dataset["db_path_temp"]
    work_root = str(Path(base_db).parent / "work_extras")
    steps = []
    commands = [
        (
            "scenario_d_cold_cache",
            PY, str(BENCH_DIR / "scenario_d_analytics.py"),
            "--base-db", base_db, "--meta", str(meta),
            "--work-dir", str(Path(work_root) / "d_cold"),
            "--analytics-cache-ttl", "0", "--out-prefix", "scenario_d_cold",
        ),
        (
            "etag_304_probe",
            PY, str(BENCH_DIR / "probe_etag.py"),
            "--base-db", base_db, "--meta", str(meta),
            "--work-dir", str(Path(work_root) / "etag"),
        ),
        (
            "single_run_optimized",
            PY, str(BENCH_DIR / "supplemental_single_run.py"),
            "--base-db", base_db, "--meta", str(meta),
            "--label", "optimized",
            "--out", str(RESULTS_DIR / "single_run_optimized.json"),
            "--work-dir", str(Path(work_root) / "single"),
        ),
    ]
    for name, *cmd in commands:
        started = datetime.now().isoformat(timespec="seconds")
        t0 = time.perf_counter()
        print(f"[extras] {name}: {' '.join(cmd)}", flush=True)
        proc = subprocess.run(cmd, cwd=str(BENCH_DIR), text=True, capture_output=True)
        entry = {
            "name": name,
            "command": " ".join(cmd),
            "started_at": started,
            "duration_seconds": round(time.perf_counter() - t0, 3),
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-4000:],
            "stderr_tail": proc.stderr[-4000:],
        }
        steps.append(entry)
        if proc.returncode != 0:
            print(proc.stdout[-2000:]); print(proc.stderr[-2000:], file=sys.stderr)
            raise SystemExit(proc.returncode)
        if proc.stdout.strip():
            print(proc.stdout.strip().splitlines()[-1][:800], flush=True)
    write_json(
        RESULTS_DIR / "extras_manifest.json",
        {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "environment": collect_environment(),
            "steps": steps,
        },
    )
    print(json.dumps({"extras_done": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
