"""Authenticated HelloPuppy API backed by PostgreSQL."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field

from . import kakao, purchases, receipt, rewards, storage, verification
from .database import Connection, close_pool, db_connection, init_db, transaction
from .health import (
    LIVING_ENVIRONMENTS, PROGRESSIONS, REGISTRATION_TYPES, SHARE_SCOPES, SPECIES,
    HealthValidationError, build_summary, questionnaire_row_to_dict, record_row_to_dict, to_fhir_bundle,
    validate_choice, validate_details, validate_iso_date, validate_systems,
)

ROOT = Path(__file__).resolve().parents[1]
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
MAX_COMMUNITY_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_POST_PHOTOS = 10  # photos per community post
MAX_IMAGE_PIXELS = 50_000_000  # iPhone 48MP photos (8064 x 6048) included
# Pillow format name -> format the photo is stored in. Phones: iPhone saves HEIC (Pillow: HEIF) by default, Galaxy can
# save HEIF, and many phone JPEGs carry a multi-picture block that Pillow reports as MPO. Browsers show all as JPEG.
ALLOWED_FORMATS = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
                   "HEIF": "image/jpeg", "AVIF": "image/jpeg"}
ACTIVITY_LABELS = verification.ACTIVITY_LABELS
# 포인트 규칙(적립량, 하루/월 횟수, 월 한도, 멍뭉 플러스 1.5배)은 rewards.py 에 모여 있다.
ACTIVITY_POINTS = {"walk": rewards.BASE_POINTS["walk"], "feeding": rewards.BASE_POINTS["feeding"]}
DAILY_REWARD_LIMITS = rewards.DAILY_REWARD_LIMITS  # 같은 dict: 테스트가 바꾸면 규칙에도 반영된다
MAX_PHOTO_AGE_HOURS = int(os.getenv("HELLOPUPPY_MAX_PHOTO_AGE_HOURS", "24"))
RECEIPT_POINTS = rewards.BASE_POINTS["receipt"]
RECEIPT_MAX_AGE_DAYS = int(os.getenv("HELLOPUPPY_RECEIPT_MAX_AGE_DAYS", "7"))
DUPLICATE_HASH_DISTANCE = 6
STARTING_POINTS = int(os.getenv("HELLOPUPPY_STARTING_POINTS", "0"))
TOKEN_TTL_DAYS = int(os.getenv("HELLOPUPPY_TOKEN_TTL_DAYS", "30"))
PBKDF2_ITERATIONS = 310_000
MAX_SHARE_HOURS = rewards.PLUS_SHARE_HOURS  # 무료 회원은 72시간, 멍뭉 플러스는 30일까지 (create_health_share 에서 확인)
# 로그인 시도 제한: 창(분) 안에 이메일별·IP별 실패가 한도에 닿으면 429 로 막는다.
LOGIN_WINDOW_MINUTES = int(os.getenv("HELLOPUPPY_LOGIN_WINDOW_MINUTES", "15"))
LOGIN_MAX_FAILURES_PER_EMAIL = int(os.getenv("HELLOPUPPY_LOGIN_MAX_FAILURES_PER_EMAIL", "5"))
LOGIN_MAX_FAILURES_PER_IP = int(os.getenv("HELLOPUPPY_LOGIN_MAX_FAILURES_PER_IP", "20"))
# 리버스 프록시(nginx 등) 뒤에서만 켠다. 켜면 X-Forwarded-For 첫 주소를 클라이언트 IP 로 본다.
TRUST_PROXY = os.getenv("HELLOPUPPY_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    with transaction() as db:
        purchases.backfill(db)  # receipts moved over from an old database before the purchase log existed
    yield
    close_pool()


app = FastAPI(title="HelloPuppy API", version="2.0.0", lifespan=lifespan)
_frontend_origin = os.getenv("HELLOPUPPY_FRONTEND_ORIGIN", "*")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in _frontend_origin.split(",") if origin.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Health-Share-Token"]
)

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso() -> str:
    return utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def hash_password(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    actual_salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt, PBKDF2_ITERATIONS)
    return actual_salt, digest


def create_session(db: Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires_at = (utc_now() + timedelta(days=TOKEN_TTL_DAYS)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    db.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(%s,%s,%s)", (token_hash, user_id, expires_at))
    return token


def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    token = authorization[7:]
    if len(token) < 40 or len(token) > 256:
        raise HTTPException(status_code=401, detail="로그인 토큰이 올바르지 않습니다.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db_connection() as db:
        user = db.execute("""SELECT u.id,u.email,u.display_name,u.created_at,s.token_hash
            FROM sessions s JOIN users u ON u.id=s.user_id
            WHERE s.token_hash=%s AND s.expires_at>%s""", (token_hash, utc_iso())).fetchone()
    if user is None:
        raise HTTPException(status_code=401, detail="로그인 토큰이 만료되었거나 로그아웃되었습니다.")
    return dict(user)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=1, max_length=80)


class KakaoLoginRequest(BaseModel):
    code: str = Field(min_length=1, max_length=2000)
    redirect_uri: str = Field(min_length=1, max_length=500)


class LoginRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class DisplayNameRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=80)


class EmailChangeRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    email: str = Field(min_length=5, max_length=254)
    current_password: str = Field(min_length=1, max_length=128)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=10, max_length=128)


class PetProfileRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(default="", max_length=80)
    breed: str = Field(default="", max_length=120)
    birth_date: str = Field(default="", max_length=10)
    sex: str = Field(default="", max_length=20)
    weight_kg: float | None = Field(default=None, ge=0, le=150)
    neutered: str = Field(default="unknown", max_length=20)
    guardian_name: str = Field(default="", max_length=80)
    guardian_phone: str = Field(default="", max_length=40)
    microchip_id: str = Field(default="", max_length=80)
    allergies: str = Field(default="", max_length=4000)
    medical_notes: str = Field(default="", max_length=6000)
    species: str = Field(default="dog", max_length=20)
    birth_date_estimated: bool = False
    coat_features: str = Field(default="", max_length=300)
    registration_type: str = Field(default="", max_length=20)
    blood_type: str = Field(default="", max_length=40)
    living_environment: str = Field(default="", max_length=20)
    other_pets: str = Field(default="", max_length=300)


class FoodProfileRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    food_name: str = Field(default="", max_length=160)
    meals_per_day: int | None = Field(default=None, ge=1, le=12)
    feeding_schedule: str = Field(default="", max_length=200)
    food_notes: str = Field(default="", max_length=1000)
    amount_per_meal: str = Field(default="", max_length=80)
    treats: str = Field(default="", max_length=500)
    supplements: str = Field(default="", max_length=500)
    diet_changed_date: str = Field(default="", max_length=10)


class HealthRecordRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    record_type: str = Field(min_length=1, max_length=40)
    record_date: str = Field(min_length=10, max_length=10)
    clinic: str = Field(default="", max_length=160)
    title: str = Field(default="", max_length=160)
    notes: str = Field(default="", max_length=6000)
    details: dict[str, Any] = Field(default_factory=dict)
    image_id: int | None = Field(default=None, ge=1)


class ClinicRecordRequest(HealthRecordRequest):
    """A record written by a veterinarian through a guardian's read_write share link."""
    author_name: str = Field(min_length=1, max_length=80)
    author_license: str = Field(default="", max_length=40)


class QuestionnaireRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    visit_date: str = Field(min_length=10, max_length=10)
    clinic: str = Field(default="", max_length=160)
    chief_complaint: str = Field(min_length=1, max_length=1000)
    onset_date: str = Field(default="", max_length=10)
    frequency: str = Field(default="", max_length=300)
    progression: str = Field(default="", max_length=20)
    home_care: str = Field(default="", max_length=1000)
    recent_changes: str = Field(default="", max_length=1000)
    concerns: str = Field(default="", max_length=1000)
    systems: dict[str, Any] = Field(default_factory=dict)
    image_id: int | None = Field(default=None, ge=1)


class HealthShareRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    clinic_name: str = Field(min_length=1, max_length=160)
    scope: str = Field(default="read", max_length=20)
    hours: int = Field(default=24, ge=1, le=MAX_SHARE_HOURS)


class CommunityPostRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    category: str = Field(default="daily", max_length=40)
    title: str = Field(default="", max_length=160)
    body: str = Field(min_length=1, max_length=10000)
    location_name: str = Field(default="", max_length=200)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    image_id: int | None = Field(default=None, ge=1)  # one photo (older clients)
    image_ids: list[int] = Field(default_factory=list, max_length=MAX_POST_PHOTOS)  # photos in display order


class CommunityPostUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(default="", max_length=160)
    body: str = Field(min_length=1, max_length=10000)


class ProductRedeemRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=80)


class CommentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=4000)


