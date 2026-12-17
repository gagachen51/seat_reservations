"""Scenario D: high-frequency /api/admin/analytics reads (7/30/90 day windows)."""

from __future__ import annotations

import argparse
import json
import re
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
    persist_server_log,
    median,
    start_server,
    stop_server,
    summarize_latencies,
    write_csv,
    write_json,
)


def parse_lock_mentions(log_path: Path) -> dict[str, int]:
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "database_is_locked_log_lines": len(re.findall(r"database is locked", text, re.IGNORECASE)),
        "storage_unavailable_log_lines": len(re.findall(r"storage unavailable", text, re.IGNORECASE)),
        "status_500_log_lines": len(re.findall(r"\s500\s", text)),
        "status_503_log_lines": len(re.findall(r"\s503\s", text)),
    }


def request_headers(token: str, csrf: str) -> dict[str, str]:
    return {"Cookie": f"seat_session={token}; seat_csrf={csrf}", "X-CSRF-Token": csrf}


def run_combo(
    *,
    base_db: Path,
    meta: dict,
    work_dir: Path,
    concurrency: int,
    window_days: int,
    requests_per_worker: int,
    tag: str,
    round_index: int,
    warmup: bool = False,
    extra_env: dict[str, str] | None = None,
    prime_cache: bool = False,
    prefix: str = "scenario_d",
) -> tuple[dict, list[dict]]:
    work_db = copy_db_for_round(
        base_db, work_dir, f"{prefix}_{tag}_c{concurrency}_w{window_days}_r{round_index}"
    )
    log_path = work_dir / f"{prefix}_{tag}_c{concurrency}_w{window_days}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path, extra_env=extra_env)
    today = date.fromisoformat(meta["dates"]["today"])
    date_from = (today - timedelta(days=window_days - 1)).isoformat()
    date_to = today.isoformat()
    path = f"/api/admin/analytics?date_from={date_from}&date_to={date_to}"
    if prime_cache:
        with httpx.Client(base_url=url, timeout=120.0) as prime_client:
            prime_headers = request_headers(admin_token(0), admin_csrf(0))
            prime_resp = prime_client.get(path, headers=prime_headers)
            if prime_resp.status_code != 200:
                stop_server(proc, None)
                raise RuntimeError(f"prime cache failed: {prime_resp.status_code} {prime_resp.text[:200]}")
    barrier = threading.Barrier(concurrency)
    records: list[dict] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        tok = admin_token(index % 20)
        csrf = admin_csrf(index % 20)
        headers = request_headers(tok, csrf)
        client = httpx.Client(
            base_url=url,
            timeout=120.0,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )
        try:
            try:
                client.get("/api/health")
            except Exception:  # noqa: BLE001
                pass
            barrier.wait(timeout=60)
            for req_idx in range(requests_per_worker):
                started = time.perf_counter()
                status = None
                error_code = ""
                exception = ""
                body = {}
                try:
                    response = client.get(path, headers=headers)
                    elapsed = (time.perf_counter() - started) * 1000.0
                    status = response.status_code
                    try:
                        parsed = response.json()
                        body = parsed if isinstance(parsed, dict) else {}
                    except Exception:  # noqa: BLE001
                        body = {}
                    if body and not body.get("ok", False):
                        err = body.get("error") or {}
                        error_code = str(err.get("code") or "")
                except Exception as exc:  # noqa: BLE001
                    elapsed = (time.perf_counter() - started) * 1000.0
                    exception = f"{type(exc).__name__}: {exc}"
                rec = {
                    "round": round_index,
                    "concurrency": concurrency,
                    "window_days": window_days,
                    "worker": index,
                    "req_index": req_idx,
                    "warmup": warmup,
                    "path": path,
                    "status": status,
                    "error_code": error_code,
                    "exception": exception,
                    "latency_ms": round(elapsed, 3),
                    "ts_unix_ms": int(time.time() * 1000),
                }
                with lock:
                    records.append(rec)
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(concurrency)]
    wall_start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    wall_seconds = time.perf_counter() - wall_start
    time.sleep(0.05)
    stop_server(proc, None)
    persist_server_log(log_path)
    server_log = parse_lock_mentions(log_path)

    status_dist = Counter(str(r["status"]) for r in records)
    error_dist = Counter(r["error_code"] for r in records if r["error_code"])
    summary = {
        "scenario": "D_analytics_reads",
        "concurrency": concurrency,
        "window_days": window_days,
        "date_from": date_from,
        "date_to": date_to,
        "tag": tag,
        "round": round_index,
        "warmup": warmup,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "requests_per_worker": requests_per_worker,
        "requests": len(records),
        "wall_seconds": round(wall_seconds, 4),
        "qps": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "status_distribution": dict(sorted(status_dist.items())),
        "error_code_distribution": dict(sorted(error_dist.items())),
        "latency": summarize_latencies([r["latency_ms"] for r in records]),
        "server_log": server_log,
        "server_url_port": port,
        "prime_cache": prime_cache,
    }
    return summary, records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--concurrencies", default="5,15")
    parser.add_argument("--windows", default="7,30,90")
    parser.add_argument("--requests-per-worker", type=int, default=6)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--skip-warmup", action="store_true")
    parser.add_argument("--analytics-cache-ttl", type=int, default=None)
    parser.add_argument("--prime-cache", action="store_true")
    parser.add_argument("--out-prefix", default="scenario_d")
    args = parser.parse_args()
    extra_env = (
        {"SEAT_ANALYTICS_CACHE_TTL_SECONDS": str(args.analytics_cache_ttl)}
        if args.analytics_cache_ttl is not None
        else None
    )

    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "scenario_d")
    concurrencies = [int(v) for v in args.concurrencies.split(",") if v.strip()]
    windows = [int(v) for v in args.windows.split(",") if v.strip()]

    all_records: list[dict] = []
    warmups: list[dict] = []
    rounds: list[dict] = []
    for concurrency in concurrencies:
        for window in windows:
            if not args.skip_warmup:
                warm_summary, warm_records = run_combo(
                    base_db=base_db, meta=meta, work_dir=work_dir,
                    concurrency=min(5, concurrency), window_days=window,
                    requests_per_worker=2, tag="warmup", round_index=0, warmup=True,
                    extra_env=extra_env, prime_cache=args.prime_cache, prefix=args.out_prefix,
                )
                warm_summary["warmup_concurrency"] = min(5, concurrency)
                warmups.append(warm_summary)
                all_records.extend(warm_records)
            for ridx in range(1, args.rounds + 1):
                summary, records = run_combo(
                    base_db=base_db, meta=meta, work_dir=work_dir,
                    concurrency=concurrency, window_days=window,
                    requests_per_worker=args.requests_per_worker,
                    tag="formal", round_index=ridx, warmup=False,
                    extra_env=extra_env, prime_cache=args.prime_cache, prefix=args.out_prefix,
                )
                rounds.append(summary)
                all_records.extend(records)
                print(
                    json.dumps(
                        {
                            "scenario": "D",
                            "concurrency": concurrency,
                            "window": window,
                            "round": ridx,
                            "requests": summary["requests"],
                            "qps": summary["qps"],
                            "p50_ms": summary["latency"].get("p50_ms"),
                            "p95_ms": summary["latency"].get("p95_ms"),
                            "p99_ms": summary["latency"].get("p99_ms"),
                            "max_ms": summary["latency"].get("max_ms"),
                            "status": summary["status_distribution"],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

    medians = []
    for concurrency in concurrencies:
        for window in windows:
            subset = [
                r for r in rounds
                if r["concurrency"] == concurrency and r["window_days"] == window
            ]
            medians.append(
                {
                    "scenario": "D_analytics_reads",
                    "concurrency": concurrency,
                    "window_days": window,
                    "rounds": len(subset),
                    "requests_median": median([r["requests"] for r in subset]),
                    "qps_median": round(median([r["qps"] for r in subset]), 3),
                    "p50_ms_median": round(median([r["latency"]["p50_ms"] for r in subset]), 3),
                    "p95_ms_median": round(median([r["latency"]["p95_ms"] for r in subset]), 3),
                    "p99_ms_median": round(median([r["latency"]["p99_ms"] for r in subset]), 3),
                    "max_ms_median": round(median([r["latency"]["max_ms"] for r in subset]), 3),
                    "http_5xx_median": median(
                        [sum(v for k, v in r["status_distribution"].items() if int(k) >= 500) for r in subset]
                    ),
                }
            )

    payload = {
        "scenario": "D_analytics_reads",
        "description": "Concurrent GET /api/admin/analytics over 7/30/90 day windows, distinct admin sessions, real HTTP service",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "dataset_generated_at": meta.get("generated_at"),
        "analytics_cache_ttl_override": args.analytics_cache_ttl,
        "prime_cache": args.prime_cache,
        "warmups": warmups,
        "rounds": rounds,
        "medians": medians,
    }
    write_json(RESULTS_DIR / f"{args.out_prefix}.json", payload)
    write_csv(
        RESULTS_DIR / f"{args.out_prefix}_requests.csv",
        [
            "round", "concurrency", "window_days", "worker", "req_index", "warmup",
            "path", "status", "error_code", "exception", "latency_ms", "ts_unix_ms",
        ],
        all_records,
    )
    write_json(RESULTS_DIR / f"{args.out_prefix}_summary.json", {"medians": medians})
    print(json.dumps({"scenario": "D_done", "medians": medians}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
