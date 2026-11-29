"""Tests for Slufy tool router and slugification."""
import asyncio
import pytest
from fastapi import Request

from app.tools.slufy.router import _slugify, slufy, slufy_slug


def test_slugify_basic():
    assert _slugify("Hello World") == "hello-world"
    assert _slugify("Chào mừng bạn đến với Personal Tool!") == "chao-mung-ban-den-voi-personal-tool"
    assert _slugify("Đà Nẵng & Hà Nội - 2026") == "da-nang-ha-noi-2026"


def test_slugify_vietnamese_characters():
    assert _slugify("Điện Biên Phủ") == "dien-bien-phu"
    assert _slugify("đường phố") == "duong-pho"
    assert _slugify("ĐẶC BIỆT") == "dac-biet"


def test_slugify_special_characters():
    assert _slugify("!@#$%^&*()_+") == "chuo-khong-hop-le"
    assert _slugify("  multiple   spaces   and---hyphens  ") == "multiple-spaces-and-hyphens"


def test_slufy_page_rendering():
    scope = {"type": "http", "method": "GET", "path": "/tools/slufy", "headers": []}
    req = Request(scope)
    html_res = asyncio.run(slufy(req))
    assert html_res.status_code == 200
    html_content = html_res.body.decode("utf-8")
    assert 'slufy-input' in html_content
    assert 'data-case="sentence"' in html_content
    assert 'data-case="capitalized"' in html_content
    assert 'data-case="upper"' in html_content
    assert 'data-case="lower"' in html_content
    assert 'data-case="title"' in html_content
    assert 'data-case="alternating"' in html_content
    assert 'data-case="inverse"' in html_content


def test_slufy_slug_function():
    res = asyncio.run(slufy_slug("Tiêu đề bài viết SEO"))
    assert res["ok"] is True
    assert res["slug"] == "tieu-de-bai-viet-seo"

    empty_res = asyncio.run(slufy_slug(""))
    assert empty_res["ok"] is False
