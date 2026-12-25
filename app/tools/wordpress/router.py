"""Router for WordPress Manager tool.

Routes
------
GET  /tools/wordpress                              : Web UI page
GET  /tools/wordpress/api/config-status            : Non-secret config status
POST /tools/wordpress/api/test-connection          : Verify WP API credentials
GET  /tools/wordpress/api/posts                    : List posts from WP REST API
GET  /tools/wordpress/api/posts/{post_id}          : Get single post (raw content)
POST /tools/wordpress/api/browse-folder            : Native Windows folder picker
POST /tools/wordpress/api/scan-folder              : Inspect folder HTML & local images
POST /tools/wordpress/api/posts/{post_id}/merge    : Upload local images, replace links, merge & update post
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.templates import templates
from app.tools.image_compressor import services as img_services
from app.tools.wordpress import services

router = APIRouter()


class ScanFolderRequest(BaseModel):
    folder_path: str = Field(..., description="Đường dẫn thư mục chứa file HTML và ảnh")
    html_filename: Optional[str] = Field(None, description="Tên file HTML (mặc định article.html)")


class MergePostRequest(BaseModel):
    folder_path: str = Field(..., description="Đường dẫn thư mục chứa file HTML và ảnh")
    html_filename: Optional[str] = Field(None, description="Tên file HTML (mặc định article.html)")
    position: str = Field("append", description="append, prepend hoặc replace")


@router.get("/wordpress", name="wordpress")
async def wordpress_page(request: Request):
    """Render WordPress Manager page."""
    cfg_status = services.get_config_status()
    return templates.TemplateResponse(
        request,
        "tools/wordpress.html",
        {
            "active_tool": "wordpress",
            "wp_status": cfg_status,
        },
    )


@router.get("/wordpress/api/config-status", name="wordpress-config-status")
async def config_status():
    return {"success": True, **services.get_config_status()}


@router.post("/wordpress/api/test-connection", name="wordpress-test-connection")
async def test_connection():
    try:
        result = await services.test_connection()
        return {"success": True, **result}
    except services.WordPressError as exc:
        return JSONResponse(
            {"success": False, "error": exc.message},
            status_code=exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 400,
        )


@router.get("/wordpress/api/posts", name="wordpress-list-posts")
async def list_posts(
    page: int = Query(1, ge=1),
    per_page: Optional[int] = Query(None, ge=1, le=100),
    search: str = Query(""),
    status: str = Query("any"),
):
    try:
        data = await services.list_posts(page=page, per_page=per_page, search=search, status=status)
        return {"success": True, **data}
    except services.WordPressError as exc:
        return JSONResponse(
            {"success": False, "error": exc.message},
            status_code=exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 400,
        )


@router.get("/wordpress/api/posts/{post_id}", name="wordpress-get-post")
async def get_post(post_id: int):
    try:
        cfg_status = services.get_config_status()
        post = await services.get_post(post_id, require_edit_context=cfg_status["is_ready"])
        return {"success": True, "post": post}
    except services.WordPressError as exc:
        return JSONResponse(
            {"success": False, "error": exc.message},
            status_code=exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 400,
        )


@router.post("/wordpress/api/browse-folder", name="wordpress-browse-folder")
async def browse_folder():
    """Open native folder picker dialog and return selected path."""
    selected = await img_services.pick_folder_dialog()
    return {"success": True, "folder": selected}


@router.post("/wordpress/api/scan-folder", name="wordpress-scan-folder")
async def scan_folder(payload: ScanFolderRequest):
    try:
        info = services.scan_content_folder(
            payload.folder_path,
            html_filename=payload.html_filename,
        )
        return {
            "success": True,
            "folder_path": info["folder_path"],
            "html_filename": info["html_filename"],
            "html_length": info["html_length"],
            "html_preview": info["html_content"][:3000],
            "images": info["images"],
            "total_images": info["total_images"],
            "existing_images": info["existing_images"],
            "missing_images": info["missing_images"],
        }
    except services.WordPressError as exc:
        return JSONResponse({"success": False, "error": exc.message}, status_code=400)


@router.post("/wordpress/api/posts/{post_id}/merge", name="wordpress-merge-post")
async def merge_post_content(post_id: int, payload: MergePostRequest):
    """Upload local images, replace links in HTML, merge with current post content, and save to WP."""
    try:
        cfg = services.get_wp_config()
        # 1. Fetch current post content (raw Gutenberg HTML)
        current_post = await services.get_post(post_id, require_edit_context=True, cfg=cfg)

        # 2. Upload all local images referenced in HTML and replace local src links
        prep = await services.upload_images_and_replace_html(
            payload.folder_path,
            html_filename=payload.html_filename,
            cfg=cfg,
        )

        if prep["errors"]:
            return JSONResponse(
                {
                    "success": False,
                    "error": (
                        f"Có {len(prep['errors'])} ảnh upload thất bại nên đã dừng cập nhật bài viết "
                        "để tránh chèn link ảnh hỏng."
                    ),
                    "upload_results": prep["upload_results"],
                    "upload_errors": prep["errors"],
                },
                status_code=502,
            )

        # 3. Merge existing content with newly prepared HTML
        position = (payload.position or "append").strip().lower()
        if position not in ("append", "prepend", "replace"):
            position = "append"
        merged_html = services.merge_contents(
            current_post["content"],
            prep["replaced_html"],
            position=position,
        )

        # 4. Update post on WordPress
        updated_post = await services.update_post_content(post_id, merged_html, cfg=cfg)

        return {
            "success": True,
            "post": updated_post,
            "position": position,
            "uploaded_count": len(prep["upload_results"]),
            "upload_results": prep["upload_results"],
            "original_length": len(current_post["content"]),
            "added_length": len(prep["replaced_html"]),
            "merged_length": len(merged_html),
            "replaced_html_preview": prep["replaced_html"][:4000],
        }
    except services.WordPressError as exc:
        return JSONResponse(
            {"success": False, "error": exc.message},
            status_code=exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 400,
        )
