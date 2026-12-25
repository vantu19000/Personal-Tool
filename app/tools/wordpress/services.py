"""WordPress REST API service helpers.

Handles:
- Reading & normalizing WordPress settings from ``settings_store``.
- Building Basic Auth (Application Password) or Bearer Token headers.
- Testing connection, listing posts, reading single post (raw content), updating post content.
- Scanning a local content folder (``article.html`` + image subfolders like ``image-1/...``).
- Uploading local images to WordPress Media API (``POST /wp-json/wp/v2/media``).
- Replacing local ``<img src="...">`` paths with uploaded WordPress URLs while preserving
  Gutenberg block comments (``<!-- wp:heading -->``, ``<!-- wp:image -->``, ``<!-- wp:code -->``).
- Merging existing post content with new HTML content (append or prepend).
"""
from __future__ import annotations

import base64
import html as _html
import mimetypes
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import aiohttp

from app.core import settings_store

DEFAULT_SITE_URL = "https://ondebug.net"
DEFAULT_HTML_FILENAME = "article.html"
VALID_STATUSES = ("any", "publish", "draft", "pending", "private", "future")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Match <img ...> tags and locate their src / alt attributes.
_IMG_TAG_RE = re.compile(r"<img\b[^>]*?>", re.IGNORECASE | re.DOTALL)
_SRC_ATTR_RE = re.compile(r"""(\bsrc\s*=\s*)(["'])([^"']*)(\2)""", re.IGNORECASE)
_ALT_ATTR_RE = re.compile(r"""\balt\s*=\s*(["'])([^"']*)\1""", re.IGNORECASE)


