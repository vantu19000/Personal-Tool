"""Persistent, block-based settings store (JSON on disk).

Design
------
Each tool owns its own *block* of settings. A block is described by metadata
(a display title/description, a Pydantic model for validation, and a list of
renderable fields) in :data:`BLOCKS`. Both the settings router and the
``settings.html`` template render/collect blocks *dynamically* from this
registry — so adding a new tool's configuration is a one-file change here and
requires **no** new route or template.

Settings are stored as a single JSON document at :data:`SETTINGS_FILE`, grouped
by block id::

    {
        "system":        {"home_title": "...", "home_description": "..."},
        "srt_translator": {"system_prompt": "..."},
        "pdf_to_md":     {"pages_per_file": 10, ...}
    }
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Type

from pydantic import BaseModel, Field, ValidationError

from app.core.config import BASE_DIR

# ``app/core/settings_store.py`` -> app/ -> ``app/data`` (git-ignored, local only)
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"


# ---------------------------------------------------------------------------
# Field / block metadata (drives the settings page automatically)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldDef:
    """Metadata for one renderable settings field.

    ``kind`` is one of ``"text" | "textarea" | "number" | "select"``. ``placeholder`` /
    ``help_text`` are surfaced in the UI.
    """

    key: str
    label: str
    kind: str = "text"
    placeholder: str = ""
    help_text: str = ""
    options: List[Dict[str, str]] = field(default_factory=list)


@dataclass
class BlockDef:
    """A single tool's configuration block."""

    id: str
    title: str
    description: str
    model: Type[BaseModel]
    default: Dict[str, Any]
    fields: List[FieldDef] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pydantic models (validation) for each block
# ---------------------------------------------------------------------------


class SystemSettings(BaseModel):
    """App-wide settings block (homepage title + description + shared Ollama config + shared OpenAI/DeepSeek config)."""

    home_title: str = Field(..., max_length=300)
    home_description: str = Field(..., max_length=1000)
    ollama_timeout_seconds: int = Field(600, ge=10, le=86400)
    ollama_base_url: str = Field("http://localhost:11434", max_length=200)
    openai_api_key: str = Field("", max_length=200)
    openai_base_url: str = Field("https://api.openai.com/v1", max_length=300)
    deepseek_api_key: str = Field("", max_length=200)
    deepseek_base_url: str = Field("https://api.deepseek.com", max_length=300)


class PdfToMdSettings(BaseModel):
    """PDF → Markdown settings block."""

    pages_per_file: int = Field(10, ge=1, le=500)
    extract_images: bool = Field(True)
    image_embed_mode: str = Field("folder")
    ocr_images: bool = Field(False)
    ocr_mode: str = Field("auto")
    ollama_model: str = Field("llama3.2-vision", max_length=100)
    gemini_api_key: str = Field("", max_length=200)


class ImageToPromptSettings(BaseModel):
    """Image to Prompt settings block."""

    default_provider: str = Field("ollama", max_length=50)
    default_model: str = Field("qwen3.8:latest", max_length=100)
    default_language: str = Field("pt-BR", max_length=20)
    character_description: str = Field("", max_length=500)
    aspect_ratio_mode: str = Field("none", max_length=50)
    target_aspect_ratio: str = Field("4:5", max_length=50)
    generate_image: bool = Field(False)
    image_model: str = Field("gpt-image-2.5-flare", max_length=100)
    image_quality: str = Field("medium", max_length=50)
    reference_folder: str = Field("", max_length=500)
    system_prompt: str = Field(..., min_length=5, max_length=8000)
    timeout_seconds: int = Field(1200, ge=30, le=86400)


