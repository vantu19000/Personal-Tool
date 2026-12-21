import asyncio
import io
import json
from unittest.mock import patch

import openpyxl
from fastapi.testclient import TestClient

from main import create_app
from app.tools.xlsx_translator import services
from app.tools.xlsx_translator.services import (
    XLSXFormatError,
    XLSXTranslationConfig,
    XLSXTranslationError,
    extract_sheet1_rows,
    translate_chunk,
    translate_workbook_bytes,
)

app = create_app()
client = TestClient(app)


def _make_xlsx_bytes(rows: list, extra_sheet: bool = False) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for r_idx, val in enumerate(rows, start=1):
        ws.cell(row=r_idx, column=1).value = val
    if extra_sheet:
        ws2 = wb.create_sheet("OtherSheet")
        ws2["A1"] = "Keep me"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_translator_page_renders_vi_and_en():
    resp_vi = client.get("/tools/xlsx-translator?lang=vi")
    assert resp_vi.status_code == 200
    assert "XLSX Translator" in resp_vi.text
    assert "translategemma:4b" in resp_vi.text
    assert "checkOllamaConnection()" in resp_vi.text

    resp_en = client.get("/tools/xlsx-translator?lang=en")
    assert resp_en.status_code == 200
    assert "Auto-detect source language" in resp_en.text


