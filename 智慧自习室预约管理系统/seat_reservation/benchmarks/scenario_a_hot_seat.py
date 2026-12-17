"""Scenario A: hot single-seat flash sale (20 / 50 / 100 concurrent threads)."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

from common import (
    RESULTS_DIR,
    auth_cookies,
    auth_headers,
    copy_db_for_round,
    default_work_root,
    ensure_dirs,
    persist_server_log,
    median,
    start_server,
    stop_server,
    student_csrf,
    student_token,
    summarize_latencies,
    write_csv,
    write_json,
)

HOT_SEAT = "R01-S001"
START_TIME = "10:00"
END_TIME = "11:00"
START_SLOT = 20
END_SLOT = 22


def parse_lock_mentions(log_path: Path) -> dict[str, int]:
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "database_is_locked_log_lines": len(re.findall(r"database is locked", text, re.IGNORECASE)),
        "storage_unavailable_log_lines": len(re.findall(r"storage unavailable", text, re.IGNORECASE)),
        "status_500_log_lines": len(re.findall(r"\s500\s", text)),
        "status_503_log_lines": len(re.findall(r"\s503\s", text)),
    }


def run_one_burst(
    *,
    base_db: Path,
    meta: dict,
    work_dir: Path,
    concurrency: int,
    tag: str,
    round_index: int,
) -> tuple[dict, list[dict]]:
    work_db = copy_db_for_round(base_db, work_dir, f"scenario_a_{tag}_r{round_index}")
    log_path = work_dir / f"scenario_a_{tag}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path)
    barrier = threading.Barrier(concurrency)
    records: list[dict] = []
    lock = threading.Lock()
    payload = {
        "seat_id": HOT_SEAT,
        "date": meta["dates"]["bench_day"],
        "start": START_TIME,
        "end": END_TIME,
    }

    def worker(index: int) -> None:
        token = student_token(index)
        csrf = student_csrf(index)
        client = httpx.Client(
            base_url=url,
            cookies=auth_cookies(token, csrf),
            headers=auth_headers(csrf),
            timeout=300.0,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )
        try:
            try:
                client.get("/api/health")
            except Exception:  # noqa: BLE001
                pass
            barrier.wait(timeout=60)
            started = time.perf_counter()
            status = None
            error_code = ""
            rule = ""
            message = ""
            exception = ""
            try:
                response = client.post("/api/reservations", json=payload)
                elapsed = (time.perf_counter() - started) * 1000.0
                status = response.status_code
                try:
                    body = response.json()
                except Exception:  # noqa: BLE001
                    body = {}
                if isinstance(body, dict) and not body.get("ok", False):
                    err = body.get("error") or {}
                    error_code = str(err.get("code") or "")
                    rule = str(err.get("rule") or "")
                    message = str(err.get("message") or "")[:200]
            except Exception as exc:  # noqa: BLE001
                elapsed = (time.perf_counter() - started) * 1000.0
                exception = f"{type(exc).__name__}: {exc}"
            rec = {
                "round": round_index,
                "concurrency": concurrency,
                "worker": index,
                "request_kind": "reserve_hot_seat",
                "status": status,
                "error_code": error_code,
                "rule": rule,
                "message": message,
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
        t.join(timeout=360)
    wall_seconds = time.perf_counter() - wall_start
    # Let server finish flushing responses before stopping.
    time.sleep(0.05)
    stop_server(proc, None)
    persist_server_log(log_path)
    server_log = parse_lock_mentions(log_path)

    db_conn = sqlite3.connect(work_db)
    try:
        db_rows = db_conn.execute(
            """
            SELECT COUNT(DISTINCT reservation_id) AS reservations,
                   COUNT(*) AS slots
            FROM reservation_slots
            WHERE seat_id = ? AND date = ? AND slot IN (?, ?)
            """,
            (HOT_SEAT, meta["dates"]["bench_day"], START_SLOT, END_SLOT - 1),
        ).fetchone()
        db_reservation_ids = [
            row[0]
            for row in db_conn.execute(
                "SELECT DISTINCT reservation_id FROM reservation_slots WHERE seat_id = ? AND date = ? AND slot IN (?, ?)",
                (HOT_SEAT, meta["dates"]["bench_day"], START_SLOT, END_SLOT - 1),
            ).fetchall()
        ]
    finally:
        db_conn.close()

    status_dist = Counter(str(r["status"]) for r in records)
    error_dist = Counter(r["error_code"] for r in records if r["error_code"])
    conflict_dist = Counter(
        f"{r['error_code']}/{r['rule']}" if r["rule"] else r["error_code"]
        for r in records
        if r["error_code"]
    )
    success = sum(1 for r in records if r["status"] == 201)
    server_5xx = sum(1 for r in records if r["status"] is not None and r["status"] >= 500)
    lock_errors = sum(
        1
        for r in records
        if (r["status"] is not None and r["status"] >= 500)
        or "locked" in (r["message"] + r["exception"]).lower()
    )
    latencies = [r["latency_ms"] for r in records]
    summary = {
        "scenario": "A_hot_seat",
        "variant": concurrency,
        "tag": tag,
        "round": round_index,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "concurrency": concurrency,
        "target": payload,
        "wall_seconds": round(wall_seconds, 4),
        "requests": len(records),
        "success_201": success,
        "status_distribution": dict(sorted(status_dist.items())),
        "error_code_distribution": dict(sorted(error_dist.items())),
        "conflict_code_distribution": dict(sorted(conflict_dist.items())),
        "http_5xx_count": server_5xx,
        "database_locked_or_5xx_count": lock_errors,
        "server_log": server_log,
        "db_occupancy": {
            "distinct_reservations": int(db_rows[0]),
            "slot_rows": int(db_rows[1]),
            "reservation_ids": db_reservation_ids,
        },
        "oversold": int(db_rows[0]) > 1 or success > 1,
        "assertion_exactly_one_success": success == 1,
        "assertion_zero_oversell": int(db_rows[0]) == 1,
        "latency": summarize_latencies(latencies),
        "latency_success": summarize_latencies(
            [r["latency_ms"] for r in records if r["status"] == 201]
        ),
        "latency_conflict": summarize_latencies(
            [r["latency_ms"] for r in records if r["status"] == 409]
        ),
        "qps_completed": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "server_url_port": port,
    }
    return summary, records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--variants", default="20,50,100")
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--skip-warmup", action="store_true")
    args = parser.parse_args()

    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "scenario_a")
    variants = [int(v) for v in args.variants.split(",") if v.strip()]

    all_records: list[dict] = []
    warmups: list[dict] = []
    rounds: list[dict] = []
    for concurrency in variants:
        if not args.skip_warmup:
            warm_summary, warm_records = run_one_burst(
                base_db=base_db,
                meta=meta,
                work_dir=work_dir,
                concurrency=min(5, concurrency),
                tag=f"warmup_{concurrency}",
                round_index=0,
            )
            warm_summary["warmup_concurrency"] = min(5, concurrency)
            warm_summary["warmup"] = True
            warmups.append(warm_summary)
            for rec in warm_records:
                rec["warmup"] = True
                all_records.append(rec)
        for ridx in range(1, args.rounds + 1):
            summary, records = run_one_burst(
                base_db=base_db,
                meta=meta,
                work_dir=work_dir,
                concurrency=concurrency,
                tag=f"c{concurrency}",
                round_index=ridx,
            )
            rounds.append(summary)
            all_records.extend(records)
            print(
                json.dumps(
                    {
                        "scenario": "A",
                        "concurrency": concurrency,
                        "round": ridx,
                        "success": summary["success_201"],
                        "conflict": summary["status_distribution"].get("409", 0),
                        "5xx": summary["http_5xx_count"],
                        "oversold": summary["oversold"],
                        "p95_ms": summary["latency"].get("p95_ms"),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    medians: list[dict] = []
    for concurrency in variants:
        subset = [r for r in rounds if r["concurrency"] == concurrency]
        medians.append(
            {
                "scenario": "A_hot_seat",
                "concurrency": concurrency,
                "rounds": len(subset),
                "success_201_median": median([r["success_201"] for r in subset]),
                "http_5xx_median": median([r["http_5xx_count"] for r in subset]),
                "oversold_any": any(r["oversold"] for r in subset),
                "wall_seconds_median": round(median([r["wall_seconds"] for r in subset]), 4),
                "p50_ms_median": round(median([r["latency"]["p50_ms"] for r in subset]), 3),
                "p95_ms_median": round(median([r["latency"]["p95_ms"] for r in subset]), 3),
                "p99_ms_median": round(median([r["latency"]["p99_ms"] for r in subset]), 3),
                "max_ms_median": round(median([r["latency"]["max_ms"] for r in subset]), 3),
                "qps_median": round(median([r["qps_completed"] for r in subset]), 3),
            }
        )

    payload = {
        "scenario": "A_hot_seat",
        "description": "Barrier-synchronised single-seat flash sale, distinct student sessions, real HTTP service",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "dataset_generated_at": meta.get("generated_at"),
        "target": {"seat_id": HOT_SEAT, "date": meta["dates"]["bench_day"], "start": START_TIME, "end": END_TIME},
        "warmups": warmups,
        "rounds": rounds,
        "medians": medians,
        "assertions": {
            "all_rounds_exactly_one_success": all(r["assertion_exactly_one_success"] for r in rounds),
            "all_rounds_zero_oversell": all(r["assertion_zero_oversell"] for r in rounds),
            "any_oversold": any(r["oversold"] for r in rounds),
        },
    }
    write_json(RESULTS_DIR / "scenario_a.json", payload)
    write_csv(
        RESULTS_DIR / "scenario_a_requests.csv",
        [
            "round", "concurrency", "worker", "warmup", "request_kind", "status",
            "error_code", "rule", "message", "exception", "latency_ms", "ts_unix_ms",
        ],
        all_records,
    )
    write_json(RESULTS_DIR / "scenario_a_summary.json", {"medians": medians, "assertions": payload["assertions"]})
    print(json.dumps({"scenario": "A_done", "medians": medians, "assertions": payload["assertions"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
