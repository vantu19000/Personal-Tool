import asyncio
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import create_app
from app.tools.srt_translator import services
from app.tools.srt_translator.services import SRTTranslationError, TranslationConfig, load_srt, translate_files
import pysrt

app = create_app()
client = TestClient(app)

VALID_SRT_CONTENT = """1
00:00:01,000 --> 00:00:04,000
Hello, world!

2
00:00:05,000 --> 00:00:08,000
How are you?
"""


def test_load_srt_valid(tmp_path: Path):
    f = tmp_path / "test.srt"
    f.write_text(VALID_SRT_CONTENT, encoding="utf-8")
    subs = load_srt(f)
    assert len(subs) == 2
    assert subs[0].text == "Hello, world!"


def test_load_srt_with_bom(tmp_path: Path):
    f = tmp_path / "test_bom.srt"
    f.write_text(VALID_SRT_CONTENT, encoding="utf-8-sig")
    subs = load_srt(f)
    assert len(subs) == 2


def test_load_srt_empty_raises(tmp_path: Path):
    f = tmp_path / "empty.srt"
    f.write_text("", encoding="utf-8")
    with pytest.raises(SRTTranslationError, match="File trống"):
        load_srt(f)


def test_load_srt_invalid_format_raises(tmp_path: Path):
    f = tmp_path / "invalid.srt"
    f.write_text("Just some text without any subtitle formatting", encoding="utf-8")
    with pytest.raises(SRTTranslationError, match="không chứa phụ đề SRT"):
        load_srt(f)


def test_translate_files_logs_and_records_errors(tmp_path: Path):
    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    src_dir.mkdir()

    # 1 valid file, 1 empty/corrupt file
    ok_file = src_dir / "valid.srt"
    ok_file.write_text(VALID_SRT_CONTENT, encoding="utf-8")

    bad_file = src_dir / "corrupted.srt"
    bad_file.write_text("", encoding="utf-8")

    # Mock translate_subtitles so we don't need real Ollama running
    async def mock_translate_subtitles(subs, config, progress=None):
        out_subs = pysrt.SubRipFile()
        for s in subs:
            out_subs.append(pysrt.SubRipItem(index=s.index, start=s.start, end=s.end, text="Xin chào"))
        return out_subs

    with patch.object(services, "translate_subtitles", side_effect=mock_translate_subtitles):
        with patch("app.tools.srt_translator.services.api_logger.error") as mock_api_log:
            report = asyncio.run(translate_files(src_dir, out_dir, config=TranslationConfig(model="test")))

    assert len(report) == 2
    ok_entries = [r for r in report if r["status"] == "ok"]
    bad_entries = [r for r in report if r["status"] != "ok"]

    assert len(ok_entries) == 1
    assert ok_entries[0]["file"] == "valid.srt"

    assert len(bad_entries) == 1
    assert bad_entries[0]["file"] == "corrupted.srt"
    assert "File trống" in bad_entries[0]["error"]

    # Verify api_logger was called for the failed file
    assert mock_api_log.called
    logged_error_message = str(mock_api_log.call_args)
    assert "corrupted.srt" in logged_error_message

    # Verify error.log file was created in output folder
    error_log_path = out_dir / "error.log"
    assert error_log_path.exists()
    content = error_log_path.read_text(encoding="utf-8")
    assert "corrupted.srt" in content
    assert "File trống" in content


def test_srt_translator_router_page():
    resp = client.get("/tools/srt-translator")
    assert resp.status_code == 200
    assert "SRT Translator" in resp.text
    assert "srt_translator_batch_source" in resp.text
    assert "srt_translator_batch_output" in resp.text


def test_srt_translator_translate_empty_file_logs_error():
    with patch("app.tools.srt_translator.router.api_logger.warning") as mock_log:
        resp = client.post(
            "/tools/srt-translator/translate",
            files={"file": ("empty.srt", io.BytesIO(b""), "application/x-subrip")},
            data={"model": "translategemma:4b", "target": "vi"},
        )
    assert resp.status_code == 400
    assert mock_log.called
    assert any("empty.srt" in str(c) for c in mock_log.call_args_list)


def test_srt_translator_folder_batch_streaming(tmp_path: Path):
    src_dir = tmp_path / "batch_src"
    out_dir = tmp_path / "batch_out"
    src_dir.mkdir()

    # 1 valid file, 1 corrupted file
    (src_dir / "1_ok.srt").write_text(VALID_SRT_CONTENT, encoding="utf-8")
    (src_dir / "2_bad.srt").write_text("invalid content", encoding="utf-8")

    async def mock_translate_subtitles(subs, config, progress=None):
        return subs

    with patch.object(services, "translate_subtitles", side_effect=mock_translate_subtitles):
        resp = client.post(
            "/tools/srt-translator/folder",
            data={
                "source_folder": str(src_dir),
                "output_folder": str(out_dir),
                "model": "translategemma:4b",
                "target": "vi",
            },
        )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.strip().split("\n") if line.strip()]

    types = [e["type"] for e in events]
    assert "start" in types
    assert "file_done" in types
    assert "file_error" in types
    assert "done" in types

    done_event = [e for e in events if e["type"] == "done"][0]
    assert done_event["total"] == 2
    assert done_event["ok"] == 1
    assert done_event["failed"] == 1
    assert done_event["error_log"] is not None

    file_error_event = [e for e in events if e["type"] == "file_error"][0]
    assert file_error_event["file"] == "2_bad.srt"
    assert file_error_event["error"] != ""


def test_translate_chunk_recovers_missing_entries():
    """Verify that when Ollama omits 2 items (e.g. 191, 192), it retries the missing items and succeeds."""
    chunk = [
        pysrt.SubRipItem(index=i, text=f"Line {i}")
        for i in range(161, 193)  # 32 items: 161 to 192
    ]

    call_count = 0

    async def mock_ollama_chat(session, config, system_prompt, user_message):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First response: returns items 161..190 (omitting 191, 192)
            items = [{"id": i, "text": f"Dịch {i}"} for i in range(161, 191)]
            return json.dumps(items)
        else:
            # Second response: returns the 2 missing items
            return json.dumps([
                {"id": 191, "text": "Dịch 191"},
                {"id": 192, "text": "Dịch 192"},
            ])

    with patch("app.tools.srt_translator.services._ollama_chat", side_effect=mock_ollama_chat):
        res = asyncio.run(services.translate_chunk(None, TranslationConfig(model="test"), chunk))

    assert len(res) == 32
    assert res[161] == "Dịch 161"
    assert res[190] == "Dịch 190"
    assert res[191] == "Dịch 191"
    assert res[192] == "Dịch 192"
    assert call_count == 2


def test_translate_chunk_falls_back_to_original_when_unresolvable():
    """Verify that if an item fails completely, it keeps the original text rather than crashing."""
    chunk = [pysrt.SubRipItem(index=1, text="Original line 1")]

    async def mock_ollama_fail(*args, **kwargs):
        raise services.SRTFormatError("Cannot parse output")

    with patch("app.tools.srt_translator.services._ollama_chat", side_effect=mock_ollama_fail):
        res = asyncio.run(services.translate_chunk(None, TranslationConfig(model="test"), chunk))

    assert len(res) == 1
    assert res[1] == "Original line 1"

