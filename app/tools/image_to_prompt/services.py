"""Core services for Image to Prompt (Reverse Prompt) tool using local Ollama vision models."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional

import aiohttp
from PIL import Image

DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3.8:latest"
DEFAULT_TIMEOUT_SECONDS = 1200.0  # 20 phút (20 * 60s)
DEFAULT_CHARACTER_DESC = ""
DEFAULT_ASPECT_RATIO_MODE = "none"
DEFAULT_TARGET_ASPECT_RATIO = "4:5"

# AI Provider configuration for Image-to-Prompt
SUPPORTED_PROVIDERS = [
    ("ollama", "Ollama (Local Vision)"),
    ("deepseek", "DeepSeek API"),
]
DEFAULT_PROVIDER = "ollama"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
SUPPORTED_DEEPSEEK_MODELS = [
    ("deepseek-chat", "deepseek-chat (Mặc định)"),
    ("deepseek-reasoner", "deepseek-reasoner"),
]

# OpenAI Image Generation configuration
SUPPORTED_IMAGE_MODELS = [
    ("gpt-image-2.5-flare", "gpt-image-2.5-flare (Mặc định)"),
    ("gpt-image-2.6-flare", "gpt-image-2.6-flare"),
    ("gpt-image-2.6-sunburst", "gpt-image-2.6-sunburst"),
    ("gpt-image-2.5-sunburst", "gpt-image-2.5-sunburst"),
]
IMAGE_MODEL_NAMES = [m[0] for m in SUPPORTED_IMAGE_MODELS]
DEFAULT_IMAGE_MODEL = "gpt-image-2.5-flare"

SUPPORTED_IMAGE_QUALITIES = [
    ("medium", "medium (Mặc định)"),
    ("low", "low"),
    ("high", "high"),
]
IMAGE_QUALITY_NAMES = [q[0] for q in SUPPORTED_IMAGE_QUALITIES]
DEFAULT_IMAGE_QUALITY = "medium"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

STANDARD_RATIOS = [
    (1, 1, "1:1"),
    (16, 9, "16:9"),
    (9, 16, "9:16"),
    (4, 3, "4:3"),
    (3, 4, "3:4"),
    (3, 2, "3:2"),
    (2, 3, "2:3"),
    (4, 5, "4:5"),
    (5, 4, "5:4"),
    (21, 9, "21:9"),
    (9, 21, "9:21"),
]

PROMPT_LANGUAGES = {
    "pt-BR": "Português - Brasil (Tiếng Bồ Đào Nha - Brazil)",
    "en": "English",
    "vi": "Vietnamese (Tiếng Việt)",
    "ja": "Japanese (Tiếng Nhật)",
    "ko": "Korean (Tiếng Hàn)",
    "zh": "Chinese (Tiếng Trung)",
    "fr": "French (Tiếng Pháp)",
    "de": "German (Tiếng Đức)",
    "es": "Spanish (Tiếng Tây Ban Nha)",
}

PROMPT_LANG_NAMES = {
    "pt-BR": "Portuguese (Brazil)",
    "en": "English",
    "vi": "Vietnamese",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}

DEFAULT_SYSTEM_PROMPT = ""

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tiff"}


class ImageToPromptError(RuntimeError):
    """Base error for the image to prompt pipeline."""


def detect_image_dimensions_and_ratio(image_bytes: bytes) -> tuple[int, int, str]:
    """Detect image width, height, and closest standard aspect ratio string (e.g. '16:9', '1:1')."""
    if not image_bytes:
        return 0, 0, "1:1"
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
    except Exception:
        return 0, 0, "1:1"

    if w <= 0 or h <= 0:
        return 0, 0, "1:1"

    ratio_val = w / h
    best_ratio = "1:1"
    min_diff = float("inf")
    for rw, rh, name in STANDARD_RATIOS:
        target = rw / rh
        diff = abs(ratio_val - target)
        if diff < min_diff:
            min_diff = diff
            best_ratio = name

    # If the ratio deviates notably from standard ratios, calculate reduced fraction or decimal
    if min_diff > 0.08:
        g = math.gcd(w, h)
        rw, rh = w // g, h // g
        if rw <= 30 and rh <= 30:
            best_ratio = f"{rw}:{rh}"
        else:
            best_ratio = f"{round(ratio_val, 2)}:1"

    return w, h, best_ratio


def apply_aspect_ratio_to_prompt(prompt: str, aspect_ratio: str, mode: str = "both") -> str:
    """Append or correct aspect ratio tags/descriptions in the prompt based on mode."""
    if not prompt or not aspect_ratio or mode == "none":
        return prompt

    cleaned = prompt.strip()
    ar_tag = f"--ar {aspect_ratio}"
    natural_tag = f"Aspect ratio: {aspect_ratio}"

    # If the prompt already has a mismatching --ar or Aspect ratio (e.g. model generated 2:3 instead of 4:5), replace it
    if re.search(r"--ar\s+\d+:\d+", cleaned, re.IGNORECASE):
        cleaned = re.sub(r"--ar\s+\d+:\d+", ar_tag, cleaned, flags=re.IGNORECASE)
    if re.search(r"aspect\s+ratio:\s*\d+:\d+", cleaned, re.IGNORECASE):
        cleaned = re.sub(r"aspect\s+ratio:\s*\d+:\d+", natural_tag, cleaned, flags=re.IGNORECASE)

    has_ar = bool(re.search(r"--ar\s+\d+:\d+", cleaned, re.IGNORECASE))
    has_natural = bool(re.search(r"aspect\s+ratio:\s*\d+:\d+", cleaned, re.IGNORECASE))

    if mode == "midjourney":
        if not has_ar:
            cleaned = f"{cleaned} {ar_tag}"
    elif mode == "natural":
        if not has_natural:
            cleaned = f"{cleaned}\n\n{natural_tag}."
    elif mode == "both":
        additions = []
        if not has_natural:
            additions.append(f"{natural_tag}.")
        if not has_ar:
            additions.append(ar_tag)
        if additions:
            cleaned = f"{cleaned} {' '.join(additions)}"

    return cleaned.strip()


@dataclass
class PromptConfig:
    """Runtime configuration for reverse prompt generation."""

    base_url: str = DEFAULT_OLLAMA_BASE_URL
    model: str = DEFAULT_MODEL
    prompt: str = DEFAULT_SYSTEM_PROMPT
    language: str = "pt-BR"
    character_description: str = ""
    aspect_ratio_mode: str = DEFAULT_ASPECT_RATIO_MODE
    target_aspect_ratio: str = DEFAULT_TARGET_ASPECT_RATIO
    temperature: float = 0.2
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    overwrite: bool = False
    reference_face_bytes: Optional[bytes] = None
    # Provider options ("ollama" | "deepseek")
    provider: str = DEFAULT_PROVIDER
    deepseek_api_key: str = ""
    deepseek_base_url: str = DEFAULT_DEEPSEEK_BASE_URL
    # OpenAI Image Generation options
    generate_image: bool = False
    image_model: str = DEFAULT_IMAGE_MODEL
    image_quality: str = DEFAULT_IMAGE_QUALITY
    reference_folder: str = ""
    openai_api_key: str = ""
    openai_base_url: str = DEFAULT_OPENAI_BASE_URL
    seo_keywords: str = ""


def prepare_prompt(
    prompt: str,
    language: str = "pt-BR",
    character_description: str = "",
    aspect_ratio: str = "",
    width: int = 0,
    height: int = 0,
    aspect_ratio_mode: str = "none",
    seo_keywords: str = "",
) -> str:
    """Only find and replace template variables in the prompt, with no additional text or guidelines appended."""
    p = prompt or DEFAULT_SYSTEM_PROMPT
    if not p:
        return ""

    lang_name = PROMPT_LANGUAGES.get(language, language)
    ar_val = aspect_ratio or "4:5"
    dim_str = f"{width}x{height}" if (width and height) else ""
    seo_clean = seo_keywords.strip()

    # 1. Output Language ({output_language} and alias {language})
    p = re.sub(r"\{\s*(?:output_language|language)\s*\}", lang_name, p, flags=re.IGNORECASE)

    # 2. Aspect Ratio ({aspect_ratio} and alias {ratio})
    p = re.sub(r"\{\s*(?:aspect_ratio|ratio)\s*\}", ar_val, p, flags=re.IGNORECASE)

    # 3. Dimensions / Resolution ({dimensions}, {resolution}, {width}, {height})
    p = re.sub(r"\{\s*(?:dimensions|resolution)\s*\}", dim_str or "auto", p, flags=re.IGNORECASE)
    p = re.sub(r"\{\s*width\s*\}", str(width) if width else "", p, flags=re.IGNORECASE)
    p = re.sub(r"\{\s*height\s*\}", str(height) if height else "", p, flags=re.IGNORECASE)

    # 4. Character description ({character_description})
    p = re.sub(r"\{\s*character_description\s*\}", character_description, p, flags=re.IGNORECASE)

    # 5. SEO Keywords ({seo_keywords}, {seo_keyword}, {keywords})
    p = re.sub(r"\{\s*(?:seo_keywords|seo_keyword|keywords)\s*\}", seo_clean, p, flags=re.IGNORECASE)

    return p


async def list_ollama_models(
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    timeout_seconds: float = 5.0,
) -> list[str]:
    """Return the names of models available on local Ollama instance (/api/tags)."""
    url = base_url.rstrip("/") + "/api/tags"
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        raise ImageToPromptError(f"Không kết nối được tới Ollama tại {base_url}: {exc}") from exc

    models = data.get("models")
    if not isinstance(models, list):
        raise ImageToPromptError("Phản hồi /api/tags từ Ollama không đúng định dạng.")
    names = [m["name"] for m in models if isinstance(m, dict) and m.get("name")]
    return sorted(names)


def scan_image_files(folder: str | Path, recursive: bool = False) -> list[Path]:
    """Scan and return all image files in the target folder.
    
    Excludes generated result images (<slug> or -result) and recognizes both:
    1. Images located directly in the folder
    2. Original images inside dedicated subfolders (e.g. image-1/image-1.jpg)
    """
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise ImageToPromptError(f"Thư mục không tồn tại: {root}")

    def is_generated_image(p: Path) -> bool:
        stem = p.stem.lower()
        if stem.endswith("-result"):
            return True
        parent = p.parent
        if parent != root:
            if p.stem != parent.name:
                for sibling in parent.iterdir():
                    if sibling.is_file() and sibling != p and sibling.suffix.lower() in SUPPORTED_EXTENSIONS:
                        if sibling.stem == parent.name or sibling.name.startswith("image-"):
                            return True
        return False

    files: list[Path] = []
    if recursive:
        for p in root.glob("**/*"):
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                if not is_generated_image(p):
                    files.append(p)
    else:
        for p in root.glob("*"):
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                if not p.stem.endswith("-result"):
                    files.append(p)
            elif p.is_dir():
                sub_imgs = []
                for sub_p in p.glob("*"):
                    if sub_p.is_file() and sub_p.suffix.lower() in SUPPORTED_EXTENSIONS and not is_generated_image(sub_p):
                        sub_imgs.append(sub_p)
                matching = [img for img in sub_imgs if img.stem == p.name or img.name.startswith("image-")]
                if matching:
                    files.append(matching[0])
                elif sub_imgs:
                    files.append(sub_imgs[0])

    def natural_sort_key(p: Path):
        return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", p.name)]

    return sorted(files, key=natural_sort_key)


def rename_images_to_standard_format(folder: str | Path, recursive: bool = False) -> list[dict[str, str]]:
    """Step 1: Rename all images in folder to image-1.ext, image-2.ext...
    
    Also renames any existing corresponding .txt file (e.g. old_name.txt -> image-1.txt).
    Uses a 2-pass rename with unique temporary names to prevent overwrite collisions.
    Returns list of dicts: [{'old_name': str, 'new_name': str, 'path': str}].
    """
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise ImageToPromptError(f"Thư mục không tồn tại: {root}")

    files = scan_image_files(root, recursive=recursive)
    if not files:
        return []

    # Sort files naturally so image1, image2, image10 are ordered properly
    def natural_sort_key(p: Path):
        return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", p.name)]

    files = sorted(files, key=natural_sort_key)

    import uuid
    session_id = uuid.uuid4().hex[:8]

    # Plan renames: (orig_img, temp_img, target_img, orig_txt_opt, temp_txt_opt, target_txt)
    plan = []
    for idx, img_path in enumerate(files, start=1):
        ext = img_path.suffix.lower()
        target_name = f"image-{idx}{ext}"
        target_path = img_path.parent / target_name

        temp_name = f"__pronto_tmp_{session_id}_{idx}__{ext}"
        temp_path = img_path.parent / temp_name

        orig_txt = img_path.with_suffix(".txt")
        has_txt = orig_txt.exists() and orig_txt.is_file()
        temp_txt = img_path.parent / f"__pronto_tmp_{session_id}_{idx}__.txt" if has_txt else None
        target_txt = target_path.with_suffix(".txt")

        plan.append({
            "orig_img": img_path,
            "temp_img": temp_path,
            "target_img": target_path,
            "orig_txt": orig_txt if has_txt else None,
            "temp_txt": temp_txt,
            "target_txt": target_txt,
        })

    # Pass 1: rename all images and corresponding existing .txt to temporary names
    for item in plan:
        if item["orig_img"] != item["target_img"]:
            item["orig_img"].rename(item["temp_img"])
            if item["orig_txt"] and item["temp_txt"] and item["orig_txt"].exists():
                item["orig_txt"].rename(item["temp_txt"])

    # Pass 2: rename from temporary names to final image-{idx}.ext
    records = []
    for item in plan:
        if item["orig_img"] != item["target_img"]:
            item["temp_img"].rename(item["target_img"])
            if item["temp_txt"] and item["temp_txt"].exists():
                item["temp_txt"].rename(item["target_txt"])
        records.append({
            "old_name": item["orig_img"].name,
            "new_name": item["target_img"].name,
            "path": str(item["target_img"]),
        })

    return records


def extract_ollama_error(raw_response: str) -> str:
    """Extract raw error message directly from Ollama response JSON or text."""
    if not raw_response or not raw_response.strip():
        return "Lỗi rỗng từ dịch vụ Ollama."
    text = raw_response.strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            if "error" in data and data["error"]:
                return str(data["error"])
            if "message" in data and data["message"]:
                return str(data["message"])
    except Exception:
        pass
    return text


def clean_extracted_prompt(text: str) -> str:
    """Clean model response, stripping code blocks, markdown tags, or extra quotes."""
    text = (text or "").strip()
    if not text:
        return ""

    # Remove markdown code fences if wrapped in ```prompt ... ``` or ``` ... ```
    fence_match = re.search(r"```(?:markdown|prompt|txt|text|json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    # Remove leading common bot phrases like "Here is the prompt:", "Prompt:", etc.
    text = re.sub(r"^(?:Here is(?: a| the)? prompt:?|Generated prompt:?)\s*", "", text, flags=re.IGNORECASE).strip()

    # Remove surrounding quotes if entire text is wrapped in "..."
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        text = text[1:-1].strip()

    return text


def clean_extracted_title(title: str) -> str:
    """Clean extracted title, stripping parentheticals like (Title), (Tiêu đề), labels, and markdown."""
    t = (title or "").strip()
    if not t:
        return ""
    # Strip numbering at start: e.g. "1. ", "1 - ", "1, ", "1) "
    t = re.sub(r"^(?:[\d\.\)\-\*\+:,]\s*)+", "", t).strip()
    # Strip parenthetical annotations at the start like (Title), (Tiêu đề), (bằng tiếng Việt), (Vietnamese)...
    t = re.sub(
        r"^\s*\(?\s*(?:Image\s*Title|Title|Tiêu\s*đề(?:\s*ảnh)?|Tên\s*(?:ảnh|hình\s*ảnh)?|Name|tiếng\s*[^)]*|bằng\s*tiếng\s*[^)]*|vietnamese|english)\s*\)?\s*[:：\-]*(?:\*\*)?\s*",
        "",
        t,
        flags=re.IGNORECASE,
    ).strip()
    t = re.sub(
        r"^\s*\([^)]*(?:title|tên|tiêu đề|tiếng|vietnamese|english|ảnh|name)[^)]*\)\s*[:：\-]*(?:\*\*)?\s*",
        "",
        t,
        flags=re.IGNORECASE,
    ).strip()
    # Strip residual label prefix: "Title:", "Tiêu đề:", "**Title:**", "PHẦN 3: 5 TIÊU ĐỀ BÀI VIẾT CHUẨN SEO"
    t = re.sub(
        r"^(?:#{1,6}\s*)?(?:\*\*)?(?:(?:PHẦN|PART)\s*\d*[:：\-\.]*)?\s*(?:\d+\s+)?(?:Image\s*Title|Titles?|Title|Tiêu\s*đề(?:\s*bài\s*viết)?(?:\s*chuẩn\s*seo)?(?:\s*ảnh)?|Tên\s*(?:ảnh|hình\s*ảnh)?|Name)(?:\s*\([^)]*\))?(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*",
        "",
        t,
        flags=re.IGNORECASE,
    ).strip()
    # Strip any remaining leading/trailing punctuation or markdown symbols
    t = re.sub(r"^[\s\*#_`:\-–—\(\)]+", "", t)
    t = re.sub(r"[\s\*#_`:\-–—]+$", "", t)
    if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
        t = t[1:-1].strip()
    return t


def format_prompt_sections(prompt: str) -> str:
    """Ensure prompt sections (Subject, Pose, Expression, Clothing, Background, Lighting, Camera, Style...)
    are separated and each section begins on a new line."""
    if not prompt:
        return ""
    p = prompt.strip()

    # Pattern for section headers like "Pose:", "**Pose:**", "- Pose:", "Background:"
    # If preceded by any non-newline character, insert a newline before it
    pattern = re.compile(
        r"(?<=[^\n])\s+(?=(?:[-*•]\s*)?(?:\*\*)?"
        r"(?:Subject|Pose|Expression|Clothing|Outfit|Background|Lighting|Camera|Angle|Shot|Style|Color(?:s)?|Mood|Atmosphere|"
        r"Sujeito|Rosto|Expressão|Roupa|Vestimenta|Cenário|Fundo|Iluminação|Luz|Câmera|Ângulo|Estilo|Cores|Ambiente)"
        r"(?:\*\*)?\s*[:：])",
        re.IGNORECASE,
    )
    p = pattern.sub("\n", p)

    # Clean redundant empty lines (more than 2 consecutive newlines)
    p = re.sub(r"\n{3,}", "\n\n", p)
    return p.strip()


def clean_extracted_prompt_body(prompt: str) -> str:
    """Return the exact prompt as generated by AI, keeping original wording, formatting, and sections as-is."""
    p = (prompt or "").strip()
    if not p:
        return ""
    # If wrapped in markdown code fence (```...```), unwrap it
    fence_match = re.search(r"```(?:markdown|prompt|txt|text)?\s*([\s\S]*?)\s*```", p, re.IGNORECASE)
    if fence_match:
        p = fence_match.group(1).strip()
    # Strip standalone parenthetical language header at the start if any (e.g. "(bằng tiếng Việt):**\n")
    p = re.sub(
        r"^(?:#{1,6}\s*)?(?:\*\*)?(?:(?:PHẦN|PART)\s*\d*\s*[:：\-\.]*\s*)?"
        r"(?:MAIN\s*PROMPT|Image\s*Prompt|Prompt|Gợi\s*ý\s*prompt|Mô\s*tả\s*prompt|Nội\s*dung\s*prompt)?"
        r"\s*\([^)]*(?:tiếng|vietnamese|english|language|ngôn ngữ|prompt)[^)]*\)"
        r"(?:\*\*)?"
        r"\s*[:：\-]*(?:\*\*)?\s*",
        "",
        p,
        flags=re.IGNORECASE,
    ).strip()
    # Strip redundant repeated 'Prompt:' or 'PHẦN 1: PROMPT' label at start if present
    p = re.sub(
        r"^(?:#{1,6}\s*)?(?:\*\*)?(?:(?:PHẦN|PART)\s*\d*\s*[:：\-\.]*\s*)?(?:MAIN\s*PROMPT|Image\s*Prompt|Prompt|Nội\s*dung\s*prompt)\s*(?:[:：\-]+|(?=\s*\n|$))(?:\*\*)?\s*",
        "",
        p,
        flags=re.IGNORECASE,
    ).strip()
    return p


def clean_multiline_title(text: str) -> str:
    """Clean multiline title section (e.g. 5 SEO titles), preserving numbered list or bullets."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = [line.strip() for line in raw.split("\n") if line.strip()]
    if not lines:
        return ""
    if len(lines) == 1:
        return clean_extracted_title(lines[0])

    cleaned_lines = []
    for line in lines:
        l = line.strip()
        # If line is wrapped in bold e.g. **1. Retrato...** -> 1. Retrato...
        if l.startswith("**") and l.endswith("**") and len(l) > 4:
            l = l[2:-2].strip()
        # Remove markdown heading hashes if present
        l = re.sub(r"^#{1,6}\s*", "", l).strip()
        # Strip redundant labels/headers if present on standalone line
        if re.match(
            r"^(?:#{1,6}\s*)?(?:\*\*)?(?:(?:PHẦN|PART)\s*\d*[:：\-\.]*)?\s*(?:\d+\s+)?(?:Image\s*Title|Titles?|Title|Tiêu\s*đề(?:\s*bài\s*viết)?(?:\s*chuẩn\s*seo)?(?:\s*ảnh)?|Tên\s*(?:ảnh|hình\s*ảnh)?|Name|Sugestões\s*de\s*Títulos)(?:\s*\([^)]*\))?(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*$",
            l,
            re.IGNORECASE,
        ) or re.match(
            r"^(?:#{1,6}\s*)?(?:\*\*)?(?:PHẦN|PART)\s*\d+\s*[:：\-\.][^\n]*(?:\*\*)?$",
            l,
            re.IGNORECASE,
        ):
            continue
        if l:
            cleaned_lines.append(l)

    return "\n".join(cleaned_lines).strip()


