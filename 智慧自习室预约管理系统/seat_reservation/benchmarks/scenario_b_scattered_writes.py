"""Scenario B: scattered-seat high-frequency writes mixed with check-in/cancel."""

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
    admin_csrf,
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
from seat_reservation.security import build_seat_qr_token

BENCH_DATE_OFFSET = 3
OPS_PER_WORKER = 10
CREATE_USER_BASE = 2000


def parse_lock_mentions(log_path: Path) -> dict[str, int]:
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "database_is_locked_log_lines": len(re.findall(r"database is locked", text, re.IGNORECASE)),
        "storage_unavailable_log_lines": len(re.findall(r"storage unavailable", text, re.IGNORECASE)),
        "status_500_log_lines": len(re.findall(r"\s500\s", text)),
        "status_503_log_lines": len(re.findall(r"\s503\s", text)),
    }


def make_plan(ops_per_worker: int, concurrency: int) -> list[dict]:
    plan = []
    for w in range(concurrency):
        for j in range(ops_per_worker):
            op_index = w * ops_per_worker + j
            rem = op_index % 10
            group = op_index // 10
            if rem <= 3:
                action = "cancel"
                checkin_idx = None
            elif rem <= 6:
                action = "checkin"
                checkin_idx = group * 3 + (rem - 4)
            else:
                action = "keep"
                checkin_idx = None
            plan.append(
                {
                    "worker": w,
                    "seq": j,
                    "op_index": op_index,
                    "user_index": CREATE_USER_BASE + op_index,
                    "seat_index": op_index,
                    "action": action,
                    "checkin_idx": checkin_idx,
                }
            )
    return plan


def request_headers(token: str, csrf: str) -> dict[str, str]:
    return {
        "Cookie": f"seat_session={token}; seat_csrf={csrf}",
        "X-CSRF-Token": csrf,
    }