DEFAULT_IMAGE_TO_PROMPT = (
    "Dịch ngược bức ảnh thành prompt tạo ảnh AI chi tiết, dùng để chia sẻ cho người khác.\n\n"
    "YÊU CẦU QUAN TRỌNG VỀ KHUÔN MẶT THAM CHIẾU:\n"
    "Prompt này sẽ được chia sẻ cho người khác. Khi họ dùng prompt, họ sẽ tải lên kèm khuôn mặt của họ để làm ảnh tham chiếu (reference image / face reference). "
    "Do đó, trong nội dung prompt BẮT BUỘC phải nhắc đến việc: khuôn mặt và đặc điểm nhận diện của nhân vật (nhân vật nam hoặc nữ / male or female character / model tùy theo người trong ảnh gốc) sẽ dựa trên ảnh tham chiếu "
    "do người dùng tải lên (ví dụ bằng {output_language}: 'o rosto e os traços faciais devem ser exatamente baseados na imagem de referência anexada'). "
    "Tuyệt đối không mô tả chi tiết khuôn mặt gốc trong ảnh để người dùng dễ thay thế khuôn mặt của họ.\n\n"
    "BẮT CHƯỚC TOÀN BỘ CÁC YẾU TỐ CÒN LẠI TỪ BỨC ẢNH GỐC:\n"
    "- Không gian & Môi trường: Ánh sáng, bóng đổ, không khí xung quanh, nhiệt độ màu.\n"
    "- Phong cách: Phong cách nhiếp ảnh chân thực, độ nét cao, chất lượng hình ảnh cao cấp.\n"
    "- Khoảng cách camera: Cận cảnh (close-up), trung cảnh (medium shot) hoặc toàn thân (full-body).\n"
    "- Vị trí & góc máy camera: Góc ngang tầm mắt (eye-level), góc thấp (low-angle), góc cao, v.v.\n"
    "- Dáng người, hành động, hành vi & cảm xúc: Tư thế, cử chỉ tay, dáng người, cảm xúc tinh tế và chi tiết tới mức nhân vật (nam hoặc nữ) đang nhìn vào đâu (ví dụ: nhìn thẳng vào ống kính, nhìn nghiêng 45 độ, ánh mắt suy tư...).\n"
    "- Tông màu: Bảng màu chủ đạo, độ tương phản và ánh sáng.\n"
    "- Background: Hậu cảnh, bối cảnh xung quanh, chi tiết nội thất/ngoại cảnh và độ sâu trường ảnh (bokeh).\n"
    "- Tỷ lệ ảnh: {aspect_ratio} (hoặc 4:5).\n\n"
    "GỢI Ý 5 TIÊU ĐỀ CHO PROMPT & SLUG (TỐI ƯU SEO):\n"
    "Gợi ý cho tôi 5 cái tên (tiêu đề) cho prompt và slug tương ứng, tối ưu SEO tốt bằng {output_language}.\n"
    "Yêu cầu độ dài: Mỗi tiêu đề BẮT BUỘC phải ngắn gọn, súc tích và GIỚI HẠN DƯỚI 80 KÝ TỰ (tối đa 80 ký tự) để tối ưu hiển thị SEO.\n"
    "Định dạng bắt buộc cho từng tiêu đề (nhận diện đúng chủ thể nam hoặc nữ từ ảnh gốc):\n"
    "[Loại ảnh: Retrato / Foto Editorial / Foto Executiva] + [Chủ thể: de uma mulher elegante / Feminina (nếu là nữ) hoặc de um homem elegante / Masculino (nếu là nam)] + [Tư thế/Bối cảnh/Điểm nhấn]\n\n"
    "CẤU TRÚC PHẦN PROMPT (BẮT BUỘC CHIA THEO TỪNG PHẦN, MỖI PHẦN XUỐNG DÒNG):\n"
    "Trong mục 'Prompt:', KHÔNG ĐƯỢC viết thành một đoạn văn duy nhất. BẮT BUỘC phải chia theo từng phần rõ ràng, mỗi phần nằm trên một dòng riêng biệt:\n"
    "- Subject: Mô tả chủ thể (nam hoặc nữ), độ tuổi ước tính và chỉ định khuôn mặt dựa trên ảnh tham chiếu đính kèm bằng {output_language}.\n"
    "- Pose: Tư thế, dáng đứng/ngồi, cử chỉ tay chân, hướng cơ thể bằng {output_language}.\n"
    "- Expression: Biểu cảm khuôn mặt, ánh mắt nhìn thẳng vào ống kính máy ảnh hoặc nhìn nghiêng bằng {output_language}.\n"
    "- Clothing: Trang phục, phụ kiện, màu sắc, chất liệu vải bằng {output_language}.\n"
    "- Background: Hậu cảnh, bối cảnh không gian, chi tiết nội thất/ngoại cảnh, độ mờ trường ảnh (bokeh) bằng {output_language}.\n"
    "- Lighting: Ánh sáng, bóng đổ, nguồn sáng, nhiệt độ màu, ánh sáng tự nhiên/studio bằng {output_language}.\n"
    "- Camera: Khoảng cách camera (close-up/medium shot/full-body), góc máy, tiêu cự ống kính bằng {output_language}.\n"
    "- Style: Phong cách nhiếp ảnh chân thực (photorealistic), độ sắc nét cao cấp bằng {output_language}.\n\n"
    "NGÔN NGỮ ĐẦU RA:\n"
    "- Cả 5 Tiêu đề và Nội dung các phần trong Prompt BẮT BUỘC phải viết bằng: {output_language}.\n"
    "- Slug: là slug URL chuẩn SEO viết thường, không dấu, ngăn cách bằng dấu gạch ngang (-) cho từng tiêu đề tương ứng.\n\n"
    "ĐỊNH DẠNG TRẢ VỀ (Bắt buộc giữ đúng các nhãn 'Title:', 'Slug:' và 'Prompt:'):\n"
    "Title:\n"
    "1. <Tiêu đề 1 dưới 80 ký tự>\n"
    "2. <Tiêu đề 2 dưới 80 ký tự>\n"
    "3. <Tiêu đề 3 dưới 80 ký tự>\n"
    "4. <Tiêu đề 4 dưới 80 ký tự>\n"
    "5. <Tiêu đề 5 dưới 80 ký tự>\n\n"
    "Slug:\n"
    "1. <slug-tieu-de-1>\n"
    "2. <slug-tieu-de-2>\n"
    "3. <slug-tieu-de-3>\n"
    "4. <slug-tieu-de-4>\n"
    "5. <slug-tieu-de-5>\n\n"
    "Prompt:\n"
    "Subject: <mô tả chủ thể & khuôn mặt tham chiếu bằng {output_language}>\n"
    "Pose: <mô tả tư thế, cử chỉ bằng {output_language}>\n"
    "Expression: <mô tả biểu cảm, ánh mắt bằng {output_language}>\n"
    "Clothing: <mô tả trang phục bằng {output_language}>\n"
    "Background: <mô tả bối cảnh, hậu cảnh bằng {output_language}>\n"
    "Lighting: <mô tả ánh sáng, không khí bằng {output_language}>\n"
    "Camera: <mô tả góc máy, khoảng cách bằng {output_language}>\n"
    "Style: <mô tả phong cách ảnh bằng {output_language}>"
)