def slugify_text(text: str) -> str:
    """Convert text into a URL-friendly slug (lowercase, unaccented ASCII, hyphen-separated).
    Handles Vietnamese, Portuguese, and other Latin alphabets.
    """
    import unicodedata

    if not text:
        return ""
    # Strip leading numbering like '1. ', '1) ', '1 - ', '1, '
    t = re.sub(r"^\s*\d+[\.\)\-:,]\s*", "", text).strip()
    # Normalize 'đ'/'Đ'
    t = t.replace("đ", "d").replace("Đ", "D")
    # Decompose unicode to separate base letters from diacritics
    normalized = unicodedata.normalize("NFD", t)
    # Strip combining marks (accents: tilde, acute, grave, cedilla, etc.)
    stripped = "".join(ch for ch in normalized if unicodedata.category(ch)[0] != "M")
    # Lowercase and convert non-alphanumeric chars to hyphens
    slug = "".join(ch if ("a" <= ch <= "z" or "0" <= ch <= "9") else "-" for ch in stripped.lower())
    # Collapse multiple hyphens and strip edges
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug


def generate_slugs_from_title_text(title_text: str) -> str:
    """Generate numbered slugs matching each line of title_text."""
    if not title_text or not title_text.strip():
        return ""
    lines = [ln.strip() for ln in title_text.strip().split("\n") if ln.strip()]
    if not lines:
        return ""
    if len(lines) == 1:
        return slugify_text(lines[0])

    slug_lines = []
    for idx, line in enumerate(lines, 1):
        s = slugify_text(line)
        if s:
            slug_lines.append(f"{idx}. {s}")
    return "\n".join(slug_lines)


