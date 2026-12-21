"""Core service: XLSX Column 1 -> Column 2 translation via local Ollama.

Pipeline
--------
1. Load an ``.xlsx`` workbook from bytes (or file path) using ``openpyxl``.
2. Read Sheet 1 (``wb.worksheets[0]``), Column 1 (Column A).
3. Split non-empty text cells into chunks (default 25 rows/chunk) so the
   model's context window is never exceeded.
4. Send each chunk as ``[{"id": <row_num>, "text": "..."}, ...]`` to Ollama
   (``POST /api/chat``) with a system prompt that auto-detects the source
   language of each row independently and translates to Vietnamese (or the
   configured target language).
5. Parse the JSON response (with markdown-fence / bracket fallbacks),
   recover partial results, retry missing rows, bisect failing chunks, and
   write each translation into Column 2 (Column B) of Sheet 1.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional, Sequence

import aiohttp
import openpyxl

from app.core import settings_store
from app.core.config import get_ollama_base_url, get_ollama_timeout
from app.core.logger import api_logger

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants / defaults
# ---------------------------------------------------------------------------

DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "translategemma:4b"
DEFAULT_CHUNK_SIZE = 25
DEFAULT_MAX_RETRIES = 2
DEFAULT_TIMEOUT_SECONDS = 600.0

SYSTEM_PROMPT_TEMPLATE = (
    "Bạn là trình dịch thuật đa ngôn ngữ chuyên nghiệp. "
    "Với mỗi phần tử trong mảng JSON đầu vào, hãy TỰ ĐỘNG PHÁT HIỆN ngôn ngữ nguồn của 'text' "
    "(mỗi dòng có thể thuộc một ngôn ngữ khác nhau như tiếng Anh, Bồ Đào Nha, Pháp, Tây Ban Nha, "
    "Đức, Hungary, Indonesia, Nhật, Hàn, Trung, Việt, v.v.) và dịch chính xác, tự nhiên sang {target_language}. "
    "Nếu 'text' đã là {target_language} hoặc là mã số/ký hiệu thuần túy, hãy giữ nguyên hợp lý. "
    "Giữ nguyên cấu trúc JSON và id, không giải thích, không thêm lời chào, không bọc markdown thừa. "
    "Trả về DUY NHẤT một mảng JSON gồm các đối tượng "
    '{{"id": <số nguyên>, "text": "<bản dịch>"}} — id giữ nguyên, '
    "trật tự giữ nguyên, số lượng phần tử bằng với đầu vào."
)

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(\[.*?\]|\{.*?\})\s*```", re.DOTALL)
_PURE_NUMERIC_RE = re.compile(r"^[\d\s.,+\-*/%:=()]+$")

# (done_rows, total_rows, chunk_idx, total_chunks)
ProgressCallback = Callable[[int, int, int, int], Awaitable[None] | None]


class XLSXTranslationError(RuntimeError):
    """Base error for the XLSX translation pipeline."""


class XLSXFormatError(XLSXTranslationError):
    """The model returned a payload that could not be parsed/validated."""


@dataclass
class XLSXTranslationConfig:
    """Runtime knobs for an XLSX translation run."""

    base_url: str = ""
    model: str = DEFAULT_MODEL
    target_language: str = "tiếng Việt"
    target_code: str = "vi"
    chunk_size: int = DEFAULT_CHUNK_SIZE
    max_retries: int = DEFAULT_MAX_RETRIES
    timeout_seconds: float = 0.0
    temperature: float = 0.2
    skip_header: bool = False

    def __post_init__(self) -> None:
        if not self.base_url:
            self.base_url = get_ollama_base_url()
        if not self.timeout_seconds or self.timeout_seconds <= 0:
            self.timeout_seconds = get_ollama_timeout()
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")


# ---------------------------------------------------------------------------
# Ollama model discovery
# ---------------------------------------------------------------------------


async def list_ollama_models(
    base_url: str | None = None,
    timeout_seconds: float = 5.0,
) -> list[str]:
    """Return sorted model names available on local Ollama (GET /api/tags)."""
    resolved_base = (base_url or get_ollama_base_url()).rstrip("/")
    url = f"{resolved_base}/api/tags"
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        raise XLSXTranslationError(
            f"Không liên hệ được Ollama tại {resolved_base}: {exc}"
        ) from exc

    models = data.get("models")
    if not isinstance(models, list):
        raise XLSXTranslationError("Phản hồi /api/tags từ Ollama không đúng định dạng.")
    names = [m["name"] for m in models if isinstance(m, dict) and m.get("name")]
    return sorted(names)


# ---------------------------------------------------------------------------
# Prompt building & JSON extraction
# ---------------------------------------------------------------------------


def _build_system_prompt(config: XLSXTranslationConfig) -> str:
    """Build system prompt, allowing override via settings_store."""
    template = (
        settings_store.get_field("xlsx_translator", "system_prompt", SYSTEM_PROMPT_TEMPLATE)
        or SYSTEM_PROMPT_TEMPLATE
    )
    return template.replace("{target_language}", config.target_language)


def _build_user_message(
    config: XLSXTranslationConfig,
    chunk: Sequence[tuple[int, str]],
    strict: bool = False,
) -> str:
    """Serialize ``[(row_id, text), ...]`` into the JSON array payload."""
    payload = [{"id": row_id, "text": text} for row_id, text in chunk]
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    if strict:
        return (
            "Lần trả về trước không hợp lệ. Dịch lại và trả về DUY NHẤT mảng "
            "JSON thuần (không markdown, không chú thích, không văn bản thừa). "
            'Mỗi phần tử đúng dạng {"id": <số>, "text": "<bản dịch>"}. '
            "Dữ liệu cần dịch:\n" + body
        )
    return (
        "Tự động phát hiện ngôn ngữ của từng 'text' và dịch sang "
        f"{config.target_language}. Trả về lại đúng mảng JSON với id không đổi "
        "(chỉ thay 'text' bằng bản dịch):\n" + body
    )


def _coerce_to_list(data: Any) -> list[dict[str, Any]] | None:
    if isinstance(data, dict):
        for key in ("translations", "items", "result", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data] if "id" in data and "text" in data else None
    if not isinstance(data, list):
        return None
    cleaned = [item for item in data if isinstance(item, dict) and "id" in item]
    return cleaned or None


def _extract_json(raw: str) -> list[dict[str, Any]]:
    """Best-effort extraction of the JSON array from Ollama output."""
    text = (raw or "").strip()
    if not text:
        raise XLSXFormatError("Empty response from Ollama")

    candidates: list[str] = [text]

    fence = _FENCE_RE.search(text)
    if fence:
        candidates.append(fence.group(1))

    start, end = text.find("["), text.rfind("]")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        coerced = _coerce_to_list(data)
        if coerced is not None:
            return coerced
        last_error = XLSXFormatError("Parsed JSON is not a list of {id, text}")

    raise XLSXFormatError(
        f"Could not extract a JSON array from model output "
        f"(last error: {last_error}). Raw head: {text[:200]!r}"
    )


def _extract_valid_translations(
    parsed: list[dict[str, Any]], expected_ids: Sequence[int]
) -> tuple[dict[int, str], list[int]]:
    result: dict[int, str] = {}
    for item in parsed:
        try:
            key = int(item["id"])
        except (TypeError, ValueError):
            continue
        value = item.get("text")
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()

    missing = [i for i in expected_ids if i not in result]
    return result, missing


# ---------------------------------------------------------------------------
# Ollama chat + chunked translation with partial recovery & bisection
# ---------------------------------------------------------------------------


async def _ollama_chat(
    session: aiohttp.ClientSession,
    config: XLSXTranslationConfig,
    system_prompt: str,
    user_message: str,
) -> str:
    """One non-streaming POST /api/chat call."""
    url = config.base_url.rstrip("/") + "/api/chat"
    payload = {
        "model": config.model,
        "stream": False,
        "system": system_prompt,
        "temperature": config.temperature,
        "messages": [{"role": "user", "content": user_message}],
    }
    timeout = aiohttp.ClientTimeout(total=config.timeout_seconds)
    async with session.post(url, json=payload, timeout=timeout) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise XLSXTranslationError(f"Ollama HTTP {resp.status} at {url}: {body[:500]}")
        data = await resp.json()

    content = (data.get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise XLSXFormatError(f"Ollama returned no message content: {str(data)[:300]}")
    return content


async def translate_chunk(
    session: aiohttp.ClientSession,
    config: XLSXTranslationConfig,
    chunk: Sequence[tuple[int, str]],
) -> dict[int, str]:
    """Translate one chunk of ``(row_id, text)`` with retries & bisection."""
    if not chunk:
        return {}

    system_prompt = _build_system_prompt(config)
    remaining_items = list(chunk)
    collected: dict[int, str] = {}

    attempt = 0
    while remaining_items and attempt <= config.max_retries:
        expected_ids = [row_id for row_id, _ in remaining_items]
        user_message = _build_user_message(config, remaining_items, strict=attempt > 0)
        try:
            raw = await _ollama_chat(session, config, system_prompt, user_message)
            parsed = _extract_json(raw)
            valid, missing_ids = _extract_valid_translations(parsed, expected_ids)
            collected.update(valid)

            if not missing_ids:
                return collected

            if valid:
                logger.info(
                    f"[xlsx-translator] Chunk (rows {expected_ids[0]}-{expected_ids[-1]}): "
                    f"đã dịch {len(valid)}/{len(expected_ids)} dòng, tiếp tục {len(missing_ids)} dòng còn thiếu"
                )
                missing_set = set(missing_ids)
                remaining_items = [item for item in remaining_items if item[0] in missing_set]
            else:
                attempt += 1
                if attempt <= config.max_retries:
                    await asyncio.sleep(1.0 * attempt)
        except (XLSXFormatError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning(
                f"[xlsx-translator] Chunk (rows {expected_ids[0]}-{expected_ids[-1]}) lần {attempt + 1} lỗi: {exc}"
            )
            attempt += 1
            if attempt <= config.max_retries:
                await asyncio.sleep(1.0 * attempt)

    if len(remaining_items) > 1:
        mid = len(remaining_items) // 2
        first_half = await translate_chunk(session, config, remaining_items[:mid])
        second_half = await translate_chunk(session, config, remaining_items[mid:])
        collected.update(first_half)
        collected.update(second_half)
        return collected

    for row_id, orig_text in remaining_items:
        if row_id not in collected:
            api_logger.warning(
                f"[xlsx-translator] Dòng {row_id} giữ nguyên bản gốc do model không dịch: {orig_text[:60]!r}"
            )
            collected[row_id] = orig_text

    return collected


# ---------------------------------------------------------------------------
# Workbook processing (Sheet 1, Col 1 -> Col 2)
# ---------------------------------------------------------------------------


def _chunk_items(
    items: Sequence[tuple[int, str]], chunk_size: int
) -> list[list[tuple[int, str]]]:
    return [list(items[i : i + chunk_size]) for i in range(0, len(items), chunk_size)]


def extract_sheet1_rows(
    wb: openpyxl.Workbook, skip_header: bool = False
) -> tuple[list[tuple[int, str]], dict[int, str], int]:
    """Read Sheet 1 Column 1 and partition into translatable rows & passthrough rows.

    Returns ``(to_translate, passthrough_map, total_non_empty)``.
    Purely numeric/punctuation cells are placed in ``passthrough_map`` so we
    preserve them in Column 2 without wasting an LLM call.
    """
    if not wb.worksheets:
        raise XLSXTranslationError("File Excel không có sheet nào.")

    ws = wb.worksheets[0]
    start_row = 2 if skip_header else 1
    to_translate: list[tuple[int, str]] = []
    passthrough: dict[int, str] = {}
    total_non_empty = 0

    for row_idx in range(start_row, ws.max_row + 1):
        val = ws.cell(row=row_idx, column=1).value
        if val is None:
            continue
        text = str(val).strip()
        if not text:
            continue
        total_non_empty += 1
        if isinstance(val, (int, float)) or _PURE_NUMERIC_RE.fullmatch(text):
            passthrough[row_idx] = text
        else:
            to_translate.append((row_idx, text))

    return to_translate, passthrough, total_non_empty


async def translate_workbook_bytes(
    raw_bytes: bytes,
    config: XLSXTranslationConfig | None = None,
    progress: Optional[ProgressCallback] = None,
) -> tuple[bytes, dict[str, int]]:
    """Translate Sheet 1 Column 1 -> Column 2 of an ``.xlsx`` file in memory.

    Returns ``(output_xlsx_bytes, stats)``.
    """
    if not raw_bytes:
        raise XLSXTranslationError("File trống — không có dữ liệu Excel để dịch.")

    config = config or XLSXTranslationConfig()

    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise XLSXTranslationError(f"Không đọc được file Excel (.xlsx): {exc}") from exc

    to_translate, passthrough, total_non_empty = extract_sheet1_rows(
        wb, skip_header=config.skip_header
    )
    if total_non_empty == 0:
        raise XLSXTranslationError("Sheet 1 cột 1 không có dữ liệu nào để dịch.")

    ws = wb.worksheets[0]
    translations: dict[int, str] = dict(passthrough)

    chunks = _chunk_items(to_translate, config.chunk_size)
    done_rows = len(passthrough)
    total_rows = total_non_empty

    if chunks:
        connector = aiohttp.TCPConnector(limit=0)
        async with aiohttp.ClientSession(connector=connector) as session:
            for idx, chunk in enumerate(chunks, start=1):
                chunk_result = await translate_chunk(session, config, chunk)
                translations.update(chunk_result)
                done_rows += len(chunk)
                if progress:
                    maybe_coro = progress(done_rows, total_rows, idx, len(chunks))
                    if asyncio.iscoroutine(maybe_coro):
                        await maybe_coro
    elif progress:
        maybe_coro = progress(done_rows, total_rows, 0, 0)
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

    # Write translations into Column 2 (Column B) of Sheet 1
    for row_idx, translated_text in translations.items():
        ws.cell(row=row_idx, column=2).value = translated_text

    # Give Column B a readable width if it's unset or very narrow
    col_b_dim = ws.column_dimensions["B"]
    if col_b_dim.width is None or col_b_dim.width < 32:
        col_b_dim.width = 36

    out_buf = io.BytesIO()
    wb.save(out_buf)
    out_buf.seek(0)

    stats = {
        "total_rows": total_non_empty,
        "translated_rows": len(to_translate),
        "passthrough_rows": len(passthrough),
    }
    return out_buf.getvalue(), stats
