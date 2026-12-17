"""Generate a deterministic, benchmark-only SQLite database in the system temp dir.

The repository's own data files are never touched. The generated database uses
the application's real migrations (Database.migrate) so schema, indexes,
triggers, WAL mode and foreign keys match the application exactly.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import tempfile
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

from common import (
    ADMIN_PRIMARY,
    ADMIN_SESSION_COUNT,
    DEFAULT_SEED,
    PROJECT_ROOT,
    RESULTS_DIR,
    SRC_DIR,
    admin_csrf,
    admin_token,
    ensure_dirs,
    student_csrf,
    student_id,
    student_token,
    token_hash,
    write_json,
)

from seat_reservation.domain.params import PARAM_SPECS, ParamSet
from seat_reservation.domain.timeutil import datetime_at, fmt_datetime
from seat_reservation.storage.database import Database

QR_SECRET = "bench-qr-secret-20261216"
DUMMY_HASH = "pbkdf2_sha256$1$benchmarksalt$00"


def build_dataset(args: argparse.Namespace) -> dict:
    t0 = time.perf_counter()
    rng = random.Random(args.seed)
    now = datetime.now().replace(microsecond=0)
    today = now.date()

    out_root = Path(args.output_dir).resolve() if args.output_dir else Path(tempfile.mkdtemp(prefix="seat_perf_bench_"))
    out_root.mkdir(parents=True, exist_ok=True)
    db_path = out_root / "benchmark_base.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    db = Database(db_path)
    applied = db.migrate()

    students = args.students
    teachers = args.teachers
    room_admins = args.room_admins
    sys_admins = args.sys_admins
    rooms_n = args.rooms
    seats_per_room = args.seats_per_room
    total_seats = rooms_n * seats_per_room
    reservations_n = args.reservations

    # Allocate the 50,000 reservations without ever placing seeded reservations
    # on the two benchmark target dates (today+3 / today+4).
    active_today = min(1000, total_seats, max(0, reservations_n // 50))
    checkin_pending = min(300, students // 2, max(0, total_seats))
    due_pending = min(20, max(0, students // 10))
    future_pending = min(2680, max(0, reservations_n - active_today - checkin_pending - due_pending - 1000))
    hist_count = max(0, reservations_n - active_today - checkin_pending - due_pending - future_pending)

    room_ids = [f"R{i:02d}" for i in range(1, rooms_n + 1)]
    seats: list[tuple[str, str, str, int, int, int]] = []
    seat_ids: list[str] = []
    for r_idx, room_id in enumerate(room_ids):
        for s_idx in range(1, seats_per_room + 1):
            seat_id = f"{room_id}-S{s_idx:03d}"
            seat_type = ("standard", "power", "quiet", "discussion")[s_idx % 4]
            seats.append((seat_id, room_id, seat_type, 1, s_idx % 2, 1 if s_idx % 3 == 0 else 0))
            seat_ids.append(seat_id)

    users_rows: list[tuple] = []
    student_ids: list[str] = []
    for i in range(students):
        uid = student_id(i)
        student_ids.append(uid)
        users_rows.append(
            (
                uid,
                f"压测学生{i:05d}",
                "student",
                "计算机学院",
                f"压测班{(i % 40) + 1:02d}",
                100,
                "active",
                "none",
                None,
                0,
                DUMMY_HASH,
                0,
                fmt_datetime(now - timedelta(days=150)),
                fmt_datetime(now - timedelta(days=1)),
            )
        )
    for i in range(teachers):
        uid = f"BT{i + 1:04d}"
        users_rows.append(
            (uid, f"压测教师{i + 1:02d}", "teacher", "计算机学院", f"压测班{(i % 40) + 1:02d}", 100,
             "active", "none", None, 0, DUMMY_HASH, 0,
             fmt_datetime(now - timedelta(days=150)), fmt_datetime(now - timedelta(days=1)))
        )
    for i in range(room_admins):
        uid = f"BA{i + 1:04d}"
        users_rows.append(
            (uid, f"压测自习室管理员{i + 1:02d}", "room_admin", "后勤保障处", "", 100,
             "active", "none", None, 0, DUMMY_HASH, 0,
             fmt_datetime(now - timedelta(days=150)), fmt_datetime(now - timedelta(days=1)))
        )
    for i in range(sys_admins):
        uid = ADMIN_PRIMARY if i == 0 else f"AD{i + 1:04d}"
        users_rows.append(
            (uid, f"压测系统管理员{i + 1:02d}", "sys_admin", "信息化中心", "", 100,
             "active", "none", None, 0, DUMMY_HASH, 0,
             fmt_datetime(now - timedelta(days=150)), fmt_datetime(now - timedelta(days=1)))
        )

    room_rows = [
        (rid, f"{rid} 自习室", f"压测楼 {rid}", "open", 14, 46, fmt_datetime(now - timedelta(days=150)))
        for rid in room_ids
    ]
    seat_rows = [
        (sid, rid, stype, cap, "available", hp, win, "", fmt_datetime(now - timedelta(days=150)))
        for sid, rid, stype, cap, hp, win in seats
    ]

    # ---- reservations -------------------------------------------------
    reservation_rows: list[tuple] = []
    slot_rows: list[tuple] = []
    day_seq: dict[str, int] = {}
    date_counts: dict[str, int] = {}
    hist_meta: list[tuple[str, str, str, str, str, str]] = []  # id,user,seat,date,status,end_at

    def next_res_id(day: date) -> str:
        key = day.strftime("%Y%m%d")
        seq = day_seq.get(key, 0) + 1
        day_seq[key] = seq
        return f"R{key}-{seq:04d}"

    def add_res(
        *,
        day: date,
        user_id: str,
        seat_id: str,
        start_slot: int,
        end_slot: int,
        start_at: datetime,
        end_at: datetime,
        status: str,
        created_at: datetime,
        updated_at: datetime,
        checked_in_at: datetime | None = None,
        checkin_deadline: datetime | None = None,
        away_at: datetime | None = None,
        away_deadline: datetime | None = None,
        checked_out_at: datetime | None = None,
        end_reason: str | None = None,
        occupy: bool = False,
    ) -> str:
        rid = next_res_id(day)
        reservation_rows.append(
            (
                rid, user_id, seat_id, day.isoformat(), start_slot, end_slot,
                fmt_datetime(start_at), fmt_datetime(end_at), status, "self",
                fmt_datetime(created_at), fmt_datetime(updated_at),
                fmt_datetime(checked_in_at), fmt_datetime(checkin_deadline),
                fmt_datetime(away_at), fmt_datetime(away_deadline),
                fmt_datetime(checked_out_at), end_reason, None, None, 0,
                json.dumps({}, ensure_ascii=False), 1,
            )
        )
        date_counts[day.isoformat()] = date_counts.get(day.isoformat(), 0) + 1
        if occupy:
            for slot in range(start_slot, end_slot):
                slot_rows.append((rid, seat_id, user_id, day.isoformat(), slot))
        return rid

    # Historical terminal reservations across the last 120 days.
    hist_days = [today - timedelta(days=d) for d in range(120, 0, -1)]
    if hist_count:
        weights = [("completed", 0.65), ("cancelled", 0.15), ("no_show", 0.12), ("released", 0.08)]
        status_pool: list[str] = []
        for name, weight in weights:
            status_pool.extend([name] * int(round(weight * 100)))
        for idx in range(hist_count):
            day = hist_days[idx % len(hist_days)] if args.sequential_days else rng.choice(hist_days)
            user_id = student_ids[idx % students]
            seat_id = seat_ids[(idx * 37 + rng.randrange(total_seats)) % total_seats]
            start_slot = rng.randint(14, 44)
            end_slot = min(start_slot + rng.choice((1, 1, 2)), 46)
            start_at = datetime_at(day, start_slot)
            end_at = datetime_at(day, end_slot)
            status = rng.choice(status_pool)
            created_at = start_at - timedelta(hours=rng.randint(1, 48))
            checked_in_at = None
            checked_out_at = None
            end_reason = None
            if status == "completed":
                checked_in_at = start_at + timedelta(minutes=rng.randint(0, 10))
                checked_out_at = end_at
                end_reason = "normal_checkout"
            elif status == "cancelled":
                checked_out_at = created_at + timedelta(minutes=rng.randint(1, 30))
                end_reason = "self_cancel"
            elif status == "no_show":
                end_reason = "no_show"
            else:
                if rng.random() < 0.5:
                    checked_in_at = start_at + timedelta(minutes=rng.randint(0, 10))
                    end_reason = "away_timeout"
                else:
                    end_reason = "admin_release"
                checked_out_at = end_at
            rid = add_res(
                day=day, user_id=user_id, seat_id=seat_id,
                start_slot=start_slot, end_slot=end_slot,
                start_at=start_at, end_at=end_at, status=status,
                created_at=created_at, updated_at=end_at,
                checked_in_at=checked_in_at,
                checkin_deadline=start_at + timedelta(minutes=15),
                checked_out_at=checked_out_at, end_reason=end_reason,
            )
            hist_meta.append((rid, user_id, seat_id, day.isoformat(), status, fmt_datetime(end_at)))

    # Today's active (in_use / away) reservations.
    for i in range(active_today):
        seat_id = seat_ids[i % total_seats]
        user_id = student_ids[i % students]
        is_away = i % 10 < 3
        start_at = now - timedelta(minutes=30)
        end_at = now + timedelta(minutes=60)
        add_res(
            day=today, user_id=user_id, seat_id=seat_id,
            start_slot=14, end_slot=16, start_at=start_at, end_at=end_at,
            status="away" if is_away else "in_use",
            created_at=now - timedelta(minutes=90), updated_at=now - timedelta(minutes=25),
            checked_in_at=now - timedelta(minutes=30),
            checkin_deadline=now - timedelta(minutes=15),
            away_at=now - timedelta(minutes=10) if is_away else None,
            away_deadline=now + timedelta(minutes=20) if is_away else None,
            occupy=True,
        )

    # Pending reservations whose check-in window is currently open (for scenario B).
    checkin_targets: list[tuple[str, str, str]] = []  # reservation_id, user_id, seat_id
    base_user = active_today
    for i in range(checkin_pending):
        seat_id = seat_ids[i % total_seats]
        user_id = student_ids[(base_user + i) % students]
        start_at = now - timedelta(minutes=1)
        end_at = now + timedelta(minutes=59)
        rid = add_res(
            day=today, user_id=user_id, seat_id=seat_id,
            start_slot=18, end_slot=20, start_at=start_at, end_at=end_at,
            status="pending",
            created_at=now - timedelta(minutes=30), updated_at=now - timedelta(minutes=30),
            checkin_deadline=now + timedelta(minutes=14),
            occupy=True,
        )
        checkin_targets.append((rid, user_id, seat_id))

    # A small number of already-due pending reservations so run_timeout_sweep
    # has real work to do during scenario C.
    for i in range(due_pending):
        seat_id = seat_ids[(i + 700) % total_seats]
        user_id = student_ids[(base_user + checkin_pending + i) % students]
        start_at = now - timedelta(minutes=45)
        end_at = now + timedelta(minutes=45)
        add_res(
            day=today, user_id=user_id, seat_id=seat_id,
            start_slot=22, end_slot=24, start_at=start_at, end_at=end_at,
            status="pending",
            created_at=now - timedelta(hours=2), updated_at=now - timedelta(hours=2),
            checkin_deadline=now - timedelta(minutes=30),
            occupy=True,
        )

    # Future pending reservations on day+1, +2, +5, +6 (day+3/+4 stay pristine).
    future_offsets = [1, 2, 5, 6]
    future_day_counter: dict[int, int] = {}
    for i in range(future_pending):
        offset = future_offsets[i % len(future_offsets)]
        day = today + timedelta(days=offset)
        per_day = future_day_counter.get(offset, 0)
        future_day_counter[offset] = per_day + 1
        seat_id = seat_ids[per_day % total_seats]
        user_id = student_ids[(i + 1500) % students]
        start_slot = 20
        end_slot = 22
        start_at = datetime_at(day, start_slot)
        end_at = datetime_at(day, end_slot)
        add_res(
            day=day, user_id=user_id, seat_id=seat_id,
            start_slot=start_slot, end_slot=end_slot,
            start_at=start_at, end_at=end_at, status="pending",
            created_at=now - timedelta(hours=rng.randint(1, 48)),
            updated_at=now - timedelta(hours=rng.randint(1, 24)),
            checkin_deadline=start_at + timedelta(minutes=15),
            occupy=True,
        )

    # ---- auxiliary tables ---------------------------------------------
    completed_meta = [m for m in hist_meta if m[4] == "completed"]

    violation_rows = []
    credit_rows = []
    violation_count = min(1500, max(1, len(hist_meta)))
    for i in range(violation_count):
        rid, uid, sid, day_s, _status, end_s = hist_meta[(i * 29) % len(hist_meta)]
        occurred = datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S") - timedelta(minutes=rng.randint(0, 30))
        vtype = rng.choice(("no_show", "away_timeout", "late_checkout", "late_cancel", "false_report", "manual_inspection"))
        status = rng.choices(("active", "appealing", "revoked"), weights=(80, 10, 10))[0]
        vid = f"VIO-{i + 1:06d}"
        violation_rows.append(
            (vid, rid, uid, vtype, rng.choice((5, 10, 20)), "system", status,
             fmt_datetime(occurred), "压测历史违规", None, fmt_datetime(occurred),
             None, None, None, None, None)
        )

    for i in range(3000):
        if i < violation_count and i < len(violation_rows):
            vid, rid, uid, vtype, points, _src, _st, occurred, _note, _op, created, *_ = violation_rows[i]
            credit_rows.append(
                (f"CL-{i + 1:07d}", uid, -int(points), max(0, 100 - int(points)),
                 "违规：压测历史违规", vid, None, created)
            )
        else:
            uid = student_ids[(i * 13) % students]
            ts = now - timedelta(days=rng.randint(0, 119), hours=rng.randint(0, 20))
            credit_rows.append(
                (f"CL-{i + 1:07d}", uid, 1, 100, "按时签到签退奖励", None, None, fmt_datetime(ts))
            )

    waitlist_rows = []
    for i in range(2000):
        day = today + timedelta(days=rng.randint(-30, 6))
        start_slot = rng.randint(14, 44)
        end_slot = min(start_slot + rng.choice((1, 2)), 46)
        status = rng.choices(
            ("queued", "notified", "confirmed", "expired", "cancelled"),
            weights=(35, 10, 20, 15, 20),
        )[0]
        created = datetime.combine(day, dtime(0, 0)) - timedelta(hours=rng.randint(1, 72))
        notified_at = None
        confirm_deadline = None
        if status == "notified":
            # 预置为已过确认截止时间，保证无论压测何时运行 sweep 处理口径一致。
            notified_at = now - timedelta(minutes=10)
            confirm_deadline = now - timedelta(minutes=5)
        waitlist_rows.append(
            (f"W-{i + 1:06d}", student_ids[(i * 7) % students], seat_ids[(i * 11) % total_seats],
             day.isoformat(), start_slot, end_slot, status, (i % 5) + 1,
             fmt_datetime(created), fmt_datetime(notified_at), fmt_datetime(confirm_deadline), 0)
        )

    complaint_rows = []
    c_types = ("occupied_seat", "noise", "facility", "misjudged")
    for i in range(600):
        day = today - timedelta(days=rng.randint(0, 119))
        created = datetime.combine(day, dtime(rng.randint(8, 21), rng.randint(0, 59)))
        status = rng.choices(("pending", "resolved", "rated"), weights=(20, 45, 35))[0]
        resolved_at = created + timedelta(hours=rng.randint(1, 48)) if status != "pending" else None
        rating = rng.randint(1, 5) if status == "rated" else None
        linked = hist_meta[(i * 17) % len(hist_meta)] if i % 5 != 0 else None
        complaint_rows.append(
            (f"C-{i + 1:06d}", student_ids[(i * 3) % students],
             linked[2] if linked else None, linked[0] if linked else None,
             c_types[i % len(c_types)], f"压测投诉内容 {i}", status,
             "已处理" if status != "pending" else None,
             "AD0001" if status != "pending" else None,
             fmt_datetime(resolved_at), rating, "", fmt_datetime(created))
        )

    review_rows = []
    review_count = min(4000, len(completed_meta))
    step = max(1, len(completed_meta) // review_count) if review_count else 1
    used_review_res: set[str] = set()
    r_i = 0
    for k in range(review_count):
        rid, uid, sid, _day_s, _st, end_s = completed_meta[(k * step) % len(completed_meta)]
        if rid in used_review_res:
            continue
        used_review_res.add(rid)
        end_at = datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S")
        created = end_at + timedelta(minutes=rng.randint(1, 600))
        review_rows.append(
            (f"RV-{r_i + 1:06d}", rid, uid, sid, rng.choices((1, 2, 3, 4, 5), weights=(5, 5, 15, 35, 40))[0],
             json.dumps(["安静", "有电"][: r_i % 3], ensure_ascii=False),
             f"压测评价 {r_i}", None, None, None, fmt_datetime(created))
        )
        r_i += 1

    audit_rows = []
    actions = ("reservation_create", "reservation_cancel", "check_in", "export_csv", "param_update", "login")
    for i in range(10000):
        day = today - timedelta(days=rng.randint(0, 119))
        created = datetime.combine(day, dtime(rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59)))
        uid = student_ids[(i * 5) % students]
        audit_rows.append(
            (f"A-{i + 1:07d}", uid, "student", actions[i % len(actions)],
             "reservation", f"R-{i}", None, json.dumps({"result": "success"}, ensure_ascii=False),
             "127.0.0.1", fmt_datetime(created))
        )

    session_rows = []
    for i in range(students):
        tok = student_token(i)
        csrf = student_csrf(i)
        session_rows.append(
            (token_hash(tok), student_id(i), fmt_datetime(now - timedelta(hours=1)),
             fmt_datetime(now + timedelta(hours=7)), fmt_datetime(now),
             "127.0.0.1", "benchmark-client", csrf)
        )
    for i in range(ADMIN_SESSION_COUNT):
        tok = admin_token(i)
        csrf = admin_csrf(i)
        session_rows.append(
            (token_hash(tok), ADMIN_PRIMARY, fmt_datetime(now - timedelta(hours=1)),
             fmt_datetime(now + timedelta(hours=7)), fmt_datetime(now),
             "127.0.0.1", "benchmark-admin", csrf)
        )

    params_rows = []
    defaults = ParamSet()
    for spec in PARAM_SPECS:
        params_rows.append((spec.code, defaults.text(spec.code), fmt_datetime(now), "SYSTEM"))

    sequence_rows: list[tuple[str, int]] = []
    for stamp, seq in day_seq.items():
        sequence_rows.append((f"reservation:{stamp}", seq))
    sequence_rows.extend(
        [
            ("audit", len(audit_rows)),
            ("violation", len(violation_rows)),
            ("credit", len(credit_rows)),
            ("notification", 0),
            ("waitlist", len(waitlist_rows)),
            ("complaint", len(complaint_rows)),
            ("review", len(review_rows)),
        ]
    )

    # ---- bulk insert in one transaction -------------------------------
    with db.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO users(id, name, role, department, class_name, credit, status, limit_type,
                              limit_until, consecutive_no_show, password_hash, must_change_password,
                              created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            users_rows,
        )
        conn.executemany(
            "INSERT INTO rooms(id, name, location, status, open_slot, close_slot, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            room_rows,
        )
        conn.executemany(
            "INSERT INTO seats(id, room_id, seat_type, capacity, admin_status, has_power, is_window, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            seat_rows,
        )
        conn.executemany(
            "INSERT INTO app_secrets(key, value, created_at) VALUES (?, ?, ?)",
            [("seat_qr_secret", QR_SECRET, fmt_datetime(now))],
        )
        conn.executemany(
            """
            INSERT INTO reservations(
                id, user_id, seat_id, date, start_slot, end_slot, start_at, end_at, status, source,
                created_at, updated_at, checked_in_at, checkin_deadline, away_at, away_deadline,
                checked_out_at, end_reason, credential_code, credential_issued_at, credential_used,
                policy_json, version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            reservation_rows,
        )
        conn.executemany(
            "INSERT INTO reservation_slots(reservation_id, seat_id, user_id, date, slot) VALUES (?, ?, ?, ?, ?)",
            slot_rows,
        )
        conn.executemany(
            """
            INSERT INTO violations(id, reservation_id, user_id, type, points, source, status,
                                   occurred_at, note, operator_id, created_at, appeal_reason, appeal_at,
                                   review_note, reviewed_by, reviewed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            violation_rows,
        )
        conn.executemany(
            """
            INSERT INTO credit_logs(id, user_id, delta, balance_after, reason, violation_id,
                                    operator_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            credit_rows,
        )
        conn.executemany(
            """
            INSERT INTO waitlist(id, user_id, seat_id, date, start_slot, end_slot, status, seq,
                                 created_at, notified_at, confirm_deadline, defer_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            waitlist_rows,
        )
        conn.executemany(
            """
            INSERT INTO complaints(id, user_id, seat_id, reservation_id, type, content, status,
                                   feedback, resolved_by, resolved_at, rating, rating_comment, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            complaint_rows,
        )
        conn.executemany(
            """
            INSERT INTO reviews(id, reservation_id, user_id, seat_id, rating, tags_json, content,
                                reply, replied_by, replied_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            review_rows,
        )
        conn.executemany(
            """
            INSERT INTO audit_logs(id, actor_id, actor_role, action, target_type, target_id,
                                   before_json, after_json, ip, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            audit_rows,
        )
        conn.executemany(
            """
            INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen_at, ip,
                                 user_agent, csrf_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            session_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO system_params(code, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            params_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO sequences(name, value) VALUES (?, ?)",
            sequence_rows,
        )

    # Compute a contiguous historical date window whose reservation count is as
    # close as possible to the 10,000 export ceiling without exceeding it.
    export_range = {"date_from": None, "date_to": None, "rows": 0}
    hist_dates_sorted = [d.isoformat() for d in hist_days]
    best_rows = 0
    left = 0
    running = 0
    for right, key in enumerate(hist_dates_sorted):
        running += date_counts.get(key, 0)
        while running > 10_000 and left <= right:
            running -= date_counts.get(hist_dates_sorted[left], 0)
            left += 1
        if running > best_rows:
            best_rows = running
            export_range = {
                "date_from": hist_dates_sorted[left],
                "date_to": hist_dates_sorted[right],
                "rows": running,
            }

    # Flush WAL so the base file can be copied as a single self-contained file.
    conn = db.connect()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        schema_version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        counts = {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in (
                "users", "rooms", "seats", "reservations", "reservation_slots",
                "violations", "credit_logs", "waitlist", "complaints", "reviews",
                "audit_logs", "sessions", "system_params", "sequences", "schema_migrations",
            )
        }
    finally:
        conn.close()

    meta = {
        "seed": args.seed,
        "generated_at": now.isoformat(sep=" "),
        "db_path_temp": str(db_path),
        "db_size_bytes": db_path.stat().st_size,
        "migrations_applied": applied,
        "schema_version": int(schema_version),
        "journal_mode": journal_mode,
        "integrity_check": integrity,
        "foreign_key_issues": len(fk_issues),
        "requested": {
            "students": students,
            "teachers": teachers,
            "room_admins": room_admins,
            "sys_admins": sys_admins,
            "rooms": rooms_n,
            "seats_per_room": seats_per_room,
            "reservations": reservations_n,
            "days": 120,
        },
        "allocation": {
            "historical_days": 120,
            "historical_reservations": hist_count,
            "today_active": active_today,
            "checkin_pending": checkin_pending,
            "due_pending": due_pending,
            "future_pending": future_pending,
        },
        "counts": counts,
        "dates": {
            "today": today.isoformat(),
            "historical_from": hist_days[0].isoformat(),
            "bench_day": (today + timedelta(days=3)).isoformat(),
            "bench_day_alt": (today + timedelta(days=4)).isoformat(),
            "future_seeded_offsets": future_offsets,
        },
        "checkin_targets": [
            {"reservation_id": rid, "user_id": uid, "seat_id": sid}
            for rid, uid, sid in checkin_targets
        ],
        "export_range": export_range,
        "admin_session_count": ADMIN_SESSION_COUNT,
        "admin_primary": ADMIN_PRIMARY,
        "qr_secret": QR_SECRET,
        "token_scheme": {
            "student_token": "bench-token-student-{index:05d}",
            "student_csrf": "bench-csrf-student-{index:05d}",
            "admin_token": "bench-token-admin-{index:02d}",
            "admin_csrf": "bench-csrf-admin-{index:02d}",
            "session_last_seen_at": "generated_at; each round copy refreshes last_seen_at to round start so business paths are isolated (authenticate() touch is probed separately)",
        },
        "generation_seconds": round(time.perf_counter() - t0, 3),
    }
    ensure_dirs()
    meta_path = Path(args.meta_path) if args.meta_path else (RESULTS_DIR / "dataset.json")
    write_json(meta_path, meta)
    print(json.dumps({"db": str(db_path), "meta": str(meta_path), "seconds": meta["generation_seconds"], "counts": counts}, ensure_ascii=False))
    return {"db_path": db_path, "meta_path": meta_path, "meta": meta}


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate benchmark-only SQLite DB in temp dir")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--meta-path", default="")
    parser.add_argument("--students", type=int, default=5000)
    parser.add_argument("--teachers", type=int, default=20)
    parser.add_argument("--room-admins", type=int, default=4)
    parser.add_argument("--sys-admins", type=int, default=2)
    parser.add_argument("--rooms", type=int, default=20)
    parser.add_argument("--seats-per-room", type=int, default=50)
    parser.add_argument("--reservations", type=int, default=50000)
    parser.add_argument("--sequential-days", action="store_true", default=False)
    args = parser.parse_args()
    build_dataset(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
