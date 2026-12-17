"""Shared helpers for the SQLite lock baseline benchmark suite.

Only benchmark orchestration lives here. No application source under src/ is
modified or imported in a way that changes its behaviour.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

BENCH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BENCH_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

RESULTS_DIR = Path(
    os.environ.get("SEAT_BENCH_RESULTS_DIR", str(BENCH_DIR / "results" / "baseline"))
).resolve()
SERVER_LOG_DIR = RESULTS_DIR / "server_logs"

DEFAULT_SEED = 20261216
# Deterministic token conventions shared by generator and scenarios.
STUDENT_PREFIX = "BS"
STUDENT_COUNT = 5000
ADMIN_PRIMARY = "AD0001"
ADMIN_SESSION_COUNT = 20


def student_id(index: int) -> str:
    return f"{STUDENT_PREFIX}{index:05d}"


def student_token(index: int) -> str:
    return f"bench-token-student-{index:05d}"


def student_csrf(index: int) -> str:
    return f"bench-csrf-student-{index:05d}"


def admin_token(index: int) -> str:
    return f"bench-token-admin-{index:02d}"


def admin_csrf(index: int) -> str:
    return f"bench-csrf-admin-{index:02d}"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def ensure_dirs() -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    SERVER_LOG_DIR.mkdir(parents=True, exist_ok=True)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def clean_env_for_server(db_path: Path, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["SEAT_ENV"] = "test"
    env["SEAT_DB_PATH"] = str(db_path)
    env["SEAT_SCHEDULER_ENABLED"] = "false"
    env["SEAT_LOG_LEVEL"] = "WARNING"
    env["SEAT_HOST"] = "127.0.0.1"
    env["PYTHONPATH"] = str(SRC_DIR)
    # Never let a developer shell's .env override benchmark paths/ports.
    env["SEAT_ENV_FILE"] = str(PROJECT_ROOT / "__no_such_env_file__")
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def start_server(
    db_path: Path,
    log_path: Path,
    port: int | None = None,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen, str, int]:
    """Start the real uvicorn service on a temp DB copy."""
    import httpx

    port = port or find_free_port()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("w", encoding="utf-8", errors="replace")
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "run.py"),
        "--db",
        str(db_path),
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=clean_env_for_server(db_path, extra_env),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    last_error = None
    while time.time() < deadline:
        if proc.poll() is not None:
            log_handle.flush()
            raise RuntimeError(f"server exited early rc={proc.returncode}; see {log_path}")
        try:
            with httpx.Client(timeout=0.5) as client:
                response = client.get(url + "/api/health")
                if response.status_code == 200:
                    return proc, url, port
        except Exception as exc:  # noqa: BLE001 - startup poll
            last_error = exc
        time.sleep(0.1)
    stop_server(proc, log_handle)
    raise RuntimeError(f"server did not become ready at {url}: {last_error}")


def stop_server(proc: subprocess.Popen | None, log_handle: Any = None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    if log_handle is not None:
        try:
            log_handle.close()
        except Exception:  # noqa: BLE001
            pass


def copy_db_for_round(base_db: Path, work_dir: Path, name: str) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    dest = work_dir / f"{name}.db"
    if dest.exists():
        dest.unlink()
    for suffix in ("-wal", "-shm"):
        side = Path(str(dest) + suffix)
        if side.exists():
            side.unlink()
    shutil.copy2(base_db, dest)
    # Keep the preseeded sessions freshly active at the start of every round so
    # scenario timings measure business paths, not threadpool exhaustion from
    # unrelated idle-session renewal. Touch cost is quantified separately by
    # probe_auth_touch.py.
    conn = sqlite3.connect(dest)
    try:
        conn.execute(
            "UPDATE sessions SET last_seen_at = ?",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return dest


def auth_cookies(token: str, csrf: str) -> dict[str, str]:
    return {"seat_session": token, "seat_csrf": csrf}


def auth_headers(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def percentile(sorted_values: list[float], p: float) -> float:
    """Nearest-rank percentile (documented in the report)."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = max(1, math.ceil(p / 100.0 * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def summarize_latencies(latencies_ms: Iterable[float]) -> dict[str, Any]:
    values = sorted(float(v) for v in latencies_ms)
    if not values:
        return {"count": 0}
    n = len(values)
    return {
        "count": n,
        "min_ms": round(values[0], 3),
        "p50_ms": round(percentile(values, 50), 3),
        "p95_ms": round(percentile(values, 95), 3),
        "p99_ms": round(percentile(values, 99), 3),
        "max_ms": round(values[-1], 3),
        "mean_ms": round(sum(values) / n, 3),
        "percentile_method": "nearest-rank",
    }


def median(values: Iterable[float]) -> float:
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    n = len(vals)
    mid = n // 2
    if n % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path: Path, fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


def collect_environment() -> dict[str, Any]:
    import sqlite3

    import fastapi
    import httpx
    import pydantic
    import uvicorn

    from seat_reservation import __version__ as app_version

    total_mem = None
    cpu_name = platform.processor()
    try:
        if os.name == "nt":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            total_mem = int(stat.ullTotalPhys)
            avail_mem = int(stat.ullAvailPhys)
        else:
            avail_mem = None
    except Exception:  # noqa: BLE001
        avail_mem = None
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor | Select -First 1).Name"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if out.stdout.strip():
                cpu_name = out.stdout.strip().splitlines()[0]
    except Exception:  # noqa: BLE001
        pass
    return {
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "os": platform.platform(),
        "os_version": platform.version(),
        "machine": platform.machine(),
        "cpu": cpu_name,
        "logical_cpus": os.cpu_count(),
        "memory_total_bytes": total_mem,
        "memory_total_gib": round(total_mem / (1024**3), 2) if total_mem else None,
        "memory_available_bytes": avail_mem,
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "sqlite": sqlite3.sqlite_version,
        "fastapi": fastapi.__version__,
        "uvicorn": uvicorn.__version__,
        "pydantic": pydantic.__version__,
        "httpx": httpx.__version__,
        "app_version": app_version,
    }


def persist_server_log(log_path: Path) -> Path:
    """Copy a per-round server log into benchmarks/results/baseline/server_logs/."""
    ensure_dirs()
    dest = SERVER_LOG_DIR / log_path.name
    if log_path.exists():
        shutil.copy2(log_path, dest)
    return dest


def default_work_root() -> Path:
    return Path(tempfile.mkdtemp(prefix="seat_perf_bench_"))


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def bench_dates(base_now: datetime | None = None) -> dict[str, Any]:
    now = (base_now or datetime.now()).replace(microsecond=0)
    today = now.date()
    return {
        "generated_at": now.isoformat(sep=" "),
        "today": today.isoformat(),
        "bench_day": (today + timedelta(days=3)).isoformat(),
        "bench_day_alt": (today + timedelta(days=4)).isoformat(),
        "checkin_start_at": (now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "checkin_deadline": (now + timedelta(minutes=14)).strftime("%Y-%m-%d %H:%M:%S"),
    }