class WordPressError(RuntimeError):
    """Raised when a WordPress REST API call or local folder operation fails."""

    def __init__(self, message: str, status_code: Optional[int] = None, detail: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.detail = detail


def normalize_site_url(url: str) -> str:
    """Normalize a WordPress domain/URL to ``https://domain`` without trailing slash."""
    cleaned = (url or "").strip()
    if not cleaned:
        cleaned = DEFAULT_SITE_URL
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    cleaned = cleaned.rstrip("/")
    # Strip accidental /wp-json suffix
    if cleaned.lower().endswith("/wp-json"):
        cleaned = cleaned[:-8].rstrip("/")
    return cleaned


def get_wp_config() -> Dict[str, Any]:
    """Read effective WordPress configuration from settings store."""
    raw = settings_store.get_block("wordpress") or {}
    site_url = normalize_site_url(str(raw.get("site_url") or DEFAULT_SITE_URL))
    username = str(raw.get("username") or "").strip()
    api_key = str(raw.get("api_key") or "").strip()
    auth_mode = str(raw.get("auth_mode") or "basic").strip().lower()
    if auth_mode not in ("basic", "bearer"):
        auth_mode = "basic"
    default_html = str(raw.get("default_html_filename") or DEFAULT_HTML_FILENAME).strip() or DEFAULT_HTML_FILENAME
    try:
        posts_per_page = max(1, min(100, int(raw.get("posts_per_page") or 20)))
    except (ValueError, TypeError):
        posts_per_page = 20
    try:
        timeout_seconds = max(5, min(600, int(raw.get("timeout_seconds") or 60)))
    except (ValueError, TypeError):
        timeout_seconds = 60

    return {
        "site_url": site_url,
        "username": username,
        "api_key": api_key,
        "auth_mode": auth_mode,
        "default_html_filename": default_html,
        "posts_per_page": posts_per_page,
        "timeout_seconds": timeout_seconds,
    }


def get_config_status() -> Dict[str, Any]:
    """Return non-secret WordPress configuration summary for UI."""
    cfg = get_wp_config()
    has_api_key = bool(cfg["api_key"])
    has_username = bool(cfg["username"])
    is_ready = has_api_key and (has_username if cfg["auth_mode"] == "basic" else True)
    return {
        "site_url": cfg["site_url"],
        "auth_mode": cfg["auth_mode"],
        "has_username": has_username,
        "has_api_key": has_api_key,
        "is_ready": is_ready,
        "default_html_filename": cfg["default_html_filename"],
        "posts_per_page": cfg["posts_per_page"],
        "timeout_seconds": cfg["timeout_seconds"],
    }


def build_auth_headers(cfg: Optional[Dict[str, Any]] = None, require_auth: bool = False) -> Dict[str, str]:
    """Build Authorization + Accept + User-Agent headers for WordPress REST API requests.

    A standard User-Agent is included because LiteSpeed/ModSecurity WAF rules commonly
    reject aiohttp's default User-Agent with HTTP 406 Not Acceptable.
    """
    effective = cfg if cfg is not None else get_wp_config()
    headers: Dict[str, str] = {
        "Accept": "application/json, */*;q=0.8",
        "User-Agent": DEFAULT_USER_AGENT,
    }

    api_key = (effective.get("api_key") or "").strip()
    username = (effective.get("username") or "").strip()
    auth_mode = (effective.get("auth_mode") or "basic").strip().lower()

    if not api_key:
        if require_auth:
            raise WordPressError(
                "Chưa cấu hình API Key / Application Password WordPress. "
                "Vui lòng vào màn hình Cấu hình (/settings) để nhập thông tin."
            )
        return headers

    if auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        if not username:
            if require_auth:
                raise WordPressError(
                    "Chế độ Basic Auth (Application Password) yêu cầu cả Username WordPress. "
                    "Vui lòng bổ sung Username trong Cấu hình (/settings)."
                )
            return headers
        token = base64.b64encode(f"{username}:{api_key}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    return headers


def _extract_wp_error_message(status: int, body_text: str, payload: Any) -> str:
    """Extract a readable Vietnamese error message from a WordPress API failure."""
    if isinstance(payload, dict) and payload.get("message"):
        msg = str(payload["message"])
        code = payload.get("code")
        if code:
            return f"WordPress API lỗi ({status} - {code}): {msg}"
        return f"WordPress API lỗi ({status}): {msg}"
    if status == 401:
        return "Xác thực WordPress thất bại (401). Vui lòng kiểm tra lại Username và API Key trong Cấu hình."
    if status == 403:
        return "Không có quyền thực hiện thao tác trên WordPress (403)."
    if status == 404:
        return "Không tìm thấy endpoint hoặc bài viết trên WordPress (404)."
    if status == 406:
        return (
            "WordPress/hosting từ chối request (406 Not Acceptable — thường do WAF/ModSecurity). "
            "Vui lòng kiểm tra cấu hình User-Agent hoặc rule bảo mật trên host."
        )
    snippet = (body_text or "").strip()[:300]
    return f"WordPress API trả về lỗi HTTP {status}{': ' + snippet if snippet else ''}"


def _format_post_summary(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a WordPress post JSON object for the frontend."""
    title_obj = raw.get("title") or {}
    content_obj = raw.get("content") or {}
    excerpt_obj = raw.get("excerpt") or {}

    title_rendered = _html.unescape(str(title_obj.get("rendered") or "").strip())
    title_raw = str(title_obj.get("raw") or title_rendered)
    content_raw = content_obj.get("raw")
    content_rendered = str(content_obj.get("rendered") or "")
    has_raw = content_raw is not None

    return {
        "id": raw.get("id"),
        "slug": raw.get("slug") or "",
        "status": raw.get("status") or "unknown",
        "date": raw.get("date") or "",
        "modified": raw.get("modified") or "",
        "link": raw.get("link") or "",
        "title": title_rendered or title_raw or f"(Bài viết #{raw.get('id')})",
        "title_raw": title_raw,
        "excerpt": _html.unescape(re.sub(r"<[^>]+>", "", str(excerpt_obj.get("rendered") or "")).strip()),
        "content": str(content_raw) if has_raw else content_rendered,
        "content_is_raw": has_raw,
        "featured_media": raw.get("featured_media") or 0,
    }


def _timeout(cfg: Dict[str, Any]) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=float(cfg.get("timeout_seconds") or 60))


async def test_connection(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Verify WordPress REST API connectivity and credentials."""
    effective = cfg if cfg is not None else get_wp_config()
    headers = build_auth_headers(effective, require_auth=True)
    url = f"{effective['site_url']}/wp-json/wp/v2/users/me"

    try:
        async with aiohttp.ClientSession(timeout=_timeout(effective)) as session:
            async with session.get(url, headers=headers) as resp:
                body_text = await resp.text()
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
                if resp.status >= 400:
                    raise WordPressError(
                        _extract_wp_error_message(resp.status, body_text, payload),
                        status_code=resp.status,
                        detail=payload,
                    )
                user = payload if isinstance(payload, dict) else {}
                return {
                    "ok": True,
                    "site_url": effective["site_url"],
                    "user": {
                        "id": user.get("id"),
                        "name": user.get("name") or user.get("slug") or "",
                        "slug": user.get("slug") or "",
                    },
                }
    except WordPressError:
        raise
    except aiohttp.ClientError as exc:
        raise WordPressError(f"Không thể kết nối tới {effective['site_url']}: {exc}") from exc


async def list_posts(
    page: int = 1,
    per_page: Optional[int] = None,
    search: str = "",
    status: str = "any",
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fetch paginated posts from WordPress REST API."""
    effective = cfg if cfg is not None else get_wp_config()
    page = max(1, int(page or 1))
    limit = max(1, min(100, int(per_page or effective["posts_per_page"] or 20)))
    status_clean = (status or "any").strip().lower()
    if status_clean not in VALID_STATUSES:
        status_clean = "any"

    has_auth = bool(effective.get("api_key")) and (
        bool(effective.get("username")) if effective.get("auth_mode") == "basic" else True
    )
    # Without auth, WordPress only allows status=publish on public endpoints.
    effective_status = status_clean if has_auth else "publish"
    headers = build_auth_headers(effective, require_auth=False)

    params: Dict[str, Any] = {
        "page": page,
        "per_page": limit,
        "status": effective_status,
        "orderby": "modified",
        "order": "desc",
    }
    if search and search.strip():
        params["search"] = search.strip()

    url = f"{effective['site_url']}/wp-json/wp/v2/posts"

    try:
        async with aiohttp.ClientSession(timeout=_timeout(effective)) as session:
            async with session.get(url, headers=headers, params=params) as resp:
                body_text = await resp.text()
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
                if resp.status >= 400:
                    raise WordPressError(
                        _extract_wp_error_message(resp.status, body_text, payload),
                        status_code=resp.status,
                        detail=payload,
                    )
                total = int(resp.headers.get("X-WP-Total") or (len(payload) if isinstance(payload, list) else 0))
                total_pages = int(resp.headers.get("X-WP-TotalPages") or 1)
                items = [_format_post_summary(item) for item in (payload or []) if isinstance(item, dict)]
                return {
                    "items": items,
                    "page": page,
                    "per_page": limit,
                    "total": total,
                    "total_pages": max(1, total_pages),
                    "authenticated": has_auth,
                    "effective_status": effective_status,
                    "site_url": effective["site_url"],
                }
    except WordPressError:
        raise
    except aiohttp.ClientError as exc:
        raise WordPressError(f"Không thể kết nối tới {effective['site_url']}: {exc}") from exc


async def get_post(
    post_id: int,
    require_edit_context: bool = True,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fetch a single WordPress post. Prefers ``context=edit`` to obtain raw Gutenberg HTML."""
    effective = cfg if cfg is not None else get_wp_config()
    headers = build_auth_headers(effective, require_auth=require_edit_context)
    url = f"{effective['site_url']}/wp-json/wp/v2/posts/{int(post_id)}"
    params = {"context": "edit"} if "Authorization" in headers else {}

    try:
        async with aiohttp.ClientSession(timeout=_timeout(effective)) as session:
            async with session.get(url, headers=headers, params=params) as resp:
                body_text = await resp.text()
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
                if resp.status >= 400:
                    raise WordPressError(
                        _extract_wp_error_message(resp.status, body_text, payload),
                        status_code=resp.status,
                        detail=payload,
                    )
                if not isinstance(payload, dict):
                    raise WordPressError("Phản hồi bài viết từ WordPress không hợp lệ.")
                return _format_post_summary(payload)
    except WordPressError:
        raise
    except aiohttp.ClientError as exc:
        raise WordPressError(f"Không thể kết nối tới {effective['site_url']}: {exc}") from exc


async def update_post_content(
    post_id: int,
    content: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Update a WordPress post's content via REST API."""
    effective = cfg if cfg is not None else get_wp_config()
    headers = build_auth_headers(effective, require_auth=True)
    headers["Content-Type"] = "application/json"
    url = f"{effective['site_url']}/wp-json/wp/v2/posts/{int(post_id)}"

    try:
        async with aiohttp.ClientSession(timeout=_timeout(effective)) as session:
            async with session.post(url, headers=headers, json={"content": content}) as resp:
                body_text = await resp.text()
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
                if resp.status >= 400:
                    raise WordPressError(
                        _extract_wp_error_message(resp.status, body_text, payload),
                        status_code=resp.status,
                        detail=payload,
                    )
                if not isinstance(payload, dict):
                    raise WordPressError("Phản hồi cập nhật bài viết từ WordPress không hợp lệ.")
                return _format_post_summary(payload)
    except WordPressError:
        raise
    except aiohttp.ClientError as exc:
        raise WordPressError(f"Không thể kết nối tới {effective['site_url']}: {exc}") from exc


async def upload_media(
    file_path: Path,
    alt_text: str = "",
    title: str = "",
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Upload a local image file to WordPress Media Library (``POST /wp-json/wp/v2/media``)."""
    effective = cfg if cfg is not None else get_wp_config()
    headers = build_auth_headers(effective, require_auth=True)
    url = f"{effective['site_url']}/wp-json/wp/v2/media"

    path_obj = Path(file_path)
    if not path_obj.is_file():
        raise WordPressError(f"Không tìm thấy file ảnh: {path_obj}")

    mime_type, _ = mimetypes.guess_type(path_obj.name)
    if not mime_type:
        mime_type = "application/octet-stream"

    data = path_obj.read_bytes()
    form = aiohttp.FormData()
    form.add_field(
        "file",
        data,
        filename=path_obj.name,
        content_type=mime_type,
    )
    if alt_text:
        form.add_field("alt_text", alt_text)
    if title:
        form.add_field("title", title)

    try:
        async with aiohttp.ClientSession(timeout=_timeout(effective)) as session:
            async with session.post(url, headers=headers, data=form) as resp:
                body_text = await resp.text()
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
                if resp.status >= 400:
                    raise WordPressError(
                        _extract_wp_error_message(resp.status, body_text, payload),
                        status_code=resp.status,
                        detail=payload,
                    )
                if not isinstance(payload, dict) or not payload.get("source_url"):
                    raise WordPressError("WordPress không trả về source_url sau khi upload ảnh.")
                return {
                    "id": payload.get("id"),
                    "source_url": str(payload["source_url"]),
                    "filename": path_obj.name,
                    "alt_text": alt_text,
                }
    except WordPressError:
        raise
    except aiohttp.ClientError as exc:
        raise WordPressError(f"Không thể upload ảnh {path_obj.name}: {exc}") from exc


# ---------------------------------------------------------------------------
# Local HTML & Image handling
# ---------------------------------------------------------------------------


def _is_remote_or_inline_src(src: str) -> bool:
    s = (src or "").strip().lower()
    return (
        not s
        or s.startswith("http://")
        or s.startswith("https://")
        or s.startswith("//")
        or s.startswith("data:")
    )


def _resolve_local_image(root_folder: Path, src: str) -> Tuple[Optional[Path], bool]:
    """Resolve an ``<img src="...">`` relative path safely inside ``root_folder``."""
    root_resolved = root_folder.resolve()
    decoded = unquote((src or "").strip()).lstrip("/")
    if not decoded:
        return None, False
    candidate = (root_resolved / decoded.replace("\\", "/")).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        # Path traversal outside selected folder
        return None, False
    return candidate, candidate.is_file()


def extract_local_images(html_content: str, folder_path: Path | str) -> List[Dict[str, Any]]:
    """Find all unique local ``<img src="...">`` references inside ``html_content``."""
    root = Path(folder_path)
    seen: set[str] = set()
    results: List[Dict[str, Any]] = []

    for tag_match in _IMG_TAG_RE.finditer(html_content or ""):
        tag = tag_match.group(0)
        src_match = _SRC_ATTR_RE.search(tag)
        if not src_match:
            continue
        raw_src = src_match.group(3)
        if _is_remote_or_inline_src(raw_src):
            continue
        if raw_src in seen:
            continue
        seen.add(raw_src)

        alt_match = _ALT_ATTR_RE.search(tag)
        alt_text = _html.unescape(alt_match.group(2)) if alt_match else ""

        resolved_path, exists = _resolve_local_image(root, raw_src)
        file_size = resolved_path.stat().st_size if (exists and resolved_path is not None) else 0

        results.append({
            "src": raw_src,
            "alt": alt_text,
            "resolved_path": str(resolved_path) if resolved_path else "",
            "filename": resolved_path.name if resolved_path else Path(raw_src).name,
            "exists": exists,
            "size": file_size,
        })

    return results


def replace_image_sources(html_content: str, url_map: Dict[str, str]) -> str:
    """Replace local ``<img src="...">`` values using ``url_map`` without altering HTML structure."""
    if not html_content or not url_map:
        return html_content

    def _replace_in_tag(tag_match: re.Match[str]) -> str:
        tag = tag_match.group(0)

        def _replace_src(src_match: re.Match[str]) -> str:
            prefix, quote_char, raw_src, close_quote = src_match.groups()
            new_url = url_map.get(raw_src)
            if not new_url:
                return src_match.group(0)
            escaped = _html.escape(new_url, quote=True)
            return f"{prefix}{quote_char}{escaped}{close_quote}"

        return _SRC_ATTR_RE.sub(_replace_src, tag, count=1)

    return _IMG_TAG_RE.sub(_replace_in_tag, html_content)


def merge_contents(
    existing_html: str,
    new_html: str,
    position: str = "append",
    separator: str = "\n\n",
) -> str:
    """Merge existing WordPress post HTML with newly prepared HTML (append, prepend, or replace)."""
    existing = (existing_html or "").strip()
    incoming = (new_html or "").strip()
    pos = (position or "append").strip().lower()
    if pos == "replace":
        return incoming
    if not existing:
        return incoming
    if not incoming:
        return existing
    if pos == "prepend":
        return f"{incoming}{separator}{existing}"
    return f"{existing}{separator}{incoming}"


def scan_content_folder(
    folder_path: str,
    html_filename: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate a local content folder, read its HTML file, and inspect referenced local images."""
    folder_str = (folder_path or "").strip()
    if not folder_str:
        raise WordPressError("Vui lòng nhập hoặc chọn đường dẫn thư mục chứa file HTML.")

    folder = Path(folder_str)
    if not folder.exists() or not folder.is_dir():
        raise WordPressError(f"Thư mục không tồn tại: {folder_str}")

    cfg = get_wp_config()
    filename = (html_filename or cfg["default_html_filename"] or DEFAULT_HTML_FILENAME).strip()
    html_file = folder / filename
    if not html_file.is_file():
        raise WordPressError(f"Không tìm thấy file HTML '{filename}' trong thư mục: {folder_str}")

    html_content = html_file.read_text(encoding="utf-8")
    images = extract_local_images(html_content, folder)
    missing_images = [img for img in images if not img["exists"]]

    return {
        "folder_path": str(folder),
        "html_filename": filename,
        "html_path": str(html_file),
        "html_content": html_content,
        "html_length": len(html_content),
        "images": images,
        "total_images": len(images),
        "existing_images": len(images) - len(missing_images),
        "missing_images": len(missing_images),
    }


async def upload_images_and_replace_html(
    folder_path: str,
    html_filename: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Scan folder HTML, upload all referenced local images, and replace their URLs in HTML."""
    effective = cfg if cfg is not None else get_wp_config()
    # Fail fast before uploading anything if credentials are missing.
    build_auth_headers(effective, require_auth=True)

    scan = scan_content_folder(folder_path, html_filename=html_filename)
    html_content = scan["html_content"]
    images = scan["images"]

    missing = [img["src"] for img in images if not img["exists"]]
    if missing:
        raise WordPressError(
            f"Thiếu {len(missing)} file ảnh local được tham chiếu trong {scan['html_filename']}: "
            + ", ".join(missing[:5])
            + ("..." if len(missing) > 5 else "")
        )

    url_map: Dict[str, str] = {}
    upload_results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    for img in images:
        src = img["src"]
        file_path = Path(img["resolved_path"])
        alt_text = img.get("alt") or ""
        try:
            uploaded = await upload_media(file_path, alt_text=alt_text, title=alt_text, cfg=effective)
            url_map[src] = uploaded["source_url"]
            upload_results.append({
                "src": src,
                "filename": uploaded["filename"],
                "media_id": uploaded["id"],
                "source_url": uploaded["source_url"],
                "status": "uploaded",
            })
        except WordPressError as exc:
            errors.append({
                "src": src,
                "filename": img["filename"],
                "error": exc.message,
                "status": "error",
            })

    replaced_html = replace_image_sources(html_content, url_map)
    return {
        "scan": scan,
        "url_map": url_map,
        "upload_results": upload_results,
        "errors": errors,
        "replaced_html": replaced_html,
    }
