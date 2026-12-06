"""Point rules and the 멍뭉 플러스 subscription.

Points cost the operator real money (1P is worth about 1원 in the point shop), so every reward is small and capped:

| reward              | points | limit                    |
|---------------------|--------|--------------------------|
| 산책 인증            | 10P    | 2 a day                  |
| 급여 인증            | 3P     | 2 a day                  |
| 영수증 리워드         | 30P    | 1 a day, 4 a month       |
| 7일 연속 산책 보너스   | 30P    | 4 a month                |
| monthly cap (free)  | 600P   | sum of the rewards above |

멍뭉 플러스 members earn 1.5 times as much (rounded) and their monthly cap is 900P. Days and months follow Korean time.
Every number can be changed with an environment variable (HELLOPUPPY_...).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg import Connection


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


KST = timezone(timedelta(hours=9))  # Korea has no daylight saving time

WALK, FEEDING, RECEIPT, STREAK = "walk", "feeding", "receipt", "streak"
BASE_POINTS = {
    WALK: _env_int("HELLOPUPPY_WALK_POINTS", 10),
    FEEDING: _env_int("HELLOPUPPY_FEEDING_POINTS", 3),
    RECEIPT: _env_int("HELLOPUPPY_RECEIPT_POINTS", 30),
    STREAK: _env_int("HELLOPUPPY_STREAK_POINTS", 30),
}
DAILY_REWARD_LIMITS = {
    WALK: _env_int("HELLOPUPPY_WALK_DAILY_LIMIT", 2),
    FEEDING: _env_int("HELLOPUPPY_FEEDING_DAILY_LIMIT", 2),
    RECEIPT: _env_int("HELLOPUPPY_RECEIPT_DAILY_LIMIT", 1),
}
MONTHLY_LIMITS = {
    RECEIPT: _env_int("HELLOPUPPY_RECEIPT_MONTHLY_LIMIT", 4),
    STREAK: _env_int("HELLOPUPPY_STREAK_MONTHLY_LIMIT", 4),
}
STREAK_DAYS = _env_int("HELLOPUPPY_STREAK_DAYS", 7)
FREE_MONTHLY_CAP = _env_int("HELLOPUPPY_FREE_MONTHLY_CAP", 600)
PLUS_MONTHLY_CAP = _env_int("HELLOPUPPY_PLUS_MONTHLY_CAP", 900)
PLUS_MULTIPLIER = float(os.getenv("HELLOPUPPY_PLUS_MULTIPLIER", "1.5"))

# points_ledger.reason for each reward. These rewards count toward the monthly cap.
REASONS = {WALK: "산책 인증", FEEDING: "급여 인증", RECEIPT: "영수증 리워드", STREAK: "연속 산책 보너스"}

PLUS_PRICE_MONTH = 3300
PLUS_PRICE_YEAR = 33000
TRIAL_DAYS = _env_int("HELLOPUPPY_PLUS_TRIAL_DAYS", 30)
FREE_SHARE_HOURS = 72
PLUS_SHARE_HOURS = 24 * 30


def utc_text(moment: datetime) -> str:
    """The same text form the database uses for created_at (UTC, milliseconds, Z)."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_kst() -> datetime:
    return datetime.now(KST)


def day_start(moment: datetime | None = None) -> str:
    moment = moment or now_kst()
    return utc_text(moment.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0))


def month_start(moment: datetime | None = None) -> str:
    moment = moment or now_kst()
    return utc_text(moment.astimezone(KST).replace(day=1, hour=0, minute=0, second=0, microsecond=0))


# ---------------- subscription ----------------
def subscription_row(db: Connection, user_id: int) -> dict[str, Any] | None:
    return db.execute("SELECT plan,status,started_at,expires_at,trial_used_at FROM subscriptions WHERE user_id=%s", (user_id,)).fetchone()


def is_plus(db: Connection, user_id: int) -> bool:
    row = subscription_row(db, user_id)
    return bool(row and row["status"] in ("trial", "active") and row["expires_at"] > utc_text(datetime.now(timezone.utc)))