def _decode_image(data: bytes, max_bytes: int = MAX_UPLOAD_BYTES) -> tuple[Image.Image, str]:
    if not data:
        raise HTTPException(status_code=400, detail="사진 파일이 비어 있습니다.")
    if len(data) > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"사진은 {limit_mb}MB 이하로 올려 주세요.")
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in ALLOWED_FORMATS:
            raise HTTPException(status_code=415, detail="JPEG, PNG, WEBP, HEIC(아이폰) 사진만 지원합니다.")
        if image.width < 64 or image.height < 64 or image.width * image.height > MAX_IMAGE_PIXELS:
            raise HTTPException(status_code=400, detail="사진 크기가 지원 범위를 벗어났습니다.")
        # the stored copy is re-encoded in this format (storage.strip_metadata): HEIC/AVIF/MPO become JPEG
        mime = ALLOWED_FORMATS[image.format]
        image.verify()
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        return image, mime
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as error:
        raise HTTPException(status_code=400, detail="올바른 이미지 파일이 아닙니다.") from error


def _store_image(db: Connection, user_id: int, purpose: str, filename: str, mime: str, data: bytes, perceptual_hash: str = "") -> int:
    """Save the photo without its EXIF/GPS metadata (storage.py: a file, or the database) and record it in images."""
    storage_path = storage.save_image(data, mime, db)
    row = db.execute(
        "INSERT INTO images(user_id,purpose,mime_type,original_name,storage_path,perceptual_hash) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",
        (user_id, purpose, mime, Path(filename).name[:255], storage_path, perceptual_hash)
    ).fetchone()
    return int(row["id"])


def _image_response(row: dict[str, Any] | None, cache_control: str = "private, no-store") -> Any:
    from fastapi.responses import Response

    if row is None:
        raise HTTPException(status_code=404, detail="사진을 찾을 수 없습니다.")
    try:
        content = storage.read_image(row["storage_path"])
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="사진 파일을 찾을 수 없습니다.") from error
    return Response(content=content, media_type=row["mime_type"], headers={"Cache-Control": cache_control})


def _lock_points(db: Connection, user_id: int) -> dict[str, Any] | None:
    """Lock this user's points row until the transaction ends.

    Requests for the same user then run one at a time from here on, so the daily reward count and the balance cannot be
    read by two requests at once (SQLite did this with BEGIN IMMEDIATE, which locked the whole database).
    """
    return db.execute("SELECT balance FROM points_accounts WHERE user_id=%s FOR UPDATE", (user_id,)).fetchone()


def _award_points(db: Connection, user_id: int, delta: int, reason: str, reference: str) -> int:
    account = _lock_points(db, user_id)
    if account is None:
        raise HTTPException(status_code=404, detail="포인트 계정을 찾을 수 없습니다.")
    new_balance = int(account["balance"]) + delta
    if new_balance < 0:
        raise HTTPException(status_code=409, detail="포인트가 부족합니다.")
    db.execute(
        "UPDATE points_accounts SET balance=%s, updated_at=%s WHERE user_id=%s",
        (new_balance, utc_iso(), user_id)
    )
    db.execute(
        "INSERT INTO points_ledger(user_id,delta,balance_after,reason,reference) VALUES(%s,%s,%s,%s,%s)",
        (user_id, delta, new_balance, reason, reference)
    )
    return new_balance


@app.get("/health")
def health() -> dict[str, Any]:
    with db_connection() as db:
        db.execute("SELECT 1")
    status = verification.verifier.status()
    return {
        "status": "ok",
        "database": "postgresql",
        **status,
        **receipt.reader.status(),
        "activity_model": status["trained_classifier"],
        "dog_detector": status["object_detector"] is not None,
    }


def _create_user(db: Connection, email: str, display_name: str, salt: bytes, digest: bytes) -> int:
    """A new account with its empty pet profile and points account (shared by e-mail sign-up and Kakao login)."""
    user_id = int(db.execute(
        "INSERT INTO users(email,display_name,password_salt,password_hash) VALUES(%s,%s,%s,%s) RETURNING id",
        (email, display_name, salt, digest)
    ).fetchone()["id"])
    db.execute("INSERT INTO pets(user_id) VALUES(%s)", (user_id,))
    db.execute("INSERT INTO points_accounts(user_id,balance) VALUES(%s,%s)", (user_id, STARTING_POINTS))
    if STARTING_POINTS:
        db.execute(
            "INSERT INTO points_ledger(user_id,delta,balance_after,reason,reference) VALUES(%s,%s,%s,%s,%s)",
            (user_id, STARTING_POINTS, STARTING_POINTS, "신규 가입 기본 포인트", f"signup:{user_id}")
        )
    db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user_id, "register", "user", user_id))
    return user_id


def _session_response(db: Connection, user_id: int) -> dict[str, Any]:
    access_token = create_session(db, user_id)
    user = db.execute("SELECT id,email,display_name,created_at FROM users WHERE id=%s", (user_id,)).fetchone()
    points = db.execute("SELECT balance FROM points_accounts WHERE user_id=%s", (user_id,)).fetchone()
    return {"access_token": access_token, "token_type": "bearer", "user": dict(user), "points": int(points["balance"]) if points else 0}


@app.post("/api/auth/register")
def register(request: RegisterRequest) -> dict[str, Any]:
    email = request.email.lower()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise HTTPException(status_code=422, detail="올바른 이메일 주소를 입력하세요.")
    salt, digest = hash_password(request.password)
    try:
        with transaction() as db:
            user_id = _create_user(db, email, request.display_name, salt, digest)
            return _session_response(db, user_id)
    except psycopg.errors.UniqueViolation as error:
        raise HTTPException(status_code=409, detail="이미 등록된 이메일입니다.") from error


@app.post("/api/auth/kakao")
async def kakao_login(request: KakaoLoginRequest) -> dict[str, Any]:
    """Kakao Login: the browser comes back from Kakao with ?code=..., and gets our own session token here.

    The same Kakao account always signs in to the same HelloPuppy account. A Kakao account with a verified e-mail that
    matches an existing account is linked to it; otherwise a new account is made (no password: e-mail login stays off
    because the stored password is random).
    """
    try:
        profile = await run_in_threadpool(kakao.login, request.code, request.redirect_uri)
    except kakao.KakaoError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    with transaction() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"kakao:{profile.kakao_id}",))  # double-click safe
        linked = db.execute("SELECT user_id FROM oauth_accounts WHERE provider='kakao' AND provider_user_id=%s",
                            (profile.kakao_id,)).fetchone()
        if linked:
            user_id = int(linked["user_id"])
        else:
            existing = db.execute("SELECT id FROM users WHERE email=%s", (profile.email,)).fetchone() if profile.email else None
            if existing:
                user_id = int(existing["id"])
            else:
                salt, digest = hash_password(secrets.token_urlsafe(32))
                email = profile.email or f"kakao-{profile.kakao_id}@kakao.hellopuppy"
                user_id = _create_user(db, email, profile.nickname, salt, digest)
            db.execute("INSERT INTO oauth_accounts(provider,provider_user_id,user_id) VALUES('kakao',%s,%s)",
                       (profile.kakao_id, user_id))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user_id, "login_kakao", "user", user_id))
        return _session_response(db, user_id)


def _client_ip(http: Request) -> str:
    if TRUST_PROXY and (forwarded := http.headers.get("x-forwarded-for")):
        return forwarded.split(",")[0].strip()
    return http.client.host if http.client else "unknown"


def _login_blocked(keys: list[tuple[str, int]]) -> int | None:
    """Seconds until the oldest counted failure expires, if any key reached its limit within the window."""
    window_start = (utc_now() - timedelta(minutes=LOGIN_WINDOW_MINUTES)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db_connection() as db:
        for key, limit in keys:
            rows = db.execute("SELECT created_at FROM login_failures WHERE key=%s AND created_at>%s ORDER BY created_at DESC LIMIT %s",
                              (key, window_start, limit)).fetchall()
            if len(rows) >= limit:
                oldest = datetime.fromisoformat(rows[-1]["created_at"].replace("Z", "+00:00"))
                return max(1, int((oldest + timedelta(minutes=LOGIN_WINDOW_MINUTES) - utc_now()).total_seconds()) + 1)
    return None


@app.post("/api/auth/login")
def login(request: LoginRequest, http: Request) -> dict[str, Any]:
    email = request.email.lower()
    keys = [(f"email:{email}", LOGIN_MAX_FAILURES_PER_EMAIL), (f"ip:{_client_ip(http)}", LOGIN_MAX_FAILURES_PER_IP)]
    if retry_after := _login_blocked(keys):
        raise HTTPException(status_code=429, headers={"Retry-After": str(retry_after)},
                            detail=f"로그인 시도가 너무 많아요. {max(1, round(retry_after / 60))}분 뒤에 다시 시도해 주세요.")
    with db_connection() as db:
        user = db.execute("SELECT * FROM users WHERE lower(email)=%s", (email,)).fetchone()
    # 없는 이메일도 같은 비용으로 계산하고 실패로 센다 (가입 여부를 응답 시간·잠금으로 알 수 없도록).
    salt, expected = (bytes(user["password_salt"]), bytes(user["password_hash"])) if user else (bytes(16), b"")
    _, supplied = hash_password(request.password, salt)
    if user is None or not hmac.compare_digest(supplied, expected):
        with transaction() as db:
            db.cursor().executemany("INSERT INTO login_failures(key) VALUES(%s)", [(key,) for key, _ in keys])
            db.execute("DELETE FROM login_failures WHERE created_at<%s", ((utc_now() - timedelta(days=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),))
        raise HTTPException(status_code=401, detail="이메일 또는 비밀번호가 올바르지 않습니다.")
    public_user = {key: user[key] for key in ("id", "email", "display_name", "created_at")}
    with transaction() as db:
        db.execute("DELETE FROM login_failures WHERE key=%s", (keys[0][0],))  # 성공하면 이 계정의 실패 횟수는 초기화
        access_token = create_session(db, int(user["id"]))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "login", "user", user["id"]))
    return {"access_token": access_token, "token_type": "bearer", "user": public_user}


