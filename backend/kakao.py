"""Kakao Login, server side (REST API key): exchange the authorization code for a token, then read the Kakao user.

Flow: start.html sends the browser to kauth.kakao.com/oauth/authorize?client_id=<REST API key>&redirect_uri=...; Kakao
sends it back to start.html?code=...; the page posts the code here (POST /api/auth/kakao) and gets our own session token.
The REST API key is public (it is in the authorize URL). The client secret stays on the server
(HELLOPUPPY_KAKAO_CLIENT_SECRET or KAKAO_CLIENT_SECRET, e.g. in the Modal secret).

Kakao Developers settings this needs: [앱] > [플랫폼 키] > [REST API 키] > 리다이렉트 URI (every start.html address),
[카카오 로그인] > [사용 설정] ON, [동의항목] 닉네임. Email is optional (it needs a business app on Kakao's side).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

TOKEN_URL = "https://kauth.kakao.com/oauth/token"
USER_URL = "https://kapi.kakao.com/v2/user/me"
DEFAULT_REST_API_KEY = "4c22b6760600887506ad8c5f57b5a8d0"  # public: it is part of the login URL the browser opens
DEFAULT_REDIRECT_URIS = ("https://winoh0816.github.io/HelloPuppy/start.html", "http://127.0.0.1:5500/start.html")


class KakaoError(Exception):
    """Login could not be completed; the message is safe to show to the user."""


@dataclass
class KakaoUser:
    kakao_id: str
    nickname: str
    email: str | None  # only a verified, valid email


def rest_api_key() -> str:
    return os.getenv("HELLOPUPPY_KAKAO_REST_API_KEY", DEFAULT_REST_API_KEY).strip()


def client_secret() -> str:
    return (os.getenv("HELLOPUPPY_KAKAO_CLIENT_SECRET") or os.getenv("KAKAO_CLIENT_SECRET") or "").strip()


def allowed_redirect_uris() -> set[str]:
    configured = os.getenv("HELLOPUPPY_KAKAO_REDIRECT_URIS")
    values = configured.split(",") if configured else DEFAULT_REDIRECT_URIS
    return {value.strip() for value in values if value.strip()}


def _post_form(url: str, fields: dict[str, str]) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"})
    return _send(request)


def _get(url: str, access_token: str) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    return _send(request)


def _send(request: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read() or b"{}")
        except ValueError:
            body = {}
        code = body.get("error_code") or body.get("code") or error.code
        detail = body.get("error_description") or body.get("msg") or ""
        raise KakaoError(f"카카오 로그인에 실패했어요. ({code}) {detail}".strip()) from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise KakaoError("카카오 서버에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.") from error


def exchange_code(code: str, redirect_uri: str) -> str:
    """Authorization code -> Kakao access token."""
    fields = {"grant_type": "authorization_code", "client_id": rest_api_key(), "redirect_uri": redirect_uri, "code": code}
    if secret := client_secret():
        fields["client_secret"] = secret
    token = _post_form(TOKEN_URL, fields).get("access_token")
    if not token:
        raise KakaoError("카카오 로그인 토큰을 받지 못했어요.")
    return token


def fetch_user(access_token: str) -> KakaoUser:
    data = _get(USER_URL, access_token)
    if not data.get("id"):
        raise KakaoError("카카오 사용자 정보를 받지 못했어요.")
    account = data.get("kakao_account") or {}
    profile = account.get("profile") or {}
    nickname = (profile.get("nickname") or (data.get("properties") or {}).get("nickname") or "").strip()
    email = account.get("email") if account.get("is_email_valid") and account.get("is_email_verified") else None
    return KakaoUser(kakao_id=str(data["id"]), nickname=nickname[:80] or "카카오 사용자", email=(email or "").lower() or None)


def login(code: str, redirect_uri: str) -> KakaoUser:
    if redirect_uri not in allowed_redirect_uris():
        raise KakaoError("허용되지 않은 로그인 주소예요.")
    return fetch_user(exchange_code(code, redirect_uri))
