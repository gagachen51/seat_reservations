"""Probe ETag / If-None-Match 304 hot response throughput & latency (optimized only)."""

from __future__ import annotations

import argparse
import json
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from common import (
    RESULTS_DIR,
    admin_csrf,
    admin_token,
    copy_db_for_round,
    default_work_root,
    ensure_dirs,
    median,
    persist_server_log,
    start_server,
    stop_server,
    summarize_latencies,
    write_csv,
    write_json,
)


def headers_for(index: int, *, etag: str | None = None) -> dict[str, str]:
    tok = admin_token(index % 20)
    csrf = admin_csrf(index % 20)
    headers = {"Cookie": f"seat_session={tok}; seat_csrf={csrf}", "X-CSRF-Token": csrf}
    if etag:
        headers["If-None-Match"] = etag
    return headers


def run_round(*, base_db: Path, meta: dict, work_dir: Path, concurrency: int, window_days: int, requests_per_worker: int, prefix: str, round_index: int) -> tuple[dict, list[dict]]:
    work_db = copy_db_for_round(base_db, work_dir, f"{prefix}_c{concurrency}_w{window_days}_r{round_index}")
    log_path = work_dir / f"{prefix}_c{concurrency}_w{window_days}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path)
    today = date.fromisoformat(meta["dates"]["today"])
    date_from = (today - timedelta(days=window_days - 1)).isoformat()
    path = f"/api/admin/analytics?date_from={date_from}&date_to={today.isoformat()}"
    try:
        with httpx.Client(base_url=url, timeout=120.0) as prime:
            first = prime.get(path, headers=headers_for(0))
            if first.status_code != 200:
                raise RuntimeError(f"prime failed {first.status_code}")
            etag = first.headers.get("etag")
            assert etag
        barrier = threading.Barrier(concurrency)
        records: list[dict] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            client = httpx.Client(base_url=url, timeout=120.0)
            try:
                barrier.wait(timeout=60)
                for req_idx in range(requests_per_worker):
                    started = time.perf_counter()
                    status = None
                    err = ""
                    try:
                        resp = client.get(path, headers=headers_for(index, etag=etag))
                        elapsed = (time.perf_counter() - started) * 1000.0
                        status = resp.status_code
                        if status != 304:
                            err = resp.text[:200]
                    except Exception as exc:  # noqa: BLE001
                        elapsed = (time.perf_counter() - started) * 1000.0
                        err = f"{type(exc).__name__}: {exc}"
                    with lock:
                        records.append(
                            {
                                "round": round_index,
                                "concurrency": concurrency,
                                "window_days": window_days,
                                "worker": index,
                                "req_index": req_idx,
                                "status": status,
                                "error": err,
                                "latency_ms": round(elapsed, 3),
                            }
                        )
            finally:
                client.close()

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(concurrency)]
        wall_start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        wall_seconds = time.perf_counter() - wall_start
        time.sleep(0.05)
    finally:
        stop_server(proc, None)
        persist_server_log(log_path)
    summary = {
        "concurrency": concurrency,
        "window_days": window_days,
        "round": round_index,
        "requests": len(records),
        "wall_seconds": round(wall_seconds, 4),
        "qps": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "status_distribution": dict(sorted(Counter(str(r["status"]) for r in records).items())),
        "latency": summarize_latencies([r["latency_ms"] for r in records]),
        "etag": etag,
    }
    return summary, records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=15)
    parser.add_argument("--windows", default="7,30,90")
    parser.add_argument("--requests-per-worker", type=int, default=6)
    parser.add_argument("--work-dir", default="")
    args = parser.parse_args()
    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "etag_probe")
    windows = [int(w) for w in args.windows.split(",") if w.strip()]
    all_records = []
    rounds = []
    for window in windows:
        for ridx in range(1, args.rounds + 1):
            summary, records = run_round(
                base_db=base_db, meta=meta, work_dir=work_dir,
                concurrency=args.concurrency, window_days=window,
                requests_per_worker=args.requests_per_worker,
                prefix="etag_probe", round_index=ridx,
            )
            summary["window_days"] = window
            rounds.append(summary)
            all_records.extend(records)
    medians = []
    for window in windows:
        subset = [r for r in rounds if r["window_days"] == window]
        medians.append(
            {
                "window_days": window,
                "concurrency": args.concurrency,
                "rounds": len(subset),
                "requests_median": median([r["requests"] for r in subset]),
                "qps_median": round(median([r["qps"] for r in subset]), 3),
                "p50_ms_median": round(median([r["latency"]["p50_ms"] for r in subset]), 3),
                "p95_ms_median": round(median([r["latency"]["p95_ms"] for r in subset]), 3),
                "p99_ms_median": round(median([r["latency"]["p99_ms"] for r in subset]), 3),
                "max_ms_median": round(median([r["latency"]["max_ms"] for r in subset]), 3),
                "status_304_median": median(
                    [r["status_distribution"].get("304", 0) for r in subset]
                ),
            }
        )
    payload = {
        "probe": "etag_304",
        "description": "Conditional GET /api/admin/analytics with If-None-Match after prime; optimized hot cache returns 304",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "rounds": rounds,
        "medians": medians,
    }
    write_json(RESULTS_DIR / "etag_304_probe.json", payload)
    write_csv(
        RESULTS_DIR / "etag_304_probe_requests.csv",
        ["round", "concurrency", "window_days", "worker", "req_index", "status", "error", "latency_ms"],
        all_records,
    )
    write_json(RESULTS_DIR / "etag_304_probe_summary.json", {"medians": medians})
    print(json.dumps({"probe": "etag_304_done", "medians": medians}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