@app.get("/api/auth/me")
def me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        points = db.execute("SELECT balance FROM points_accounts WHERE user_id=%s", (user["id"],)).fetchone()
    public_user = {key: user[key] for key in ("id", "email", "display_name", "created_at")}
    return {"user": public_user, "points": int(points["balance"]) if points else 0}


@app.post("/api/auth/logout")
def logout(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, bool]:
    with transaction() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=%s", (user["token_hash"],))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "logout", "user", user["id"]))
    return {"logged_out": True}


@app.put("/api/auth/display-name")
def update_display_name(
    request: DisplayNameRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    with transaction() as db:
        db.execute("UPDATE users SET display_name=%s WHERE id=%s", (request.display_name, user["id"]))
        db.execute(
            "INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)",
            (user["id"], "update_display_name", "user", user["id"]),
        )
        updated = db.execute(
            "SELECT id,email,display_name,created_at FROM users WHERE id=%s", (user["id"],)
        ).fetchone()
    return {"user": dict(updated)}


@app.put("/api/auth/email")
def update_email(
    request: EmailChangeRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    email = request.email.lower()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise HTTPException(status_code=422, detail="올바른 이메일 주소를 입력하세요.")
    with transaction() as db:
        account = db.execute(
            "SELECT password_salt,password_hash FROM users WHERE id=%s", (user["id"],)
        ).fetchone()
        _, supplied = hash_password(request.current_password, bytes(account["password_salt"]))
        if not hmac.compare_digest(supplied, bytes(account["password_hash"])):
            raise HTTPException(status_code=401, detail="현재 비밀번호가 올바르지 않습니다.")
        try:
            db.execute("UPDATE users SET email=%s WHERE id=%s", (email, user["id"]))
        except psycopg.errors.UniqueViolation as error:
            raise HTTPException(status_code=409, detail="이미 등록된 이메일입니다.") from error
        db.execute(
            "INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)",
            (user["id"], "update_email", "user", user["id"]),
        )
        updated = db.execute(
            "SELECT id,email,display_name,created_at FROM users WHERE id=%s", (user["id"],)
        ).fetchone()
    return {"user": dict(updated)}


@app.put("/api/auth/password")
def update_password(
    request: PasswordChangeRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    with transaction() as db:
        account = db.execute(
            "SELECT password_salt,password_hash FROM users WHERE id=%s", (user["id"],)
        ).fetchone()
        _, supplied = hash_password(request.current_password, bytes(account["password_salt"]))
        if not hmac.compare_digest(supplied, bytes(account["password_hash"])):
            raise HTTPException(status_code=401, detail="현재 비밀번호가 올바르지 않습니다.")
        salt, digest = hash_password(request.new_password)
        db.execute(
            "UPDATE users SET password_salt=%s,password_hash=%s WHERE id=%s",
            (salt, digest, user["id"]),
        )
        db.execute("DELETE FROM sessions WHERE user_id=%s AND token_hash<>%s", (user["id"], user["token_hash"]))
        db.execute(
            "INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)",
            (user["id"], "update_password", "user", user["id"]),
        )
    return {"password_updated": True}


@app.get("/api/points")
def get_points(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, int]:
    with db_connection() as db:
        row = db.execute("SELECT balance FROM points_accounts WHERE user_id=%s", (user["id"],)).fetchone()
    return {"balance": int(row["balance"]) if row else 0}


@app.get("/api/points/ledger")
def get_points_ledger(limit: int = 100, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    safe_limit = max(1, min(limit, 300))
    with db_connection() as db:
        rows = db.execute(
            "SELECT id,delta,balance_after,reason,reference,created_at FROM points_ledger WHERE user_id=%s ORDER BY id DESC LIMIT %s",
            (user["id"], safe_limit)
        ).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.get("/api/pet/profile")
def get_pet_profile(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        row = db.execute("SELECT * FROM pets WHERE user_id=%s", (user["id"],)).fetchone()
    return {"profile": dict(row) if row else None}


@app.put("/api/pet/profile")
def save_pet_profile(request: PetProfileRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if request.birth_date:
        try:
            date.fromisoformat(request.birth_date)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="생년월일은 YYYY-MM-DD 형식이어야 합니다.") from error
    data = request.model_dump()
    if data["sex"] not in {"", "female", "male", "unknown"}:
        raise HTTPException(status_code=422, detail="성별 값이 올바르지 않습니다.")
    if data["neutered"] not in {"yes", "no", "unknown"}:
        raise HTTPException(status_code=422, detail="중성화 값이 올바르지 않습니다.")
    try:
        validate_choice(data["species"], SPECIES, "동물 종류")
        validate_choice(data["registration_type"], REGISTRATION_TYPES, "동물등록 방식")
        validate_choice(data["living_environment"], LIVING_ENVIRONMENTS, "생활환경")
    except HealthValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    with transaction() as db:
        db.execute("""UPDATE pets SET name=%s,breed=%s,birth_date=%s,sex=%s,weight_kg=%s,neutered=%s,guardian_name=%s,guardian_phone=%s,microchip_id=%s,allergies=%s,medical_notes=%s,
                species=%s,birth_date_estimated=%s,coat_features=%s,registration_type=%s,blood_type=%s,living_environment=%s,other_pets=%s,updated_at=%s WHERE user_id=%s""",
                   (data["name"], data["breed"], data["birth_date"], data["sex"], data["weight_kg"], data["neutered"], data["guardian_name"], data["guardian_phone"], data["microchip_id"], data["allergies"], data["medical_notes"],
                    data["species"], int(data["birth_date_estimated"]), data["coat_features"], data["registration_type"], data["blood_type"], data["living_environment"], data["other_pets"], utc_iso(), user["id"]))
        row = db.execute("SELECT * FROM pets WHERE user_id=%s", (user["id"],)).fetchone()
    return {"profile": dict(row)}


@app.get("/api/pet/food")
def get_food(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        row = db.execute("SELECT f.* FROM food_profiles f JOIN pets p ON p.id=f.pet_id WHERE p.user_id=%s", (user["id"],)).fetchone()
    return {"food": dict(row) if row else None}


@app.put("/api/pet/food")
def save_food(request: FoodProfileRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        validate_iso_date(request.diet_changed_date, "사료 변경일")
    except HealthValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    with transaction() as db:
        pet = db.execute("SELECT id FROM pets WHERE user_id=%s", (user["id"],)).fetchone()
        db.execute("""INSERT INTO food_profiles(pet_id,food_name,meals_per_day,feeding_schedule,food_notes,amount_per_meal,treats,supplements,diet_changed_date,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(pet_id) DO UPDATE SET food_name=excluded.food_name,meals_per_day=excluded.meals_per_day,feeding_schedule=excluded.feeding_schedule,food_notes=excluded.food_notes,
            amount_per_meal=excluded.amount_per_meal,treats=excluded.treats,supplements=excluded.supplements,diet_changed_date=excluded.diet_changed_date,updated_at=excluded.updated_at""",
            (pet["id"], request.food_name, request.meals_per_day, request.feeding_schedule, request.food_notes,
             request.amount_per_meal, request.treats, request.supplements, request.diet_changed_date, utc_iso()))
        row = db.execute("SELECT * FROM food_profiles WHERE pet_id=%s", (pet["id"],)).fetchone()
    return {"food": dict(row)}


def _activity_cutoff(days: int = 30) -> str:
    return (utc_now() - timedelta(days=days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _require_health_image(db: Connection, user_id: int, image_id: int | None) -> None:
    if image_id is None:
        return
    image = db.execute("SELECT id FROM images WHERE id=%s AND user_id=%s AND purpose='health'", (image_id, user_id)).fetchone()
    if image is None:
        raise HTTPException(status_code=404, detail="업로드한 건강 기록 사진을 찾을 수 없습니다.")


def _insert_health_record(db: Connection, user_id: int, request: HealthRecordRequest, *, source: str = "guardian",
                          clinic: str | None = None, author_name: str = "", author_license: str = "") -> dict[str, Any]:
    try:
        validate_iso_date(request.record_date, "날짜")
        details = validate_details(request.record_type, request.details)
    except HealthValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    _require_health_image(db, user_id, request.image_id)
    pet = db.execute("SELECT id FROM pets WHERE user_id=%s", (user_id,)).fetchone()
    row = db.execute("""INSERT INTO health_records(user_id,pet_id,record_type,record_date,clinic,title,notes,details_json,source,author_name,author_license,image_id)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (user_id, pet["id"], request.record_type, request.record_date, clinic if clinic is not None else request.clinic,
         request.title, request.notes, json.dumps(details, ensure_ascii=False), source, author_name, author_license, request.image_id)).fetchone()
    if request.record_type == "weight":
        # 가장 최근 체중 측정 기록을 기본 정보의 현재 체중으로 반영한다.
        newer = db.execute("""SELECT 1 FROM health_records WHERE user_id=%s AND record_type='weight' AND id<>%s
            AND record_date>%s""", (user_id, row["id"], request.record_date)).fetchone()
        if newer is None:
            db.execute("UPDATE pets SET weight_kg=%s,updated_at=%s WHERE id=%s", (details["weight_kg"], utc_iso(), pet["id"]))
    return record_row_to_dict(row)


@app.get("/api/health/summary")
def get_health_summary(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        summary = build_summary(db, int(user["id"]), _activity_cutoff())
    return {"summary": summary}


@app.get("/api/health/records")
def list_health_records(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        rows = db.execute("SELECT * FROM health_records WHERE user_id=%s ORDER BY record_date DESC,id DESC", (user["id"],)).fetchall()
    return {"items": [record_row_to_dict(row) for row in rows]}


@app.post("/api/health/records")
def create_health_record(request: HealthRecordRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with transaction() as db:
        record = _insert_health_record(db, int(user["id"]), request)
    return {"record": record}


@app.delete("/api/health/records/{record_id}")
def delete_health_record(record_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, bool]:
    with transaction() as db:
        cursor = db.execute("DELETE FROM health_records WHERE id=%s AND user_id=%s", (record_id, user["id"]))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="건강 기록을 찾을 수 없습니다.")
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "delete_health_record", "health_record", record_id))
    return {"deleted": True}


@app.get("/api/health/questionnaires")
def list_questionnaires(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        rows = db.execute("SELECT * FROM pre_visit_questionnaires WHERE user_id=%s ORDER BY visit_date DESC,id DESC", (user["id"],)).fetchall()
    return {"items": [questionnaire_row_to_dict(row) for row in rows]}


@app.post("/api/health/questionnaires")
def create_questionnaire(request: QuestionnaireRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        validate_iso_date(request.visit_date, "방문일")
        validate_iso_date(request.onset_date, "증상 시작일")
        validate_choice(request.progression, PROGRESSIONS, "경과")
        systems = validate_systems(request.systems)
    except HealthValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    with transaction() as db:
        _require_health_image(db, int(user["id"]), request.image_id)
        pet = db.execute("SELECT id FROM pets WHERE user_id=%s", (user["id"],)).fetchone()
        row = db.execute("""INSERT INTO pre_visit_questionnaires(user_id,pet_id,visit_date,clinic,chief_complaint,onset_date,frequency,progression,home_care,recent_changes,concerns,systems_json,image_id)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (user["id"], pet["id"], request.visit_date, request.clinic, request.chief_complaint, request.onset_date, request.frequency,
             request.progression, request.home_care, request.recent_changes, request.concerns, json.dumps(systems, ensure_ascii=False), request.image_id)).fetchone()
    return {"questionnaire": questionnaire_row_to_dict(row)}


@app.delete("/api/health/questionnaires/{questionnaire_id}")
def delete_questionnaire(questionnaire_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, bool]:
    with transaction() as db:
        cursor = db.execute("DELETE FROM pre_visit_questionnaires WHERE id=%s AND user_id=%s", (questionnaire_id, user["id"]))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="문진표를 찾을 수 없습니다.")
    return {"deleted": True}


@app.get("/api/health/export/fhir")
def export_health_fhir(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with transaction() as db:
        summary = build_summary(db, int(user["id"]), _activity_cutoff())
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "export_fhir", "pet", summary["pet"].get("id")))
    return to_fhir_bundle(summary, utc_iso())


# ---------------------------------------------------------------------------
# 병원 공유: 보호자가 병원별로 기한부 링크를 발급하고, 병원은 로그인 없이 링크로 열람(·입력)한다.
# 토큰 원문은 발급 응답에서 한 번만 돌려주고 DB에는 SHA-256 해시만 저장한다.
# ---------------------------------------------------------------------------

def _share_status(row: dict[str, Any]) -> str:
    if row["revoked_at"]:
        return "revoked"
    return "active" if row["expires_at"] > utc_iso() else "expired"


@app.post("/api/health/shares")
def create_health_share(request: HealthShareRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if request.scope not in SHARE_SCOPES:
        raise HTTPException(status_code=422, detail="공유 권한 값이 올바르지 않습니다.")
    with db_connection() as db:
        plus = rewards.is_plus(db, int(user["id"]))
    if request.hours > rewards.FREE_SHARE_HOURS and not plus:
        raise HTTPException(status_code=403, detail=f"공유 링크는 {rewards.FREE_SHARE_HOURS}시간까지 만들 수 있어요. 멍뭉 플러스는 30일까지 가능해요.")
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires_at = (utc_now() + timedelta(hours=request.hours)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with transaction() as db:
        row = db.execute("""INSERT INTO health_shares(user_id,token_hash,clinic_name,scope,expires_at) VALUES(%s,%s,%s,%s,%s)
            RETURNING id,clinic_name,scope,expires_at,revoked_at,created_at""",
                         (user["id"], token_hash, request.clinic_name, request.scope, expires_at)).fetchone()
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "share_create", "health_share", row["id"]))
    return {"share": {**dict(row), "status": "active", "access_count": 0, "last_accessed_at": None}, "token": token}


@app.get("/api/health/shares")
def list_health_shares(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        rows = db.execute("""SELECT s.id,s.clinic_name,s.scope,s.expires_at,s.revoked_at,s.created_at,
            (SELECT COUNT(*) FROM audit_logs a WHERE a.entity_type='health_share' AND a.entity_id=s.id AND a.action IN ('share_view','share_write','share_export')) AS access_count,
            (SELECT MAX(a.created_at) FROM audit_logs a WHERE a.entity_type='health_share' AND a.entity_id=s.id AND a.action IN ('share_view','share_write','share_export')) AS last_accessed_at
            FROM health_shares s WHERE s.user_id=%s ORDER BY s.id DESC LIMIT 50""", (user["id"],)).fetchall()
    return {"items": [{**dict(row), "status": _share_status(row)} for row in rows]}


@app.delete("/api/health/shares/{share_id}")
def revoke_health_share(share_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, bool]:
    with transaction() as db:
        cursor = db.execute("UPDATE health_shares SET revoked_at=%s WHERE id=%s AND user_id=%s AND revoked_at IS NULL", (utc_iso(), share_id, user["id"]))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="공유 링크를 찾을 수 없거나 이미 취소되었습니다.")
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user["id"], "share_revoke", "health_share", share_id))
    return {"revoked": True}


def get_health_share(x_health_share_token: str | None = Header(default=None)) -> dict[str, Any]:
    # 만료·취소된 링크도 존재 여부를 드러내지 않도록 모두 404로 응답한다.
    not_found = HTTPException(status_code=404, detail="공유 링크가 없거나 만료·취소되었습니다. 보호자에게 새 링크를 요청하세요.")
    if not x_health_share_token or not 20 <= len(x_health_share_token) <= 128:
        raise not_found
    token_hash = hashlib.sha256(x_health_share_token.encode("utf-8")).hexdigest()
    with db_connection() as db:
        share = db.execute("SELECT * FROM health_shares WHERE token_hash=%s AND revoked_at IS NULL AND expires_at>%s", (token_hash, utc_iso())).fetchone()
    if share is None:
        raise not_found
    return dict(share)


def _log_share_access(db: Connection, share: dict[str, Any], action: str) -> None:
    db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (share["user_id"], action, "health_share", share["id"]))


def _public_share(share: dict[str, Any]) -> dict[str, Any]:
    return {key: share[key] for key in ("clinic_name", "scope", "expires_at")}


@app.get("/api/shared/health")
def view_shared_health(share: dict[str, Any] = Depends(get_health_share)) -> dict[str, Any]:
    with transaction() as db:
        summary = build_summary(db, int(share["user_id"]), _activity_cutoff())
        _log_share_access(db, share, "share_view")
    return {"share": _public_share(share), "summary": summary}


@app.get("/api/shared/health/fhir")
def export_shared_health_fhir(share: dict[str, Any] = Depends(get_health_share)) -> dict[str, Any]:
    with transaction() as db:
        summary = build_summary(db, int(share["user_id"]), _activity_cutoff())
        _log_share_access(db, share, "share_export")
    return to_fhir_bundle(summary, utc_iso())


@app.post("/api/shared/health/records")
def create_shared_health_record(request: ClinicRecordRequest, share: dict[str, Any] = Depends(get_health_share)) -> dict[str, Any]:
    if share["scope"] != "read_write":
        raise HTTPException(status_code=403, detail="이 공유 링크는 열람 전용입니다.")
    if request.image_id is not None:
        raise HTTPException(status_code=422, detail="병원 입력 기록에는 사진을 첨부할 수 없습니다.")
    with transaction() as db:
        record = _insert_health_record(db, int(share["user_id"]), request, source="clinic", clinic=share["clinic_name"],
                                       author_name=request.author_name, author_license=request.author_license)
        _log_share_access(db, share, "share_write")
    return {"record": record}


@app.get("/api/shared/health/images/{image_id}")
def get_shared_health_image(image_id: int, share: dict[str, Any] = Depends(get_health_share)) -> Any:
    with db_connection() as db:
        row = db.execute("""SELECT i.mime_type,i.storage_path FROM images i
            WHERE i.id=%s AND i.user_id=%s AND i.purpose='health' AND (
                EXISTS(SELECT 1 FROM health_records r WHERE r.image_id=i.id AND r.user_id=i.user_id)
                OR EXISTS(SELECT 1 FROM pre_visit_questionnaires q WHERE q.image_id=i.id AND q.user_id=i.user_id))""",
                         (image_id, share["user_id"])).fetchone()
    return _image_response(row)


@app.post("/api/uploads")
async def upload_image(purpose: str, photo: UploadFile = File(...), user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if purpose not in {"community", "health"}:
        raise HTTPException(status_code=422, detail="지원하지 않는 이미지 용도입니다.")
    max_upload_bytes = MAX_COMMUNITY_UPLOAD_BYTES if purpose == "community" else MAX_UPLOAD_BYTES
    data = await photo.read(max_upload_bytes + 1)
    if len(data) > max_upload_bytes:
        limit_mb = max_upload_bytes // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"사진은 {limit_mb}MB 이하로 올려 주세요.")
    _, mime = _decode_image(data, max_upload_bytes)
    with transaction() as db:
        image_id = _store_image(db, int(user["id"]), purpose, photo.filename or "upload", mime, data)
    return {"image_id": image_id, "purpose": purpose}


@app.get("/api/images/{image_id}")
def get_image(image_id: int, user: dict[str, Any] = Depends(get_current_user)) -> Any:
    with db_connection() as db:
        row = db.execute("""SELECT i.mime_type,i.storage_path FROM images i
            WHERE i.id=%s AND (i.user_id=%s OR EXISTS(SELECT 1 FROM community_posts p WHERE p.image_id=i.id)
                OR EXISTS(SELECT 1 FROM post_images pi WHERE pi.image_id=i.id))""",
                         (image_id, user["id"])).fetchone()
    return _image_response(row)


@app.get("/api/community/posts")
def list_posts(limit: int = 50, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    safe_limit = max(1, min(limit, 100))
    with db_connection() as db:
        rows = db.execute("""SELECT p.id,p.user_id,p.pet_id,p.category,p.title,p.body,p.location_name,p.latitude,p.longitude,p.image_id,p.created_at,p.updated_at,
            u.display_name,(p.user_id=%s) AS is_mine,
            COALESCE((SELECT array_agg(pi.image_id ORDER BY pi.position) FROM post_images pi WHERE pi.post_id=p.id),
                     CASE WHEN p.image_id IS NULL THEN ARRAY[]::integer[] ELSE ARRAY[p.image_id] END) AS image_ids,
            (SELECT COUNT(*) FROM post_likes l WHERE l.post_id=p.id) AS like_count,
            EXISTS(SELECT 1 FROM post_likes l WHERE l.post_id=p.id AND l.user_id=%s) AS liked
            FROM community_posts p JOIN users u ON u.id=p.user_id ORDER BY p.id DESC LIMIT %s""", (user["id"], user["id"], safe_limit)).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.get("/api/community/walk-map")
def list_public_walk_map_posts(limit: int = 100) -> dict[str, Any]:
    """Return only locations explicitly shared by logged-in community members."""
    safe_limit = max(1, min(limit, 200))
    with db_connection() as db:
        rows = db.execute("""SELECT p.id,p.category,p.title,p.body,p.location_name,p.latitude,p.longitude,p.image_id,p.created_at,u.display_name,
            (SELECT COUNT(*) FROM community_place_recommendations r WHERE r.post_id=p.id) AS recommendation_count
            FROM community_posts p JOIN users u ON u.id=p.user_id
            WHERE p.location_name<>'' AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
            ORDER BY p.id DESC LIMIT %s""", (safe_limit,)).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.get("/api/community/walk-map/images/{image_id}")
def get_public_walk_map_image(image_id: int) -> Any:
    """Serve an image only when it is attached to an explicitly public map post."""

    with db_connection() as db:
        row = db.execute("""SELECT i.mime_type,i.storage_path FROM images i
            JOIN community_posts p ON p.image_id=i.id
            WHERE i.id=%s AND i.purpose='community' AND p.location_name<>''
                AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL""", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="공개 지도 게시물의 사진을 찾을 수 없습니다.")
    return _image_response(row, "public, max-age=300")


@app.get("/api/community/posts/{post_id}/recommendation")
def get_place_recommendation(post_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        post = db.execute("SELECT id FROM community_posts WHERE id=%s AND location_name<>''", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(status_code=404, detail="추천 장소를 찾을 수 없습니다.")
        recommended = db.execute("SELECT 1 FROM community_place_recommendations WHERE post_id=%s AND user_id=%s", (post_id, user["id"])).fetchone()
        count = db.execute("SELECT COUNT(*) AS count FROM community_place_recommendations WHERE post_id=%s", (post_id,)).fetchone()["count"]
    return {"recommended": recommended is not None, "count": int(count)}


@app.post("/api/community/posts/{post_id}/recommendation")
def recommend_place(post_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with transaction() as db:
        post = db.execute("SELECT id FROM community_posts WHERE id=%s AND location_name<>''", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(status_code=404, detail="추천 장소를 찾을 수 없습니다.")
        db.execute("INSERT INTO community_place_recommendations(post_id,user_id) VALUES(%s,%s) ON CONFLICT DO NOTHING", (post_id, user["id"]))
        count = db.execute("SELECT COUNT(*) AS count FROM community_place_recommendations WHERE post_id=%s", (post_id,)).fetchone()["count"]
    return {"recommended": True, "count": int(count)}


@app.post("/api/community/posts")
def create_post(request: CommunityPostRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if (request.latitude is None) != (request.longitude is None):
        raise HTTPException(status_code=422, detail="지도 위치는 위도와 경도를 함께 선택해야 합니다.")
    image_ids = list(dict.fromkeys(request.image_ids or ([request.image_id] if request.image_id else [])))  # keep order, drop repeats
    if len(image_ids) > MAX_POST_PHOTOS:
        raise HTTPException(status_code=422, detail=f"사진은 한 게시글에 {MAX_POST_PHOTOS}장까지 올릴 수 있어요.")
    if image_ids:
        with db_connection() as db:
            owned = db.execute("SELECT COUNT(*) AS n FROM images WHERE id = ANY(%s) AND user_id=%s AND purpose='community'",
                               (image_ids, user["id"])).fetchone()["n"]
        if owned != len(image_ids):
            raise HTTPException(status_code=404, detail="업로드한 커뮤니티 사진을 찾을 수 없습니다.")
    with transaction() as db:
        pet = db.execute("SELECT id FROM pets WHERE user_id=%s", (user["id"],)).fetchone()
        row = db.execute("INSERT INTO community_posts(user_id,pet_id,category,title,body,location_name,latitude,longitude,image_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                         (user["id"], pet["id"], request.category, request.title, request.body, request.location_name, request.latitude, request.longitude,
                          image_ids[0] if image_ids else None)).fetchone()
        for position, image_id in enumerate(image_ids):
            db.execute("INSERT INTO post_images(post_id,image_id,position) VALUES(%s,%s,%s)", (row["id"], image_id, position))
    return {"post": {**dict(row), "image_ids": image_ids}}


@app.post("/api/community/posts/{post_id}/like")
def toggle_post_like(post_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with transaction() as db:
        post = db.execute("SELECT id FROM community_posts WHERE id=%s", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")
        existing = db.execute("SELECT 1 FROM post_likes WHERE post_id=%s AND user_id=%s", (post_id, user["id"])).fetchone()
        if existing:
            db.execute("DELETE FROM post_likes WHERE post_id=%s AND user_id=%s", (post_id, user["id"]))
            liked = False
        else:
            # 같은 버튼을 빠르게 두 번 눌러 동시에 들어와도 오류 대신 한 번만 남긴다
            db.execute("INSERT INTO post_likes(post_id,user_id) VALUES(%s,%s) ON CONFLICT DO NOTHING", (post_id, user["id"]))
            liked = True
        count = db.execute("SELECT COUNT(*) AS count FROM post_likes WHERE post_id=%s", (post_id,)).fetchone()["count"]
    return {"liked": liked, "count": int(count)}


@app.get("/api/community/posts/{post_id}/comments")
def list_post_comments(post_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        rows = db.execute("SELECT c.id,c.post_id,c.body,c.created_at,u.display_name FROM post_comments c JOIN users u ON u.id=c.user_id WHERE c.post_id=%s ORDER BY c.id LIMIT 300", (post_id,)).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.post("/api/community/posts/{post_id}/comments")
def create_post_comment(post_id: int, request: CommentRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with transaction() as db:
        post = db.execute("SELECT id FROM community_posts WHERE id=%s", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")
        comment_id = db.execute("INSERT INTO post_comments(post_id,user_id,body) VALUES(%s,%s,%s) RETURNING id",
                                (post_id, user["id"], request.body)).fetchone()["id"]
        row = db.execute("SELECT c.id,c.post_id,c.body,c.created_at,u.display_name FROM post_comments c JOIN users u ON u.id=c.user_id WHERE c.id=%s", (comment_id,)).fetchone()
    return {"comment": dict(row)}


@app.put("/api/community/posts/{post_id}")
def update_post(post_id: int, request: CommunityPostUpdateRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """The author changes the title and text of their own post (photos and place stay as they are)."""
    with transaction() as db:
        row = db.execute("UPDATE community_posts SET title=%s, body=%s, updated_at=%s WHERE id=%s AND user_id=%s RETURNING id,title,body,created_at,updated_at",
                         (request.title, request.body, utc_iso(), post_id, user["id"])).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="게시글을 찾을 수 없거나 수정 권한이 없습니다.")
    return {"post": dict(row)}


@app.delete("/api/community/posts/{post_id}")
def delete_post(post_id: int, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, bool]:
    with transaction() as db:
        cursor = db.execute("DELETE FROM community_posts WHERE id=%s AND user_id=%s", (post_id, user["id"]))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="게시글을 찾을 수 없거나 삭제 권한이 없습니다.")
    return {"deleted": True}


@app.post("/api/verify/{activity}")
async def verify_photo(activity: str, photo: UploadFile = File(...), user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if activity not in ACTIVITY_LABELS:
        raise HTTPException(status_code=404, detail="지원하지 않는 인증 종류입니다.")
    data = await photo.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="사진은 12MB 이하로 올려 주세요.")
    image, mime = _decode_image(data)
    if not verification.verifier.ready:
        demo_mode = os.getenv("HELLOPUPPY_DEMO_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
        with transaction() as db:
            image_id = _store_image(db, int(user["id"]), f"verification_{activity}", photo.filename or "photo", mime, data)
            if demo_mode:
                db.execute("""INSERT INTO activity_logs(user_id,pet_id,activity,status,predicted,confidence,margin,image_id)
                    SELECT %s,id,%s,'demo',%s,1.0,1.0,%s FROM pets WHERE user_id=%s""",
                    (user["id"], activity, activity, image_id, user["id"]))
                balance_row = db.execute("SELECT balance FROM points_accounts WHERE user_id=%s", (user["id"],)).fetchone()
                balance = int(balance_row["balance"]) if balance_row else 0
            else:
                db.execute("""INSERT INTO activity_logs(user_id,pet_id,activity,status,predicted,image_id)
                    SELECT %s,id,%s,'unavailable','',%s FROM pets WHERE user_id=%s""",
                    (user["id"], activity, image_id, user["id"]))
        if demo_mode:
            return {
                "verified": False, "demo": True, "activity": activity,
                "activity_label": ACTIVITY_LABELS[activity], "predicted": activity,
                "confidence": 1.0, "margin": 1.0, "dog_detected": None,
                "dog_confidence": None, "scores": {activity: 1.0},
                "points_awarded": 0, "balance": balance,
                "message": "시연 모드: 더미 판정이 완료되었습니다. 실제 AI 인증 및 포인트 적립은 아닙니다."
            }
        raise HTTPException(status_code=503, detail=verification.verifier.status()["message"] or "사진 판별 모델을 사용할 수 없습니다.")

    user_id = int(user["id"])
    label = ACTIVITY_LABELS[activity]
    photo_hash = verification.difference_hash(image)
    taken_at = verification.photo_taken_at(Image.open(io.BytesIO(data)))
    fraud_checks: list[dict[str, Any]] = []

    # 1) 이미 포인트를 받은 사진(재압축·크기 변경 포함)을 다시 올렸는지
    with db_connection() as db:
        used_hashes = [row["perceptual_hash"] for row in db.execute("""SELECT i.perceptual_hash FROM activity_logs a JOIN images i ON i.id=a.image_id
            WHERE a.user_id=%s AND a.status='verified' AND i.perceptual_hash<>''""", (user_id,)).fetchall()]
    duplicate = any(verification.hamming_distance(photo_hash, used) <= DUPLICATE_HASH_DISTANCE for used in used_hashes)
    fraud_checks.append({"key": "duplicate", "label": "새로운 사진", "passed": not duplicate,
                         "detail": "이미 인증에 사용한 사진이에요." if duplicate else "처음 제출한 사진이에요."})
    # 2) 촬영 시각. 브라우저가 EXIF를 지우는 경우가 많아 정보가 없으면 통과시키고 기록만 남긴다.
    stale = taken_at is not None and datetime.now() - taken_at > timedelta(hours=MAX_PHOTO_AGE_HOURS)
    fraud_checks.append({"key": "taken_at", "label": f"최근 {MAX_PHOTO_AGE_HOURS}시간 내 촬영", "passed": None if taken_at is None else not stale,
                         "detail": "촬영 시각 정보가 없어요." if taken_at is None else f"촬영 {taken_at:%Y-%m-%d %H:%M}"})

    if duplicate or stale:
        decision, analysis = None, None
        verified = False
        checks = fraud_checks
        message = "이미 인증에 사용한 사진이에요. 새로 촬영해 주세요." if duplicate else f"{MAX_PHOTO_AGE_HOURS}시간 이내에 촬영한 사진만 인증할 수 있어요."
    else:
        decision, analysis = await run_in_threadpool(verification.verifier.verify, activity, image)
        verified = decision.verified
        checks = decision.checks + fraud_checks
        message = decision.message

    # 3) 포인트: 하루 횟수, 이번 달 한도, 멍뭉 플러스 1.5배 (rewards.py, 한국 시간 기준)
    details = {
        "checks": checks,
        "scores": analysis.activity_scores if analysis else None,
        "outdoor": analysis.outdoor if analysis else None,
        "leash": analysis.leash if analysis else None,
        "subject": analysis.subject if analysis else None,
        "detections": [d.to_dict() for d in analysis.detections] if analysis and analysis.detections is not None else None,
        "sources": analysis.sources if analysis else [],
        "photo_taken_at": taken_at.isoformat() if taken_at else None,
    }
    points_awarded = bonus_awarded = 0
    limit_note = ""
    with transaction() as db:
        account = _lock_points(db, user_id)  # 같은 사용자의 동시 요청이 하루 횟수를 함께 넘기지 않도록
        image_id = _store_image(db, user_id, f"verification_{activity}", photo.filename or "photo", mime, data, photo_hash)
        activity_id = db.execute("""INSERT INTO activity_logs(user_id,pet_id,activity,status,predicted,confidence,margin,image_id,details_json)
            SELECT %s,id,%s,%s,%s,%s,%s,%s,%s FROM pets WHERE user_id=%s RETURNING id""",
            (user_id, activity, "verified" if verified else "rejected", decision.predicted if decision else "",
             decision.confidence if decision else None, decision.margin if decision else None, image_id,
             json.dumps(details, ensure_ascii=False), user_id)).fetchone()["id"]
        balance = int(account["balance"]) if account else 0
        if verified:
            points_awarded, limit_note = rewards.reward(db, user_id, activity)
            if points_awarded:
                balance = _award_points(db, user_id, points_awarded, rewards.REASONS[activity], f"activity:{activity_id}")
            if activity == "walk" and rewards.walk_streak_ready(db, user_id):
                bonus_awarded, _ = rewards.reward(db, user_id, rewards.STREAK)
                if bonus_awarded:
                    balance = _award_points(db, user_id, bonus_awarded, rewards.REASONS[rewards.STREAK], f"streak:{activity_id}")
    if verified and not points_awarded:
        message += f" {limit_note}"
    if bonus_awarded:
        message += f" {rewards.STREAK_DAYS}일 연속 산책 보너스 {bonus_awarded}P도 받았어요!"

    return {
        "verified": verified, "activity": activity, "activity_label": label,
        "predicted": decision.predicted if decision else None,
        "confidence": round(decision.confidence, 4) if decision else None,
        "margin": round(decision.margin, 4) if decision else None,
        "dog_detected": None if not decision or decision.dog_confidence is None else any(c["key"] == "dog" and c["passed"] for c in decision.checks),
        "dog_confidence": round(decision.dog_confidence, 4) if decision and decision.dog_confidence is not None else None,
        "scores": {key: round(value, 4) for key, value in analysis.activity_scores.items()} if analysis else {},
        "checks": checks, "points_awarded": points_awarded, "bonus_awarded": bonus_awarded, "balance": balance, "message": message,
    }


def _receipt_checks(fields: receipt.ReceiptFields, line_count: int, duplicate_receipt: bool, duplicate_photo: bool) -> list[dict[str, Any]]:
    today = datetime.now().date()
    purchased = date.fromisoformat(fields.purchased_date) if fields.purchased_date else None
    age_days = (today - purchased).days if purchased else None
    recent = age_days is not None and -1 <= age_days <= RECEIPT_MAX_AGE_DAYS
    return [
        {"key": "text", "label": "영수증 글자 인식", "passed": line_count >= 3, "detail": f"{line_count}줄을 읽었어요." if line_count else "글자를 읽지 못했어요. 영수증 전체가 밝게 보이게 찍어 주세요."},
        {"key": "pet", "label": "반려동물 관련 구매", "passed": bool(fields.pet_keywords),
         "detail": f"확인한 단어: {', '.join(fields.pet_keywords[:6])}" if fields.pet_keywords else "펫샵·사료·간식 등 반려동물 관련 내용을 찾지 못했어요."},
        {"key": "total", "label": "결제 금액", "passed": fields.total_amount is not None,
         "detail": f"{fields.total_amount:,}원" if fields.total_amount else "합계·결제 금액을 찾지 못했어요."},
        {"key": "date", "label": f"최근 {RECEIPT_MAX_AGE_DAYS}일 이내 구매", "passed": recent,
         "detail": "거래 날짜를 찾지 못했어요." if purchased is None else f"거래일 {purchased.isoformat()}" + ("" if recent else " · 기간이 지났거나 날짜가 올바르지 않아요.")},
        {"key": "duplicate", "label": "처음 제출한 영수증", "passed": not (duplicate_receipt or duplicate_photo),
         "detail": "이미 리워드를 받은 영수증이에요." if duplicate_receipt else ("이미 제출한 사진이에요." if duplicate_photo else "처음 제출한 영수증이에요.")},
    ]


@app.post("/api/receipts")
async def scan_receipt(photo: UploadFile = File(...), dataset_consent: bool = Form(False),
                       user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """OCR a pet-shop receipt, extract its fields and items, log the purchase and award points once per receipt.

    dataset_consent (optional, off by default): the user agrees that this receipt photo and its OCR result may be used to
    improve our receipt OCR. Without it the photo is only kept for the reward checks.
    """
    data = await photo.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="사진은 12MB 이하로 올려 주세요.")
    image, mime = _decode_image(data)
    if not await run_in_threadpool(lambda: receipt.reader.ready):
        raise HTTPException(status_code=503, detail=receipt.reader.error or "OCR 엔진을 사용할 수 없습니다.")
    user_id = int(user["id"])
    lines, meta = await run_in_threadpool(receipt.reader.read, image)
    fields = receipt.parse_receipt([line.text for line in lines])
    fingerprint = fields.fingerprint()
    photo_hash = verification.difference_hash(image)

    with db_connection() as db:
        duplicate_receipt = fingerprint is not None and db.execute(
            "SELECT 1 FROM receipts WHERE fingerprint=%s AND status='verified'", (fingerprint,)).fetchone() is not None
        used_hashes = [row["perceptual_hash"] for row in db.execute("""SELECT i.perceptual_hash FROM receipts r JOIN images i ON i.id=r.image_id
            WHERE r.user_id=%s AND r.status='verified' AND i.perceptual_hash<>''""", (user_id,)).fetchall()]
    duplicate_photo = any(verification.hamming_distance(photo_hash, used) <= DUPLICATE_HASH_DISTANCE for used in used_hashes)
    checks = _receipt_checks(fields, len(lines), duplicate_receipt, duplicate_photo)
    verified = all(check["passed"] for check in checks)

    points_awarded = 0
    limit_note = ""
    with transaction() as db:
        account = _lock_points(db, user_id)  # 같은 사용자의 동시 요청이 하루 횟수를 함께 넘기지 않도록
        image_id = _store_image(db, user_id, "receipt", photo.filename or "receipt", mime, data, photo_hash)
        # 구매 기록: 반려동물 구매이고 금액이 있으며 내 기록에 같은 영수증이 없으면 남긴다 (리워드 조건과 별개)
        logged_dup = purchases.is_logged_duplicate(db, user_id, fingerprint) or duplicate_photo
        in_log, log_reason = purchases.log_state(bool(fields.pet_keywords) or fields.pet_store, fields.pet_amount, logged_dup)
        receipt_id = db.execute("""INSERT INTO receipts(user_id,image_id,status,store_name,business_number,purchased_date,purchased_time,
            total_amount,approval_number,fingerprint,raw_text,details_json,pet_store,pet_amount,in_log,log_reason,
            dataset_consent,dataset_consent_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (user_id, image_id, "verified" if verified else "rejected", fields.store_name or "", fields.business_number or "",
             fields.purchased_date, fields.purchased_time, fields.total_amount, fields.approval_number or "", fingerprint,
             "\n".join(line.text for line in lines),
             json.dumps({"checks": checks, "fields": fields.to_dict(), "lines": [line.to_dict() for line in lines], **meta}, ensure_ascii=False),
             int(fields.pet_store), fields.pet_amount, in_log, log_reason, int(dataset_consent), utc_iso() if dataset_consent else None)
        ).fetchone()["id"]
        purchases.save_items(db, receipt_id, user_id, fields.items)
        balance = int(account["balance"]) if account else 0
        if verified:
            points_awarded, limit_note = rewards.reward(db, user_id, rewards.RECEIPT)
            if points_awarded:
                balance = _award_points(db, user_id, points_awarded, rewards.REASONS[rewards.RECEIPT], f"receipt:{receipt_id}")

    if verified and points_awarded:
        message = f"영수증 인증에 성공해 {points_awarded}P를 받았어요."
    elif verified:
        message = f"영수증은 확인했지만 포인트는 받지 못했어요. {limit_note}"
    else:
        message = "영수증을 확인하지 못했어요. 확인 필요: " + ", ".join(check["label"] for check in checks if not check["passed"])
    return {
        "id": receipt_id, "verified": verified, "points_awarded": points_awarded, "balance": balance, "message": message,
        "checks": checks, "fields": fields.to_dict(), "lines": [line.text for line in lines], "ocr": meta,
        "log": {"in_log": bool(in_log), "reason": log_reason, "pet_amount": fields.pet_amount}, "dataset_consent": dataset_consent,
    }


RECEIPT_COLUMNS = """id,status,store_name,purchased_date,purchased_time,total_amount,pet_store,pet_amount,in_log,log_reason,
    items_corrected,dataset_consent,image_id,created_at"""


def _receipt_with_items(db: Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = purchases.items_of(db, [row["id"] for row in rows])
    return [{**dict(row), "items": items.get(row["id"], [])} for row in rows]


@app.get("/api/receipts")
def list_receipts(limit: int = 20, logged_only: bool = False, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Recent receipts with their items. logged_only: only the purchases counted in the purchase log."""
    safe_limit = max(1, min(limit, 200))
    where = "user_id=%s AND in_log=1" if logged_only else "user_id=%s"
    with db_connection() as db:
        rows = db.execute(f"""SELECT {RECEIPT_COLUMNS} FROM receipts WHERE {where}
            ORDER BY COALESCE(purchased_date, substr(created_at,1,10)) DESC, id DESC LIMIT %s""", (user["id"], safe_limit)).fetchall()
        return {"items": _receipt_with_items(db, rows), "categories": purchases.CATEGORY_NAMES}


@app.get("/api/receipts/summary")
def receipt_summary(months: int = 6, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Pet-supply spending: total, monthly, by category and most bought products (logged receipts only)."""
    with db_connection() as db:
        return purchases.summary(db, int(user["id"]), max(1, min(months, 24)))


@app.get("/api/receipts/report")
def receipt_monthly_report(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """멍뭉 플러스: this month's pet-supply spending against last month, per category."""
    with db_connection() as db:
        if not rewards.is_plus(db, int(user["id"])):
            raise HTTPException(status_code=403, detail="월간 지출 리포트는 멍뭉 플러스 혜택이에요.")
        return purchases.monthly_report(db, int(user["id"]), rewards.now_kst().date())


class ReceiptItemRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    amount: int = Field(ge=0, le=10_000_000)
    quantity: int | None = Field(default=None, ge=1, le=999)
    unit_price: int | None = Field(default=None, ge=0, le=10_000_000)
    category: str = "기타 용품"


class ReceiptItemsRequest(BaseModel):
    items: list[ReceiptItemRequest] = Field(max_length=60)


class DatasetConsentRequest(BaseModel):
    consent: bool


def _own_receipt(db: Connection, receipt_id: int, user_id: int) -> dict[str, Any]:
    row = db.execute(f"SELECT {RECEIPT_COLUMNS},fingerprint FROM receipts WHERE id=%s AND user_id=%s", (receipt_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    return row


@app.put("/api/receipts/{receipt_id}/items")
def update_receipt_items(receipt_id: int, request: ReceiptItemsRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Fix the items OCR read. Marking every row '반려용품 아님' takes the receipt out of the purchase log, and marking a
    row as a pet product puts a receipt that OCR missed back in. Corrected items also become checked training labels."""
    items = [item.model_dump() for item in request.items]
    for item in items:
        if item["category"] not in purchases.CATEGORY_NAMES:
            raise HTTPException(status_code=422, detail=f"알 수 없는 분류입니다: {item['category']}")
    user_id = int(user["id"])
    with transaction() as db:
        row = _own_receipt(db, receipt_id, user_id)
        amount = receipt.pet_amount(items, row["total_amount"], bool(row["pet_store"])) if items else None
        has_pet = any(item["category"] != purchases.NOT_PET for item in items)
        duplicate = row["log_reason"] == "duplicate" or purchases.is_logged_duplicate(db, user_id, row["fingerprint"], receipt_id)
        in_log, reason = purchases.log_state(has_pet, amount, duplicate)
        purchases.save_items(db, receipt_id, user_id, items)
        db.execute("UPDATE receipts SET pet_amount=%s, in_log=%s, log_reason=%s, items_corrected=1 WHERE id=%s", (amount, in_log, reason, receipt_id))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user_id, "receipt_items_update", "receipt", receipt_id))
        updated = db.execute(f"SELECT {RECEIPT_COLUMNS} FROM receipts WHERE id=%s", (receipt_id,)).fetchall()
        return {"receipt": _receipt_with_items(db, updated)[0]}


@app.put("/api/receipts/{receipt_id}/dataset-consent")
def update_dataset_consent(receipt_id: int, request: DatasetConsentRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Give or withdraw consent to use this receipt photo for OCR training. Withdrawn photos are left out of every later export."""
    user_id = int(user["id"])
    with transaction() as db:
        _own_receipt(db, receipt_id, user_id)
        db.execute("UPDATE receipts SET dataset_consent=%s, dataset_consent_at=%s WHERE id=%s",
                   (int(request.consent), utc_iso() if request.consent else None, receipt_id))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)",
                   (user_id, "dataset_consent_on" if request.consent else "dataset_consent_off", "receipt", receipt_id))
    return {"id": receipt_id, "dataset_consent": request.consent}


@app.get("/api/missions/today")
def missions_today(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Today's reward missions for the home screen: how many rewards each mission already paid out today."""
    pages = {"walk": "auth.html", "feeding": "feeding.html", "receipt": "receipt.html"}
    with db_connection() as db:
        plus = rewards.is_plus(db, int(user["id"]))
        rows = db.execute("""SELECT reason, COUNT(*) AS count, SUM(delta) AS points FROM points_ledger
            WHERE user_id=%s AND delta>0 AND created_at>=%s GROUP BY reason""", (user["id"], rewards.day_start())).fetchall()
        month = rewards.subscription_state(db, int(user["id"]))["points"]
    earned = {row["reason"]: (int(row["count"]), int(row["points"])) for row in rows}
    missions = []
    for key, page in pages.items():
        count, _ = earned.get(rewards.REASONS[key], (0, 0))
        limit = rewards.DAILY_REWARD_LIMITS[key]
        missions.append({"key": key, "label": rewards.REASONS[key], "points": rewards.points_for(key, plus), "daily_limit": limit,
                         "page": page, "rewarded_today": count, "done": count >= limit})
    points_today = sum(earned.get(reason, (0, 0))[1] for reason in rewards.REASONS.values())
    return {"missions": missions, "points_today": points_today, "month": month, "plan": "plus" if plus else "free"}


@app.get("/api/subscription")
def get_subscription(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        return rewards.subscription_state(db, int(user["id"]))


@app.post("/api/subscription/trial")
def start_plus_trial(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Start the free 멍뭉 플러스 trial (once per account). Paid plans need a payment provider, which is not connected yet."""
    user_id = int(user["id"])
    with transaction() as db:
        _lock_points(db, user_id)  # one request at a time per user
        row = rewards.subscription_row(db, user_id)
        if row and row["trial_used_at"]:
            raise HTTPException(status_code=409, detail="무료 체험은 계정마다 한 번만 할 수 있어요.")
        now = utc_now()
        expires = (now + timedelta(days=rewards.TRIAL_DAYS)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        started = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        db.execute("""INSERT INTO subscriptions(user_id,plan,status,started_at,expires_at,trial_used_at) VALUES(%s,'plus','trial',%s,%s,%s)
            ON CONFLICT (user_id) DO UPDATE SET plan='plus', status='trial', started_at=EXCLUDED.started_at,
                expires_at=EXCLUDED.expires_at, trial_used_at=EXCLUDED.trial_used_at""", (user_id, started, expires, started))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user_id, "plus_trial_start", "subscription", user_id))
        return rewards.subscription_state(db, user_id)


@app.post("/api/subscription/cancel")
def cancel_plus(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    user_id = int(user["id"])
    with transaction() as db:
        if not rewards.is_plus(db, user_id):
            raise HTTPException(status_code=409, detail="이용 중인 멍뭉 플러스가 없어요.")
        db.execute("UPDATE subscriptions SET status='canceled', expires_at=%s WHERE user_id=%s", (utc_iso(), user_id))
        db.execute("INSERT INTO audit_logs(user_id,action,entity_type,entity_id) VALUES(%s,%s,%s,%s)", (user_id, "plus_cancel", "subscription", user_id))
        return rewards.subscription_state(db, user_id)


@app.get("/api/activity/logs")
def list_activity_logs(days: int = 30, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    safe_days = max(1, min(days, 365))
    cutoff = (utc_now() - timedelta(days=safe_days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db_connection() as db:
        rows = db.execute("SELECT id,activity,status,predicted,confidence,margin,created_at FROM activity_logs WHERE user_id=%s AND created_at>=%s ORDER BY id DESC",
                          (user["id"], cutoff)).fetchall()
    return {"items": [dict(row) for row in rows]}


SHOP_CATALOG = {
    "snack-001": ("조인트 덴탈 츄 샘플팩", 500, "assets/images/brand/icon-bone.png"),
    "food-001": ("프리미엄 연어 화식 100g", 1000, "assets/images/brand/emoji-drink.png"),
    "snack-002": ("수제 트릿 체험팩", 300, "assets/images/brand/emoji-best.png"),
    "food-002": ("소형견 맞춤 사료 샘플", 700, "assets/images/brand/emoji-start.png"),
    "health-001": ("반려견 영양 케어 샘플", 800, "assets/images/brand/icon-paw.png"),
    "goods-001": ("산책 배변봉투 세트", 400, "assets/images/brand/icon-bone.png"),
}


@app.post("/api/shop/redeem")
def redeem_product(request: ProductRedeemRequest, user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    product = SHOP_CATALOG.get(request.product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="상품을 찾을 수 없습니다.")
    product_name, cost, image_path = product
    reference = secrets.token_urlsafe(24)
    with transaction() as db:
        balance = _award_points(db, int(user["id"]), -cost, f"상품 교환: {product_name}", f"redeem:{reference}")
        redemption = db.execute("INSERT INTO shop_redemptions(user_id,product_id,product_name,image_path,cost) VALUES(%s,%s,%s,%s,%s) RETURNING *",
                                (user["id"], request.product_id, product_name, image_path[:500], cost)).fetchone()
    return {"redemption": dict(redemption), "balance": balance}


@app.get("/api/shop/redemptions")
def list_redemptions(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    with db_connection() as db:
        rows = db.execute("SELECT * FROM shop_redemptions WHERE user_id=%s ORDER BY id DESC LIMIT 200", (user["id"],)).fetchall()
    return {"items": [dict(row) for row in rows]}