class ImageCompressorSettings(BaseModel):
    """Image Compressor settings block."""

    default_quality: int = Field(20, ge=1, le=100)
    backup_folder_name: str = Field("backup", min_length=1, max_length=100)


class WordPressSettings(BaseModel):
    """WordPress REST API settings block."""

    site_url: str = Field("https://ondebug.net", max_length=300)
    username: str = Field("", max_length=200)
    api_key: str = Field("", max_length=500)
    auth_mode: str = Field("basic", max_length=20)
    default_html_filename: str = Field("article.html", min_length=1, max_length=200)
    posts_per_page: int = Field(20, ge=1, le=100)
    timeout_seconds: int = Field(60, ge=5, le=600)


class SRTSettings(BaseModel):
    """SRT Translator settings block (the model's system prompt).

    The prompt may contain the literal placeholder ``{target_language}`` which
    is substituted with the chosen target language per request.
    """

    system_prompt: str = Field(..., min_length=5, max_length=8000)


# Default SRT prompt — kept in sync with the historical built-in prompt.
DEFAULT_SRT_PROMPT = (
    "Bạn là trình dịch phụ đề chuyên dụng. "
    "Chỉ dịch giá trị 'text' sang {target_language}. "
    "Giữ nguyên cấu trúc JSON và id, không giải thích, "
    "không thêm lời chào, không bọc markdown thừa. "
    "Trả về DUY NHẤT một mảng JSON gồm các đối tượng "
    '{"id": <số nguyên>, "text": "<bản dịch>"} — id giữ nguyên, '
    "trật tự giữ nguyên, số lượng phần tử bằng với đầu vào."
)


class XLSXSettings(BaseModel):
    """XLSX Translator settings block (system prompt)."""

    system_prompt: str = Field(..., min_length=5, max_length=8000)


