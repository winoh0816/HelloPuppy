"""Point rules (monthly cap, 7-day walk streak), the 멍뭉 플러스 trial and its benefits, and editing community posts."""

from __future__ import annotations

import io
import random
from datetime import timedelta

from fastapi.testclient import TestClient
from PIL import Image

import backend.app as api_module
from backend import database, rewards
from backend.app import app
from backend.verification import Analysis, Detection, Settings, decide

DOG = Detection("dog", 0.9, (0.30, 0.30, 0.60, 0.80))


class _WalkVerifier:
    """Every photo looks like a clear walk."""
    ready = True

    def status(self):
        return {"ready": True, "message": None, "trained_classifier": False, "object_detector": "fake", "clip_model": "fake", "prompt_version": "test"}

    def verify(self, activity, image):
        analysis = Analysis({"walk": 0.9, "feeding": 0.05, "other": 0.05}, 0.9, 0.5, [DOG])
        return decide(activity, analysis, Settings()), analysis


def _photo(seed: int) -> bytes:
    rng = random.Random(seed)
    image = Image.new("RGB", (160, 120))
    image.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(160 * 120)])
    buffer = io.BytesIO()
    image.resize((640, 480), Image.Resampling.NEAREST).save(buffer, format="JPEG")
    return buffer.getvalue()


def _register(client: TestClient, email: str) -> tuple[dict[str, str], int]:
    body = client.post("/api/auth/register", json={"email": email, "password": "correct horse battery staple",
                                                   "display_name": email.split("@")[0]}).json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]["id"]


def _ledger(user_id: int, delta: int, reason: str, reference: str) -> None:
    with database.transaction() as db:
        balance = db.execute("UPDATE points_accounts SET balance=balance+%s WHERE user_id=%s RETURNING balance", (delta, user_id)).fetchone()["balance"]
        db.execute("INSERT INTO points_ledger(user_id,delta,balance_after,reason,reference) VALUES(%s,%s,%s,%s,%s)",
                   (user_id, delta, balance, reason, reference))


def test_rewards_follow_daily_limit_monthly_cap_and_plus_multiplier(postgres):
    with TestClient(app) as client:
        headers, user_id = _register(client, "points@example.test")
        with database.transaction() as db:
            assert rewards.reward(db, user_id, "walk") == (10, "")
            assert rewards.reward(db, user_id, "feeding") == (3, "")
        # 590P already earned this month: the next walk only pays the 10P left under the 600P cap, then nothing
        _ledger(user_id, 590, "영수증 리워드", "seed-1")
        with database.transaction() as db:
            assert rewards.reward(db, user_id, "walk") == (10, "")
        _ledger(user_id, 10, "산책 인증", "seed-2")
        with database.transaction() as db:
            points, note = rewards.reward(db, user_id, "feeding")
            assert points == 0 and "600P" in note
        # points from the shop or other reasons do not count toward the cap
        month = client.get("/api/subscription", headers=headers).json()
        assert month["plan"] == "free" and month["points"]["earned_this_month"] == 600 and month["points"]["remaining"] == 0

        # 멍뭉 플러스: 1.5x (rounded) and a 900P cap
        trial = client.post("/api/subscription/trial", headers=headers)
        assert trial.status_code == 200 and trial.json()["plan"] == "plus" and trial.json()["points"]["monthly_cap"] == 900
        with database.transaction() as db:
            assert rewards.reward(db, user_id, "walk") == (15, "")
            assert rewards.reward(db, user_id, "feeding") == (5, "")
        missions = client.get("/api/missions/today", headers=headers).json()
        assert {m["key"]: m["points"] for m in missions["missions"]} == {"walk": 15, "feeding": 5, "receipt": 45}

        # the trial is once per account; canceling ends the benefits
        assert client.post("/api/subscription/trial", headers=headers).status_code == 409
        canceled = client.post("/api/subscription/cancel", headers=headers).json()
        assert canceled["plan"] == "free" and canceled["trial_available"] is False
        assert client.post("/api/subscription/cancel", headers=headers).status_code == 409


