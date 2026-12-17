"""Run EXPLAIN QUERY PLAN against the benchmark DB for the hot read/write paths."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from common import RESULTS_DIR, ensure_dirs, write_csv, write_json


def queries(day_from: date, day_to: date, export_from: date, export_to: date, today: date):
    start_at = f"{day_from.isoformat()} 00:00:00"
    end_at = f"{day_to.isoformat()} 23:59:59"
    return [
        # ---- analytics_queries.build_range_summary -------------------------
        {
            "id": "analytics_kpi_main",
            "source": "storage/analytics_queries.py:build_range_summary (main KPI)",
            "params": [day_from.isoformat(), day_to.isoformat()],
            "sql": """
                SELECT COUNT(*) AS reservations,
                       COALESCE(SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END), 0) AS pending,
                       COALESCE(SUM(CASE WHEN r.status='completed' THEN 1 ELSE 0 END), 0) AS completed,
                       COALESCE(SUM(CASE WHEN r.status='cancelled' THEN 1 ELSE 0 END), 0) AS cancelled,
                       COALESCE(SUM(CASE WHEN r.status='released' THEN 1 ELSE 0 END), 0) AS released,
                       COALESCE(SUM(CASE WHEN r.status='no_show' THEN 1 ELSE 0 END), 0) AS no_show,
                       COALESCE(SUM(CASE WHEN r.checked_in_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS checkins,
                       AVG(CASE WHEN r.status='completed' THEN (r.end_slot - r.start_slot) * 30.0 END) AS avg_minutes
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                WHERE r.date BETWEEN ? AND ?
            """,
        },
        {
            "id": "analytics_daily_summary",
            "source": "storage/analytics_queries.py:_daily_summary",
            "params": [day_from.isoformat(), day_to.isoformat()],
            "sql": """
                SELECT r.date AS day,
                       COUNT(*) AS reservations,
                       COALESCE(SUM(CASE WHEN r.status='completed' THEN 1 ELSE 0 END), 0) AS completed,
                       COALESCE(SUM(CASE WHEN r.status='no_show' THEN 1 ELSE 0 END), 0) AS no_show,
                       COALESCE(SUM(CASE WHEN r.status='cancelled' THEN 1 ELSE 0 END), 0) AS cancelled,
                       COALESCE(SUM(CASE WHEN r.status='released' THEN 1 ELSE 0 END), 0) AS released,
                       COALESCE(SUM(CASE WHEN r.checked_in_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS checkins
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                WHERE r.date BETWEEN ? AND ?
                GROUP BY r.date
                ORDER BY r.date
            """,
        },
        {
            "id": "analytics_peak_hours",
            "source": "storage/analytics_queries.py:_peak_hours",
            "params": [day_from.isoformat(), day_to.isoformat()],
            "sql": """
                SELECT r.start_slot AS slot,
                       COUNT(*) AS count,
                       AVG((r.end_slot - r.start_slot) * 30.0) AS avg_minutes
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                WHERE r.date BETWEEN ? AND ?
                GROUP BY r.start_slot
                ORDER BY r.start_slot
            """,
        },
        {
            "id": "analytics_room_seat_count",
            "source": "storage/analytics_queries.py:_room_ranking (seat count per room)",
            "params": ["R01"],
            "sql": "SELECT COUNT(*) AS c FROM seats WHERE room_id = ?",
        },
        {
            "id": "analytics_room_stats",
            "source": "storage/analytics_queries.py:_room_ranking (per-room stats)",
            "params": [day_from.isoformat(), day_to.isoformat(), "R01"],
            "sql": """
                SELECT COUNT(*) AS reservations,
                       COALESCE(SUM(CASE WHEN r.status='completed' THEN 1 ELSE 0 END), 0) AS completed,
                       COALESCE(SUM(CASE WHEN r.status='no_show' THEN 1 ELSE 0 END), 0) AS no_show,
                       COALESCE(SUM(CASE WHEN r.status='cancelled' THEN 1 ELSE 0 END), 0) AS cancelled,
                       COALESCE(SUM(CASE WHEN r.status='released' THEN 1 ELSE 0 END), 0) AS released,
                       COALESCE(SUM(CASE WHEN r.checked_in_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS checkins,
                       COALESCE(SUM(CASE WHEN r.status != 'cancelled' THEN r.end_slot - r.start_slot ELSE 0 END), 0) AS booked_slots,
                       AVG(CASE WHEN r.status='completed' THEN (r.end_slot - r.start_slot) * 30.0 END) AS avg_minutes
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                WHERE r.date BETWEEN ? AND ? AND s.room_id = ?
            """,
        },
        {
            "id": "analytics_violation_trend",
            "source": "storage/analytics_queries.py:_violation_trend",
            "params": [start_at, end_at],
            "sql": """
                SELECT substr(v.occurred_at, 1, 10) AS day, v.type AS type, COUNT(*) AS count
                FROM violations v
                JOIN reservations r ON r.id = v.reservation_id
                JOIN seats s ON s.id = r.seat_id
                WHERE v.occurred_at >= ? AND v.occurred_at <= ?
                GROUP BY day, v.type
                ORDER BY day, v.type
            """,
        },
        {
            "id": "analytics_rating_distribution",
            "source": "storage/analytics_queries.py:_rating_distribution",
            "params": [start_at, end_at],
            "sql": """
                SELECT rv.rating AS rating, COUNT(*) AS count
                FROM reviews rv
                JOIN seats s ON s.id = rv.seat_id
                WHERE rv.created_at >= ? AND rv.created_at <= ?
                GROUP BY rv.rating
                ORDER BY rv.rating
            """,
        },
        {
            "id": "analytics_waitlist_funnel",
            "source": "storage/analytics_queries.py:_waitlist_funnel",
            "params": [day_from.isoformat(), day_to.isoformat()],
            "sql": """
                SELECT w.status AS status, COUNT(*) AS count
                FROM waitlist w
                JOIN seats s ON s.id = w.seat_id
                WHERE w.date >= ? AND w.date <= ?
                GROUP BY w.status
            """,
        },
        {
            "id": "analytics_complaint_sla_status",
            "source": "storage/analytics_queries.py:_complaint_sla (status aggregation)",
            "params": [start_at, end_at],
            "sql": """
                SELECT c.status AS status, COUNT(*) AS count
                FROM complaints c
                LEFT JOIN seats cs ON cs.id = c.seat_id
                LEFT JOIN reservations cr ON cr.id = c.reservation_id
                LEFT JOIN seats rs ON rs.id = cr.seat_id
                WHERE c.created_at >= ? AND c.created_at <= ?
                GROUP BY c.status
            """,
        },
        {
            "id": "analytics_complaint_sla_avg",
            "source": "storage/analytics_queries.py:_complaint_sla (avg hours/rating)",
            "params": [start_at, end_at],
            "sql": """
                SELECT AVG((julianday(c.resolved_at) - julianday(c.created_at)) * 24.0) AS avg_hours,
                       AVG(c.rating) AS avg_rating
                FROM complaints c
                LEFT JOIN seats cs ON cs.id = c.seat_id
                LEFT JOIN reservations cr ON cr.id = c.reservation_id
                LEFT JOIN seats rs ON rs.id = cr.seat_id
                WHERE c.created_at >= ? AND c.created_at <= ? AND c.resolved_at IS NOT NULL
            """,
        },
        # ---- run_timeout_sweep queries -------------------------------------
        {
            "id": "sweep_list_active_reservations",
            "source": "domain/engine.py:run_timeout_sweep -> repository.list_active_reservations",
            "params": ["away", "in_use", "pending"],
            "sql": """
                SELECT r.* FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                WHERE r.status IN (?, ?, ?)
                ORDER BY r.start_at, r.id
            """,
        },
        {
            "id": "sweep_list_due_pending",
            "source": "domain/engine.py:run_timeout_sweep -> repository.list_due_pending",
            "params": ["2026-12-17 12:00:00"],
            "sql": "SELECT * FROM reservations WHERE status='pending' AND checkin_deadline < ? ORDER BY start_at",
        },
        {
            "id": "sweep_list_due_away",
            "source": "domain/engine.py:run_timeout_sweep -> repository.list_due_away",
            "params": ["2026-12-17 12:00:00"],
            "sql": "SELECT * FROM reservations WHERE status='away' AND away_deadline < ? ORDER BY start_at",
        },
        {
            "id": "sweep_list_due_in_use",
            "source": "domain/engine.py:run_timeout_sweep -> repository.list_due_in_use",
            "params": ["2026-12-17 12:00:00"],
            "sql": "SELECT * FROM reservations WHERE status IN ('in_use','away') AND end_at < ? ORDER BY start_at",
        },
        {
            "id": "sweep_list_due_reminders",
            "source": "domain/engine.py:run_timeout_sweep -> repository.list_due_reminders",
            "params": ["2026-12-17 12:00:00", "2026-12-17 12:15:00"],
            "sql": """
                SELECT * FROM reservations
                WHERE status='pending' AND start_at > ? AND start_at <= ?
                ORDER BY start_at
            """,
        },
        {
            "id": "sweep_due_waitlist",
            "source": "domain/engine.py:run_timeout_sweep -> repository.due_waitlist",
            "params": ["2026-12-17 12:00:00"],
            "sql": "SELECT * FROM waitlist WHERE status='notified' AND confirm_deadline < ?",
        },
        {
            "id": "sweep_expire_seat_blocks",
            "source": "domain/engine.py:run_timeout_sweep -> repository.expire_seat_blocks",
            "params": ["2026-12-17 12:00:00"],
            "sql": "SELECT * FROM seat_blocks WHERE released_at IS NULL AND end_at <= ? ORDER BY end_at, id",
        },
        # ---- export_queries.py ---------------------------------------------
        {
            "id": "export_complaints",
            "source": "storage/export_queries.py:complaint_rows",
            "params": [start_at, end_at],
            "sql": """
                SELECT c.*, u.name AS user_name
                FROM complaints c
                JOIN users u ON u.id = c.user_id
                WHERE c.created_at >= ? AND c.created_at <= ?
                ORDER BY c.created_at DESC, c.id DESC
                LIMIT 10001
            """,
        },
        {
            "id": "export_blacklist",
            "source": "storage/export_queries.py:blacklist_rows",
            "params": [start_at, end_at],
            "sql": """
                SELECT b.*, u.name AS user_name
                FROM blacklist b
                JOIN users u ON u.id = b.user_id
                WHERE b.created_at >= ? AND b.created_at <= ?
                ORDER BY b.created_at DESC, b.id DESC
                LIMIT 10001
            """,
        },
        {
            "id": "export_credit_logs",
            "source": "storage/export_queries.py:credit_log_rows",
            "params": [start_at, end_at],
            "sql": """
                SELECT cl.*, u.name AS user_name
                FROM credit_logs cl
                JOIN users u ON u.id = cl.user_id
                WHERE cl.created_at >= ? AND cl.created_at <= ?
                ORDER BY cl.created_at DESC, cl.id DESC
                LIMIT 10001
            """,
        },
        {
            "id": "export_waitlist",
            "source": "storage/export_queries.py:waitlist_rows",
            "params": [day_from.isoformat(), day_to.isoformat()],
            "sql": """
                SELECT w.*, u.name AS user_name, s.room_id AS room_id, r.name AS room_name
                FROM waitlist w
                JOIN users u ON u.id = w.user_id
                JOIN seats s ON s.id = w.seat_id
                JOIN rooms r ON r.id = s.room_id
                WHERE w.date >= ? AND w.date <= ?
                ORDER BY w.date DESC, w.start_slot, w.seq, w.id
                LIMIT 10001
            """,
        },
        # ---- large reservations export (repository.list_reservations) ------
        {
            "id": "export_reservations_count",
            "source": "storage/repository.py:list_reservations (export count)",
            "params": [export_from.isoformat(), export_to.isoformat()],
            "sql": """
                SELECT COUNT(*) AS c
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                JOIN rooms rm ON rm.id = s.room_id
                JOIN users u ON u.id = r.user_id
                LEFT JOIN reviews rv ON rv.reservation_id = r.id
                WHERE 1=1 AND r.date >= ? AND r.date <= ?
            """,
        },
        {
            "id": "export_reservations_select",
            "source": "storage/repository.py:list_reservations (export rows + limit/offset)",
            "params": [export_from.isoformat(), export_to.isoformat(), 10001, 0],
            "sql": """
                SELECT r.*, s.room_id AS room_id, rm.name AS room_name, u.name AS user_name,
                       (rv.id IS NOT NULL) AS has_review
                FROM reservations r
                JOIN seats s ON s.id = r.seat_id
                JOIN rooms rm ON rm.id = s.room_id
                JOIN users u ON u.id = r.user_id
                LEFT JOIN reviews rv ON rv.reservation_id = r.id
                WHERE 1=1 AND r.date >= ? AND r.date <= ?
                ORDER BY r.start_at DESC, r.id DESC LIMIT ? OFFSET ?
            """,
        },
        # ---- other hot paths -------------------------------------------------
        {
            "id": "hotspot_find_seat_conflict",
            "source": "storage/repository.py:find_seat_conflict (create reservation)",
            "params": ["R01-S001", "2026-12-20", 20, 22],
            "sql": """
                SELECT reservation_id FROM reservation_slots
                WHERE seat_id = ? AND date = ? AND slot >= ? AND slot < ? LIMIT 1
            """,
        },
        {
            "id": "hotspot_find_user_conflict",
            "source": "storage/repository.py:find_user_conflict (create reservation)",
            "params": ["BS00001", "2026-12-20", 20, 22],
            "sql": """
                SELECT reservation_id FROM reservation_slots
                WHERE user_id = ? AND date = ? AND slot >= ? AND slot < ? LIMIT 1
            """,
        },
        {
            "id": "hotspot_daily_usage",
            "source": "storage/repository.py:daily_usage (create reservation quota check)",
            "params": ["BS00001", "2026-12-20", "away", "completed", "in_use", "pending"],
            "sql": """
                SELECT COUNT(*) AS c, COALESCE(SUM((end_slot - start_slot) * 30), 0) AS minutes
                FROM reservations
                WHERE user_id = ? AND date = ? AND status IN (?, ?, ?, ?)
            """,
        },
        {
            "id": "hotspot_seat_views_occupied",
            "source": "storage/repository.py:seat_views (GET /api/seats occupancy lookup)",
            "params": [today.isoformat(), 14, 46],
            "sql": """
                SELECT sl.seat_id, r.status, r.id AS reservation_id
                FROM reservation_slots sl JOIN reservations r ON r.id = sl.reservation_id
                WHERE sl.date = ? AND sl.slot >= ? AND sl.slot < ?
            """,
        },
        {
            "id": "hotspot_seat_views_blocks",
            "source": "storage/repository.py:seat_views (active seat blocks lookup)",
            "params": ["2026-12-17 15:00:00", "2026-12-17 14:00:00"],
            "sql": """
                SELECT seat_id FROM seat_blocks
                WHERE released_at IS NULL AND start_at < ? AND end_at > ?
            """,
        },
        {
            "id": "hotspot_session_auth_select",
            "source": "service/auth.py:authenticate (session lookup)",
            "params": ["0" * 64],
            "sql": "SELECT * FROM sessions WHERE token_hash = ?",
        },
        {
            "id": "hotspot_export_violations_select",
            "source": "storage/repository.py:list_violations (violations export)",
            "params": ["2026-11-01 00:00:00", "2026-12-17 23:59:59", 10001, 0],
            "sql": """
                SELECT v.* FROM violations v JOIN users u ON u.id=v.user_id
                WHERE v.occurred_at >= ? AND v.occurred_at <= ?
                ORDER BY v.occurred_at DESC, v.id DESC LIMIT ? OFFSET ?
            """,
        },
        {
            "id": "hotspot_export_audit_select",
            "source": "storage/repository.py:list_audit (audit export)",
            "params": ["2026-11-01 00:00:00", "2026-12-17 23:59:59", 10001, 0],
            "sql": """
                SELECT * FROM audit_logs
                WHERE created_at >= ? AND created_at <= ?
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            """,
        },
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--meta", default=str(RESULTS_DIR / "dataset.json"))
    parser.add_argument("--out-json", default=str(RESULTS_DIR / "explain_query_plan.json"))
    parser.add_argument("--out-csv", default=str(RESULTS_DIR / "explain_query_plan.csv"))
    args = parser.parse_args()

    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    today = date.fromisoformat(meta["dates"]["today"])
    day_to = today
    day_from_90 = today - timedelta(days=89)
    export_from = date.fromisoformat(meta["export_range"]["date_from"])
    export_to = date.fromisoformat(meta["export_range"]["date_to"])

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    results = []
    for item in queries(day_from_90, day_to, export_from, export_to, today):
        plan_rows = conn.execute("EXPLAIN QUERY PLAN " + item["sql"], item["params"]).fetchall()
        plan = [
            {
                "id": row["id"],
                "parent": row["parent"],
                "notused": row["notused"],
                "detail": row["detail"],
            }
            for row in plan_rows
        ]
        scans = [p["detail"] for p in plan if "SCAN" in p["detail"].upper()]
        results.append(
            {
                "id": item["id"],
                "source": item["source"],
                "sql": " ".join(item["sql"].split()),
                "params": item["params"],
                "plan": plan,
                "has_scan": bool(scans),
                "scan_details": scans,
            }
        )
    conn.close()

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "db": str(args.db),
        "date_window_analytics": {"date_from": day_from_90.isoformat(), "date_to": day_to.isoformat()},
        "export_window": {"date_from": export_from.isoformat(), "date_to": export_to.isoformat()},
        "total_queries": len(results),
        "scan_queries": sum(1 for r in results if r["has_scan"]),
        "results": results,
    }
    ensure_dirs()
    write_json(Path(args.out_json), payload)
    rows = []
    for r in results:
        for idx, p in enumerate(r["plan"]):
            rows.append(
                {
                    "query_id": r["id"],
                    "source": r["source"],
                    "has_scan": r["has_scan"],
                    "step": idx,
                    "detail": p["detail"],
                }
            )
    write_csv(Path(args.out_csv), ["query_id", "source", "has_scan", "step", "detail"], rows)
    print(json.dumps({"queries": len(results), "with_scan": payload["scan_queries"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
