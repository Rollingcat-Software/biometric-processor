"""Bad input of one caller answers 4xx, never 500.

identity-core-api counts a 5xx answer as an outage of this service. An empty picture that
answered 500 therefore let a single caller stop the face login of everybody.
"""

import json

import pytest
from fastapi import FastAPI, File, UploadFile
from fastapi.testclient import TestClient

from app.api.middleware.error_handler import setup_exception_handlers
from app.api.schemas.verification import EmbeddingVerifyRequest
from app.infrastructure.storage.local_file_storage import LocalFileStorage


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    setup_exception_handlers(app)
    storage = LocalFileStorage(storage_path=str(tmp_path), max_file_size=1024)

    @app.post("/upload")
    async def upload(file: UploadFile = File(...)):
        await storage.save_temp(file)
        return {"saved": True}

    @app.post("/vector")
    async def vector(request: EmbeddingVerifyRequest):
        return {"accepted": len(request.embedding)}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("name", "content"),
    [("face.jpg", b""), ("face.exe", b"MZ"), ("face.jpg", b"\xff\xd8" * 1024)],
    ids=["empty", "wrong type", "too large"],
)
def test_unusable_upload_is_the_callers_fault(client, name, content):
    response = client.post("/upload", files={"file": (name, content, "image/jpeg")})

    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_UPLOAD"


def test_usable_upload_is_saved(client):
    response = client.post("/upload", files={"file": ("face.jpg", b"\xff\xd8\xff", "image/jpeg")})

    assert response.status_code == 200


def test_storage_that_cannot_write_is_still_our_fault(client, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("app.infrastructure.storage.local_file_storage.aiofiles.open", refuse)
    response = client.post("/upload", files={"file": ("face.jpg", b"\xff\xd8\xff", "image/jpeg")})

    assert response.status_code == 500
    assert response.json()["error_code"] == "FILE_STORAGE_ERROR"


@pytest.mark.parametrize("number", ["1e39", "1e400", "NaN", "Infinity"])
def test_vector_out_of_range_is_the_callers_fault(client, number):
    """422, or 400 when the refused value itself cannot be repeated in a JSON answer."""
    values = ", ".join(["0.0"] * 511 + [number])
    body = '{"user_id": ' + json.dumps("user-1") + ', "embedding": [' + values + "]}"

    response = client.post("/vector", content=body, headers={"Content-Type": "application/json"})

    assert response.status_code in (400, 422)