DEFAULT_XLSX_PROMPT = (
    "Bạn là trình dịch thuật đa ngôn ngữ chuyên nghiệp. "
    "Với mỗi phần tử trong mảng JSON đầu vào, hãy TỰ ĐỘNG PHÁT HIỆN ngôn ngữ nguồn của 'text' "
    "(mỗi dòng có thể thuộc một ngôn ngữ khác nhau như tiếng Anh, Bồ Đào Nha, Pháp, Tây Ban Nha, "
    "Đức, Hungary, Indonesia, Nhật, Hàn, Trung, Việt, v.v.) và dịch chính xác, tự nhiên sang {target_language}. "
    "Nếu 'text' đã là {target_language} hoặc là mã số/ký hiệu thuần túy, hãy giữ nguyên hợp lý. "
    "Giữ nguyên cấu trúc JSON và id, không giải thích, không thêm lời chào, không bọc markdown thừa. "
    "Trả về DUY NHẤT một mảng JSON gồm các đối tượng "
    '{"id": <số nguyên>, "text": "<bản dịch>"} — id giữ nguyên, '
    "trật tự giữ nguyên, số lượng phần tử bằng với đầu vào."
)


# ---------------------------------------------------------------------------
# Block registry — ADD A NEW TOOL'S CONFIG BLOCK HERE
# ---------------------------------------------------------------------------

