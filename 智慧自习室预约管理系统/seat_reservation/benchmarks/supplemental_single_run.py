"""Single-run (no concurrent interference) export_csv and run_timeout_sweep timing."""

from __future__ import annotations

import argparse
import csv
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

from common import (
    PROJECT_ROOT,
    RESULTS_DIR,
    admin_csrf,
    admin_token,
    clean_env_for_server,
    copy_db_for_round,
    default_work_root,
    start_server,
    stop_server,
    write_json,
)


def headers_admin() -> dict[str, str]:
    tok = admin_token(0)
    csrf = admin_csrf(0)
    return {"Cookie": f"seat_session={tok}; seat_csrf={csrf}", "X-CSRF-Token": csrf}


def run_export(*, base_db: Path, meta: dict, work_dir: Path, label: str) -> dict:
    work_db = copy_db_for_round(base_db, work_dir, f"single_export_{label}")
    log_path = work_dir / f"single_export_{label}.server.log"
    proc, url, port = start_server(work_db, log_path)
    try:
        with httpx.Client(base_url=url, timeout=120.0) as client:
            headers = headers_admin()
            before_response = client.get("/api/admin/system", headers=headers)
            before = (
                before_response.json().get("data", {}).get("db", {}).get("lock_metrics")
                if before_response.status_code == 200
                else None
            )
            date_from = meta["export_range"]["date_from"]
            date_to = meta["export_range"]["date_to"]
            path = f"/api/admin/export/reservations.csv?date_from={date_from}&date_to={date_to}"
            started = time.perf_counter()
            response = client.get(path, headers=headers)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            after_response = client.get("/api/admin/system", headers=headers)
            after = (
                after_response.json().get("data", {}).get("db", {}).get("lock_metrics")
                if after_response.status_code == 200
                else None
            )
        rows_count = None
        if response.status_code == 200:
            text = response.content.decode("utf-8-sig")
            reader = csv.reader(io.StringIO(text))
            next(reader, None)
            rows_count = sum(1 for _ in reader)
        delta = None
        if before is not None and after is not None:
            delta = {
                "write_transactions": after["write_transactions"] - before["write_transactions"],
                "hold_total_ms": round(after["hold_total_ms"] - before["hold_total_ms"], 3),
                "begin_wait_total_ms": round(after["begin_wait_total_ms"] - before["begin_wait_total_ms"], 3),
                "write_retries": after["write_retries"] - before["write_retries"],
                "busy_errors": after["busy_errors"] - before["busy_errors"],
            }
        return {
            "label": label,
            "status": response.status_code,
            "latency_ms": round(elapsed_ms, 3),
            "bytes": len(response.content),
            "data_rows": rows_count,
            "export_range": meta["export_range"],
            "lock_metrics_available": before is not None and after is not None,
            "lock_metrics_delta": delta,
            "server_url_port": port,
        }
    finally:
        stop_server(proc, None)


def run_sweep(*, base_db: Path, meta: dict, work_dir: Path, label: str) -> dict:
    work_db = copy_db_for_round(base_db, work_dir, f"single_sweep_{label}")
    cmd = [sys.executable, str(PROJECT_ROOT / "run.py"), "--db", str(work_db), "sweep"]
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=clean_env_for_server(work_db),
        capture_output=True,
        text=True,
        timeout=180,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    summary = None
    try:
        summary = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        summary = None
    return {
        "label": label,
        "returncode": proc.returncode,
        "duration_ms": round(elapsed_ms, 3),
        "summary": summary,
        "stdout": proc.stdout[-1000:],
        "stderr": proc.stderr[-1000:],
        "command": " ".join(cmd),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--label", default="optimized")
    parser.add_argument("--out", required=True)
    parser.add_argument("--work-dir", default="")
    args = parser.parse_args()
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "single_run")
    work_dir.mkdir(parents=True, exist_ok=True)
    export = run_export(base_db=Path(args.base_db), meta=meta, work_dir=work_dir, label=args.label)
    sweep = run_sweep(base_db=Path(args.base_db), meta=meta, work_dir=work_dir, label=args.label)
    payload = {
        "label": args.label,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "export_csv": export,
        "run_timeout_sweep": sweep,
        "work_dir": str(work_dir),
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(out_path, payload)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
