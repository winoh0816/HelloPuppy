from __future__ import annotations

import io

from fastapi.testclient import TestClient
from PIL import Image

from backend.app import MAX_POST_PHOTOS, app


def _jpeg(color: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (120, 90), color).save(buffer, "JPEG")
    return buffer.getvalue()


def _account(client: TestClient, email: str) -> dict[str, str]:
    token = client.post("/api/auth/register", json={"email": email, "password": "correct horse battery staple",
                                                    "display_name": email.split("@")[0]}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _upload(client: TestClient, headers: dict[str, str], color: tuple[int, int, int]) -> int:
    response = client.post("/api/uploads?purpose=community", headers=headers, files={"photo": ("p.jpg", _jpeg(color), "image/jpeg")})
    assert response.status_code == 200
    return response.json()["image_id"]


def test_post_with_several_photos_keeps_their_order_and_others_can_see_them(postgres):
    with TestClient(app) as client:
        author = _account(client, "author@example.test")
        reader = _account(client, "reader@example.test")
        ids = [_upload(client, author, color) for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
        ordered = [ids[2], ids[0], ids[1]]
        created = client.post("/api/community/posts", headers=author, json={"body": "사진 세 장", "image_ids": ordered})
        assert created.status_code == 200, created.text
        assert created.json()["post"]["image_id"] == ordered[0]  # first photo kept for the map and home preview

        post = client.get("/api/community/posts", headers=reader).json()["items"][0]
        assert post["image_ids"] == ordered and post["image_id"] == ordered[0]
        for image_id in ordered:  # another member can open every photo of the post
            assert client.get(f"/api/images/{image_id}", headers=reader).status_code == 200


def test_single_photo_posts_and_limits(postgres):
    with TestClient(app) as client:
        author = _account(client, "one@example.test")
        stranger = _account(client, "stranger@example.test")
        single = _upload(client, author, (10, 10, 10))
        client.post("/api/community/posts", headers=author, json={"body": "예전 방식", "image_id": single})
        assert client.get("/api/community/posts", headers=author).json()["items"][0]["image_ids"] == [single]

        foreign = _upload(client, stranger, (20, 20, 20))
        theirs = client.post("/api/community/posts", headers=author, json={"body": "남의 사진", "image_ids": [single, foreign]})
        assert theirs.status_code == 404

        too_many = client.post("/api/community/posts", headers=author, json={"body": "많이", "image_ids": list(range(1, MAX_POST_PHOTOS + 2))})
        assert too_many.status_code == 422

        no_photo = client.post("/api/community/posts", headers=author, json={"body": "글만"})
        assert no_photo.status_code == 200
        assert client.get("/api/community/posts", headers=author).json()["items"][0]["image_ids"] == []