BLOCKS: Dict[str, BlockDef] = {
    "system": BlockDef(
        id="system",
        title="System",
        description="Cấu hình chung của ứng dụng (trang chủ).",
        model=SystemSettings,
        default={
            "home_title": "Chào mừng đến với Personal Multi-Tool 👋",
            "home_description": (
                "Bộ công cụ web chạy local. Chọn một tool từ sidebar bên "
                "trái để bắt đầu."
            ),
            "ollama_timeout_seconds": 600,
            "ollama_base_url": "http://localhost:11434",
            "openai_api_key": "",
            "openai_base_url": "https://api.openai.com/v1",
            "deepseek_api_key": "",
            "deepseek_base_url": "https://api.deepseek.com",
        },
        fields=[
            FieldDef(
                key="home_title",
                label="Tiêu đề trang chủ",
                kind="text",
                placeholder="Tiêu đề hiển thị ở đầu trang chủ",
            ),
            FieldDef(
                key="home_description",
                label="Mô tả trang chủ",
                kind="textarea",
                placeholder="Mô tả ngắn gọn của trang chủ",
            ),
            FieldDef(
                key="ollama_timeout_seconds",
                label="Thời gian chờ Ollama dùng chung (giây)",
                kind="number",
                placeholder="600",
                help_text="Thời gian chờ tối đa (giây) cho mọi tính năng gọi Ollama. Mặc định 600s (10 phút).",
            ),
            FieldDef(
                key="ollama_base_url",
                label="Địa chỉ máy chủ Ollama",
                kind="text",
                placeholder="http://localhost:11434",
                help_text="Endpoint URL của máy chủ Ollama cục bộ.",
            ),
            FieldDef(
                key="openai_api_key",
                label="OpenAI API Key (Dùng chung hệ thống)",
                kind="password",
                placeholder="sk-...",
                help_text="Khóa API OpenAI dùng chung cho toàn hệ thống (bắt đầu bằng sk-...).",
            ),
            FieldDef(
                key="openai_base_url",
                label="OpenAI Base URL (Dùng chung hệ thống)",
                kind="text",
                placeholder="https://api.openai.com/v1",
                help_text="Địa chỉ endpoint OpenAI API dùng chung (mặc định https://api.openai.com/v1).",
            ),
            FieldDef(
                key="deepseek_api_key",
                label="DeepSeek API Key (Dùng chung hệ thống)",
                kind="password",
                placeholder="sk-...",
                help_text="Khóa API DeepSeek dùng chung (bắt đầu bằng sk-...). Có thể cấu hình tại đây, trong app/data/settings.json hoặc biến môi trường DEEPSEEK_API_KEY.",
            ),
            FieldDef(
                key="deepseek_base_url",
                label="DeepSeek Base URL (Dùng chung hệ thống)",
                kind="text",
                placeholder="https://api.deepseek.com",
                help_text="Địa chỉ endpoint DeepSeek API (mặc định https://api.deepseek.com).",
            ),
        ],
    ),
    "image_to_prompt": BlockDef(
        id="image_to_prompt",
        title="Image to Prompt",
        description="Cấu hình cho tool dịch ngược ảnh sang prompt AI qua Ollama Vision hoặc DeepSeek API.",
        model=ImageToPromptSettings,
        default={
            "default_provider": "ollama",
            "default_model": "qwen3.8:latest",
            "default_language": "pt-BR",
            "character_description": "",
            "aspect_ratio_mode": "none",
            "target_aspect_ratio": "4:5",
            "generate_image": False,
            "image_model": "gpt-image-2.5-flare",
            "image_quality": "medium",
            "reference_folder": "",
            "system_prompt": DEFAULT_IMAGE_TO_PROMPT,
            "timeout_seconds": 1200,
        },
        fields=[
            FieldDef(
                key="default_model",
                label="Model Ollama mặc định",
                kind="text",
                placeholder="qween3.8",
                help_text="Tên model Vision trên Ollama (ví dụ: qween3.8, qwen2.5-vl, llava).",
            ),
            FieldDef(
                key="default_language",
                label="Ngôn ngữ Prompt mặc định",
                kind="text",
                placeholder="en",
                help_text="Mã ngôn ngữ prompt sinh ra (vd: en cho tiếng Anh, vi cho tiếng Việt).",
            ),
            FieldDef(
                key="aspect_ratio_mode",
                label="Cách bắt chước tỷ lệ ảnh gốc",
                kind="select",
                options=[
                    {"value": "none", "label": "Tắt (không tự động gắn tỷ lệ)"},
                    {"value": "natural", "label": "Chỉ câu tự nhiên (Aspect ratio: {ratio})"},
                ],
                help_text="Tự động đo tỷ lệ khung hình của ảnh gốc và gắn vào prompt đầu ra.",
            ),
            FieldDef(
                key="timeout_seconds",
                label="Thời gian chờ tối đa (giây)",
                kind="number",
                placeholder="1200",
                help_text="Thời gian chờ Ollama xử lý mỗi ảnh (mặc định 1200s = 20 phút).",
            ),
            FieldDef(
                key="system_prompt",
                label="Chỉ dẫn trích xuất prompt (System Prompt)",
                kind="textarea",
                placeholder="Prompt gửi cho Ollama...",
                help_text="Câu lệnh gửi cho AI. Hỗ trợ các biến: {output_language}, {aspect_ratio}, {width}, {height}.",
            ),
            FieldDef(
                key="generate_image",
                label="Tạo ảnh với OpenAI API (Mặc định)",
                kind="checkbox",
                help_text="Tự động gọi OpenAI API để tạo ảnh từ prompt sinh ra (mặc định tắt).",
            ),
            FieldDef(
                key="image_model",
                label="Model OpenAI tạo ảnh mặc định",
                kind="select",
                options=[
                    {"value": "gpt-image-2.5-flare", "label": "gpt-image-2.5-flare (Mặc định)"},
                    {"value": "gpt-image-2.6-flare", "label": "gpt-image-2.6-flare"},
                    {"value": "gpt-image-2.6-sunburst", "label": "gpt-image-2.6-sunburst"},
                    {"value": "gpt-image-2.5-sunburst", "label": "gpt-image-2.5-sunburst"},
                ],
                help_text="Model OpenAI tạo ảnh khi bật tùy chọn tạo ảnh.",
            ),
            FieldDef(
                key="image_quality",
                label="Chất lượng ảnh mặc định",
                kind="select",
                options=[
                    {"value": "medium", "label": "medium (Mặc định)"},
                    {"value": "low", "label": "low"},
                    {"value": "high", "label": "high"},
                ],
                help_text="Chất lượng ảnh tạo ra bởi OpenAI API (low, medium, high).",
            ),
            FieldDef(
                key="reference_folder",
                label="Thư mục ảnh tham chiếu mặc định",
                kind="text",
                placeholder="D:\\Photos\\FaceReferences",
                help_text="Thư mục chứa ảnh tham chiếu, hệ thống chọn ngẫu nhiên 1 ảnh đính kèm mỗi lần tạo ảnh.",
            ),
        ],
    ),
    "srt_translator": BlockDef(
        id="srt_translator",
        title="SRT Translator",
        description="Cấu hình cho tool dịch phụ đề .srt.",
        model=SRTSettings,
        default={"system_prompt": DEFAULT_SRT_PROMPT},
        fields=[
            FieldDef(
                key="system_prompt",
                label="System prompt dịch",
                kind="textarea",
                placeholder="{target_language}",
                help_text=(
                    "Prompt gửi cho model Ollama. Dùng {target_language} để "
                    "điền ngôn ngữ đích (được thay tự động khi dịch)."
                ),
            ),
        ],
    ),
    "xlsx_translator": BlockDef(
        id="xlsx_translator",
        title="XLSX Translator",
        description="Cấu hình cho tool dịch file Excel (.xlsx) cột 1 sang cột 2.",
        model=XLSXSettings,
        default={"system_prompt": DEFAULT_XLSX_PROMPT},
        fields=[
            FieldDef(
                key="system_prompt",
                label="System prompt dịch XLSX",
                kind="textarea",
                placeholder="{target_language}",
                help_text=(
                    "Prompt gửi cho model Ollama. Dùng {target_language} để "
                    "điền ngôn ngữ đích (mặc định tiếng Việt)."
                ),
            ),
        ],
    ),
    "pdf_to_md": BlockDef(
        id="pdf_to_md",
        title="PDF to Markdown",
        description="Cấu hình cho tool chuyển PDF sang Markdown (hỗ trợ văn bản, ảnh minh họa và OCR).",
        model=PdfToMdSettings,
        default={
            "pages_per_file": 10,
            "extract_images": True,
            "image_embed_mode": "folder",
            "ocr_images": False,
            "ocr_mode": "auto",
            "ollama_model": "llama3.2-vision",
            "gemini_api_key": "",
        },
        fields=[
            FieldDef(
                key="pages_per_file",
                label="Số trang mỗi file Markdown",
                kind="number",
                placeholder="10",
                help_text=(
                    "Mỗi file .md sẽ chứa tối đa số trang này (từ 1 đến 500). "
                    "PDF dài hơn sẽ được tách thành nhiều file/zip."
                ),
            ),
            FieldDef(
                key="extract_images",
                label="Trích xuất hình ảnh minh họa (true / false)",
                kind="text",
                placeholder="true",
                help_text="Trích xuất sơ đồ, biểu đồ, hình vẽ và chèn vào vị trí tương ứng trong Markdown.",
            ),
            FieldDef(
                key="image_embed_mode",
                label="Cách lưu ảnh (folder / base64)",
                kind="text",
                placeholder="folder",
                help_text="folder: nén file zip chứa folder images/; base64: nhúng thẳng mã base64 vào file .md.",
            ),
            FieldDef(
                key="ocr_images",
                label="Chuyển ảnh và trang scan sang text (true / false)",
                kind="text",
                placeholder="false",
                help_text="true: nhận diện chữ OCR từ ảnh và trang scan sang text Markdown; false: giữ nguyên ảnh scan.",
            ),
            FieldDef(
                key="ocr_mode",
                label="Chế độ OCR cho trang scan (auto / gemini / ollama / off)",
                kind="text",
                placeholder="auto",
                help_text="auto: tự động fallback; gemini: dùng Google Gemini; ollama: dùng model vision local; off: tắt OCR.",
            ),
            FieldDef(
                key="gemini_api_key",
                label="Gemini API Key (Tùy chọn cho OCR AI)",
                kind="text",
                placeholder="AIzaSy...",
                help_text="API key Gemini miễn phí từ Google AI Studio để nhận diện chữ tiếng Việt từ trang scan.",
            ),
            FieldDef(
                key="ollama_model",
                label="Tên model Ollama Vision",
                kind="text",
                placeholder="llama3.2-vision",
                help_text="Model multimodal trên Ollama (ví dụ llama3.2-vision, llava, minicpm-v).",
            ),
        ],
    ),
    "image_compressor": BlockDef(
        id="image_compressor",
        title="Nén Ảnh",
        description="Cấu hình mặc định cho công cụ Nén Ảnh (tỷ lệ % chất lượng nén và thư mục sao lưu).",
        model=ImageCompressorSettings,
        default={
            "default_quality": 20,
            "backup_folder_name": "backup",
        },
        fields=[
            FieldDef(
                key="default_quality",
                label="Tỷ lệ % nén ảnh mặc định (1 - 100)",
                kind="number",
                placeholder="20",
                help_text="Số nguyên từ 1 đến 100. Mặc định là 20% (mức nén cao, tiết kiệm dung lượng tối đa).",
            ),
            FieldDef(
                key="backup_folder_name",
                label="Tên thư mục sao lưu ảnh gốc",
                kind="text",
                placeholder="backup",
                help_text="Tên thư mục con tự động tạo để chứa ảnh gốc khi nén theo thư mục (mặc định: backup).",
            ),
        ],
    ),
    "wordpress": BlockDef(
        id="wordpress",
        title="WordPress (ondebug.net)",
        description="Cấu hình kết nối WordPress REST API để xem danh sách bài viết, upload ảnh và ghép nội dung.",
        model=WordPressSettings,
        default={
            "site_url": "https://ondebug.net",
            "username": "",
            "api_key": "",
            "auth_mode": "basic",
            "default_html_filename": "article.html",
            "posts_per_page": 20,
            "timeout_seconds": 60,
        },
        fields=[
            FieldDef(
                key="site_url",
                label="Domain / URL trang WordPress",
                kind="text",
                placeholder="https://ondebug.net",
                help_text="Địa chỉ trang WordPress (không cần /wp-json). Mặc định: https://ondebug.net.",
            ),
            FieldDef(
                key="auth_mode",
                label="Chế độ xác thực API",
                kind="select",
                options=[
                    {"value": "basic", "label": "Application Password (Basic Auth: Username + API Key)"},
                    {"value": "bearer", "label": "Bearer Token (JWT / Custom API Key)"},
                ],
                help_text="Mặc định WordPress REST API dùng Application Password (Basic Auth).",
            ),
            FieldDef(
                key="username",
                label="Username WordPress",
                kind="text",
                placeholder="admin",
                help_text="Bắt buộc khi dùng Application Password (Basic Auth). Bỏ trống nếu dùng Bearer Token.",
            ),
            FieldDef(
                key="api_key",
                label="API Key / Application Password",
                kind="password",
                placeholder="xxxx xxxx xxxx xxxx xxxx xxxx",
                help_text="Tạo trong WP Admin → Users → Profile → Application Passwords.",
            ),
            FieldDef(
                key="default_html_filename",
                label="Tên file HTML nội dung mặc định",
                kind="text",
                placeholder="article.html",
                help_text="Tên file HTML nằm trong thư mục bài viết (mặc định: article.html).",
            ),
            FieldDef(
                key="posts_per_page",
                label="Số bài viết mỗi trang",
                kind="number",
                placeholder="20",
                help_text="Số bài viết hiển thị mỗi trang khi tải danh sách từ WordPress (1 - 100).",
            ),
            FieldDef(
                key="timeout_seconds",
                label="Thời gian chờ API (giây)",
                kind="number",
                placeholder="60",
                help_text="Thời gian chờ tối đa cho mỗi request gọi WordPress API (5 - 600 giây).",
            ),
        ],
    ),
}


