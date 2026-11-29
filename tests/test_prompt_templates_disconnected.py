"""Test that /tools/prompt-templates does not fake data when MongoDB is not connected."""
import asyncio
import json
import pytest
from fastapi import Request

from app.prompt_templates.services import PromptTemplateRepository
from app.prompt_templates.router import prompt_templates_screen, api_list_prompt_templates


class DisconnectedDB:
    def __getitem__(self, name):
        raise ConnectionError("Simulated MongoDB disconnected error")


def test_repo_returns_empty_when_disconnected():
    repo = PromptTemplateRepository()
    db = DisconnectedDB()
    
    items = asyncio.run(repo.get_all_templates(db=db))
    assert items == []
    assert len(items) == 0

    tpl = asyncio.run(repo.get_template_by_id(1, db=db))
    assert tpl is None

    default_tpl = asyncio.run(repo.get_default_template(db=db))
    assert default_tpl is None


def test_screen_returns_empty_when_disconnected():
    scope = {"type": "http", "method": "GET", "path": "/tools/prompt-templates", "headers": []}
    req = Request(scope)
    db = DisconnectedDB()

    html_resp = asyncio.run(prompt_templates_screen(req, db=db))
    assert html_resp.status_code == 200

    html = html_resp.body.decode("utf-8")
    # Must NOT invent fake/seeded templates
    assert "Chân dung Nữ & Nam Chuẩn SEO" not in html
    assert "Chân dung Thời trang & Editorial" not in html
    assert "Chân dung Doanh nhân & Chuyên nghiệp" not in html
    assert "Nhiếp ảnh Đường phố Điện ảnh" not in html
    assert "Chụp Ảnh Sản Phẩm & Lookbook" not in html

    # Must show disconnected warning / empty state
    assert "Chưa kết nối cơ sở dữ liệu MongoDB" in html
    assert 'id="stat-total">0</p>' in html


def test_api_returns_empty_when_disconnected():
    db = DisconnectedDB()
    api_resp = asyncio.run(api_list_prompt_templates(db=db))
    data = json.loads(api_resp.body.decode("utf-8"))

    assert data["status"] == "ok"
    assert data["total"] == 0
    assert data["data"] == []
    assert data["db_connected"] is False
