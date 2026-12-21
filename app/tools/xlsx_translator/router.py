"""Router for the XLSX Translator tool.

GET  /tools/xlsx-translator                  — UI page
GET  /tools/xlsx-translator/models           — models available on local Ollama
POST /tools/xlsx-translator/translate        — upload .xlsx, translate Sheet 1 Col 1 -> Col 2, return .xlsx download
POST /tools/xlsx-translator/translate-stream — stream NDJSON progress events, then expose download URL
GET  /tools/xlsx-translator/download/{job_id} — download completed .xlsx from a stream job
"""
import asyncio
import json
import logging
import time
import uuid
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.core.logger import api_logger
from app.core.templates import templates
from app.tools.xlsx_translator import services

logger = logging.getLogger(__name__)
router = APIRouter()

# Target languages offered in the form: code -> (label, filename suffix)
# Vietnamese is first and default as requested.
LANGUAGES = {
    "vi": ("Tiếng Việt", "vi"),
    "en": ("English", "en"),
    "ja": ("Tiếng Nhật", "ja"),
    "ko": ("Tiếng Hàn", "ko"),
    "zh": ("Tiếng Trung", "zh"),
    "fr": ("Tiếng Pháp", "fr"),
    "de": ("Tiếng Đức", "de"),
    "es": ("Tiếng Tây Ban Nha", "es"),
    "pt-BR": ("Tiếng Bồ Đào Nha - Brazil", "pt-br"),
}

# Ephemeral in-memory store for streamed translation downloads (TTL 30 min)
_JOB_RESULTS: dict[str, tuple[float, str, bytes]] = {}
_JOB_TTL_SECONDS = 1800


def _cleanup_expired_jobs() -> None:
    now = time.monotonic()
    expired = [jid for jid, (ts, _, _) in _JOB_RESULTS.items() if now - ts > _JOB_TTL_SECONDS]
    for jid in expired:
        _JOB_RESULTS.pop(jid, None)


def _build_output_filename(original_name: str, target_code: str) -> str:
    stem = (original_name or "translated").replace("\\", "/").rsplit("/", 1)[-1]
    if stem.lower().endswith(".xlsx"):
        stem = stem[:-5]
    return f"{stem}.{target_code}.xlsx"


def _content_disposition_header(filename: str) -> str:
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii") or "translated.xlsx"
    encoded = quote(filename)
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


@router.get("/xlsx-translator", name="xlsx-translator")
async def xlsx_translator_page(request: Request):
    return templates.TemplateResponse(
        request,
        "tools/xlsx_translator.html",
        {
            "active_tool": "xlsx-translator",
            "languages": LANGUAGES,
            "default_model": services.DEFAULT_MODEL,
        },
    )


@router.get("/xlsx-translator/models", name="xlsx-translator-models")
async def xlsx_translator_models() -> JSONResponse:
    """List models available on the local Ollama instance."""
    try:
        models = await services.list_ollama_models()
    except services.XLSXTranslationError:
        return JSONResponse(
            {"online": False, "models": [], "default": services.DEFAULT_MODEL}
        )
    return JSONResponse(
        {"online": True, "models": models, "default": services.DEFAULT_MODEL}
    )


