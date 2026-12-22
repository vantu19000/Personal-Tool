"""Router for the Image to Prompt (Reverse Prompt) tool.

Routes:
- GET  /tools/image-to-prompt           — UI form page
- GET  /tools/image-to-prompt/models    — models on local Ollama (/api/tags)
- GET  /tools/image-to-prompt/scan      — scan folder for images and check existing .txt
- POST /tools/image-to-prompt/process   — batch reverse prompt from folder with NDJSON stream
- POST /tools/image-to-prompt/single    — single test image reverse prompt
"""
import asyncio
import base64
import json
import os
from pathlib import Path

from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from app.core import settings_store
from app.core.templates import templates
from app.tools.image_to_prompt import services

router = APIRouter()


def _get_provider_and_deepseek_defaults() -> tuple[str, str, str]:
    """Retrieve default provider and DeepSeek API credentials from settings_store or env."""
    sys_block = settings_store.get_block("system")
    block = settings_store.get_block("image_to_prompt")
    provider = (block.get("default_provider") or services.DEFAULT_PROVIDER).strip().lower()
    deepseek_api_key = (
        sys_block.get("deepseek_api_key")
        or block.get("deepseek_api_key")
        or os.getenv("DEEPSEEK_API_KEY", "")
    )
    deepseek_base_url = (
        sys_block.get("deepseek_base_url")
        or block.get("deepseek_base_url")
        or os.getenv("DEEPSEEK_BASE_URL", services.DEFAULT_DEEPSEEK_BASE_URL)
    )
    return provider, deepseek_api_key, deepseek_base_url


def _get_configured_defaults():
    """Retrieve default settings if configured in settings_store, else fall back to service defaults."""
    sys_block = settings_store.get_block("system")
    block = settings_store.get_block("image_to_prompt")
    model = block.get("default_model") or services.DEFAULT_MODEL
    prompt = block.get("system_prompt")
    if not prompt or prompt.strip() == "Custom prompt description for Ollama":
        prompt = services.DEFAULT_SYSTEM_PROMPT
    language = block.get("default_language") or "pt-BR"
    character_desc = block.get("character_description") or services.DEFAULT_CHARACTER_DESC
    aspect_ratio_mode = block.get("aspect_ratio_mode") or services.DEFAULT_ASPECT_RATIO_MODE
    target_aspect_ratio = block.get("target_aspect_ratio") or services.DEFAULT_TARGET_ASPECT_RATIO
    timeout = float(block.get("timeout_seconds") or services.DEFAULT_TIMEOUT_SECONDS)
    generate_image = bool(block.get("generate_image", False))
    image_model = block.get("image_model") or services.DEFAULT_IMAGE_MODEL
    image_quality = block.get("image_quality") or services.DEFAULT_IMAGE_QUALITY
    reference_folder = block.get("reference_folder", "")
    # Read from system block (cấu hình chung hệ thống), fallback to env or tool block
    openai_api_key = sys_block.get("openai_api_key") or block.get("openai_api_key") or os.getenv("OPENAI_API_KEY", "")
    openai_base_url = sys_block.get("openai_base_url") or block.get("openai_base_url") or os.getenv("OPENAI_BASE_URL", services.DEFAULT_OPENAI_BASE_URL)
    seo_keywords = block.get("seo_keywords", "")
    return (
        model,
        prompt,
        language,
        character_desc,
        aspect_ratio_mode,
        target_aspect_ratio,
        timeout,
        generate_image,
        image_model,
        image_quality,
        reference_folder,
        openai_api_key,
        openai_base_url,
        seo_keywords,
    )


