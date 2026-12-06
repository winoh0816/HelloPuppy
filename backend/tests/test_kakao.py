from __future__ import annotations

from fastapi.testclient import TestClient

from backend import database, kakao
from backend.app import app

REDIRECT = "https://winoh0816.github.io/HelloPuppy/start.html"


def _fake_kakao(monkeypatch, users: dict[str, kakao.KakaoUser], calls: list | None = None):
    """Kakao's token and user endpoints replaced: the code 'code-<id>' belongs to users[<id>]."""
    def exchange(code, redirect_uri):
        if calls is not None:
            calls.append((code, redirect_uri))
        if not code.startswith("code-"):
            raise kakao.KakaoError("카카오 로그인에 실패했어요. (KOE320) authorization code not found")
        return "token-" + code[5:]

    monkeypatch.setattr(kakao, "exchange_code", exchange)
    monkeypatch.setattr(kakao, "fetch_user", lambda token: users[token[6:]])


def test_kakao_login_creates_one_account_per_kakao_user(postgres, monkeypatch):
    calls: list = []
    _fake_kakao(monkeypatch, {"111": kakao.KakaoUser("111", "또니맘", None)}, calls)
    with TestClient(app) as client:
        first = client.post("/api/auth/kakao", json={"code": "code-111", "redirect_uri": REDIRECT})
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["user"]["display_name"] == "또니맘" and body["points"] == 0
        me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert me.status_code == 200 and me.json()["user"]["id"] == body["user"]["id"]

        again = client.post("/api/auth/kakao", json={"code": "code-111", "redirect_uri": REDIRECT}).json()
        assert again["user"]["id"] == body["user"]["id"]  # same Kakao account -> same HelloPuppy account
    assert calls[0] == ("code-111", REDIRECT)
    with database.db_connection() as db:
        assert db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 1
        assert db.execute("SELECT COUNT(*) AS n FROM pets").fetchone()["n"] == 1


def test_kakao_verified_email_links_existing_account(postgres, monkeypatch):
    _fake_kakao(monkeypatch, {"222": kakao.KakaoUser("222", "카카오닉", "owner@example.test")})
    with TestClient(app) as client:
        registered = client.post("/api/auth/register", json={"email": "owner@example.test", "password": "correct horse battery staple",
                                                              "display_name": "보호자"}).json()
        linked = client.post("/api/auth/kakao", json={"code": "code-222", "redirect_uri": REDIRECT}).json()
    assert linked["user"]["id"] == registered["user"]["id"] and linked["user"]["display_name"] == "보호자"


def test_kakao_login_rejects_unknown_redirect_and_bad_code(postgres, monkeypatch):
    _fake_kakao(monkeypatch, {})
    with TestClient(app) as client:
        evil = client.post("/api/auth/kakao", json={"code": "code-1", "redirect_uri": "https://evil.example/start.html"})
        assert evil.status_code == 400 and "허용되지 않은" in evil.json()["detail"]
        bad = client.post("/api/auth/kakao", json={"code": "expired", "redirect_uri": REDIRECT})
        assert bad.status_code == 400 and "KOE320" in bad.json()["detail"]


def test_kakao_token_request_sends_rest_key_and_client_secret(monkeypatch):
    sent = {}

    def fake_post(url, fields):
        sent.update(url=url, **fields)
        return {"access_token": "abc"}

    monkeypatch.setattr(kakao, "_post_form", fake_post)
    monkeypatch.setenv("KAKAO_CLIENT_SECRET", "s3cret")
    assert kakao.exchange_code("the-code", REDIRECT) == "abc"
    assert sent["url"] == kakao.TOKEN_URL and sent["client_id"] == kakao.rest_api_key()
    assert sent["client_secret"] == "s3cret" and sent["redirect_uri"] == REDIRECT and sent["code"] == "the-code"