@router.post("/xlsx-translator/translate", name="xlsx-translator-translate")
async def xlsx_translator_translate(
    file: UploadFile = File(..., description="File Excel .xlsx"),
    model: str = Form(services.DEFAULT_MODEL),
    target: str = Form("vi"),
    skip_header: bool = Form(False),
):
    """Translate Sheet 1 Column 1 -> Column 2 and return the .xlsx download."""
    fname = file.filename or "workbook.xlsx"
    if not fname.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ định dạng file .xlsx.")
    if target not in LANGUAGES:
        raise HTTPException(status_code=400, detail=f"Ngôn ngữ đích không hợp lệ: {target}")
    if not model or not model.strip():
        raise HTTPException(status_code=400, detail="Tên model không được để trống.")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống — không có nội dung để dịch.")

    target_language, target_code = LANGUAGES[target]
    config = services.XLSXTranslationConfig(
        model=model.strip(),
        target_language=target_language,
        target_code=target_code,
        skip_header=skip_header,
    )

    try:
        out_bytes, _stats = await services.translate_workbook_bytes(raw, config)
    except services.XLSXTranslationError as exc:
        api_logger.error(f"[xlsx-translator] Dịch thất bại cho '{fname}': {exc}", exc_info=True)
        raise HTTPException(status_code=400 if "Excel" in str(exc) or "cột 1" in str(exc) else 502, detail=str(exc))
    except Exception as exc:
        api_logger.error(f"[xlsx-translator] Lỗi không xác định cho '{fname}': {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Lỗi khi dịch file: {exc}")

    out_name = _build_output_filename(fname, target_code)
    return Response(
        content=out_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition_header(out_name)},
    )


@router.post("/xlsx-translator/translate-stream", name="xlsx-translator-translate-stream")
async def xlsx_translator_translate_stream(
    file: UploadFile = File(..., description="File Excel .xlsx"),
    model: str = Form(services.DEFAULT_MODEL),
    target: str = Form("vi"),
    skip_header: bool = Form(False),
):
    """Translate Sheet 1 Column 1 -> Column 2 while streaming NDJSON progress events."""
    fname = file.filename or "workbook.xlsx"
    if not fname.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ định dạng file .xlsx.")
    if target not in LANGUAGES:
        raise HTTPException(status_code=400, detail=f"Ngôn ngữ đích không hợp lệ: {target}")
    if not model or not model.strip():
        raise HTTPException(status_code=400, detail="Tên model không được để trống.")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File trống — không có nội dung để dịch.")

    target_language, target_code = LANGUAGES[target]
    config = services.XLSXTranslationConfig(
        model=model.strip(),
        target_language=target_language,
        target_code=target_code,
        skip_header=skip_header,
    )
    out_name = _build_output_filename(fname, target_code)

    async def event_stream():
        queue: asyncio.Queue[dict] = asyncio.Queue()

        async def on_progress(done_rows: int, total_rows: int, chunk_idx: int, total_chunks: int) -> None:
            await queue.put(
                {
                    "type": "progress",
                    "done_rows": done_rows,
                    "total_rows": total_rows,
                    "chunk": chunk_idx,
                    "total_chunks": total_chunks,
                }
            )

        async def run_job() -> None:
            try:
                out_bytes, stats = await services.translate_workbook_bytes(
                    raw, config, progress=on_progress
                )
                _cleanup_expired_jobs()
                job_id = uuid.uuid4().hex
                _JOB_RESULTS[job_id] = (time.monotonic(), out_name, out_bytes)
                await queue.put(
                    {
                        "type": "done",
                        "job_id": job_id,
                        "filename": out_name,
                        "download_url": f"/tools/xlsx-translator/download/{job_id}",
                        "stats": stats,
                    }
                )
            except Exception as exc:
                api_logger.error(f"[xlsx-translator] Stream dịch thất bại cho '{fname}': {exc}", exc_info=True)
                await queue.put({"type": "error", "error": str(exc)})

        yield json.dumps({"type": "start", "filename": fname}, ensure_ascii=False) + "\n"
        task = asyncio.create_task(run_job())

        try:
            while True:
                event = await queue.get()
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] in ("done", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")


@router.get("/xlsx-translator/download/{job_id}", name="xlsx-translator-download")
async def xlsx_translator_download(job_id: str):
    """Download the translated .xlsx file produced by a stream job."""
    _cleanup_expired_jobs()
    entry = _JOB_RESULTS.get(job_id)
    if not entry:
        raise HTTPException(status_code=404, detail="File kết quả không tồn tại hoặc đã hết hạn.")
    _ts, out_name, out_bytes = entry
    return Response(
        content=out_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition_header(out_name)},
    )