@router.get("/prompt-pronto", name="prompt-pronto-direct")
@router.get("/prompt-pronto/image-to-prompt", name="prompt-pronto-sub")
@router.get("/image-to-prompt", name="image-to-prompt")
async def image_to_prompt_page(request: Request):
    (
        default_model,
        default_prompt,
        default_language,
        default_char,
        default_ar,
        default_target_ar,
        _,
        default_gen_img,
        default_img_model,
        default_img_quality,
        default_ref_folder,
        default_openai_key,
        default_openai_url,
        default_seo_keywords,
    ) = _get_configured_defaults()

    default_provider, default_deepseek_key, _ = _get_provider_and_deepseek_defaults()

    try:
        from app.prompt_templates.services import prompt_template_repo
        prompt_templates = await prompt_template_repo.get_all_templates()
    except Exception:
        prompt_templates = []

    return templates.TemplateResponse(
        request,
        "tools/image_to_prompt.html",
        {
            "active_tool": "image-to-prompt",
            "default_provider": default_provider,
            "deepseek_configured": bool(default_deepseek_key and default_deepseek_key.strip()),
            "providers": services.SUPPORTED_PROVIDERS,
            "deepseek_models": services.SUPPORTED_DEEPSEEK_MODELS,
            "default_model": default_model,
            "default_prompt": default_prompt,
            "system_default_prompt": services.DEFAULT_SYSTEM_PROMPT,
            "default_language": default_language,
            "default_character_desc": default_char,
            "default_aspect_ratio_mode": default_ar,
            "default_target_aspect_ratio": default_target_ar,
            "default_generate_image": default_gen_img,
            "default_image_model": default_img_model,
            "default_image_quality": default_img_quality,
            "default_reference_folder": default_ref_folder,
            "default_openai_api_key": default_openai_key,
            "default_openai_base_url": default_openai_url,
            "default_seo_keywords": default_seo_keywords,
            "image_models": services.SUPPORTED_IMAGE_MODELS,
            "image_qualities": services.SUPPORTED_IMAGE_QUALITIES,
            "languages": services.PROMPT_LANGUAGES,
            "prompt_templates": prompt_templates,
        },
    )


@router.get("/image-to-prompt/models", name="image-to-prompt-models")
async def image_to_prompt_models() -> JSONResponse:
    """Check Ollama connectivity and return available models."""
    default_model = _get_configured_defaults()[0]
    try:
        models = await services.list_ollama_models()
        return JSONResponse(
            {"online": True, "models": models, "default": default_model}
        )
    except services.ImageToPromptError:
        return JSONResponse(
            {"online": False, "models": [], "default": default_model}
        )


@router.get("/image-to-prompt/scan", name="image-to-prompt-scan")
async def image_to_prompt_scan(
    folder: str = Query(..., description="Đường dẫn thư mục chứa ảnh"),
    recursive: bool = Query(False, description="Quét thư mục con"),
) -> JSONResponse:
    """Scan folder and return image stats before running batch."""
    if not folder or not folder.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập đường dẫn thư mục.")

    folder_path = Path(folder.strip()).expanduser()
    if not folder_path.is_dir():
        raise HTTPException(status_code=400, detail=f"Thư mục không tồn tại: {folder_path}")

    try:
        files = services.scan_image_files(folder_path, recursive=recursive)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    file_info = []
    existing_txt_count = 0
    for f in files:
        txt_path = f.with_suffix(".txt")
        has_txt = txt_path.exists()
        if has_txt:
            existing_txt_count += 1
        try:
            size_bytes = f.stat().st_size
        except OSError:
            size_bytes = 0

        file_info.append(
            {
                "name": f.name,
                "path": str(f),
                "size_bytes": size_bytes,
                "has_txt": has_txt,
            }
        )

    return JSONResponse(
        {
            "count": len(files),
            "existing_txt_count": existing_txt_count,
            "folder": str(folder_path),
            "files": file_info,
        }
    )


