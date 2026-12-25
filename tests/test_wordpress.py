"""Unit tests for WordPress Manager tool (settings, HTML/image processing, and routes)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core import settings_store
from app.tools.wordpress import services
from main import app

SAMPLE_GUTENBERG_HTML = """<!-- wp:heading -->
<h2 class="wp-block-heading">Chân dung khoanh tay áo vest đen</h2>
<!-- /wp:heading -->

<!-- wp:image -->
<figure class="wp-block-image"><img src="image-1/chan-dung-cong-so.jpg" alt="Chân dung khoanh tay áo vest đen"/></figure>
<!-- /wp:image -->

<!-- wp:code -->
<pre class="wp-block-code"><code>Prompt 1</code></pre>
<!-- /wp:code -->

<!-- wp:image -->
<figure class="wp-block-image"><img src="image-2/ngoai-troi.png" alt="Ngoại trời"/></figure>
<!-- /wp:image -->

<!-- wp:image -->
<figure class="wp-block-image"><img src="image-1/chan-dung-cong-so.jpg" alt="Trùng lặp"/></figure>
<!-- /wp:image -->

<!-- wp:image -->
<figure class="wp-block-image"><img src="https://ondebug.net/already-remote.jpg" alt="Remote"/></figure>
<!-- /wp:image -->
"""


def _setup_sample_folder(tmp_path: Path) -> Path:
    (tmp_path / "image-1").mkdir()
    (tmp_path / "image-2").mkdir()
    (tmp_path / "image-1" / "chan-dung-cong-so.jpg").write_bytes(b"\xff\xd8\xff\xe0fake-jpg")
    (tmp_path / "image-2" / "ngoai-troi.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
    (tmp_path / "article.html").write_text(SAMPLE_GUTENBERG_HTML, encoding="utf-8")
    return tmp_path


def test_wordpress_settings_defaults():
    cfg = services.get_wp_config()
    assert cfg["site_url"] == "https://ondebug.net"
    assert cfg["default_html_filename"] == "article.html"
    assert cfg["auth_mode"] == "basic"


def test_normalize_site_url():
    assert services.normalize_site_url("ondebug.net") == "https://ondebug.net"
    assert services.normalize_site_url("https://ondebug.net/") == "https://ondebug.net"
    assert services.normalize_site_url("https://ondebug.net/wp-json/") == "https://ondebug.net"


def test_build_auth_headers_basic_and_bearer():
    basic_cfg = {"auth_mode": "basic", "username": "admin", "api_key": "xxxx yyyy"}
    h_basic = services.build_auth_headers(basic_cfg, require_auth=True)
    assert h_basic["Authorization"].startswith("Basic ")
    assert "Mozilla/" in h_basic["User-Agent"]

    bearer_cfg = {"auth_mode": "bearer", "username": "", "api_key": "secret-token"}
    h_bearer = services.build_auth_headers(bearer_cfg, require_auth=True)
    assert h_bearer["Authorization"] == "Bearer secret-token"
    assert "Mozilla/" in h_bearer["User-Agent"]

    with pytest.raises(services.WordPressError):
        services.build_auth_headers({"auth_mode": "basic", "username": "", "api_key": ""}, require_auth=True)


def test_extract_and_replace_images_preserves_gutenberg(tmp_path: Path):
    folder = _setup_sample_folder(tmp_path)
    images = services.extract_local_images(SAMPLE_GUTENBERG_HTML, folder)
    # Deduplicated: only 2 unique local images, remote image skipped
    assert len(images) == 2
    assert images[0]["src"] == "image-1/chan-dung-cong-so.jpg"
    assert images[0]["exists"] is True
    assert images[1]["src"] == "image-2/ngoai-troi.png"
    assert images[1]["exists"] is True

    replaced = services.replace_image_sources(
        SAMPLE_GUTENBERG_HTML,
        {
            "image-1/chan-dung-cong-so.jpg": "https://ondebug.net/wp-content/uploads/2026/12/chan-dung-cong-so.jpg",
            "image-2/ngoai-troi.png": "https://ondebug.net/wp-content/uploads/2026/12/ngoai-troi.png",
        },
    )
    assert "<!-- wp:heading -->" in replaced
    assert "<!-- wp:code -->" in replaced
    assert 'src="image-1/' not in replaced
    assert 'src="image-2/' not in replaced
    assert replaced.count("https://ondebug.net/wp-content/uploads/2026/12/chan-dung-cong-so.jpg") == 2
    assert "https://ondebug.net/wp-content/uploads/2026/12/ngoai-troi.png" in replaced
    assert "https://ondebug.net/already-remote.jpg" in replaced


def test_merge_contents_append_and_prepend():
    assert services.merge_contents("<p>Old</p>", "<p>New</p>", "append") == "<p>Old</p>\n\n<p>New</p>"
    assert services.merge_contents("<p>Old</p>", "<p>New</p>", "prepend") == "<p>New</p>\n\n<p>Old</p>"
    assert services.merge_contents("<p>Old</p>", "<p>New</p>", "replace") == "<p>New</p>"
    assert services.merge_contents("", "<p>New</p>", "append") == "<p>New</p>"


def test_wordpress_page_and_settings_render():
    client = TestClient(app)
    resp = client.get("/tools/wordpress")
    assert resp.status_code == 200
    assert "WordPress Manager" in resp.text
    assert "ondebug.net" in resp.text

    settings_resp = client.get("/settings")
    assert settings_resp.status_code == 200
    assert "wordpress.site_url" in settings_resp.text
    assert "wordpress.api_key" in settings_resp.text
    assert 'type="password"' in settings_resp.text


def test_scan_folder_route(tmp_path: Path):
    folder = _setup_sample_folder(tmp_path)
    client = TestClient(app)
    resp = client.post("/tools/wordpress/api/scan-folder", json={"folder_path": str(folder)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["total_images"] == 2
    assert data["existing_images"] == 2
    assert data["missing_images"] == 0


def test_merge_post_route_uploads_replaces_and_updates(tmp_path: Path):
    folder = _setup_sample_folder(tmp_path)
    client = TestClient(app)

    fake_cfg = {
        "site_url": "https://ondebug.net",
        "username": "admin",
        "api_key": "test-key",
        "auth_mode": "basic",
        "default_html_filename": "article.html",
        "posts_per_page": 20,
        "timeout_seconds": 30,
    }
    fake_existing_post = {
        "id": 42,
        "slug": "bai-cu",
        "status": "publish",
        "title": "Bài cũ",
        "content": "<!-- wp:paragraph --><p>Nội dung cũ</p><!-- /wp:paragraph -->",
        "content_is_raw": True,
        "link": "https://ondebug.net/bai-cu/",
        "modified": "2026-12-22T10:00:00",
    }

    async def fake_upload_media(file_path: Path, alt_text: str = "", title: str = "", cfg=None):
        return {
            "id": 100,
            "source_url": f"https://ondebug.net/wp-content/uploads/{file_path.name}",
            "filename": file_path.name,
            "alt_text": alt_text,
        }

    captured_update = {}

    async def fake_update_post(post_id: int, content: str, cfg=None):
        captured_update["post_id"] = post_id
        captured_update["content"] = content
        return {**fake_existing_post, "content": content}

    with (
        patch.object(services, "get_wp_config", return_value=fake_cfg),
        patch.object(services, "get_post", new=AsyncMock(return_value=fake_existing_post)),
        patch.object(services, "upload_media", side_effect=fake_upload_media),
        patch.object(services, "update_post_content", side_effect=fake_update_post),
    ):
        resp = client.post(
            "/tools/wordpress/api/posts/42/merge",
            json={"folder_path": str(folder), "position": "append"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["uploaded_count"] == 2
    assert captured_update["post_id"] == 42
    merged = captured_update["content"]
    assert merged.startswith("<!-- wp:paragraph --><p>Nội dung cũ</p><!-- /wp:paragraph -->")
    assert "https://ondebug.net/wp-content/uploads/chan-dung-cong-so.jpg" in merged
    assert "https://ondebug.net/wp-content/uploads/ngoai-troi.png" in merged
    assert "image-1/chan-dung-cong-so.jpg" not in merged
    assert "image-2/ngoai-troi.png" not in merged


def test_merge_post_aborts_when_upload_fails(tmp_path: Path):
    folder = _setup_sample_folder(tmp_path)
    client = TestClient(app)

    fake_cfg = {
        "site_url": "https://ondebug.net",
        "username": "admin",
        "api_key": "test-key",
        "auth_mode": "basic",
        "default_html_filename": "article.html",
        "posts_per_page": 20,
        "timeout_seconds": 30,
    }
    fake_existing_post = {
        "id": 42,
        "slug": "bai-cu",
        "status": "publish",
        "title": "Bài cũ",
        "content": "<p>Old</p>",
        "content_is_raw": True,
        "link": "https://ondebug.net/bai-cu/",
        "modified": "2026-12-22T10:00:00",
    }
    mock_update = AsyncMock()

    with (
        patch.object(services, "get_wp_config", return_value=fake_cfg),
        patch.object(services, "get_post", new=AsyncMock(return_value=fake_existing_post)),
        patch.object(services, "upload_media", new=AsyncMock(side_effect=services.WordPressError("Upload 500"))),
        patch.object(services, "update_post_content", new=mock_update),
    ):
        resp = client.post(
            "/tools/wordpress/api/posts/42/merge",
            json={"folder_path": str(folder), "position": "append"},
        )

    assert resp.status_code == 502
    data = resp.json()
    assert data["success"] is False
    assert len(data["upload_errors"]) == 2
    mock_update.assert_not_awaited()