def clean_multiline_slug(text: str) -> str:
    """Clean multiline slug section, preserving numbered list."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = [line.strip() for line in raw.split("\n") if line.strip()]
    if not lines:
        return ""
    if len(lines) == 1:
        s = slugify_text(lines[0])
        return s

    cleaned_lines = []
    for idx, line in enumerate(lines, 1):
        l = line.strip()
        if l.startswith("**") and l.endswith("**") and len(l) > 4:
            l = l[2:-2].strip()
        l = re.sub(r"^#{1,6}\s*", "", l).strip()
        if re.match(r"^(?:URL\s*Slugs?|Slugs?|Đường\s*dẫn\s*slug)\s*[:：\-]*(?:\*\*)?\s*$", l, re.IGNORECASE):
            continue
        s = slugify_text(l)
        if s:
            cleaned_lines.append(f"{idx}. {s}")
    return "\n".join(cleaned_lines).strip()


def extract_first_title_slug(title_text: str, slug_text: str = "") -> str:
    """Extract clean URL slug of title #1 (without numeric prefix)."""
    # 1. Try from slug_text
    if slug_text and slug_text.strip():
        lines = [ln.strip() for ln in slug_text.strip().split("\n") if ln.strip()]
        for ln in lines:
            clean_s = re.sub(r"^\s*\d+[\.\)\-:,]\s*", "", ln).strip()
            if re.match(r"^(?:URL\s*Slugs?|Slugs?|Đường\s*dẫn\s*slug)\s*[:：\-]*(?:\*\*)?$", clean_s, re.IGNORECASE):
                continue
            if clean_s:
                slug_val = slugify_text(clean_s)
                if slug_val:
                    return slug_val[:100].rstrip("-")

    # 2. Try from title_text
    if title_text and title_text.strip():
        lines = [ln.strip() for ln in title_text.strip().split("\n") if ln.strip()]
        for ln in lines:
            clean_t = re.sub(r"^\s*\d+[\.\)\-:,]\s*", "", ln).strip()
            if re.match(
                r"^(?:#{1,6}\s*)?(?:\*\*)?(?:(?:PHẦN|PART)\s*\d*[:：\-\.]*)?\s*(?:\d+\s+)?(?:Image\s*Title|Titles?|Title|Tiêu\s*đề(?:\s*bài\s*viết)?(?:\s*chuẩn\s*seo)?(?:\s*ảnh)?|Tên\s*(?:ảnh|hình\s*ảnh)?|Name|Sugestões\s*de\s*Títulos)(?:\s*\([^)]*\))?(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*$",
                clean_t,
                re.IGNORECASE,
            ):
                continue
            if clean_t:
                slug_val = slugify_text(clean_t)
                if slug_val:
                    return slug_val[:100].rstrip("-")

    return ""