def subscription_state(db: Connection, user_id: int) -> dict[str, Any]:
    row = subscription_row(db, user_id)
    plus = is_plus(db, user_id)
    earned = earned_this_month(db, user_id)
    cap = PLUS_MONTHLY_CAP if plus else FREE_MONTHLY_CAP
    return {
        "plan": "plus" if plus else "free",
        "status": row["status"] if row and plus else ("expired" if row else "none"),
        "started_at": row["started_at"] if row else None,
        "expires_at": row["expires_at"] if row and plus else None,
        "trial_available": not (row and row["trial_used_at"]),
        "trial_days": TRIAL_DAYS,
        "price_month": PLUS_PRICE_MONTH,
        "price_year": PLUS_PRICE_YEAR,
        "payment_ready": False,  # 결제(PG) 연동 전: 무료 체험으로만 시작할 수 있다
        "points": {"earned_this_month": earned, "monthly_cap": cap, "remaining": max(cap - earned, 0),
                   "multiplier": PLUS_MULTIPLIER if plus else 1.0},
        "share_max_hours": PLUS_SHARE_HOURS if plus else FREE_SHARE_HOURS,
    }


# ---------------- rewards ----------------
def earned_this_month(db: Connection, user_id: int) -> int:
    row = db.execute("SELECT COALESCE(SUM(delta),0) AS total FROM points_ledger WHERE user_id=%s AND delta>0 AND reason = ANY(%s) AND created_at>=%s",
                     (user_id, list(REASONS.values()), month_start())).fetchone()
    return int(row["total"])


def rewarded_count(db: Connection, user_id: int, kind: str, since: str) -> int:
    return int(db.execute("SELECT COUNT(*) AS n FROM points_ledger WHERE user_id=%s AND reason=%s AND delta>0 AND created_at>=%s",
                          (user_id, REASONS[kind], since)).fetchone()["n"])


def points_for(kind: str, plus: bool) -> int:
    base = BASE_POINTS[kind]
    return int(base * PLUS_MULTIPLIER + 0.5) if plus else base


def reward(db: Connection, user_id: int, kind: str) -> tuple[int, str]:
    """How many points this reward pays now (0 when a limit is reached) and why not, if it pays nothing.

    The caller must hold the user's points row lock (FOR UPDATE) so two requests cannot pass the limits together.
    """
    daily = DAILY_REWARD_LIMITS.get(kind)
    if daily is not None and rewarded_count(db, user_id, kind, day_start()) >= daily:
        return 0, f"오늘 {REASONS[kind]} 포인트는 {daily}회 모두 받았어요."
    monthly = MONTHLY_LIMITS.get(kind)
    if monthly is not None and rewarded_count(db, user_id, kind, month_start()) >= monthly:
        return 0, f"이번 달 {REASONS[kind]} 포인트는 {monthly}회 모두 받았어요."
    plus = is_plus(db, user_id)
    cap = PLUS_MONTHLY_CAP if plus else FREE_MONTHLY_CAP
    room = cap - earned_this_month(db, user_id)
    if room <= 0:
        return 0, f"이번 달 적립 한도({cap:,}P)를 모두 채웠어요." + ("" if plus else " 멍뭉 플러스는 한도가 900P예요.")
    return min(points_for(kind, plus), room), ""


def walk_streak_ready(db: Connection, user_id: int) -> bool:
    """A verified walk on each of the last STREAK_DAYS Korean days (today included), and no streak bonus inside that window."""
    today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = today - timedelta(days=STREAK_DAYS - 1)
    rows = db.execute("SELECT created_at FROM activity_logs WHERE user_id=%s AND activity='walk' AND status='verified' AND created_at>=%s",
                      (user_id, utc_text(window_start))).fetchall()
    days = {datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).astimezone(KST).date() for row in rows}
    if len(days) < STREAK_DAYS:
        return False
    return rewarded_count(db, user_id, STREAK, utc_text(window_start)) == 0