def run_workload(
    *,
    base_db: Path,
    meta: dict,
    work_dir: Path,
    concurrency: int,
    ops_per_worker: int,
    tag: str,
    round_index: int,
    warmup: bool = False,
) -> tuple[dict, list[dict]]:
    work_db = copy_db_for_round(base_db, work_dir, f"scenario_b_{tag}_r{round_index}")
    log_path = work_dir / f"scenario_b_{tag}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path)
    plan = make_plan(ops_per_worker, concurrency)
    per_worker: dict[int, list[dict]] = {w: [] for w in range(concurrency)}
    for item in plan:
        per_worker[item["worker"]].append(item)
    records: list[dict] = []
    lock = threading.Lock()
    barrier = threading.Barrier(concurrency)
    checkin_targets = meta["checkin_targets"]
    qr_secret = meta["qr_secret"]
    bench_day = meta["dates"]["bench_day"]
    # Deterministic seat ids: R01-S001 .. R20-S050 (seat_index 0..999)
    def seat_id_for(idx: int) -> str:
        room = idx // 50 + 1
        seq = idx % 50 + 1
        return f"R{room:02d}-S{seq:03d}"

    def do_request(
        client: httpx.Client,
        *,
        method: str,
        path: str,
        token_idx: int,
        token_admin: bool,
        json_body: dict | None,
        kind: str,
        op: dict,
    ) -> list[dict]:
        if token_admin:
            tok = "bench-token-admin-00"
            csrf = "bench-csrf-admin-00"
        else:
            tok = student_token(token_idx)
            csrf = student_csrf(token_idx)
        headers = request_headers(tok, csrf)
        started = time.perf_counter()
        status = None
        error_code = ""
        rule = ""
        message = ""
        exception = ""
        body = {}
        try:
            response = client.request(method, path, json=json_body, headers=headers)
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
                rule = str(err.get("rule") or "")
                message = str(err.get("message") or "")[:200]
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.perf_counter() - started) * 1000.0
            exception = f"{type(exc).__name__}: {exc}"
        rec = {
            "round": round_index,
            "concurrency": concurrency,
            "worker": op["worker"],
            "op_index": op["op_index"],
            "seq": op["seq"],
            "warmup": warmup,
            "request_kind": kind,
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
        return [rec, body]

    def worker(worker_id: int) -> None:
        client = httpx.Client(
            base_url=url,
            timeout=300.0,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
        try:
            try:
                client.get("/api/health")
            except Exception:  # noqa: BLE001
                pass
            barrier.wait(timeout=60)
            for op in per_worker[worker_id]:
                user_idx = op["user_index"]
                seat_id = seat_id_for(op["seat_index"])
                payload = {
                    "seat_id": seat_id,
                    "date": bench_day,
                    "start": "10:00",
                    "end": "11:00",
                }
                _, create_body = do_request(
                    client,
                    method="POST",
                    path="/api/reservations",
                    token_idx=user_idx,
                    token_admin=False,
                    json_body=payload,
                    kind="create_reservation",
                    op=op,
                )
                reservation_id = None
                if isinstance(create_body, dict):
                    data = create_body.get("data")
                    if isinstance(data, dict):
                        reservation_id = data.get("id")
                if op["action"] == "cancel" and reservation_id:
                    do_request(
                        client,
                        method="POST",
                        path=f"/api/reservations/{reservation_id}/cancel",
                        token_idx=user_idx,
                        token_admin=False,
                        json_body=None,
                        kind="cancel_reservation",
                        op=op,
                    )
                elif op["action"] == "checkin":
                    target = checkin_targets[op["checkin_idx"]]
                    target_uid = target["user_id"]
                    target_index = int(target_uid[2:])
                    qr_token = build_seat_qr_token(target["seat_id"], qr_secret)
                    do_request(
                        client,
                        method="POST",
                        path="/api/check-in/qr",
                        token_idx=target_index,
                        token_admin=False,
                        json_body={"token": qr_token},
                        kind="check_in_qr",
                        op=op,
                    )
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(w,), daemon=True) for w in range(concurrency)]
    wall_start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=360)
    wall_seconds = time.perf_counter() - wall_start
    time.sleep(0.05)
    stop_server(proc, None)
    persist_server_log(log_path)
    server_log = parse_lock_mentions(log_path)

    db_conn = sqlite3.connect(work_db)
    try:
        db_created = int(
            db_conn.execute(
                "SELECT COUNT(*) FROM reservations WHERE date = ?", (bench_day,)
            ).fetchone()[0]
        )
        db_slots = int(
            db_conn.execute(
                "SELECT COUNT(*) FROM reservation_slots WHERE date = ?", (bench_day,)
            ).fetchone()[0]
        )
        db_checked_in = int(
            db_conn.execute(
                "SELECT COUNT(*) FROM reservations WHERE date = ? AND status = 'in_use'",
                (meta["dates"]["today"],),
            ).fetchone()[0]
        )
    finally:
        db_conn.close()

    status_dist = Counter(str(r["status"]) for r in records)
    error_dist = Counter(r["error_code"] for r in records if r["error_code"])
    by_kind = {}
    for kind in ("create_reservation", "cancel_reservation", "check_in_qr"):
        subset = [r for r in records if r["request_kind"] == kind]
        if subset:
            by_kind[kind] = {
                "count": len(subset),
                "status_distribution": dict(sorted(Counter(str(r["status"]) for r in subset).items())),
                "error_code_distribution": dict(sorted(Counter(r["error_code"] for r in subset if r["error_code"]).items())),
                "latency": summarize_latencies([r["latency_ms"] for r in subset]),
            }
    write_total_expected = sum(1 for op in plan if op["action"] in ("cancel", "keep"))
    # Expected: 1 create per op; 0.4 cancel; 0.3 check-in => 1.7 requests per op.
    expected_requests = len(plan) + sum(1 for op in plan if op["action"] in ("cancel", "checkin"))
    http_5xx = sum(1 for r in records if r["status"] is not None and r["status"] >= 500)
    lock_errors = sum(
        1
        for r in records
        if (r["status"] is not None and r["status"] >= 500)
        or "locked" in (r["message"] + r["exception"]).lower()
    )
    summary = {
        "scenario": "B_scattered_writes",
        "variant": concurrency,
        "tag": tag,
        "round": round_index,
        "warmup": warmup,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "concurrency": concurrency,
        "ops_per_worker": ops_per_worker,
        "ops_total": len(plan),
        "expected_requests": expected_requests,
        "requests": len(records),
        "wall_seconds": round(wall_seconds, 4),
        "ops_tps": round(len(plan) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "request_tps": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "status_distribution": dict(sorted(status_dist.items())),
        "error_code_distribution": dict(sorted(error_dist.items())),
        "by_kind": by_kind,
        "latency": summarize_latencies([r["latency_ms"] for r in records]),
        "http_5xx_count": http_5xx,
        "database_locked_or_5xx_count": lock_errors,
        "server_log": server_log,
        "db_state": {
            "bench_day_reservations": db_created,
            "bench_day_slot_rows": db_slots,
            "today_in_use_after_checkins": db_checked_in,
        },
        "server_url_port": port,
    }
    return summary, records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--variants", default="20,50")
    parser.add_argument("--ops-per-worker", type=int, default=OPS_PER_WORKER)
    parser.add_argument("--high-concurrency-ops-per-worker", type=int, default=2)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--skip-warmup", action="store_true")
    args = parser.parse_args()

    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "scenario_b")
    variants = [int(v) for v in args.variants.split(",") if v.strip()]

    all_records: list[dict] = []
    warmups: list[dict] = []
    rounds: list[dict] = []
    for concurrency in variants:
        if not args.skip_warmup:
            warm_summary, warm_records = run_workload(
                base_db=base_db, meta=meta, work_dir=work_dir,
                concurrency=min(5, concurrency), ops_per_worker=2,
                tag=f"warmup_{concurrency}", round_index=0, warmup=True,
            )
            warm_summary["warmup_concurrency"] = min(5, concurrency)
            warmups.append(warm_summary)
            all_records.extend(warm_records)
        ops_this_variant = (
            args.ops_per_worker if concurrency < 40 else args.high_concurrency_ops_per_worker
        )
        for ridx in range(1, args.rounds + 1):
            summary, records = run_workload(
                base_db=base_db, meta=meta, work_dir=work_dir,
                concurrency=concurrency, ops_per_worker=ops_this_variant,
                tag=f"c{concurrency}", round_index=ridx, warmup=False,
            )
            rounds.append(summary)
            all_records.extend(records)
            print(
                json.dumps(
                    {
                        "scenario": "B",
                        "concurrency": concurrency,
                        "round": ridx,
                        "requests": summary["requests"],
                        "request_tps": summary["request_tps"],
                        "p50_ms": summary["latency"].get("p50_ms"),
                        "p95_ms": summary["latency"].get("p95_ms"),
                        "p99_ms": summary["latency"].get("p99_ms"),
                        "5xx": summary["http_5xx_count"],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    medians = []
    for concurrency in variants:
        subset = [r for r in rounds if r["concurrency"] == concurrency]
        medians.append(
            {
                "scenario": "B_scattered_writes",
                "concurrency": concurrency,
                "rounds": len(subset),
                "requests_median": median([r["requests"] for r in subset]),
                "request_tps_median": round(median([r["request_tps"] for r in subset]), 3),
                "ops_tps_median": round(median([r["ops_tps"] for r in subset]), 3),
                "p50_ms_median": round(median([r["latency"]["p50_ms"] for r in subset]), 3),
                "p95_ms_median": round(median([r["latency"]["p95_ms"] for r in subset]), 3),
                "p99_ms_median": round(median([r["latency"]["p99_ms"] for r in subset]), 3),
                "max_ms_median": round(median([r["latency"]["max_ms"] for r in subset]), 3),
                "http_5xx_median": median([r["http_5xx_count"] for r in subset]),
                "success_rate_all_requests_median": round(
                    median(
                        [
                            sum(v for k, v in r["status_distribution"].items() if str(k) in ("200", "201"))
                            / max(1, r["requests"])
                            for r in subset
                        ]
                    ),
                    6,
                ),
            }
        )

    payload = {
        "scenario": "B_scattered_writes",
        "description": "Scattered seat reservations with interleaved self-cancel and seat-QR check-in, real HTTP service",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "dataset_generated_at": meta.get("generated_at"),
        "workload_mix": {
            "create_reservation": "100% of ops",
            "cancel_reservation": "40% of ops (op_index % 10 in 0..3)",
            "check_in_qr": "30% of ops (op_index % 10 in 4..6)",
            "keep_pending": "30% of ops (op_index % 10 in 7..9)",
        },
        "warmups": warmups,
        "rounds": rounds,
        "medians": medians,
    }
    write_json(RESULTS_DIR / "scenario_b.json", payload)
    write_csv(
        RESULTS_DIR / "scenario_b_requests.csv",
        [
            "round", "concurrency", "worker", "op_index", "seq", "warmup", "request_kind",
            "status", "error_code", "rule", "message", "exception", "latency_ms", "ts_unix_ms",
        ],
        all_records,
    )
    write_json(RESULTS_DIR / "scenario_b_summary.json", {"medians": medians})
    print(json.dumps({"scenario": "B_done", "medians": medians}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