def parse_title_and_prompt(text: str) -> dict[str, str]:
    """Parse raw model output or existing txt content into a title, slug, and prompt dict."""
    cleaned = clean_extracted_prompt(text)
    if not cleaned:
        return {"title": "", "slug": "", "prompt": ""}

    # 1. Try JSON parsing (supports {"names": [...], "prompt": "..."} as well as title/titles/name)
    json_match = re.search(r"\{[\s\S]*\}", cleaned)
    if json_match:
        try:
            data = json.loads(json_match.group(0))
            if isinstance(data, dict):
                title = (
                    data.get("names")
                    or data.get("title")
                    or data.get("titles")
                    or data.get("name")
                    or data.get("tieu_de")
                    or ""
                )
                if isinstance(title, list):
                    title_str = "\n".join(str(t).strip() for t in title if str(t).strip())
                else:
                    title_str = str(title).strip()

                slug = data.get("slug") or data.get("slugs") or ""
                if isinstance(slug, list):
                    slug_str = "\n".join(str(s).strip() for s in slug if str(s).strip())
                else:
                    slug_str = str(slug).strip()

                prompt = str(data.get("prompt") or data.get("description") or "").strip()
                if title_str or prompt:
                    cleaned_title = clean_multiline_title(title_str) if "\n" in title_str else clean_extracted_title(title_str)
                    cleaned_slug = clean_multiline_slug(slug_str) if slug_str else generate_slugs_from_title_text(cleaned_title)
                    return {
                        "title": cleaned_title,
                        "slug": cleaned_slug,
                        "prompt": clean_extracted_prompt_body(prompt),
                        "style": str(data.get("style") or data.get("phong_cach") or "").strip(),
                    }
        except Exception:
            pass

    # 2. Section matching: Look for Title, Slug, Style/Summary, and Prompt sections
    title_header_regex = re.compile(
        r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:\*\*)?"
        r"(?:(?:PHẦN|PART)\s*\d*\s*[:：\-\.]*\s*)?"
        r"(?:(?:\d+\s+)?(?:Image\s*Titles?|TIÊU\s*ĐỀ\s*BÀI\s*VIẾT(?:\s*CHUẨN\s*SEO)?|TIÊU\s*ĐỀ(?:\s*ẢNH)?|TÊN\s*(?:ẢNH|HÌNH\s*ẢNH)?|TITLES?|SEO\s*TITLES?)|"
        r"GỢI\s*Ý\s*(?:\d+\s+)?(?:CÁI\s*TÊN|TIÊU\s*ĐỀ)|"
        r"SUGESTÕES\s*DE\s*TÍTULOS|NAME)"
        r"(?:\s*\([^)]*\))?"
        r"(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*",
        re.IGNORECASE,
    )
    slug_header_regex = re.compile(
        r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:\*\*)?"
        r"(?:(?:PHẦN|PART)\s*\d*\s*[:：\-\.]*\s*)?"
        r"(?:URL\s*Slugs?|Slugs?|Đường\s*dẫn\s*slug)"
        r"(?:\s*\([^)]*\))?"
        r"(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*",
        re.IGNORECASE,
    )
    prompt_header_regex = re.compile(
        r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:\*\*)?"
        r"(?:(?:PHẦN|PART)\s*1\s*[:：\-\.]*\s*(?:PROMPT|NỘI\s*DUNG\s*PROMPT|GỢI\s*Ý\s*PROMPT|MÔ\s*TẢ\s*PROMPT)?|"
        r"(?:PHẦN|PART)\s*\d+\s*[:：\-\.]*\s*(?:PROMPT|NỘI\s*DUNG\s*PROMPT|GỢI\s*Ý\s*PROMPT|MÔ\s*TẢ\s*PROMPT)|"
        r"MAIN\s*PROMPT|Image\s*Prompt|Prompt|Gợi\s*ý\s*prompt|Mô\s*tả\s*prompt|Nội\s*dung\s*prompt)"
        r"(?:\s*\([^)]*\))?"
        r"(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*",
        re.IGNORECASE,
    )
    style_header_regex = re.compile(
        r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:\*\*)?"
        r"(?:(?:PHẦN|PART)\s*2\s*[:：\-\.]*\s*(?:TÓM\s*TẮT\s*PHONG\s*CÁCH|PHONG\s*CÁCH(?:\s*ẢNH)?|STYLE(?:\s*SUMMARY)?|TỔNG\s*QUAN)?|"
        r"(?:PHẦN|PART)\s*\d+\s*[:：\-\.]*\s*(?:TÓM\s*TẮT\s*PHONG\s*CÁCH|PHONG\s*CÁCH(?:\s*ẢNH)?|STYLE(?:\s*SUMMARY)?|TỔNG\s*QUAN)|"
        r"Tóm\s*tắt\s*phong\s*cách|Phong\s*cách(?:\s*ảnh)?|Style\s*Summary)"
        r"(?:\s*\([^)]*\))?"
        r"(?:\*\*)?\s*[:：\-]*(?:\*\*)?\s*",
        re.IGNORECASE,
    )
    generic_part_regex = re.compile(
        r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:\*\*)?(?:PHẦN|PART)\s*\d+\s*[:：\-\.][^\n]*",
        re.IGNORECASE,
    )

    sections: list[tuple[int, int, str]] = []
    for rx, kind in [
        (prompt_header_regex, "prompt"),
        (style_header_regex, "style"),
        (title_header_regex, "title"),
        (slug_header_regex, "slug"),
    ]:
        m = rx.search(cleaned)
        if m:
            sections.append((m.start(), m.end(), kind))

    for m in generic_part_regex.finditer(cleaned):
        if not any(not (m.end() <= s[0] or m.start() >= s[1]) for s in sections):
            sections.append((m.start(), m.end(), "other"))

    if sections:
        sections.sort(key=lambda x: x[0])
        extracted: dict[str, str] = {}
        for i, (_, end, kind) in enumerate(sections):
            next_start = sections[i + 1][0] if i + 1 < len(sections) else len(cleaned)
            extracted[kind] = cleaned[end:next_start].strip()

        raw_title = extracted.get("title", "")
        raw_slug = extracted.get("slug", "")
        raw_prompt = extracted.get("prompt", "")
        raw_style = extracted.get("style", "")

        title = clean_multiline_title(raw_title) if "\n" in raw_title else clean_extracted_title(raw_title)
        slug = clean_multiline_slug(raw_slug) if raw_slug else generate_slugs_from_title_text(title)
        prompt = clean_extracted_prompt_body(raw_prompt)
        style = clean_extracted_prompt_body(raw_style)

        if not title and prompt:
            first_sentence = re.split(r"[.!?\n]", prompt)[0].strip()
            title = clean_extracted_title(first_sentence[:60].strip() if len(first_sentence) > 60 else first_sentence)
            slug = generate_slugs_from_title_text(title)

        return {
            "title": title,
            "slug": slug,
            "prompt": prompt,
            "style": style,
        }

    # Fallback heuristics
    lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
    if not lines:
        return {"title": "", "slug": "", "prompt": ""}
    if len(lines) == 1:
        full = lines[0]
        if len(full) > 60:
            first_clause = re.split(r"[,;:.!?]", full)[0].strip()
            if 10 <= len(first_clause) <= 60:
                title = first_clause
            else:
                split_at = full[:60].rfind(" ")
                title = full[:split_at].strip() if split_at > 20 else full[:50].strip()
            prompt = full
        else:
            title = full
            prompt = full
    elif len(lines) > 1:
        first_line = lines[0]
        if len(first_line) <= 80:
            title = first_line
            prompt = "\n".join(lines[1:]).strip()
        else:
            title = first_line[:60].strip()
            prompt = "\n".join(lines).strip()

    title = clean_extracted_title(title)
    prompt = clean_extracted_prompt_body(prompt)

    if not title and prompt:
        first_sentence = re.split(r"[.!?\n]", prompt)[0].strip()
        title = clean_extracted_title(first_sentence[:60].strip() if len(first_sentence) > 60 else first_sentence)

    slug = generate_slugs_from_title_text(title)
    return {
        "title": title,
        "slug": slug,
        "prompt": prompt,
    }