class SettingsValidationError(ValueError):
    """Raised when submitted settings fail Pydantic validation."""


def _format_validation_error(block_title: str, exc: ValidationError) -> str:
    """Format Pydantic ValidationError into a user-friendly message."""
    messages = []
    for err in exc.errors():
        field_name = " -> ".join(str(loc) for loc in err.get("loc", []))
        msg = err.get("msg", "Giá trị không hợp lệ")
        if "Input should be less than or equal to" in msg:
            limit = msg.split("equal to")[-1].strip()
            clean_msg = f"giá trị phải nhỏ hơn hoặc bằng {limit}"
        elif "Input should be greater than or equal to" in msg:
            limit = msg.split("equal to")[-1].strip()
            clean_msg = f"giá trị phải lớn hơn hoặc bằng {limit}"
        elif "String should have at least" in msg:
            clean_msg = f"độ dài chuỗi quá ngắn ({msg})"
        elif "String should have at most" in msg:
            clean_msg = f"độ dài chuỗi vượt quá giới hạn ({msg})"
        else:
            clean_msg = msg

        if field_name:
            messages.append(f"[{block_title}] {field_name}: {clean_msg}")
        else:
            messages.append(f"[{block_title}]: {clean_msg}")
    return "; ".join(messages) if messages else str(exc)