def test_receipt_reward_has_a_monthly_limit(postgres, monkeypatch):
    monkeypatch.setitem(rewards.DAILY_REWARD_LIMITS, "receipt", 99)  # only the monthly limit is checked here
    with TestClient(app) as client:
        _, user_id = _register(client, "receipts@example.test")
        for index in range(4):
            _ledger(user_id, 30, "영수증 리워드", f"receipt-seed-{index}")
        with database.transaction() as db:
            points, note = rewards.reward(db, user_id, "receipt")
    assert points == 0 and "이번 달" in note


def test_seven_day_walk_streak_pays_a_bonus_once(postgres, monkeypatch):
    monkeypatch.setattr(api_module.verification, "verifier", _WalkVerifier())
    with TestClient(app) as client:
        headers, user_id = _register(client, "streak@example.test")
        today = rewards.now_kst().replace(hour=12, minute=0, second=0, microsecond=0)
        with database.transaction() as db:
            for days_ago in range(1, 7):  # verified walks on the 6 days before today
                db.execute("INSERT INTO activity_logs(user_id,activity,status,created_at) VALUES(%s,'walk','verified',%s)",
                           (user_id, rewards.utc_text(today - timedelta(days=days_ago))))
        send = lambda seed: client.post("/api/verify/walk", headers=headers, files={"photo": ("p.jpg", _photo(seed), "image/jpeg")}).json()
        first = send(1)
        assert first["verified"] is True and first["points_awarded"] == 10 and first["bonus_awarded"] == 30
        assert first["balance"] == 40 and "연속 산책 보너스" in first["message"]
        second = send(2)  # same day, still inside the 7-day window: no second bonus
        assert second["points_awarded"] == 10 and second["bonus_awarded"] == 0


def test_health_share_length_and_monthly_report_need_plus(postgres):
    with TestClient(app) as client:
        headers, _ = _register(client, "share@example.test")
        share = lambda hours: client.post("/api/health/shares", headers=headers,
                                          json={"clinic_name": "행복 동물병원", "scope": "read", "hours": hours})
        assert share(72).status_code == 200
        assert share(24 * 7).status_code == 403
        assert client.get("/api/receipts/report", headers=headers).status_code == 403

        client.post("/api/subscription/trial", headers=headers)
        assert share(24 * 30).status_code == 200
        assert share(24 * 31).status_code == 422
        report = client.get("/api/receipts/report", headers=headers)
        assert report.status_code == 200 and report.json()["this_month_total"] == 0 and report.json()["categories"] == []


def test_only_the_author_can_edit_or_delete_a_post(postgres):
    with TestClient(app) as client:
        author, _ = _register(client, "writer@example.test")
        other, _ = _register(client, "reader@example.test")
        post_id = client.post("/api/community/posts", headers=author, json={"title": "첫 산책", "body": "날씨가 좋아요"}).json()["post"]["id"]

        mine = client.get("/api/community/posts", headers=author).json()["items"][0]
        assert mine["is_mine"] is True and mine["updated_at"] is None and mine["created_at"]
        assert client.get("/api/community/posts", headers=other).json()["items"][0]["is_mine"] is False

        assert client.put(f"/api/community/posts/{post_id}", headers=other, json={"title": "x", "body": "남의 글"}).status_code == 404
        assert client.delete(f"/api/community/posts/{post_id}", headers=other).status_code == 404

        edited = client.put(f"/api/community/posts/{post_id}", headers=author, json={"title": "첫 산책 (수정)", "body": "바람도 시원해요"})
        assert edited.status_code == 200 and edited.json()["post"]["updated_at"]
        listed = client.get("/api/community/posts", headers=other).json()["items"][0]
        assert listed["title"] == "첫 산책 (수정)" and listed["body"] == "바람도 시원해요" and listed["updated_at"]

        assert client.delete(f"/api/community/posts/{post_id}", headers=author).json() == {"deleted": True}
        assert client.get("/api/community/posts", headers=author).json()["items"] == []
