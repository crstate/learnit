from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from app.main import create_app


class ASGITestClient:
    """Small synchronous wrapper that avoids a background event-loop thread."""

    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def perform() -> httpx.Response:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    return await client.request(method, path, **kwargs)

        return asyncio.run(perform())

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs):
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs):
        return self.request("DELETE", path, **kwargs)

    def head(self, path: str, **kwargs):
        return self.request("HEAD", path, **kwargs)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def client(data_dir: Path):
    yield ASGITestClient(create_app(data_dir, compression_enabled=False))


@pytest.fixture
def upload_course(client: ASGITestClient):
    def upload(name: str, files: dict[str, bytes]) -> dict:
        response = client.post(
            "/api/uploads",
            json={
                "course_name": name,
                "files": [{"path": path, "size": len(content)} for path, content in files.items()],
            },
        )
        assert response.status_code == 201, response.text
        upload_id = response.json()["upload_id"]
        for path, content in files.items():
            response = client.put(
                f"/api/uploads/{upload_id}/files",
                params={"path": path},
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
            assert response.status_code == 200, response.text
        response = client.post(f"/api/uploads/{upload_id}/complete")
        assert response.status_code == 201, response.text
        return response.json()

    return upload
