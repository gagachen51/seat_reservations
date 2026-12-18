"""Scenario C: 70% read / 30% write mixed load with run_timeout_sweep and a large export_csv."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import sys
import threading
import time
from collections import Counter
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

PATTERN = ("read", "read", "write", "read", "read", "read", "write", "read", "read", "write")


def parse_lock_mentions(log_path: Path) -> dict[str, int]:
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "database_is_locked_log_lines": len(re.findall(r"database is locked", text, re.IGNORECASE)),
        "storage_unavailable_log_lines": len(re.findall(r"storage unavailable", text, re.IGNORECASE)),
        "status_500_log_lines": len(re.findall(r"\s500\s", text)),
        "status_503_log_lines": len(re.findall(r"\s503\s", text)),
    }


def request_headers(token: str, csrf: str) -> dict[str, str]:
    return {
        "Cookie": f"seat_session={token}; seat_csrf={csrf}",
        "X-CSRF-Token": csrf,
    }


def run_round(
    *,
    base_db: Path,
    meta: dict,
    work_dir: Path,
    concurrency: int,
    duration: float,
    tag: str,
    round_index: int,
    interference: bool,
) -> tuple[dict, list[dict], list[dict]]:
    work_db = copy_db_for_round(base_db, work_dir, f"scenario_c_{tag}_r{round_index}")
    log_path = work_dir / f"scenario_c_{tag}_r{round_index}.server.log"
    proc, url, port = start_server(work_db, log_path)
    records: list[dict] = []
    lock = threading.Lock()
    barrier = threading.Barrier(concurrency + 1)
    go_event = threading.Event()
    timeline: dict = {
        "load_start_perf": None,
        "sweep": None,
        "export": None,
    }
    bench_day = meta["dates"]["bench_day"]
    today = meta["dates"]["today"]
    hist_from = meta["dates"]["historical_from"]
    export_range = meta["export_range"]
    operations: Counter = Counter()

    def send_request(
        client: httpx.Client,
        *,
        worker_id: int,
        iter_index: int,
        kind: str,
        method: str,
        path: str,
        token_idx: int,
        json_body: dict | None,
        op_info: dict,
    ) -> dict:
        token = student_token(token_idx)
        csrf = student_csrf(token_idx)
        headers = request_headers(token, csrf)
        started = time.perf_counter()
        status = None
        error_code = ""
        rule = ""
        message = ""
        exception = ""
        body = {}
        try:
            response = client.request(method, path, json=json_body, headers=headers)
            finished = time.perf_counter()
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
            finished = time.perf_counter()
            exception = f"{type(exc).__name__}: {exc}"
        latency = (finished - started) * 1000.0
        load_start = timeline["load_start_perf"] or started
        rec = {
            "round": round_index,
            "concurrency": concurrency,
            "worker": worker_id,
            "iter": iter_index,
            "request_kind": kind,
            "sub_kind": op_info.get("sub_kind", ""),
            "method": method,
            "path": path,
            "status": status,
            "error_code": error_code,
            "rule": rule,
            "message": message,
            "exception": exception,
            "latency_ms": round(latency, 3),
            "start_offset_ms": round((started - load_start) * 1000.0, 2),
            "finish_offset_ms": round((finished - load_start) * 1000.0, 2),
            "bucket": int(max(0.0, finished - load_start)),
            "ts_unix_ms": int(time.time() * 1000),
        }
        with lock:
            records.append(rec)
        return body

    total_seats = int(meta["requested"]["rooms"]) * int(meta["requested"]["seats_per_room"])
    seats_per_worker = max(1, total_seats // concurrency)

    def worker(worker_id: int) -> None:
        client = httpx.Client(
            base_url=url,
            timeout=120.0,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
        try:
            try:
                client.get("/api/health", timeout=5.0)
            except Exception:  # noqa: BLE001
                pass
            barrier.wait(timeout=60)
            go_event.wait(timeout=60)
            deadline = timeline["load_start_perf"] + duration
            current: dict | None = None
            cycle = 0
            iter_index = 0
            while time.perf_counter() < deadline:
                slot = PATTERN[iter_index % len(PATTERN)]
                iter_index += 1
                if slot == "write":
                    if current is None:
                        k = cycle % 4
                        cycle += 1
                        user_idx = 2000 + worker_id * 4 + k
                        seat_idx = worker_id * seats_per_worker + (k % min(4, seats_per_worker))
                        room = seat_idx // 50 + 1
                        seq = seat_idx % 50 + 1
                        seat_id = f"R{room:02d}-S{seq:03d}"
                        op_info = {"sub_kind": "create"}
                        body = send_request(
                            client, worker_id=worker_id, iter_index=iter_index,
                            kind="write",
                            method="POST", path="/api/reservations",
                            token_idx=user_idx,
                            json_body={"seat_id": seat_id, "date": bench_day, "start": "10:00", "end": "11:00"},
                            op_info=op_info,
                        )
                        data = body.get("data") if isinstance(body, dict) else None
                        if isinstance(data, dict) and data.get("id"):
                            current = {
                                "id": data["id"],
                                "user_idx": user_idx,
                                "seat_id": seat_id,
                            }
                    else:
                        op_info = {"sub_kind": "cancel"}
                        token = current["user_idx"]
                        res = send_request(
                            client, worker_id=worker_id, iter_index=iter_index,
                            kind="write",
                            method="POST", path=f"/api/reservations/{current['id']}/cancel",
                            token_idx=token, json_body=None, op_info=op_info,
                        )
                        # Clear regardless so a failed cancel does not wedge the worker.
                        current = None
                else:
                    if iter_index % 2 == 0:
                        op_info = {"sub_kind": "seats"}
                        token_idx = 3000 + worker_id
                        send_request(
                            client, worker_id=worker_id, iter_index=iter_index,
                            kind="read",
                            method="GET",
                            path=f"/api/seats?date={bench_day}&start=10:00&end=11:00&room_id=R{(worker_id % 20) + 1:02d}&only_available=true",
                            token_idx=token_idx, json_body=None, op_info=op_info,
                        )
                    else:
                        op_info = {"sub_kind": "reservations"}
                        token_idx = 3000 + worker_id
                        send_request(
                            client, worker_id=worker_id, iter_index=iter_index,
                            kind="read",
                            method="GET",
                            path=f"/api/reservations?date_from={hist_from}&date_to={today}&page=1&page_size=20",
                            token_idx=token_idx, json_body=None, op_info=op_info,
                        )
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(w,), daemon=True) for w in range(concurrency)]
    for t in threads:
        t.start()
    barrier.wait(timeout=60)
    load_start = time.perf_counter()
    timeline["load_start_perf"] = load_start
    go_event.set()

    sweep_thread = None
    export_thread = None
    if interference:
        def run_sweep() -> None:
            trigger = time.perf_counter()
            offset = trigger - load_start
            cmd = [sys.executable, str(PROJECT_ROOT / "run.py"), "--db", str(work_db), "sweep"]
            started = time.perf_counter()
            result = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=clean_env_for_server(work_db),
                capture_output=True,
                text=True,
                timeout=120,
            )
            finished = time.perf_counter()
            summary = None
            try:
                summary = json.loads(result.stdout.strip().splitlines()[-1])
            except Exception:  # noqa: BLE001
                summary = None
            timeline["sweep"] = {
                "trigger_offset_s": round(offset, 3),
                "start_offset_s": round(started - load_start, 3),
                "finish_offset_s": round(finished - load_start, 3),
                "duration_ms": round((finished - started) * 1000.0, 3),
                "returncode": result.returncode,
                "summary": summary,
                "stdout": result.stdout[-2000:],
                "stderr": result.stderr[-2000:],
                "command": " ".join(cmd),
            }

        def run_export() -> None:
            client = httpx.Client(base_url=url, timeout=120.0)
            try:
                while time.perf_counter() - load_start < 5.0:
                    time.sleep(0.05)
                trigger = time.perf_counter()
                offset = trigger - load_start
                path = (
                    f"/api/admin/export/reservations.csv?date_from={export_range['date_from']}"
                    f"&date_to={export_range['date_to']}"
                )
                headers = request_headers(admin_token(0), admin_csrf(0))
                started = time.perf_counter()
                status = None
                size = 0
                parsed_rows = None
                error = ""
                try:
                    response = client.get(path, headers=headers)
                    finished = time.perf_counter()
                    status = response.status_code
                    content = response.content
                    size = len(content)
                    try:
                        text = content.decode("utf-8-sig")
                        reader = csv.reader(io.StringIO(text))
                        next(reader, None)  # header
                        parsed_rows = sum(1 for _ in reader)
                    except Exception as exc:  # noqa: BLE001
                        error = f"parse: {exc}"
                except Exception as exc:  # noqa: BLE001
                    finished = time.perf_counter()
                    error = f"{type(exc).__name__}: {exc}"
                timeline["export"] = {
                    "trigger_offset_s": round(offset, 3),
                    "start_offset_s": round(started - load_start, 3),
                    "finish_offset_s": round(finished - load_start, 3),
                    "latency_ms": round((finished - started) * 1000.0, 3),
                    "status": status,
                    "bytes": size,
                    "parsed_data_rows": parsed_rows,
                    "expected_range": export_range,
                    "path": path,
                    "error": error,
                }
            finally:
                client.close()

        sweep_thread = threading.Thread(target=run_sweep, daemon=True)
        export_thread = threading.Thread(target=run_export, daemon=True)
        # Schedule sweep ~2s in and export ~5s in; both target the same DB while load runs.
        time.sleep(2.0)
        sweep_thread.start()
        export_thread.start()

    remaining = max(0.0, duration - (time.perf_counter() - load_start))
    time.sleep(remaining)
    for t in threads:
        t.join(timeout=360)
    if sweep_thread:
        sweep_thread.join(timeout=150)
    if export_thread:
        export_thread.join(timeout=150)
    wall_seconds = time.perf_counter() - load_start
    time.sleep(0.05)
    stop_server(proc, None)
    persist_server_log(log_path)
    server_log = parse_lock_mentions(log_path)

    bucket_rows: list[dict] = []
    max_bucket = max((r["bucket"] for r in records), default=0)
    sweep_window = None
    if timeline.get("sweep"):
        sweep_window = (timeline["sweep"]["start_offset_s"], timeline["sweep"]["finish_offset_s"])
    export_window = None
    if timeline.get("export"):
        export_window = (timeline["export"]["start_offset_s"], timeline["export"]["finish_offset_s"])
    for b in range(max_bucket + 1):
        subset = [r for r in records if r["bucket"] == b]
        if not subset:
            continue
        lat = summarize_latencies([r["latency_ms"] for r in subset])
        flags = []
        if sweep_window and not (b + 1 <= sweep_window[0] or b >= sweep_window[1]):
            flags.append("sweep")
        if export_window and not (b + 1 <= export_window[0] or b >= export_window[1]):
            flags.append("export")
        bucket_rows.append(
            {
                "round": round_index,
                "second": b,
                "requests": len(subset),
                "p50_ms": lat["p50_ms"],
                "p95_ms": lat["p95_ms"],
                "p99_ms": lat["p99_ms"],
                "max_ms": lat["max_ms"],
                "errors_5xx": sum(1 for r in subset if r["status"] is not None and r["status"] >= 500),
                "interference": "+".join(flags),
            }
        )

    status_dist = Counter(str(r["status"]) for r in records)
    error_dist = Counter(r["error_code"] for r in records if r["error_code"])
    read_records = [r for r in records if r["request_kind"] == "read"]
    write_records = [r for r in records if r["request_kind"] == "write"]
    http_5xx = sum(1 for r in records if r["status"] is not None and r["status"] >= 500)
    lock_errors = sum(
        1
        for r in records
        if (r["status"] is not None and r["status"] >= 500)
        or "locked" in (r["message"] + r["exception"]).lower()
    )
    summary = {
        "scenario": "C_mixed_interference",
        "variant": concurrency,
        "tag": tag,
        "round": round_index,
        "interference": interference,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "concurrency": concurrency,
        "duration_seconds_configured": duration,
        "wall_seconds_actual": round(wall_seconds, 4),
        "requests": len(records),
        "reads": len(read_records),
        "writes": len(write_records),
        "read_ratio": round(len(read_records) / len(records), 4) if records else 0,
        "write_ratio": round(len(write_records) / len(records), 4) if records else 0,
        "request_tps": round(len(records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "read_tps": round(len(read_records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "write_tps": round(len(write_records) / wall_seconds, 3) if wall_seconds > 0 else 0,
        "status_distribution": dict(sorted(status_dist.items())),
        "error_code_distribution": dict(sorted(error_dist.items())),
        "http_5xx_count": http_5xx,
        "database_locked_or_5xx_count": lock_errors,
        "latency_all": summarize_latencies([r["latency_ms"] for r in records]),
        "latency_read": summarize_latencies([r["latency_ms"] for r in read_records]),
        "latency_write": summarize_latencies([r["latency_ms"] for r in write_records]),
        "by_sub_kind": {
            sk: {
                "count": len([r for r in records if r["sub_kind"] == sk]),
                "latency": summarize_latencies([r["latency_ms"] for r in records if r["sub_kind"] == sk]),
            }
            for sk in sorted({r["sub_kind"] for r in records if r["sub_kind"]})
        },
        "timeline": timeline,
        "server_log": server_log,
        "per_second_buckets": bucket_rows,
        "server_url_port": port,
    }
    return summary, records, bucket_rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--duration", type=float, default=12.0)
    parser.add_argument("--warmup-duration", type=float, default=3.0)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--skip-warmup", action="store_true")
    args = parser.parse_args()

    ensure_dirs()
    base_db = Path(args.base_db)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    work_dir = Path(args.work_dir) if args.work_dir else (default_work_root() / "scenario_c")

    all_records: list[dict] = []
    all_buckets: list[dict] = []
    warmups: list[dict] = []
    rounds: list[dict] = []
    if not args.skip_warmup:
        warm_summary, warm_records, warm_buckets = run_round(
            base_db=base_db, meta=meta, work_dir=work_dir,
            concurrency=min(5, args.concurrency), duration=args.warmup_duration,
            tag="warmup", round_index=0, interference=False,
        )
        warm_summary["warmup_concurrency"] = min(5, args.concurrency)
        warm_summary["warmup"] = True
        warmups.append(warm_summary)
        all_records.extend(warm_records)
        all_buckets.extend(warm_buckets)
    for ridx in range(1, args.rounds + 1):
        summary, records, buckets = run_round(
            base_db=base_db, meta=meta, work_dir=work_dir,
            concurrency=args.concurrency, duration=args.duration,
            tag="formal", round_index=ridx, interference=True,
        )
        rounds.append(summary)
        all_records.extend(records)
        all_buckets.extend(buckets)
        print(
            json.dumps(
                {
                    "scenario": "C",
                    "round": ridx,
                    "requests": summary["requests"],
                    "tps": summary["request_tps"],
                    "p50_ms": summary["latency_all"].get("p50_ms"),
                    "p95_ms": summary["latency_all"].get("p95_ms"),
                    "p99_ms": summary["latency_all"].get("p99_ms"),
                    "max_ms": summary["latency_all"].get("max_ms"),
                    "5xx": summary["http_5xx_count"],
                    "sweep_ms": (summary["timeline"].get("sweep") or {}).get("duration_ms"),
                    "export_ms": (summary["timeline"].get("export") or {}).get("latency_ms"),
                    "export_rows": (summary["timeline"].get("export") or {}).get("parsed_data_rows"),
                    "export_status": (summary["timeline"].get("export") or {}).get("status"),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    p99s = [r["latency_all"]["p99_ms"] for r in rounds]
    maxs = [r["latency_all"]["max_ms"] for r in rounds]
    medians = {
        "scenario": "C_mixed_interference",
        "concurrency": args.concurrency,
        "rounds": len(rounds),
        "requests_median": median([r["requests"] for r in rounds]),
        "request_tps_median": round(median([r["request_tps"] for r in rounds]), 3),
        "read_tps_median": round(median([r["read_tps"] for r in rounds]), 3),
        "write_tps_median": round(median([r["write_tps"] for r in rounds]), 3),
        "read_ratio_median": round(median([r["read_ratio"] for r in rounds]), 4),
        "write_ratio_median": round(median([r["write_ratio"] for r in rounds]), 4),
        "p50_ms_median": round(median([r["latency_all"]["p50_ms"] for r in rounds]), 3),
        "p95_ms_median": round(median([r["latency_all"]["p95_ms"] for r in rounds]), 3),
        "p99_ms_median": round(median(p99s), 3),
        "max_ms_median": round(median(maxs), 3),
        "http_5xx_median": median([r["http_5xx_count"] for r in rounds]),
        "sweep_duration_ms_median": round(
            median([(r["timeline"].get("sweep") or {}).get("duration_ms", 0) for r in rounds]), 3
        ),
        "export_latency_ms_median": round(
            median([(r["timeline"].get("export") or {}).get("latency_ms", 0) for r in rounds]), 3
        ),
        "export_rows_median": median(
            [(r["timeline"].get("export") or {}).get("parsed_data_rows") or 0 for r in rounds]
        ),
    }
    payload = {
        "scenario": "C_mixed_interference",
        "description": "50-thread 70% read / 30% write mixed load, with one run_timeout_sweep and one ~10k-row reservations CSV export per round",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dataset_seed": meta.get("seed"),
        "dataset_generated_at": meta.get("generated_at"),
        "export_range": meta.get("export_range"),
        "pattern_per_10_requests": list(PATTERN),
        "warmups": warmups,
        "rounds": rounds,
        "medians": medians,
    }
    write_json(RESULTS_DIR / "scenario_c.json", payload)
    write_csv(
        RESULTS_DIR / "scenario_c_requests.csv",
        [
            "round", "concurrency", "worker", "iter", "request_kind", "sub_kind", "method", "path",
            "status", "error_code", "rule", "message", "exception", "latency_ms",
            "start_offset_ms", "finish_offset_ms", "bucket", "ts_unix_ms",
        ],
        all_records,
    )
    write_csv(
        RESULTS_DIR / "scenario_c_per_second.csv",
        ["round", "second", "requests", "p50_ms", "p95_ms", "p99_ms", "max_ms", "errors_5xx", "interference"],
        all_buckets,
    )
    write_json(RESULTS_DIR / "scenario_c_summary.json", {"medians": medians})
    print(json.dumps({"scenario": "C_done", "medians": medians}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
