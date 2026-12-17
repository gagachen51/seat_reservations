"""Controlled probe: read-only requests with fresh vs stale session last_seen_at.

Shows the cost of authenticate()'s sliding `last_seen_at` renewal: when a session
is idle >120s, every read-only request still opens a separate BEGIN IMMEDIATE
transaction to UPDATE sessions.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from common import (
    RESULTS_DIR,
    auth_cookies,
    auth_headers,
    copy_db_for_round,
    default_work_root,
    ensure_dirs,
    median,
    persist_server_log,
    start_server,
    stop_server,
    student_csrf,
    student_token,
    summarize_latencies,
    write_csv,
    write_json,
)


def parse_lock(log_path: Path) -> dict[str, int]:
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "database_is_locked_log_lines": len(re.findall(r"database is locked", text, re.IGNORECASE)),
        "session_touch_failed_lines": len(re.findall(r"session touch failed", text, re.IGNORECASE)),
        "storage_unavailable_log_lines": len(re.findall(r"storage unavailable", text, re.IGNORECASE)),
    }


def run_round(*, base_db: Path, meta: dict, work_dir: Path, mode: str, concurrency: int, round_index: int, warmup: bool):
    work_db = copy_db_for_round(base_db, work_dir, f"auth_touch_{mode}_r{round_index}")
    if mode == "stale":
        conn = sqlite3.connect(work_db)
        try:
            old = (datetime.now() - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("UPDATE sessions SET last_seen_at = ?", (old,))
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    log_path = work_dir / f"auth_touch_{mode}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path)
    path = (
        f"/api/reservations?date_from={meta['dates']['historical_from']}"
        f"&date_to={meta['dates']['today']}&page=1&page_size=20"
    )
    barrier = threading.Barrier(concurrency)
    records: list[dict] = []
    lock = threading.Lock()

    def worker(i: int):
        tok = student_token(i)
        csrf = student_csrf(i)
        client = httpx.Client(
            base_url=url,
            cookies=auth_cookies(tok, csrf),
            headers=auth_headers(csrf),
            timeout=120.0,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )
        try:
            try:
                client.get("/api/health")
            except Exception:  # noqa: BLE001
                pass
            barrier.wait(timeout=60)
            t0 = time.perf_counter()
            status = None
            err = ""
            try:
                resp = client.get(path)
                elapsed = (time.perf_counter() - t0) * 1000.0
                status = resp.status_code
                if status != 200:
                    err = resp.text[:200]
            except Exception as exc:  # noqa: BLE001
                elapsed = (time.perf_counter() - t0) * 1000.0
                err = f"{type(exc).__name__}: {exc}"
            with lock:
                records.append(
                    {
                        "round": round_index,
                        "mode": mode,
                        "warmup": warmup,
                        "worker": i,
                        "status": status,
                        "error": err,
                        "latency_ms": round(elapsed, 3),
                        "ts_unix_ms": int(time.time() * 1000),
                    }
                )
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(concurrency)]
    wall_start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=180)
    wall_seconds = time.perf_counter() - wall_start
    time.sleep(0.05)
    stop_server(proc, None)
    persist_server_log(log_path)
    summary = {
        "mode": mode,
        "warmup": warmup,
        "round": round_index,
        "concurrency": concurrency,
        "requests": len(records),
        "wall_seconds": round(wall_seconds, 4),
        "qps": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "status_distribution": dict(sorted(Counter(str(r["status"]) for r in records).items())),
        "latency": summarize_latencies([r["latency_ms"] for r in records]),
        "server_log": parse_lock(log_path),
        "server_url_port": port,
    }
    return summary, records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--work-dir", default="")
    args = parser.parse_args()
    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "auth_touch_probe")

    warm_summary, warm_records = run_round(
        base_db=base_db, meta=meta, work_dir=work_dir, mode="fresh",
        concurrency=min(5, args.concurrency), round_index=0, warmup=True,
    )
    all_records = list(warm_records)
    rounds = []
    for mode in ("fresh", "stale"):
        for ridx in range(1, args.rounds + 1):
            summary, recs = run_round(
                base_db=base_db, meta=meta, work_dir=work_dir, mode=mode,
                concurrency=args.concurrency, round_index=ridx, warmup=False,
            )
            rounds.append(summary)
            all_records.extend(recs)
    medians = {}
    for mode in ("fresh", "stale"):
        subset = [r for r in rounds if r["mode"] == mode]
        medians[mode] = {
            "mode": mode,
            "rounds": len(subset),
            "requests": median([r["requests"] for r in subset]),
            "qps_median": round(median([r["qps"] for r in subset]), 3),
            "p50_ms_median": round(median([r["latency"]["p50_ms"] for r in subset]), 3),
            "p95_ms_median": round(median([r["latency"]["p95_ms"] for r in subset]), 3),
            "p99_ms_median": round(median([r["latency"]["p99_ms"] for r in subset]), 3),
            "max_ms_median": round(median([r["latency"]["max_ms"] for r in subset]), 3),
            "session_touch_failed_median": median(
                [r["server_log"]["session_touch_failed_lines"] for r in subset]
            ),
            "http_non_200_median": median(
                [sum(v for k, v in r["status_distribution"].items() if k != "200") for r in subset]
            ),
        }
    payload = {
        "probe": "auth_touch",
        "description": "20 concurrent read-only GET /api/reservations; compare fresh sessions vs sessions idle >120s so authenticate() renews last_seen_at in a write transaction",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "path": "/api/reservations?date_from=historical&date_to=today&page=1&page_size=20",
        "warmup": warm_summary,
        "rounds": rounds,
        "medians": medians,
    }
    write_json(RESULTS_DIR / "auth_touch_probe.json", payload)
    write_csv(
        RESULTS_DIR / "auth_touch_probe_requests.csv",
        ["round", "mode", "warmup", "worker", "status", "error", "latency_ms", "ts_unix_ms"],
        all_records,
    )
    write_json(RESULTS_DIR / "auth_touch_probe_summary.json", {"medians": medians})
    print(json.dumps({"probe": "auth_touch_done", "medians": medians}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