def test_xlsx_translator_models_online_and_offline():
    async def mock_models(*args, **kwargs):
        return ["llama3.2:latest", "translategemma:4b"]

    with patch.object(services, "list_ollama_models", side_effect=mock_models):
        resp = client.get("/tools/xlsx-translator/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["online"] is True
    assert data["default"] == "translategemma:4b"
    assert "translategemma:4b" in data["models"]

    async def mock_offline(*args, **kwargs):
        raise XLSXTranslationError("Offline")

    with patch.object(services, "list_ollama_models", side_effect=mock_offline):
        resp_off = client.get("/tools/xlsx-translator/models")
    assert resp_off.status_code == 200
    assert resp_off.json()["online"] is False


def test_extract_sheet1_rows_skips_blanks_and_separates_numbers():
    raw = _make_xlsx_bytes(["Keywords", "gemini", None, "   ", 12345, "à quoi sert gemini"])
    wb = openpyxl.load_workbook(io.BytesIO(raw))

    to_translate, passthrough, total = extract_sheet1_rows(wb, skip_header=True)
    assert total == 3
    assert passthrough == {5: "12345"}
    assert to_translate == [(2, "gemini"), (6, "à quoi sert gemini")]


def test_translate_workbook_bytes_preserves_sheet1_col1_and_writes_col2():
    raw = _make_xlsx_bytes(
        ["Keywords", "how to prompt gemini", "à quoi sert gemini", 999, "tiện ích gemini"],
        extra_sheet=True,
    )

    captured_prompts: list[str] = []

    async def mock_ollama_chat(session, config, system_prompt, user_message):
        captured_prompts.append(system_prompt)
        # Parse payload from user_message
        json_part = user_message[user_message.index("[") :]
        items = json.loads(json_part)
        translated = [{"id": it["id"], "text": f"VI:{it['text']}"} for it in items]
        return json.dumps(translated, ensure_ascii=False)

    with patch("app.tools.xlsx_translator.services._ollama_chat", side_effect=mock_ollama_chat):
        out_bytes, stats = asyncio.run(
            translate_workbook_bytes(
                raw,
                XLSXTranslationConfig(
                    base_url="http://localhost:11434",
                    model="translategemma:4b",
                    target_language="Tiếng Việt",
                    skip_header=True,
                ),
            )
        )

    assert stats == {"total_rows": 4, "translated_rows": 3, "passthrough_rows": 1}
    assert any("TỰ ĐỘNG PHÁT HIỆN" in p for p in captured_prompts)

    out_wb = openpyxl.load_workbook(io.BytesIO(out_bytes))
    ws1 = out_wb.worksheets[0]
    assert ws1.cell(1, 1).value == "Keywords"
    assert ws1.cell(1, 2).value is None  # skipped header
    assert ws1.cell(2, 1).value == "how to prompt gemini"
    assert ws1.cell(2, 2).value == "VI:how to prompt gemini"
    assert ws1.cell(3, 2).value == "VI:à quoi sert gemini"
    assert ws1.cell(4, 2).value == "999"
    assert ws1.cell(5, 2).value == "VI:tiện ích gemini"
    assert out_wb["OtherSheet"]["A1"].value == "Keep me"


def test_translate_chunk_recovers_missing_and_falls_back():
    chunk = [(1, "Hello"), (2, "World")]
    calls = 0

    async def mock_partial(session, config, system_prompt, user_message):
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps([{"id": 1, "text": "Xin chào"}])
        return json.dumps([{"id": 2, "text": "Thế giới"}])

    with patch("app.tools.xlsx_translator.services._ollama_chat", side_effect=mock_partial):
        res = asyncio.run(translate_chunk(None, XLSXTranslationConfig(base_url="http://localhost:11434"), chunk))
    assert res == {1: "Xin chào", 2: "Thế giới"}
    assert calls == 2

    async def mock_fail(*args, **kwargs):
        raise XLSXFormatError("bad json")

    with patch("app.tools.xlsx_translator.services._ollama_chat", side_effect=mock_fail):
        res_fallback = asyncio.run(
            translate_chunk(None, XLSXTranslationConfig(base_url="http://localhost:11434", max_retries=0), [(1, "Fallback")])
        )
    assert res_fallback == {1: "Fallback"}


def test_xlsx_translator_translate_endpoint_and_validation():
    # Invalid extension
    resp_ext = client.post(
        "/tools/xlsx-translator/translate",
        files={"file": ("test.csv", io.BytesIO(b"a,b"), "text/csv")},
        data={"model": "translategemma:4b", "target": "vi"},
    )
    assert resp_ext.status_code == 400

    # Empty file
    resp_empty = client.post(
        "/tools/xlsx-translator/translate",
        files={"file": ("empty.xlsx", io.BytesIO(b""), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"model": "translategemma:4b", "target": "vi"},
    )
    assert resp_empty.status_code == 400

    # Valid upload
    raw = _make_xlsx_bytes(["hello", "bonjour"])

    async def mock_ollama_chat(session, config, system_prompt, user_message):
        json_part = user_message[user_message.index("[") :]
        items = json.loads(json_part)
        return json.dumps([{"id": it["id"], "text": f"Dịch-{it['text']}"} for it in items])

    with patch("app.tools.xlsx_translator.services._ollama_chat", side_effect=mock_ollama_chat):
        resp_ok = client.post(
            "/tools/xlsx-translator/translate",
            files={"file": ("keywords.xlsx", io.BytesIO(raw), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            data={"model": "translategemma:4b", "target": "vi"},
        )
    assert resp_ok.status_code == 200
    assert "keywords.vi.xlsx" in resp_ok.headers["content-disposition"]

    wb = openpyxl.load_workbook(io.BytesIO(resp_ok.content))
    ws = wb.worksheets[0]
    assert ws.cell(1, 2).value == "Dịch-hello"
    assert ws.cell(2, 2).value == "Dịch-bonjour"


def test_xlsx_translator_stream_and_download():
    raw = _make_xlsx_bytes(["gemini ai", "gemini foto"])

    async def mock_ollama_chat(session, config, system_prompt, user_message):
        json_part = user_message[user_message.index("[") :]
        items = json.loads(json_part)
        return json.dumps([{"id": it["id"], "text": f"VI-{it['text']}"} for it in items])

    with patch("app.tools.xlsx_translator.services._ollama_chat", side_effect=mock_ollama_chat):
        resp = client.post(
            "/tools/xlsx-translator/translate-stream",
            files={"file": ("sample.xlsx", io.BytesIO(raw), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            data={"model": "translategemma:4b", "target": "vi"},
        )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.strip().splitlines() if line.strip()]
    types = [e["type"] for e in events]
    assert types[0] == "start"
    assert "progress" in types
    assert types[-1] == "done"

    done_evt = events[-1]
    assert done_evt["filename"] == "sample.vi.xlsx"

    dl_resp = client.get(done_evt["download_url"])
    assert dl_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
    assert wb.worksheets[0].cell(1, 2).value == "VI-gemini ai"
    assert wb.worksheets[0].cell(2, 2).value == "VI-gemini foto"