def _default_data() -> Dict[str, Dict[str, Any]]:
    """Fresh defaults for every registered block."""
    return {block_id: copy.deepcopy(block.default) for block_id, block in BLOCKS.items()}


def _merge_over_defaults(
    defaults: Dict[str, Dict[str, Any]], raw: Any
) -> Dict[str, Dict[str, Any]]:
    """Merge persisted values over defaults.

    Only keys that exist in the current registry are kept, so stale/removed
    fields from an older settings file never leak into the schema.
    """
    merged = copy.deepcopy(defaults)
    if not isinstance(raw, dict):
        return merged
    for block_id, block_vals in raw.items():
        if block_id not in merged or not isinstance(block_vals, dict):
            continue
        for key, value in block_vals.items():
            if key in merged[block_id]:
                merged[block_id][key] = value
    return merged


class SettingsStore:
    """Thread-safe in-memory + on-disk settings store."""

    def __init__(self, path: Path = SETTINGS_FILE) -> None:
        self._path = path
        self._lock = RLock()
        self._data = self._load()

    # -- internal ----------------------------------------------------------
    def _load(self) -> Dict[str, Dict[str, Any]]:
        defaults = _default_data()
        if not self._path.exists():
            return defaults
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return defaults
        return _merge_over_defaults(defaults, raw)

    def _persist(self) -> None:
        """Atomic write (temp file + rename) so a crash never corrupts the file."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self._path)

    # -- public API --------------------------------------------------------
    def get_all(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data)

    def get_block(self, block_id: str) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data.get(block_id, {}))

    def get_field(self, block_id: str, key: str, default: Any = None) -> Any:
        with self._lock:
            value = self._data.get(block_id, {}).get(key)
            return default if value is None else value

    def save_blocks(
        self, blocks: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Dict[str, Any]]:
        """Validate + persist a partial update (block_id -> {field: value}).

        Unknown blocks / fields are ignored. Returns the full stored state.
        Raises :class:`SettingsValidationError` on invalid input.
        """
        with self._lock:
            staged: Dict[str, Dict[str, Any]] = {}
            for block_id, values in (blocks or {}).items():
                block = BLOCKS.get(block_id)
                if block is None or not isinstance(values, dict):
                    continue
                valid_keys = set(block.model.model_fields.keys())
                candidate = {
                    k: v
                    for k, v in self._data.get(block_id, {}).items()
                    if k in valid_keys
                }
                candidate.update({k: v for k, v in values.items() if k in valid_keys})
                try:
                    validated = block.model.model_validate(candidate)
                except ValidationError as exc:
                    raise SettingsValidationError(_format_validation_error(block.title, exc)) from exc
                staged[block_id] = validated.model_dump()
            self._data.update(staged)
            self._persist()
            return copy.deepcopy(self._data)

    def reset(self) -> Dict[str, Dict[str, Any]]:
        """Restore every block to its defaults and persist."""
        with self._lock:
            self._data = _default_data()
            self._persist()
            return copy.deepcopy(self._data)


# Application-wide singleton.
settings_store = SettingsStore()


# ---------------------------------------------------------------------------
# Module-level convenience functions — stable public API.
#
# These delegate to the singleton above so callers can simply do:
#     from app.core import settings_store
#     settings_store.get_field("srt_translator", "system_prompt")
# without caring about the instance.
# ---------------------------------------------------------------------------


def get_all() -> Dict[str, Dict[str, Any]]:
    """Return the full effective settings state (defaults + user overrides)."""
    return settings_store.get_all()


def get_block(block_id: str) -> Dict[str, Any]:
    """Return the effective settings dict for a single block."""
    return settings_store.get_block(block_id)


def get_field(block_id: str, key: str, default: Any = None) -> Any:
    """Return one effective field value (defaults + user overrides)."""
    return settings_store.get_field(block_id, key, default)


def save_blocks(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Persist user overrides (full replace) and return the new state."""
    return settings_store.save_blocks(payload)


def reset() -> Dict[str, Dict[str, Any]]:
    """Delete the user overrides file and return the fresh default state."""
    return settings_store.reset()