@router.post("/tools/image-to-prompt/single", name="image-to-prompt-single")
@router.post("/image-to-prompt/single", name="image-to-prompt-single-direct")
async def image_to_prompt_single(
    file: UploadFile = File(..., description="File hình ảnh cần tạo prompt"),
    reference_face: Optional[UploadFile] = File(None, description="Ảnh mặt tham chiếu (tùy chọn)"),
    provider: str = Form(""),
    model: str = Form(services.DEFAULT_MODEL),
    prompt: str = Form(""),
    language: str = Form("en"),
    character_desc: str = Form(""),
    aspect_ratio_mode: str = Form(""),
    target_aspect_ratio: str = Form("4:5"),
    seo_keywords: str = Form(""),
    generate_image: bool = Form(False),
    image_model: str = Form(""),
    image_quality: str = Form(""),
    reference_folder: str = Form(""),
    openai_api_key: str = Form(""),
    openai_base_url: str = Form(""),
):
    """Test generating a reverse prompt on a single uploaded image with optional reference face and optional image generation."""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File tải lên không có dữ liệu.")

    ref_bytes = await reference_face.read() if reference_face else None
    if ref_bytes and len(ref_bytes) == 0:
        ref_bytes = None

    (
        def_model,
        default_prompt,
        default_language,
        def_char,
        def_ar,
        def_target_ar,
        default_timeout,
        def_gen_img,
        def_img_model,
        def_img_quality,
        def_ref_folder,
        def_openai_key,
        def_openai_url,
        def_seo_keywords,
    ) = _get_configured_defaults()

    def_provider, def_deepseek_key, def_deepseek_url = _get_provider_and_deepseek_defaults()
    effective_provider = provider.strip().lower() or def_provider
    effective_api_key = openai_api_key.strip() or def_openai_key
    effective_base_url = openai_base_url.strip() or def_openai_url
    effective_img_model = image_model.strip() or def_img_model
    effective_img_quality = image_quality.strip() or def_img_quality
    effective_ref_folder = reference_folder.strip() or def_ref_folder
    effective_seo_keywords = seo_keywords.strip() or def_seo_keywords

    config = services.PromptConfig(
        provider=effective_provider,
        deepseek_api_key=def_deepseek_key,
        deepseek_base_url=def_deepseek_url,
        model=model.strip() or def_model,
        prompt=prompt.strip() or default_prompt,
        language=language.strip() or default_language,
        character_description=character_desc.strip() if character_desc.strip() else def_char,
        aspect_ratio_mode=aspect_ratio_mode.strip() if aspect_ratio_mode.strip() else def_ar,
        target_aspect_ratio=target_aspect_ratio.strip() if target_aspect_ratio.strip() else def_target_ar,
        timeout_seconds=default_timeout,
        reference_face_bytes=ref_bytes,
        generate_image=generate_image,
        image_model=effective_img_model,
        image_quality=effective_img_quality,
        reference_folder=effective_ref_folder,
        openai_api_key=effective_api_key,
        openai_base_url=effective_base_url,
        seo_keywords=effective_seo_keywords,
    )

    try:
        result = await services.generate_prompt_for_image_bytes(raw, config)
        if isinstance(result, str):
            result = services.parse_title_and_prompt(result)

        prompt_text = result.get("prompt", "")
        result_image_b64 = None
        image_gen_error = None
        ref_used_name = None

        if generate_image and prompt_text:
            try:
                single_ref_bytes = None
                if effective_ref_folder:
                    ref_info = services.get_random_reference_image(effective_ref_folder)
                    if ref_info:
                        ref_file, single_ref_bytes = ref_info
                        ref_used_name = ref_file.name
                elif ref_bytes:
                    single_ref_bytes = ref_bytes
                    ref_used_name = "reference.jpg"

                gen_bytes = await services.generate_image_openai(
                    prompt=prompt_text,
                    api_key=effective_api_key,
                    model=effective_img_model,
                    quality=effective_img_quality,
                    base_url=effective_base_url,
                    timeout_seconds=min(config.timeout_seconds, 300.0),
                    reference_image_bytes=single_ref_bytes,
                    reference_image_filename=ref_used_name or "reference.jpg",
                )
                b64_str = base64.b64encode(gen_bytes).decode("utf-8")
                result_image_b64 = f"data:image/png;base64,{b64_str}"
            except Exception as img_exc:
                image_gen_error = str(img_exc)

        prompt_title = result.get("title", "")
        slug_text = result.get("slug", "") or services.generate_slugs_from_title_text(prompt_title)

        return JSONResponse({
            "title": prompt_title,
            "slug": slug_text,
            "prompt": prompt_text,
            "style": result.get("style", ""),
            "raw_output": result.get("raw_output", ""),
            "aspect_ratio": result.get("aspect_ratio", "4:5"),
            "width": result.get("width", 0),
            "height": result.get("height", 0),
            "filename": file.filename or "image",
            "ref_image": ref_used_name,
            "result_image_b64": result_image_b64,
            "image_error": image_gen_error,
        })
    except services.ImageToPromptError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/tools/image-to-prompt/save-defaults", name="image-to-prompt-save-defaults")