async def resolve_model_name(requested_model: str, base_url: str = DEFAULT_OLLAMA_BASE_URL) -> str:
    """Normalize model name (e.g. 'qween3.8' -> 'qwen3.8:latest' if installed on Ollama)."""
    if not requested_model:
        return DEFAULT_MODEL
    try:
        available = await list_ollama_models(base_url, timeout_seconds=3.0)
        if requested_model in available:
            return requested_model
        # Check aliases: qwen 3.8 -> qwen3.8:latest, qween -> qwen, match tags
        clean_req = requested_model.lower().replace(" ", "").replace("qween", "qwen").replace(":latest", "")
        for m in available:
            clean_m = m.lower().replace(" ", "").replace(":latest", "")
            if clean_req == clean_m or clean_m.startswith(clean_req) or clean_req in clean_m:
                return m
    except Exception:
        pass
    return requested_model


def _detect_image_mime(image_bytes: bytes) -> str:
    """Detect basic MIME type from image magic bytes."""
    if image_bytes.startswith(b"\x89PNG"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and b"WEBP" in image_bytes[:16]:
        return "image/webp"
    if image_bytes.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


async def _call_deepseek_api(
    *,
    final_prompt: str,
    b64_img: str,
    mime: str,
    model: str,
    api_key: str,
    base_url: str,
    temperature: float,
    timeout_seconds: float,
) -> str:
    """Call DeepSeek Chat Completions API (OpenAI-compatible) and return raw message content."""
    clean_key = (api_key or os.getenv("DEEPSEEK_API_KEY", "")).strip()
    if not clean_key:
        raise ImageToPromptError(
            "Chưa cung cấp DeepSeek API Key. Vui lòng thêm deepseek_api_key vào app/data/settings.json, /settings hoặc biến môi trường DEEPSEEK_API_KEY."
        )

    clean_base = (base_url or os.getenv("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL)).strip().rstrip("/")
    url = f"{clean_base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json",
    }

    model_name = (model or DEFAULT_DEEPSEEK_MODEL).strip()
    if ":" in model_name and not model_name.startswith("deepseek"):
        model_name = DEFAULT_DEEPSEEK_MODEL

    content_parts: list[dict[str, Any]] = [
        {"type": "text", "text": final_prompt},
        {
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64_img}"},
        },
    ]
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": content_parts,
            }
        ],
        "temperature": temperature,
        "stream": False,
    }
    if "json" in final_prompt.lower():
        payload["response_format"] = {"type": "json_object"}

    timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=30.0)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    choices = data.get("choices") or []
                    content = ""
                    if choices and isinstance(choices[0], dict):
                        content = (choices[0].get("message") or {}).get("content") or ""
                    if content.strip():
                        return content
                    raise ImageToPromptError("DeepSeek API trả về nội dung rỗng.")

                err_text = await resp.text()
                try:
                    err_json = json.loads(err_text)
                    err_msg = (
                        (err_json.get("error") or {}).get("message")
                        if isinstance(err_json.get("error"), dict)
                        else err_json.get("error") or err_json.get("message")
                    ) or err_text
                except Exception:
                    err_msg = err_text
                raise ImageToPromptError(f"DeepSeek API Error ({resp.status}): {err_msg}")
    except aiohttp.ClientConnectorError as exc:
        raise ImageToPromptError(f"Không thể kết nối tới DeepSeek API tại {clean_base}: {exc}") from exc
    except asyncio.TimeoutError:
        mins = int(timeout_seconds // 60)
        raise ImageToPromptError(f"Hết thời gian chờ phản hồi từ DeepSeek API ({int(timeout_seconds)}s ~ {mins} phút).")
    except ImageToPromptError:
        raise
    except Exception as exc:
        raise ImageToPromptError(f"Lỗi gọi DeepSeek API: {exc}") from exc


async def generate_prompt_for_image_bytes(
    image_bytes: bytes,
    config: PromptConfig,
) -> dict[str, Any]:
    """Send image bytes (base64) to Ollama or DeepSeek and return dict with 'title', 'slug', 'prompt', 'aspect_ratio', 'width', 'height'."""
    if not image_bytes:
        raise ImageToPromptError("Dữ liệu ảnh trống.")

    w, h, detected_ar = detect_image_dimensions_and_ratio(image_bytes)
    # If aspect_ratio_mode is 'none', do not imitate physical image aspect ratio
    if config.aspect_ratio_mode == "none":
        aspect_ratio = config.target_aspect_ratio.strip() if (config.target_aspect_ratio and config.target_aspect_ratio.strip().lower() != "auto") else "4:5"
    elif config.target_aspect_ratio and config.target_aspect_ratio.strip().lower() != "auto":
        aspect_ratio = config.target_aspect_ratio.strip()
    else:
        aspect_ratio = detected_ar

    provider = (config.provider or DEFAULT_PROVIDER).strip().lower()
    base_prompt = prepare_prompt(
        prompt=config.prompt,
        language=config.language,
        character_description=config.character_description,
        aspect_ratio=aspect_ratio,
        width=w,
        height=h,
        aspect_ratio_mode=config.aspect_ratio_mode,
        seo_keywords=config.seo_keywords,
    )

    b64_img = base64.b64encode(image_bytes).decode("utf-8")
    images_payload = [b64_img]

    final_prompt = base_prompt

    def _package_result(raw_text: str, raw_ai_text: str = "") -> dict[str, Any]:
        parsed = parse_title_and_prompt(raw_text)
        prompt_val = parsed.get("prompt", "")
        # Lấy trực tiếp prompt từ AI trả về, không custom lại prompt nữa (ví dụ: không gọi apply_aspect_ratio_to_prompt)
        final_prompt_text = prompt_val
        t_val = parsed.get("title", "")
        s_val = parsed.get("slug", "") or generate_slugs_from_title_text(t_val)
        return {
            "title": t_val,
            "slug": s_val,
            "prompt": final_prompt_text,
            "style": parsed.get("style", ""),
            "raw_output": (raw_ai_text or raw_text).strip(),
            "aspect_ratio": aspect_ratio,
            "width": w,
            "height": h,
        }

    if provider == "deepseek":
        mime = _detect_image_mime(image_bytes)
        ds_content = await _call_deepseek_api(
            final_prompt=final_prompt,
            b64_img=b64_img,
            mime=mime,
            model=config.model or DEFAULT_DEEPSEEK_MODEL,
            api_key=config.deepseek_api_key,
            base_url=config.deepseek_base_url,
            temperature=config.temperature,
            timeout_seconds=config.timeout_seconds,
        )
        cleaned = clean_extracted_prompt(ds_content)
        if cleaned:
            return _package_result(cleaned, raw_ai_text=ds_content.strip())
        raise ImageToPromptError("DeepSeek API trả về nội dung rỗng.")

    model_to_use = await resolve_model_name(config.model, config.base_url)
    base = config.base_url.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=config.timeout_seconds, connect=30.0)

    chat_payload = {
        "model": model_to_use,
        "messages": [
            {
                "role": "user",
                "content": final_prompt,
                "images": images_payload,
            }
        ],
        "stream": False,
        "options": {
            "temperature": config.temperature,
        },
    }

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # First attempt: POST /api/chat
            async with session.post(f"{base}/api/chat", json=chat_payload) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    content = data.get("message", {}).get("content", "")
                    cleaned = clean_extracted_prompt(content)
                    if cleaned:
                        return _package_result(cleaned, raw_ai_text=content.strip())
                    raise ImageToPromptError("Ollama trả về nội dung rỗng.")

                err_body = await resp.text()

                # If model does not support multiple images, fallback to single image with prompt directive
                if len(images_payload) > 1 and ("only 1 image" in err_body.lower() or "one image" in err_body.lower() or "only one image" in err_body.lower()):
                    retry_payload = dict(chat_payload)
                    retry_payload["messages"] = [
                        {
                            "role": "user",
                            "content": final_prompt,
                            "images": [b64_img],
                        }
                    ]
                    async with session.post(f"{base}/api/chat", json=retry_payload) as retry_resp:
                        if retry_resp.status == 200:
                            retry_data = await retry_resp.json()
                            retry_content = retry_data.get("message", {}).get("content", "")
                            cleaned = clean_extracted_prompt(retry_content)
                            if cleaned:
                                return _package_result(cleaned, raw_ai_text=retry_content.strip())

                # If Ollama endpoint itself is not found (e.g. legacy Ollama), fallback to /api/generate
                if resp.status == 404 and "404 page not found" in err_body.lower():
                    gen_payload = {
                        "model": model_to_use,
                        "prompt": final_prompt,
                        "images": images_payload,
                        "stream": False,
                        "options": {
                            "temperature": config.temperature,
                        },
                    }
                    async with session.post(f"{base}/api/generate", json=gen_payload) as gen_resp:
                        if gen_resp.status == 200:
                            gen_data = await gen_resp.json()
                            gen_content = gen_data.get("response", "")
                            cleaned = clean_extracted_prompt(gen_content)
                            if cleaned:
                                return _package_result(cleaned, raw_ai_text=gen_content.strip())
                            raise ImageToPromptError("Ollama trả về nội dung rỗng.")
                        gen_err = await gen_resp.text()
                        raise ImageToPromptError(extract_ollama_error(gen_err))

                # Extract and raise the EXACT error returned by Ollama
                raise ImageToPromptError(extract_ollama_error(err_body))

    except aiohttp.ClientConnectorError as exc:
        raise ImageToPromptError(f"Không thể kết nối đến Ollama tại {base}. Dịch vụ có đang chạy không?") from exc
    except asyncio.TimeoutError:
        mins = int(config.timeout_seconds // 60)
        raise ImageToPromptError(f"Hết thời gian chờ phản hồi từ Ollama ({int(config.timeout_seconds)}s ~ {mins} phút).")
    except ImageToPromptError:
        raise
    except Exception as exc:
        raise ImageToPromptError(str(exc)) from exc


def get_random_reference_image(folder_path: str) -> Optional[tuple[Path, bytes]]:
    """Scan folder_path and return a randomly chosen image file path and its bytes.
    Raises ImageToPromptError if folder does not exist or contains no valid images.
    """
    clean_p = (folder_path or "").strip()
    if not clean_p:
        return None
    p = Path(clean_p)
    if not p.exists() or not p.is_dir():
        raise ImageToPromptError(f"Thư mục ảnh tham chiếu không tồn tại hoặc không phải là thư mục: '{clean_p}'")

    valid_exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    candidates = [
        f for f in p.iterdir()
        if f.is_file() and f.suffix.lower() in valid_exts and not f.name.startswith(".")
    ]
    if not candidates:
        raise ImageToPromptError(f"Thư mục ảnh tham chiếu '{clean_p}' không chứa bất kỳ file ảnh hợp lệ nào (.jpg, .jpeg, .png, .webp, .bmp).")

    chosen = random.choice(candidates)
    try:
        return chosen, chosen.read_bytes()
    except Exception as exc:
        raise ImageToPromptError(f"Không thể đọc file ảnh tham chiếu '{chosen.name}': {exc}") from exc


async def generate_image_openai(
    prompt: str,
    api_key: str = "",
    model: str = DEFAULT_IMAGE_MODEL,
    quality: str = DEFAULT_IMAGE_QUALITY,
    base_url: str = DEFAULT_OPENAI_BASE_URL,
    timeout_seconds: float = 180.0,
    size: Optional[str] = None,
    reference_image_bytes: Optional[bytes] = None,
    reference_image_filename: str = "reference.jpg",
) -> bytes:
    """Call OpenAI Images API (/v1/images/edits or /v1/images/generations) to generate image bytes.
    If reference_image_bytes is provided, calls /v1/images/edits with multipart form-data.
    """
    clean_key = (api_key or os.getenv("OPENAI_API_KEY", "")).strip()
    if not clean_key:
        raise ImageToPromptError("Chưa cung cấp OpenAI API Key. Vui lòng cấu hình OpenAI API Key trong Cài đặt hệ thống.")

    clean_base = (base_url or os.getenv("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL)).strip().rstrip("/")
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    # If reference image is provided, call /images/edits using multipart/form-data
    if reference_image_bytes:
        url = f"{clean_base}/images/edits"
        headers = {
            "Authorization": f"Bearer {clean_key}",
        }
        ref_name = reference_image_filename or "reference.jpg"
        ext = Path(ref_name).suffix.lower()
        mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"

        def _build_form(include_response_fmt: bool = True) -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field("prompt", prompt)
            form.add_field("model", model or DEFAULT_IMAGE_MODEL)
            if quality:
                form.add_field("quality", quality)
            form.add_field("n", "1")
            if include_response_fmt:
                form.add_field("response_format", "b64_json")
            if size:
                form.add_field("size", size)
            form.add_field(
                "image",
                reference_image_bytes,
                filename=ref_name,
                content_type=mime,
            )
            return form

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                form_data = _build_form(include_response_fmt=True)
                async with session.post(url, headers=headers, data=form_data) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("data", [])
                        if not items:
                            raise ImageToPromptError("OpenAI API không trả về hình ảnh nào.")
                        first_item = items[0]
                        if "b64_json" in first_item and first_item["b64_json"]:
                            return base64.b64decode(first_item["b64_json"])
                        if "url" in first_item and first_item["url"]:
                            async with session.get(first_item["url"]) as img_resp:
                                img_resp.raise_for_status()
                                return await img_resp.read()
                        raise ImageToPromptError("Phản hồi từ OpenAI không chứa ảnh b64_json hoặc url.")

                    err_text = await resp.text()

                    # Some proxies / models reject response_format parameter. Retry without it if rejected.
                    if "response_format" in err_text.lower():
                        retry_form = _build_form(include_response_fmt=False)
                        async with session.post(url, headers=headers, data=retry_form) as retry_resp:
                            if retry_resp.status == 200:
                                retry_data = await retry_resp.json()
                                retry_items = retry_data.get("data", [])
                                if retry_items and "url" in retry_items[0]:
                                    async with session.get(retry_items[0]["url"]) as img_resp:
                                        img_resp.raise_for_status()
                                        return await img_resp.read()
                                elif retry_items and "b64_json" in retry_items[0]:
                                    return base64.b64decode(retry_items[0]["b64_json"])

                    # If edits endpoint returns 404 or 405 on some proxies, fallback to /images/generations with base64 image
                    if resp.status in (404, 405):
                        gen_url = f"{clean_base}/images/generations"
                        json_headers = {
                            "Authorization": f"Bearer {clean_key}",
                            "Content-Type": "application/json",
                        }
                        payload_fb = {
                            "model": model or DEFAULT_IMAGE_MODEL,
                            "prompt": prompt,
                            "quality": quality or DEFAULT_IMAGE_QUALITY,
                            "n": 1,
                            "response_format": "b64_json",
                            "image": f"data:{mime};base64,{base64.b64encode(reference_image_bytes).decode('utf-8')}",
                        }
                        async with session.post(gen_url, headers=json_headers, json=payload_fb) as fb_resp:
                            if fb_resp.status == 200:
                                fb_data = await fb_resp.json()
                                fb_items = fb_data.get("data", [])
                                if fb_items and "b64_json" in fb_items[0]:
                                    return base64.b64decode(fb_items[0]["b64_json"])
                                if fb_items and "url" in fb_items[0]:
                                    async with session.get(fb_items[0]["url"]) as img_resp:
                                        img_resp.raise_for_status()
                                        return await img_resp.read()

                    try:
                        err_json = json.loads(err_text)
                        err_msg = err_json.get("error", {}).get("message") or str(err_json)
                    except Exception:
                        err_msg = err_text
                    raise ImageToPromptError(f"OpenAI API Error ({resp.status}): {err_msg}")
        except asyncio.TimeoutError:
            raise ImageToPromptError(f"Hết thời gian chờ phản hồi tạo ảnh từ OpenAI ({int(timeout_seconds)}s).")
        except aiohttp.ClientConnectorError as exc:
            raise ImageToPromptError(f"Không thể kết nối tới OpenAI API tại {clean_base}: {exc}") from exc
        except ImageToPromptError:
            raise
        except Exception as exc:
            raise ImageToPromptError(f"Lỗi tạo ảnh với OpenAI: {exc}") from exc

    # No reference image -> call standard /images/generations
    url = f"{clean_base}/images/generations"
    headers = {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json",
    }

    payload: dict[str, Any] = {
        "model": model or DEFAULT_IMAGE_MODEL,
        "prompt": prompt,
        "quality": quality or DEFAULT_IMAGE_QUALITY,
        "n": 1,
        "response_format": "b64_json",
    }
    if size:
        payload["size"] = size

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    items = data.get("data", [])
                    if not items:
                        raise ImageToPromptError("OpenAI API không trả về hình ảnh nào.")
                    first_item = items[0]
                    if "b64_json" in first_item and first_item["b64_json"]:
                        return base64.b64decode(first_item["b64_json"])
                    if "url" in first_item and first_item["url"]:
                        async with session.get(first_item["url"]) as img_resp:
                            img_resp.raise_for_status()
                            return await img_resp.read()
                    raise ImageToPromptError("Phản hồi từ OpenAI không chứa ảnh b64_json hoặc url.")

                err_text = await resp.text()

                # Some proxies / models reject response_format parameter. Retry without it if rejected.
                if "response_format" in err_text.lower():
                    payload_no_fmt = {k: v for k, v in payload.items() if k != "response_format"}
                    async with session.post(url, headers=headers, json=payload_no_fmt) as retry_resp:
                        if retry_resp.status == 200:
                            retry_data = await retry_resp.json()
                            retry_items = retry_data.get("data", [])
                            if retry_items and "url" in retry_items[0]:
                                async with session.get(retry_items[0]["url"]) as img_resp:
                                    img_resp.raise_for_status()
                                    return await img_resp.read()
                            elif retry_items and "b64_json" in retry_items[0]:
                                return base64.b64decode(retry_items[0]["b64_json"])

                try:
                    err_json = json.loads(err_text)
                    err_msg = err_json.get("error", {}).get("message") or str(err_json)
                except Exception:
                    err_msg = err_text
                raise ImageToPromptError(f"OpenAI API Error ({resp.status}): {err_msg}")

    except asyncio.TimeoutError:
        raise ImageToPromptError(f"Hết thời gian chờ phản hồi tạo ảnh từ OpenAI ({int(timeout_seconds)}s).")
    except aiohttp.ClientConnectorError as exc:
        raise ImageToPromptError(f"Không thể kết nối tới OpenAI API tại {clean_base}: {exc}") from exc
    except ImageToPromptError:
        raise
    except Exception as exc:
        raise ImageToPromptError(f"Lỗi tạo ảnh với OpenAI: {exc}") from exc


def save_result_image(
    image_bytes: bytes,
    original_or_target_path: Path,
    slug_name: str = "",
    extension: str = "",
) -> Path:
    """Save the generated result image.
    
    If original_or_target_path is a directory:
        Saves as <original_or_target_path>/<slug_name><extension>.
    If original_or_target_path is a file path:
        Saves alongside the file with slug_name or stem-result.
    """
    if original_or_target_path.is_dir():
        target_dir = original_or_target_path
        ext = extension if extension else ".jpg"
        if not ext.startswith("."):
            ext = f".{ext}"
        ext = ext.lower()
        file_stem = slug_name if slug_name else "result"
        target_path = target_dir / f"{file_stem}{ext}"
    else:
        target_dir = original_or_target_path.parent
        ext = extension if extension else (original_or_target_path.suffix.lower() if original_or_target_path.suffix else ".png")
        if not ext.startswith("."):
            ext = f".{ext}"
        ext = ext.lower()
        file_stem = slug_name if slug_name else f"{original_or_target_path.stem}-result"
        target_path = target_dir / f"{file_stem}{ext}"

    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            if ext in (".jpg", ".jpeg"):
                if im.mode in ("RGBA", "P"):
                    im = im.convert("RGB")
                im.save(target_path, format="JPEG", quality=95)
            elif ext == ".webp":
                im.save(target_path, format="WEBP", quality=95)
            elif ext == ".png":
                im.save(target_path, format="PNG")
            else:
                target_path = target_dir / f"{file_stem}.png"
                target_path.write_bytes(image_bytes)
    except Exception:
        target_path.write_bytes(image_bytes)
    return target_path


ARTICLE_FILENAME = "article.html"


def pick_random_title(title_text: str) -> str:
    """Pick one random title from a (possibly multiline, numbered) title block."""
    lines = []
    for ln in (title_text or "").split("\n"):
        clean = re.sub(r"^\s*\d+[\.\)\-:,]\s*", "", ln).strip()
        if clean:
            lines.append(clean)
    return random.choice(lines) if lines else ""


def build_article_html(items: list[dict[str, Any]]) -> str:
    """Build a WordPress (Gutenberg) article: for each item -> h3 title, image block, code block with prompt.

    Each item: {"title": str, "image": str (relative path / filename), "prompt": str}
    """
    import html as _html

    blocks: list[str] = []
    for idx, item in enumerate(items, start=1):
        title = _html.escape((item.get("title") or f"Ảnh {idx}").strip())
        image = _html.escape((item.get("image") or "").strip(), quote=True)
        prompt = _html.escape((item.get("prompt") or "").strip())
        blocks.append(
            f"<!-- wp:heading {{\"level\":3}} -->\n<h3 class=\"wp-block-heading\">{title}</h3>\n<!-- /wp:heading -->\n\n"
            f"<!-- wp:image -->\n<figure class=\"wp-block-image\"><img src=\"{image}\" alt=\"{title}\"/></figure>\n<!-- /wp:image -->\n\n"
            f"<!-- wp:code -->\n<pre class=\"wp-block-code\"><code>{prompt}</code></pre>\n<!-- /wp:code -->"
        )
    return "\n\n".join(blocks) + "\n"


def article_item_from_result(result: dict[str, Any], root_folder: Path) -> Optional[dict[str, str]]:
    """Convert a process_image_file result into an article item (None if no prompt)."""
    prompt = (result.get("prompt") or "").strip()
    if result.get("status") not in ("ok", "skipped") or not prompt:
        return None

    img_path_str = result.get("result_image_path") or result.get("file") or ""
    image_ref = ""
    if img_path_str:
        img_path = Path(img_path_str)
        try:
            image_ref = img_path.resolve().relative_to(root_folder.resolve()).as_posix()
        except ValueError:
            image_ref = img_path.name

    return {
        "title": pick_random_title(result.get("title", "")),
        "image": image_ref,
        "prompt": prompt,
    }


def write_article_file(items: list[dict[str, Any]], folder: Path) -> Optional[Path]:
    """Write article.html into folder. Returns path or None if no items."""
    if not items:
        return None
    target = Path(folder) / ARTICLE_FILENAME
    target.write_text(build_article_html(items), encoding="utf-8")
    return target


async def generate_prompt_for_file(
    image_path: Path,
    config: PromptConfig,
) -> dict[str, Any]:
    """Read image file and generate title, prompt, and aspect ratio."""
    try:
        raw_bytes = await asyncio.to_thread(image_path.read_bytes)
    except OSError as exc:
        raise ImageToPromptError(f"Không thể đọc file ảnh {image_path.name}: {exc}") from exc

    return await generate_prompt_for_image_bytes(raw_bytes, config)


async def process_image_file(
    image_path: Path,
    config: PromptConfig,
) -> dict[str, Any]:
    """Process a single image file, organized in a dedicated subfolder (e.g. image-1/):
    - Original image is kept as image-1 (moved into image-1/image-1.ext if not already there)
    - Prompt is saved to image-1/image-1.txt
    - Generated API image is saved as image-1/<slug-of-title-1>.ext
    """
    import shutil

    # Determine dedicated subfolder (e.g. image-1 for image-1.jpg)
    if image_path.parent.name == image_path.stem:
        item_dir = image_path.parent
    else:
        item_dir = image_path.parent / image_path.stem
    item_dir.mkdir(parents=True, exist_ok=True)

    # Move original image into subfolder if not already there
    target_img_path = item_dir / image_path.name
    if image_path.resolve() != target_img_path.resolve():
        try:
            if not target_img_path.exists():
                shutil.move(str(image_path), str(target_img_path))
            image_path = target_img_path
        except Exception:
            pass

    # Expected .txt path inside item_dir
    txt_path = item_dir / f"{image_path.stem}.txt"
    # If old .txt existed outside in parent folder, migrate it into item_dir
    old_outside_txt = item_dir.parent / f"{image_path.stem}.txt"
    if not txt_path.exists() and old_outside_txt.exists():
        try:
            shutil.move(str(old_outside_txt), str(txt_path))
        except Exception:
            pass

    # Read dimensions/aspect ratio for metadata
    try:
        raw_bytes = await asyncio.to_thread(image_path.read_bytes)
        w, h, ar = detect_image_dimensions_and_ratio(raw_bytes)
    except Exception:
        raw_bytes = b""
        w, h, ar = 0, 0, "1:1"

    result_ext = image_path.suffix.lower() if image_path.suffix else ".png"

    # Branch 1: .txt already exists and overwrite is False
    if txt_path.exists() and not config.overwrite:
        try:
            existing_content = await asyncio.to_thread(txt_path.read_text, encoding="utf-8", errors="replace")
        except Exception:
            existing_content = ""
        parsed = parse_title_and_prompt(existing_content)
        prompt_text = (parsed.get("prompt") or "").strip() or existing_content.strip()
        title_text = parsed.get("title", "")
        slug_text = parsed.get("slug", "") or generate_slugs_from_title_text(title_text)
        slug_1 = extract_first_title_slug(title_text, slug_text)
        slug_filename = slug_1 if slug_1 else f"{image_path.stem}-result"

        # Check if result image already exists in item_dir
        expected_result_img = item_dir / f"{slug_filename}{result_ext}"
        result_img_path_str = None
        if expected_result_img.exists():
            result_img_path_str = str(expected_result_img)
        elif (item_dir / f"{image_path.stem}-result{result_ext}").exists():
            result_img_path_str = str(item_dir / f"{image_path.stem}-result{result_ext}")
        else:
            for p in item_dir.iterdir():
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS and p.name != image_path.name:
                    result_img_path_str = str(p)
                    break

        img_err = None
        newly_generated_img = False
        ref_used_name = None

        if config.generate_image and not result_img_path_str and prompt_text:
            try:
                ref_bytes = None
                if config.reference_folder and config.reference_folder.strip():
                    ref_info = get_random_reference_image(config.reference_folder)
                    if ref_info:
                        ref_file, ref_bytes = ref_info
                        ref_used_name = ref_file.name
                elif config.reference_face_bytes:
                    ref_bytes = config.reference_face_bytes
                    ref_used_name = "reference.jpg"

                gen_bytes = await generate_image_openai(
                    prompt=prompt_text,
                    api_key=config.openai_api_key,
                    model=config.image_model,
                    quality=config.image_quality,
                    base_url=config.openai_base_url,
                    timeout_seconds=min(config.timeout_seconds, 300.0),
                    reference_image_bytes=ref_bytes,
                    reference_image_filename=ref_used_name or "reference.jpg",
                )
                saved_path = await asyncio.to_thread(
                    save_result_image, gen_bytes, item_dir, slug_filename, result_ext
                )
                result_img_path_str = str(saved_path)
                newly_generated_img = True
            except Exception as e:
                img_err = str(e)

        return {
            "status": "ok" if newly_generated_img else "skipped",
            "file": str(image_path),
            "filename": image_path.name,
            "txt_file": str(txt_path),
            "result_image": Path(result_img_path_str).name if result_img_path_str else None,
            "result_image_path": result_img_path_str,
            "ref_image": ref_used_name,
            "image_error": img_err,
            "title": title_text,
            "slug": slug_text,
            "prompt": prompt_text,
            "style": parsed.get("style", ""),
            "aspect_ratio": ar,
            "width": w,
            "height": h,
            "reason": "Đã tạo ảnh kết quả từ prompt có sẵn" if newly_generated_img else "File .txt đã tồn tại (đã bỏ qua vì không chọn ghi đè)",
        }

    # Branch 2: Generate prompt with Ollama, save .txt, and optionally generate image
    try:
        res = await generate_prompt_for_image_bytes(raw_bytes, config) if raw_bytes else await generate_prompt_for_file(image_path, config)
        if isinstance(res, str):
            res = parse_title_and_prompt(res)
        title = res.get("title", "").strip()
        slug_text = res.get("slug", "").strip() or generate_slugs_from_title_text(title)
        prompt_text = res.get("prompt", "").strip()
        ar_res = res.get("aspect_ratio", ar)
        w_res = res.get("width", w)
        h_res = res.get("height", h)
        slug_1 = extract_first_title_slug(title, slug_text)
        slug_filename = slug_1 if slug_1 else f"{image_path.stem}-result"

        raw_ai_output = (res.get("raw_output") or "").strip() if isinstance(res, dict) else ""
        if raw_ai_output:
            file_content = raw_ai_output + "\n"
        elif "\n" in title:
            file_content = f"Title:\n{title}\n\nSlug:\n{slug_text}\n\nPrompt:\n{prompt_text}\n"
        else:
            file_content = f"Title: {title}\nSlug: {slug_text}\n\nPrompt:\n{prompt_text}\n"
        await asyncio.to_thread(txt_path.write_text, file_content, encoding="utf-8")

        result_img_path_str = None
        img_err = None
        ref_used_name = None
        if config.generate_image and prompt_text:
            try:
                ref_bytes = None
                if config.reference_folder and config.reference_folder.strip():
                    ref_info = get_random_reference_image(config.reference_folder)
                    if ref_info:
                        ref_file, ref_bytes = ref_info
                        ref_used_name = ref_file.name
                elif config.reference_face_bytes:
                    ref_bytes = config.reference_face_bytes
                    ref_used_name = "reference.jpg"

                gen_bytes = await generate_image_openai(
                    prompt=prompt_text,
                    api_key=config.openai_api_key,
                    model=config.image_model,
                    quality=config.image_quality,
                    base_url=config.openai_base_url,
                    timeout_seconds=min(config.timeout_seconds, 300.0),
                    reference_image_bytes=ref_bytes,
                    reference_image_filename=ref_used_name or "reference.jpg",
                )
                saved_path = await asyncio.to_thread(
                    save_result_image, gen_bytes, item_dir, slug_filename, result_ext
                )
                result_img_path_str = str(saved_path)
            except Exception as e:
                img_err = str(e)

        return {
            "status": "ok",
            "file": str(image_path),
            "filename": image_path.name,
            "txt_file": str(txt_path),
            "result_image": Path(result_img_path_str).name if result_img_path_str else None,
            "result_image_path": result_img_path_str,
            "ref_image": ref_used_name,
            "image_error": img_err,
            "title": title,
            "slug": slug_text,
            "prompt": prompt_text,
            "style": res.get("style", "") if isinstance(res, dict) else "",
            "raw_output": file_content.strip(),
            "aspect_ratio": ar_res,
            "width": w_res,
            "height": h_res,
        }
    except Exception as exc:
        return {
            "status": "error",
            "file": str(image_path),
            "filename": image_path.name,
            "txt_file": str(txt_path),
            "aspect_ratio": ar,
            "width": w,
            "height": h,
            "error": str(exc),
        }