@router.post("/image-to-prompt/save-defaults", name="image-to-prompt-save-defaults-direct")
async def image_to_prompt_save_defaults(
    provider: str = Form(services.DEFAULT_PROVIDER),
    model: str = Form("qwen3.8:latest"),
    language: str = Form("pt-BR"),
    prompt: str = Form(""),
    character_desc: str = Form(""),
    aspect_ratio_mode: str = Form("none"),
    target_aspect_ratio: str = Form("4:5"),
    seo_keywords: str = Form(""),
    generate_image: bool = Form(False),
    image_model: str = Form(services.DEFAULT_IMAGE_MODEL),
    image_quality: str = Form(services.DEFAULT_IMAGE_QUALITY),
    reference_folder: str = Form(""),
    openai_api_key: str = Form(""),
    openai_base_url: str = Form(""),
):
    """Save current descriptions and options as application defaults."""
    try:
        sys_block = settings_store.get_block("system")
        blocks_to_save: dict[str, dict] = {
            "image_to_prompt": {
                "default_provider": provider.strip().lower() or services.DEFAULT_PROVIDER,
                "default_model": model.strip() or services.DEFAULT_MODEL,
                "default_language": language.strip() or "pt-BR",
                "system_prompt": prompt.strip() or services.DEFAULT_SYSTEM_PROMPT,
                "aspect_ratio_mode": aspect_ratio_mode.strip() or services.DEFAULT_ASPECT_RATIO_MODE,
                "target_aspect_ratio": target_aspect_ratio.strip() or services.DEFAULT_TARGET_ASPECT_RATIO,
                "seo_keywords": seo_keywords.strip(),
                "generate_image": generate_image,
                "image_model": image_model.strip() or services.DEFAULT_IMAGE_MODEL,
                "image_quality": image_quality.strip() or services.DEFAULT_IMAGE_QUALITY,
                "reference_folder": reference_folder.strip(),
            }
        }
        if character_desc.strip():
            blocks_to_save["image_to_prompt"]["character_description"] = character_desc.strip()
        if openai_api_key.strip() or openai_base_url.strip():
            blocks_to_save["system"] = {
                **sys_block,
                "openai_api_key": openai_api_key.strip() or sys_block.get("openai_api_key", ""),
                "openai_base_url": openai_base_url.strip() or sys_block.get("openai_base_url", services.DEFAULT_OPENAI_BASE_URL),
            }
        settings_store.settings_store.save_blocks(blocks_to_save)
        return JSONResponse({"status": "ok", "message": "Đã lưu cấu hình làm mặc định thành công!"})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Không thể lưu cấu hình: {exc}")


@router.post("/tools/image-to-prompt/rename", name="image-to-prompt-rename")
@router.post("/image-to-prompt/rename", name="image-to-prompt-rename-direct")
async def image_to_prompt_rename(
    folder: str = Form(..., description="Đường dẫn thư mục chứa ảnh cần đổi tên"),
    recursive: bool = Form(False),
):
    """Step 1 helper: Rename all images in folder to image-1.ext, image-2.ext..."""
    if not folder or not folder.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập đường dẫn thư mục.")

    folder_path = Path(folder.strip()).expanduser()
    if not folder_path.is_dir():
        raise HTTPException(status_code=400, detail=f"Thư mục không tồn tại: {folder_path}")

    try:
        renamed = services.rename_images_to_standard_format(folder_path, recursive=recursive)
        return JSONResponse({
            "status": "ok",
            "message": f"Đã đổi tên thành công {len(renamed)} file ảnh theo định dạng image-1, image-2...",
            "count": len(renamed),
            "files": renamed,
        })
    except services.ImageToPromptError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi khi đổi tên: {exc}")


@router.post("/tools/image-to-prompt/process", name="image-to-prompt-process-tools")
@router.post("/image-to-prompt/process", name="image-to-prompt-process")
async def image_to_prompt_process(
    folder: str = Form(..., description="Thư mục chứa ảnh"),
    reference_face: Optional[UploadFile] = File(None, description="Ảnh mặt tham chiếu áp dụng cho cả thư mục (tùy chọn)"),
    provider: str = Form(""),
    model: str = Form(services.DEFAULT_MODEL),
    prompt: str = Form(""),
    language: str = Form("pt-BR"),
    character_desc: str = Form(""),
    aspect_ratio_mode: str = Form(""),
    target_aspect_ratio: str = Form("4:5"),
    seo_keywords: str = Form(""),
    auto_rename: bool = Form(True, description="Tự động đổi tên ảnh thành image-1.ext, image-2.ext... trước khi gọi Ollama"),
    generate_image: bool = Form(False, description="Tạo ảnh với OpenAI API từ prompt sinh ra"),
    image_model: str = Form(""),
    image_quality: str = Form(""),
    reference_folder: str = Form(""),
    openai_api_key: str = Form(""),
    openai_base_url: str = Form(""),
    overwrite: bool = Form(False),
    recursive: bool = Form(False),
):
    """Process all images in the folder, saving reverse prompt as .txt alongside each image."""
    if not folder or not folder.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập đường dẫn thư mục.")

    folder_path = Path(folder.strip()).expanduser()
    if not folder_path.is_dir():
        raise HTTPException(status_code=400, detail=f"Thư mục không tồn tại: {folder_path}")

    files = services.scan_image_files(folder_path, recursive=recursive)
    if not files:
        raise HTTPException(
            status_code=400,
            detail=f"Không tìm thấy hình ảnh nào ({', '.join(services.SUPPORTED_EXTENSIONS)}) trong thư mục {folder_path}",
        )

    ref_bytes = await reference_face.read() if reference_face else None
    if ref_bytes and len(ref_bytes) == 0:
        ref_bytes = None

    (
        def_model,
        default_prompt,
        default_language,
        def_char,
        def_ar,
        def_target_ar,
        default_timeout,
        def_gen_img,
        def_img_model,
        def_img_quality,
        def_ref_folder,
        def_openai_key,
        def_openai_url,
        def_seo_keywords,
    ) = _get_configured_defaults()

    def_provider, def_deepseek_key, def_deepseek_url = _get_provider_and_deepseek_defaults()
    effective_provider = provider.strip().lower() or def_provider
    effective_api_key = openai_api_key.strip() or def_openai_key
    effective_base_url = openai_base_url.strip() or def_openai_url
    effective_img_model = image_model.strip() or def_img_model
    effective_img_quality = image_quality.strip() or def_img_quality
    effective_ref_folder = reference_folder.strip() or def_ref_folder
    effective_seo_keywords = seo_keywords.strip() or def_seo_keywords

    config = services.PromptConfig(
        provider=effective_provider,
        deepseek_api_key=def_deepseek_key,
        deepseek_base_url=def_deepseek_url,
        model=model.strip() or def_model,
        prompt=prompt.strip() or default_prompt,
        language=language.strip() or default_language,
        character_description=character_desc.strip() if character_desc.strip() else def_char,
        aspect_ratio_mode=aspect_ratio_mode.strip() if aspect_ratio_mode.strip() else def_ar,
        target_aspect_ratio=target_aspect_ratio.strip() if target_aspect_ratio.strip() else def_target_ar,
        timeout_seconds=default_timeout,
        overwrite=overwrite,
        reference_face_bytes=ref_bytes,
        generate_image=generate_image,
        image_model=effective_img_model,
        image_quality=effective_img_quality,
        reference_folder=effective_ref_folder,
        openai_api_key=effective_api_key,
        openai_base_url=effective_base_url,
        seo_keywords=effective_seo_keywords,
    )

    async def event_stream():
        def line(obj: dict) -> str:
            return json.dumps(obj, ensure_ascii=False) + "\n"

        current_files = files

        # Step 1: Rename images to standard image-1.ext, image-2.ext... if auto_rename is True
        if auto_rename:
            try:
                renamed_records = services.rename_images_to_standard_format(folder_path, recursive=recursive)
                if renamed_records:
                    yield line({
                        "type": "rename_done",
                        "renamed_count": len(renamed_records),
                        "message": f"Step 1: Đã đổi tên thành công {len(renamed_records)} ảnh thành image-1.ext, image-2.ext...",
                        "records": renamed_records,
                    })
                    # Re-scan newly renamed files
                    current_files = services.scan_image_files(folder_path, recursive=recursive)
            except Exception as r_err:
                yield line({
                    "type": "rename_warning",
                    "error": f"Cảnh báo Step 1 đổi tên: {r_err}. Tiếp tục xử lý với tên file hiện tại.",
                })

        total = len(current_files)
        yield line({
            "type": "start",
            "total": total,
            "folder": str(folder_path),
            "generate_image": generate_image,
            "image_model": effective_img_model if generate_image else None,
        })

        ok = skipped = failed = 0
        last_error = None
        article_items: list[dict] = []

        for index, img_path in enumerate(current_files):
            # Signal image processing started (Step 2 & optional Step 3)
            yield line({
                "type": "file_start",
                "index": index + 1,
                "total": total,
                "file": str(img_path),
                "filename": img_path.name,
                "generate_image": generate_image,
            })

            # Process image with Ollama and save .txt (and optional Step 3: OpenAI image generation)
            result = await services.process_image_file(img_path, config)
            st = result.get("status")

            article_item = services.article_item_from_result(result, folder_path)
            if article_item:
                article_items.append(article_item)

            if st == "ok":
                ok += 1
                yield line({"type": "file_done", "index": index + 1, "total": total, **result})
            elif st == "skipped":
                skipped += 1
                yield line({"type": "file_skipped", "index": index + 1, "total": total, **result})
            else:
                failed += 1
                last_error = result.get("error")
                yield line({"type": "file_error", "index": index + 1, "total": total, **result})

        article_path = None
        article_error = None
        try:
            written = services.write_article_file(article_items, folder_path)
            article_path = str(written) if written else None
        except Exception as a_err:
            article_error = f"Không thể ghi file article: {a_err}"

        yield line({
            "type": "done",
            "article_file": article_path,
            "article_count": len(article_items),
            "article_error": article_error,
            "total": total,
            "ok": ok,
            "skipped": skipped,
            "failed": failed,
            "folder": str(folder_path),
            "last_error": last_error if failed > 0 else None,
        })

    return StreamingResponse(event_stream(), media_type="application/x-ndjson; charset=utf-8")
