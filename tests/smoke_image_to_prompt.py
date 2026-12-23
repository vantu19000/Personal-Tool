"""Smoke test for the Image to Prompt tool (run with: python tests/smoke_image_to_prompt.py)."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

if sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except AttributeError:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)

print("1. Kiểm tra trang giao diện Image to Prompt render thành công...")
r = client.get("/tools/image-to-prompt")
assert r.status_code == 200, f"Status code: {r.status_code}"
assert "Image to Prompt" in r.text
assert "qwen3.8:latest" in r.text or "qwen" in r.text
assert "ollama-status-pill" in r.text
assert "ollama-offline-banner" in r.text
print("   -> OK!")

print("1b. Kiểm tra alias URL /tools/prompt-pronto...")
r_alias = client.get("/tools/prompt-pronto")
assert r_alias.status_code == 200
assert "Prompt Pronto" in r_alias.text
print("   -> OK! Alias /tools/prompt-pronto hoạt động tốt.")

print("2. Kiểm tra Dashboard và Sidebar hiển thị công cụ...")
r = client.get("/")
assert r.status_code == 200
assert "/tools/image-to-prompt" in r.text
print("   -> OK!")

print("3. Kiểm tra endpoint lấy danh sách model (/models)...")
r = client.get("/tools/image-to-prompt/models")
assert r.status_code == 200
body = r.json()
assert "online" in body
assert "models" in body
assert body["default"] == "qwen3.8:latest"
print(f"   -> OK! (online={body['online']}, models={len(body['models'])})")

print("4. Kiểm tra quét thư mục ảnh (/scan)...")
temp_dir = Path(tempfile.mkdtemp(prefix="test_img_prompt_"))
try:
    # Tạo ảnh giả lập
    img1 = temp_dir / "image1.jpg"
    img1.write_bytes(b"\xFF\xD8\xFF\xE0dummy_jpg_1")
    img2 = temp_dir / "image2.png"
    img2.write_bytes(b"\x89PNGdummy_png_2")
    # Tạo sẵn 1 file txt
    txt1 = temp_dir / "image1.txt"
    txt1.write_text("existing prompt 1", encoding="utf-8")

    r = client.get(f"/tools/image-to-prompt/scan?folder={temp_dir}")
    assert r.status_code == 200
    scan_body = r.json()
    assert scan_body["count"] == 2
    assert scan_body["existing_txt_count"] == 1
    files = {f["name"]: f for f in scan_body["files"]}
    assert files["image1.jpg"]["has_txt"] is True
    assert files["image2.png"]["has_txt"] is False
    print("   -> OK! Đã phát hiện 2 file ảnh và 1 file .txt sẵn có.")

    print("5. Kiểm tra xử lý batch ảnh (Mock Ollama)...")
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.return_value = {
            "title": "Majestic Mountain at Sunset",
            "prompt": "A hyper-realistic photo of a majestic mountain, golden hour lighting",
        }

        data = {
            "folder": str(temp_dir),
            "model": "qwen3.8:latest",
            "prompt": "Test prompt",
            "auto_rename": "false",
            "overwrite": "false",
            "recursive": "false",
        }
        r = client.post("/tools/image-to-prompt/process", data=data)
        assert r.status_code == 200
        lines = [line.strip() for line in r.text.strip().split("\n") if line.strip()]
        assert len(lines) >= 3

        # Kiểm tra file txt của image2 đã được tạo có cả Title và Prompt
        txt2 = temp_dir / "image2" / "image2.txt"
        if not txt2.exists():
            txt2 = temp_dir / "image2.txt"
        assert txt2.exists()
        txt2_content = txt2.read_text(encoding="utf-8")
        assert "Title: Majestic Mountain at Sunset" in txt2_content
        assert "Prompt:" in txt2_content
        assert "majestic mountain" in txt2_content

        # image1 không bị ghi đè vì overwrite=False
        txt1_check = temp_dir / "image1" / "image1.txt"
        if not txt1_check.exists():
            txt1_check = temp_dir / "image1.txt"
        assert txt1_check.read_text(encoding="utf-8") == "existing prompt 1"
        print("   -> OK! image2.txt đã được lưu đầy đủ Title + Prompt và image1.txt được giữ nguyên (không ghi đè).")

    print("6. Kiểm tra xử lý đơn lẻ 1 ảnh (/single)...")
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.return_value = {
            "title": "Neon Cyberpunk City",
            "prompt": "Cyberpunk city street at night, neon reflections",
        }
        files = {"file": ("test.png", b"\x89PNGdummy", "image/png")}
        r = client.post("/tools/image-to-prompt/single", files=files, data={"model": "qwen3.8:latest"})
        assert r.status_code == 200
        single_body = r.json()
        assert single_body["title"] == "Neon Cyberpunk City"
        assert "Cyberpunk" in single_body["prompt"]
        print(f"   -> OK! Title: '{single_body['title']}', Prompt: '{single_body['prompt'][:20]}...'")

    print("7. Kiểm tra trích xuất nguyên bản lỗi từ Ollama (extract_ollama_error)...")
    from app.tools.image_to_prompt.services import extract_ollama_error, ImageToPromptError
    raw_ollama_json = '{"error": "Multimodal data provided, but model does not support multimodal requests."}'
    extracted = extract_ollama_error(raw_ollama_json)
    assert extracted == "Multimodal data provided, but model does not support multimodal requests."
    print("   -> OK! Lấy nguyên bản lỗi từ JSON Ollama chính xác.")

    print("8. Kiểm tra báo lỗi khi gọi API /single...")
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.side_effect = ImageToPromptError("Multimodal data provided, but model does not support multimodal requests.")
        files = {"file": ("test.png", b"\x89PNGdummy", "image/png")}
        r = client.post("/tools/image-to-prompt/single", files=files, data={"model": "llama3:latest"})
        assert r.status_code == 400
        err_json = r.json()
        assert err_json["detail"] == "Multimodal data provided, but model does not support multimodal requests."
        print(f"   -> OK! Status 400 trả đúng nguyên bản lỗi: {err_json['detail']}")

    print("9. Kiểm tra tùy chọn ngôn ngữ đầu ra (prepare_prompt)...")
    from app.tools.image_to_prompt.services import prepare_prompt, parse_title_and_prompt
    tpl = "Describe in {output_language}."
    assert prepare_prompt(tpl, "en") == "Describe in English."
    assert "Vietnamese (Tiếng Việt)" in prepare_prompt(tpl, "vi")
    custom_p = "A custom prompt without placeholders."
    assert prepare_prompt(custom_p, "vi") == custom_p
    assert prepare_prompt(custom_p, "en") == custom_p
    print("   -> OK! Ngôn ngữ và prompt tùy chỉnh hoạt động chính xác.")

    print("10. Kiểm tra hàm bóc tách Tiêu đề & Prompt (parse_title_and_prompt)...")
    sample_md = "# Image Title\nHoàng Hôn Núi Tuyết\n\n# Prompt\nẢnh chụp góc rộng ngọn núi tuyết rực rỡ lúc hoàng hôn."
    p1 = parse_title_and_prompt(sample_md)
    assert p1["title"] == "Hoàng Hôn Núi Tuyết"
    assert "ngọn núi tuyết" in p1["prompt"]

    sample_kv = "Title: Golden Sunset\n\nPrompt:\nA cinematic sunset view over calm sea."
    p2 = parse_title_and_prompt(sample_kv)
    assert p2["title"] == "Golden Sunset"
    assert "cinematic sunset" in p2["prompt"]

    sample_json = '{"title": "Cat in Space", "prompt": "A cute cat wearing a tiny space helmet"}'
    p3 = parse_title_and_prompt(sample_json)
    assert p3["title"] == "Cat in Space"
    assert "cute cat" in p3["prompt"]

    sample_bold = "**Image Title:** Vintage Car in Rain\n**Prompt:** A black classic car on wet cobblestone."
    p4 = parse_title_and_prompt(sample_bold)
    assert p4["title"] == "Vintage Car in Rain"
    assert "classic car" in p4["prompt"]

    # Test trường hợp tiêu đề kèm (Title) và prompt kèm (bằng tiếng Việt)
    sample_user_case = (
        "**Tiêu đề (Title):** Cặp Đôi Cưới Ăn Pizza Trên Bậc Thang\n\n"
        "**Gợi ý prompt (bằng tiếng Việt):**\n\n"
        "Chụp ảnh chân dung đời thường của một cặp đôi đang ngồi trên bậc thang."
    )
    p5 = parse_title_and_prompt(sample_user_case)
    assert p5["title"] == "Cặp Đôi Cưới Ăn Pizza Trên Bậc Thang", f"Title error: {p5['title']}"
    assert "(Title)" not in p5["title"]
    assert "Title" not in p5["title"]
    assert p5["prompt"].startswith("Chụp ảnh chân dung"), f"Prompt error: {p5['prompt']}"
    assert "(bằng tiếng Việt)" not in p5["prompt"]
    assert "tiếng Việt" not in p5["prompt"][:30]

    print("   -> OK! parse_title_and_prompt xử lý sạch sẽ hoàn toàn '(Title):**' và '(bằng tiếng Việt):**'.")

    print("11. Kiểm tra DEFAULT_SYSTEM_PROMPT đã được loại bỏ...")
    from app.tools.image_to_prompt.services import DEFAULT_SYSTEM_PROMPT
    assert DEFAULT_SYSTEM_PROMPT == ""
    print("   -> OK! DEFAULT_SYSTEM_PROMPT đã được loại bỏ hoàn toàn (rỗng).")

    print("12. Kiểm tra hàm nhận diện tỷ lệ khung hình ảnh (detect_image_dimensions_and_ratio)...")
    from app.tools.image_to_prompt.services import detect_image_dimensions_and_ratio
    from PIL import Image
    import io

    # Tạo ảnh 16:9 (1920x1080)
    buf_16_9 = io.BytesIO()
    Image.new("RGB", (1920, 1080), color="blue").save(buf_16_9, format="JPEG")
    w1, h1, ar1 = detect_image_dimensions_and_ratio(buf_16_9.getvalue())
    assert (w1, h1, ar1) == (1920, 1080, "16:9")

    # Tạo ảnh 9:16 (1080x1920)
    buf_9_16 = io.BytesIO()
    Image.new("RGB", (1080, 1920), color="red").save(buf_9_16, format="PNG")
    w2, h2, ar2 = detect_image_dimensions_and_ratio(buf_9_16.getvalue())
    assert (w2, h2, ar2) == (1080, 1920, "9:16")

    # Tạo ảnh vuông 1:1 (512x512)
    buf_1_1 = io.BytesIO()
    Image.new("RGB", (512, 512), color="green").save(buf_1_1, format="PNG")
    w3, h3, ar3 = detect_image_dimensions_and_ratio(buf_1_1.getvalue())
    assert (w3, h3, ar3) == (512, 512, "1:1")
    print(f"   -> OK! Nhận diện chính xác 16:9 ({w1}x{h1}), 9:16 ({w2}x{h2}), 1:1 ({w3}x{h3}).")

    print("13. Kiểm tra gắn thông số tỷ lệ ảnh vào Prompt (apply_aspect_ratio_to_prompt)...")
    from app.tools.image_to_prompt.services import apply_aspect_ratio_to_prompt
    base_p = "A cinematic shot of a dragon."
    mj_p = apply_aspect_ratio_to_prompt(base_p, "16:9", mode="midjourney")
    assert mj_p == "A cinematic shot of a dragon. --ar 16:9"

    both_p = apply_aspect_ratio_to_prompt(base_p, "16:9", mode="both")
    assert "Aspect ratio: 16:9" in both_p
    assert "--ar 16:9" in both_p

    natural_p = apply_aspect_ratio_to_prompt(base_p, "9:16", mode="natural")
    assert "Aspect ratio: 9:16" in natural_p
    assert "--ar" not in natural_p

    none_p = apply_aspect_ratio_to_prompt(base_p, "16:9", mode="none")
    assert none_p == base_p
    print("   -> OK! apply_aspect_ratio_to_prompt hoạt động chuẩn xác theo mọi chế độ.")

    print("14. Kiểm tra endpoint lưu cấu hình mặc định (/save-defaults)...")
    save_data = {
        "model": "qwen3.8:latest",
        "language": "pt-BR",
        "prompt": "Custom prompt description for Ollama",
        "character_desc": "nhân vật nữ dùng ảnh tham chiếu cho khuôn mặt",
        "aspect_ratio_mode": "none",
        "target_aspect_ratio": "4:5",
    }
    r = client.post("/tools/image-to-prompt/save-defaults", data=save_data)
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    print("   -> OK! Lưu cấu hình mô tả và tỷ lệ cho Ollama vào settings.json thành công.")

    print("15. Kiểm tra Step 1: Đổi tên ảnh thành image-1, image-2... (/rename & services)...")
    from app.tools.image_to_prompt.services import rename_images_to_standard_format
    test_rename_dir = Path(tempfile.mkdtemp(prefix="test_rename_"))
    try:
        (test_rename_dir / "zebra.png").write_bytes(b"\x89PNGdummy")
        (test_rename_dir / "apple.jpg").write_bytes(b"\xFF\xD8\xFFdummy")
        (test_rename_dir / "apple.txt").write_text("apple prompt", encoding="utf-8")
        (test_rename_dir / "mango.webp").write_bytes(b"RIFFdummy")

        r_rename = client.post("/tools/image-to-prompt/rename", data={"folder": str(test_rename_dir)})
        assert r_rename.status_code == 200
        rename_res = r_rename.json()
        assert rename_res["status"] == "ok"
        assert rename_res["count"] == 3

        # apple -> image-1.jpg, mango -> image-2.webp, zebra -> image-3.png
        assert (test_rename_dir / "image-1.jpg").exists()
        assert (test_rename_dir / "image-1.txt").exists()
        assert (test_rename_dir / "image-1.txt").read_text(encoding="utf-8") == "apple prompt"
        assert (test_rename_dir / "image-2.webp").exists()
        assert (test_rename_dir / "image-3.png").exists()
        print("   -> OK! Đã đổi tên thành công thành image-1.jpg, image-2.webp, image-3.png và di chuyển file txt tương ứng.")
    finally:
        shutil.rmtree(test_rename_dir, ignore_errors=True)

    print("16. Kiểm tra parse 5 gợi ý tiêu đề SEO tiếng Brazil & format Title: <list title> Prompt: <prompt>...")
    sample_5_titles_output = (
        "Title:\n"
        "1. Retrato de uma mulher elegante olhando suavemente para a câmera em iluminação dourada\n"
        "2. Foto Editorial de uma mulher feminina com olhar lateral pensativo em cenário urbano\n"
        "3. Foto Executiva de uma mulher elegante com postura confiante em escritório contemporâneo\n"
        "4. Retrato de uma mulher feminina em close-up com luz suave e sombras dramáticas\n"
        "5. Foto Editorial de uma mulher elegante com vestido sofisticado e fundo desfocado\n\n"
        "Prompt:\n"
        "Uma fotografia profissional de altíssima resolução com proporção 4:5. O rosto e os traços faciais devem ser estritamente baseados na imagem de referência anexada.\n"
        "Aspect ratio: 4:5. --ar 4:5"
    )
    p_5 = parse_title_and_prompt(sample_5_titles_output)
    assert "Retrato de uma mulher elegante" in p_5["title"]
    assert "5. Foto Editorial de uma mulher elegante" in p_5["title"]
    assert p_5["title"].count("\n") == 4  # 5 lines
    assert "imagem de referência anexada" in p_5["prompt"]
    assert "--ar 4:5" in p_5["prompt"]
    print("   -> OK! parse_title_and_prompt bóc tách chính xác 5 tiêu đề SEO chuẩn format và prompt chi tiết.")

    print("17. Kiểm tra ép tỷ lệ ảnh mục tiêu (target_aspect_ratio='4:5') ghi đè tỷ lệ ảnh gốc (2:3)...")
    from app.tools.image_to_prompt.services import apply_aspect_ratio_to_prompt
    raw_prompt = "Foto profissional de alta resolução. Aspect ratio: 2:3. --ar 2:3"
    fixed_prompt = apply_aspect_ratio_to_prompt(raw_prompt, aspect_ratio="4:5", mode="both")
    assert "--ar 4:5" in fixed_prompt
    assert "Aspect ratio: 4:5" in fixed_prompt
    assert "2:3" not in fixed_prompt
    print("   -> OK! Target aspect ratio 4:5 đã thay thế hoàn toàn và ghi đè 2:3 thành công.")

    print("18. Kiểm tra danh sách model và quality tạo ảnh OpenAI (gpt-image)...")
    from app.tools.image_to_prompt.services import (
        DEFAULT_IMAGE_MODEL,
        DEFAULT_IMAGE_QUALITY,
        IMAGE_MODEL_NAMES,
        IMAGE_QUALITY_NAMES,
        save_result_image,
    )
    assert DEFAULT_IMAGE_MODEL == "gpt-image-2.5-flare"
    assert DEFAULT_IMAGE_QUALITY == "medium"
    assert "gpt-image-2.6-flare" in IMAGE_MODEL_NAMES
    assert "gpt-image-2.6-sunburst" in IMAGE_MODEL_NAMES
    assert "gpt-image-2.5-sunburst" in IMAGE_MODEL_NAMES
    assert "low" in IMAGE_QUALITY_NAMES and "high" in IMAGE_QUALITY_NAMES
    print("   -> OK! Model mặc định là gpt-image-2.5-flare, quality mặc định là medium.")

    print("19. Kiểm tra hàm lưu ảnh kết quả (save_result_image) dạng image-1-result.xxx...")
    test_img_path = temp_dir / "image-1.jpg"
    test_img_path.write_bytes(b"\xFF\xD8\xFF\xE0dummy_jpg_1")
    buf_res = io.BytesIO()
    Image.new("RGB", (100, 100), color="purple").save(buf_res, format="JPEG")
    saved_img = save_result_image(buf_res.getvalue(), test_img_path)
    assert saved_img.name == "image-1-result.jpg"
    assert saved_img.exists()
    print("   -> OK! Đã lưu chính xác file ảnh kết quả thành image-1-result.jpg.")

    print("20. Kiểm tra quy trình tạo ảnh qua OpenAI (Mock API) trong process_image_file...")
    import asyncio
    from app.tools.image_to_prompt.services import PromptConfig, process_image_file
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_prompt_gen, patch(
        "app.tools.image_to_prompt.services.generate_image_openai",
        new_callable=AsyncMock,
    ) as mock_img_gen:
        mock_prompt_gen.return_value = {
            "title": "1. Retrato de uma mulher elegante",
            "prompt": "Prompt gerado em português do Brasil",
        }
        mock_img_gen.return_value = buf_res.getvalue()

        cfg_with_img = PromptConfig(
            generate_image=True,
            image_model="gpt-image-2.5-flare",
            image_quality="medium",
            openai_api_key="sk-test-key",
            overwrite=True,
        )
        res_img_proc = asyncio.run(process_image_file(test_img_path, cfg_with_img))
        assert res_img_proc["status"] == "ok"
        expected_slug_img = "retrato-de-uma-mulher-elegante.jpg"
        assert res_img_proc["result_image"] == expected_slug_img
        assert (temp_dir / "image-1" / expected_slug_img).exists() or (test_img_path.parent / expected_slug_img).exists()
    print("   -> OK! process_image_file với generate_image=True gọi đúng generate_image_openai và lưu ảnh kết quả theo slug tiêu đề 1.")

    print("21. Kiểm tra cấu hình chung hệ thống (/settings) có trường OpenAI API Key và Base URL...")
    r_settings = client.get("/settings")
    assert r_settings.status_code == 200
    assert "system_openai_api_key" in r_settings.text or "openai_api_key" in r_settings.text
    assert "system_openai_base_url" in r_settings.text or "openai_base_url" in r_settings.text

    from app.core import settings_store as ss
    sys_b = ss.get_block("system")
    assert "openai_api_key" in sys_b
    assert "openai_base_url" in sys_b
    print("   -> OK! Cấu hình chung hệ thống (/settings) đã tích hợp đầy đủ OpenAI API Key và OpenAI Base URL.")

    print("22. Kiểm tra màn hình image-to-prompt đã bỏ ô nhập OpenAI API Key và URL, tự động lấy từ config...")
    r_page = client.get("/tools/image-to-prompt")
    assert r_page.status_code == 200
    assert 'id="openai-api-key"' not in r_page.text
    assert 'id="openai-base-url"' not in r_page.text
    assert "OpenAI API Key & Base URL được tự động lấy từ Cấu hình chung hệ thống" in r_page.text
    assert "image_to_prompt_folder" in r_page.text
    assert 'id="image-ref-folder"' in r_page.text
    assert "image_to_prompt_ref_folder" in r_page.text
    print("   -> OK! Màn hình image-to-prompt đã loại bỏ hoàn toàn ô nhập Key/URL, có input thư mục ảnh tham chiếu và lưu localStorage.")

    print("23. Kiểm tra tính năng chọn ngẫu nhiên ảnh tham chiếu từ thư mục khi tạo ảnh OpenAI...")
    from app.tools.image_to_prompt.services import get_random_reference_image
    ref_dir = temp_dir / "face_references"
    ref_dir.mkdir(parents=True, exist_ok=True)
    (ref_dir / "face1.jpg").write_bytes(buf_res.getvalue())
    (ref_dir / "face2.png").write_bytes(buf_res.getvalue())

    # Test get_random_reference_image
    rand_ref_path, rand_ref_bytes = get_random_reference_image(str(ref_dir))
    assert rand_ref_path.name in ("face1.jpg", "face2.png")
    assert len(rand_ref_bytes) > 0

    # Test process_image_file with reference_folder
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_prompt_gen2, patch(
        "app.tools.image_to_prompt.services.generate_image_openai",
        new_callable=AsyncMock,
    ) as mock_img_gen2:
        mock_prompt_gen2.return_value = {
            "title": "1. Retrato de uma mulher elegante",
            "prompt": "Prompt test random reference",
        }
        mock_img_gen2.return_value = buf_res.getvalue()

        test_img_path2 = temp_dir / "image-2.jpg"
        test_img_path2.write_bytes(buf_res.getvalue())

        cfg_ref = PromptConfig(
            generate_image=True,
            image_model="gpt-image-2.5-flare",
            reference_folder=str(ref_dir),
            openai_api_key="sk-test-key",
            overwrite=True,
        )
        res_ref_proc = asyncio.run(process_image_file(test_img_path2, cfg_ref))
        assert res_ref_proc["status"] == "ok"
        assert res_ref_proc["ref_image"] in ("face1.jpg", "face2.png")
        assert mock_img_gen2.called
        # Check that reference_image_bytes was passed to generate_image_openai
        called_kwargs = mock_img_gen2.call_args.kwargs
        assert called_kwargs.get("reference_image_bytes") is not None
        assert called_kwargs.get("reference_image_filename") in ("face1.jpg", "face2.png")
    print("   -> OK! process_image_file đã tự động lấy ngẫu nhiên 1 ảnh từ thư mục tham chiếu và truyền cho OpenAI API.")

    print("24. Kiểm tra tính năng tạo và trả về slug URL chuẩn SEO...")
    from app.tools.image_to_prompt.services import (
        slugify_text,
        generate_slugs_from_title_text,
        parse_title_and_prompt,
    )
    # Test slugify_text
    assert slugify_text("Retrato de Uma Mulher Elegante") == "retrato-de-uma-mulher-elegante"
    assert slugify_text("Café na Praça São Paulo - Edição Especial!") == "cafe-na-praca-sao-paulo-edicao-especial"
    assert slugify_text("Đường dẫn tĩnh cho ảnh đại diện") == "duong-dan-tinh-cho-anh-dai-dien"

    # Test multiline titles slug generation
    sample_5_titles = (
        "1. Mulher Elegante em Paris\n"
        "2. Retrato Urbano de Moda\n"
        "3. Estilo de Rua Sofisticado\n"
        "4. Ensaio Fotográfico Noturno\n"
        "5. Beleza Natural em Foco"
    )
    slugs_gen = generate_slugs_from_title_text(sample_5_titles)
    slug_lines = slugs_gen.split("\n")
    assert len(slug_lines) == 5
    assert slug_lines[0] == "1. mulher-elegante-em-paris"
    assert slug_lines[1] == "2. retrato-urbano-de-moda"
    assert slug_lines[4] == "5. beleza-natural-em-foco"

    # Test parsing when Slug section is explicitly provided
    ai_output_with_slug = f"Title:\n{sample_5_titles}\n\nSlug:\n{slugs_gen}\n\nPrompt:\nA beautiful portrait photograph."
    parsed_with_slug = parse_title_and_prompt(ai_output_with_slug)
    assert parsed_with_slug["slug"] == slugs_gen
    assert parsed_with_slug["prompt"] == "A beautiful portrait photograph."

    # Test parsing when Slug is missing (fallback auto-generation)
    ai_output_no_slug = f"Title:\n{sample_5_titles}\n\nPrompt:\nA beautiful portrait photograph."
    parsed_no_slug = parse_title_and_prompt(ai_output_no_slug)
    assert parsed_no_slug["slug"] == slugs_gen

    # Test process_image_file saving Slug into .txt and returning slug
    test_img_path3 = temp_dir / "image-3.jpg"
    test_img_path3.write_bytes(buf_res.getvalue())
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_p3:
        mock_p3.return_value = {
            "title": sample_5_titles,
            "slug": slugs_gen,
            "prompt": "Portrait test prompt",
            "aspect_ratio": "4:5",
            "width": 800,
            "height": 1000,
        }
        cfg3 = PromptConfig(overwrite=True)
        res3 = asyncio.run(process_image_file(test_img_path3, cfg3))
        assert res3["status"] == "ok"
        assert res3["slug"] == slugs_gen
        txt3_path = temp_dir / "image-3" / "image-3.txt" if (temp_dir / "image-3" / "image-3.txt").exists() else temp_dir / "image-3.txt"
        txt3_content = txt3_path.read_text(encoding="utf-8")
        assert "Title:\n" in txt3_content
        assert "Slug:\n" in txt3_content
        assert "Prompt:\n" in txt3_content
        assert "1. mulher-elegante-em-paris" in txt3_content

    # Test /tools/image-to-prompt/single returning slug
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_p_single:
        mock_p_single.return_value = {
            "title": "Retrato Clássico",
            "slug": "retrato-classico",
            "prompt": "Test prompt single",
            "aspect_ratio": "4:5",
        }
        r_single = client.post(
            "/tools/image-to-prompt/single",
            files={"file": ("test.jpg", buf_res.getvalue(), "image/jpeg")},
        )
        assert r_single.status_code == 200
        single_json = r_single.json()
        assert single_json["title"] == "Retrato Clássico"
        assert single_json["slug"] == "retrato-classico"

    # Test template contains slug UI elements
    r_page_slug = client.get("/tools/image-to-prompt")
    assert r_page_slug.status_code == 200
    assert 'id="single-result-slug"' in r_page_slug.text
    assert 'id="copy-single-slug-btn"' in r_page_slug.text
    assert "Copy Slug" in r_page_slug.text
    print("   -> OK! Đã sinh slug chuẩn SEO, lưu vào file .txt, trả về qua API và hiển thị trên giao diện.")

    print("25. Kiểm tra tính năng cấu trúc Prompt theo từng phần xuống dòng (Subject, Pose, Background...)...")
    from app.tools.image_to_prompt.services import format_prompt_sections
    # Test format_prompt_sections splits sections on one line into separate lines
    single_line_prompt = (
        "Subject: Um homem elegante, traços baseados na imagem de referência anexada. "
        "Pose: Em pé com a mão esquerda no bolso da calça. "
        "Expression: Olhar confiante e sereno olhando diretamente para a câmera. "
        "Clothing: Terno de alfaiataria azul marinho com camisa branca. "
        "Background: Salão moderno com grandes janelas de vidro e bokeh suave. "
        "Lighting: Luz suave natural vinda da lateral com sombras delicadas. "
        "Camera: Plano médio na altura dos olhos com lente de 85mm. "
        "Style: Fotografia profissional e hiper-realista em alta resolução."
    )
    formatted = format_prompt_sections(single_line_prompt)
    lines_fmt = formatted.split("\n")
    assert len(lines_fmt) == 8
    assert lines_fmt[0].startswith("Subject:")
    assert lines_fmt[1].startswith("Pose:")
    assert lines_fmt[2].startswith("Expression:")
    assert lines_fmt[3].startswith("Clothing:")
    assert lines_fmt[4].startswith("Background:")
    assert lines_fmt[5].startswith("Lighting:")
    assert lines_fmt[6].startswith("Camera:")
    assert lines_fmt[7].startswith("Style:")

    # Test DEFAULT_SYSTEM_PROMPT is empty (removed as requested)
    from app.tools.image_to_prompt.services import DEFAULT_SYSTEM_PROMPT
    assert DEFAULT_SYSTEM_PROMPT == ""

    # Test batch template preserves whitespace-pre-wrap for multiline prompts
    assert 'whitespace-pre-wrap leading-relaxed select-all max-h-60 overflow-y-auto' in r_page_slug.text
    print("   -> OK! Prompt đã được cấu trúc rõ ràng theo từng phần xuống dòng (Subject, Pose, Expression, Clothing, Background, Lighting, Camera, Style).")

    print("26. Kiểm tra parse định dạng mới PHẦN 1: PROMPT, PHẦN 2: TÓM TẮT PHONG CÁCH, PHẦN 3: 5 TIÊU ĐỀ BÀI VIẾT CHUẨN SEO...")
    sample_user_format = (
        "PHẦN 1: PROMPT\n\n"
        "Bức ảnh cưới toàn thân (full-body) chụp ở ngoài trời, cặp đôi chiếm khoảng 55–60% chiều cao khung và nằm ở nửa dưới, lệch nhẹ về phía trung tâm-trái, với chiếc xe hơi cổ và hàng cây xanh chiếm phần lớn không gian phía sau và bên phải.\n\n"
        "Cô dâu ở bên trái khung hình, đang bước đi với tư thế mid-stride, thân người hơi xoay về phía chú rể.\n\n"
        "Cô dâu mặc váy cưới dáng ôm sát (fitted/mermaid) màu trắng ngà, chất liệu satin trơn không ren.\n\n"
        "Phía sau hai người, đỗ ở bên phải khung hình, là một chiếc xe hơi cổ mui trần màu trắng ngà.\n\n"
        "Negative prompt: different faces, altered facial features, extra limbs, extra fingers, distorted hands\n\n"
        "PHẦN 2: TÓM TẮT PHONG CÁCH\n\n"
        "Phong cách ảnh cưới ngoài trời tự nhiên, tông màu pastel sáng và dịu, nổi bật với trang phục trắng ngà của cặp đôi tương phản trên nền cây xanh đậm.\n\n"
        "PHẦN 3: 5 TIÊU ĐỀ BÀI VIẾT CHUẨN SEO\n\n"
        "Cầm Tay Nhau Nhìn Nhau Khi Bước Đi Trước Xe Hơi Cổ Mui Trần\n"
        "Ảnh Cưới Trong Vườn Xanh Với Bức Tường Cây Lá Dày Đặc\n"
        "Ánh Sáng Ban Ngày Mềm Dịu Trên Bộ Trang Phục Trắng Ngà\n"
        "Khoảnh Khắc Lãng Mạn Khi Hai Người Quay Lại Nhìn Nhau\n"
        "Váy Cưới Dáng Ôm Xẻ Tà Và Bó Hoa Trắng Bên Bãi Cỏ"
    )
    p_user = parse_title_and_prompt(sample_user_format)
    assert p_user["prompt"].startswith("Bức ảnh cưới toàn thân")
    assert "Negative prompt: different faces" in p_user["prompt"]
    assert "PHẦN 2" not in p_user["prompt"]
    assert "PHẦN 3" not in p_user["prompt"]
    assert "TÓM TẮT PHONG CÁCH" not in p_user["prompt"]

    assert "Cầm Tay Nhau Nhìn Nhau Khi Bước Đi Trước Xe Hơi Cổ Mui Trần" in p_user["title"]
    assert "Váy Cưới Dáng Ôm Xẻ Tà Và Bó Hoa Trắng Bên Bãi Cỏ" in p_user["title"]
    assert "PHẦN 3" not in p_user["title"]
    assert "TIÊU ĐỀ" not in p_user["title"]

    user_title_lines = [l for l in p_user["title"].split("\n") if l.strip()]
    assert len(user_title_lines) == 5

    user_slug_lines = [l for l in p_user["slug"].split("\n") if l.strip()]
    assert len(user_slug_lines) == 5
    assert user_slug_lines[0] == "1. cam-tay-nhau-nhin-nhau-khi-buoc-di-truoc-xe-hoi-co-mui-tran"
    assert user_slug_lines[1] == "2. anh-cuoi-trong-vuon-xanh-voi-buc-tuong-cay-la-day-dac"
    assert user_slug_lines[4] == "5. vay-cuoi-dang-om-xe-ta-va-bo-hoa-trang-ben-bai-co"

    assert p_user["style"].startswith("Phong cách ảnh cưới ngoài trời")
    print("   -> OK! Bóc tách chính xác tuyệt đối PHẦN 1 (Prompt), PHẦN 2 (Style/Tóm tắt phong cách), PHẦN 3 (5 Tiêu đề SEO & Slugs).")

    print("27. Kiểm tra cấu trúc thư mục con 'image-1', giữ nguyên ảnh gốc, lưu txt và ảnh kết quả bằng slug tiêu đề 1...")
    from app.tools.image_to_prompt import services
    test_subfolder_dir = Path(tempfile.mkdtemp(prefix="test_subfolder_structure_"))
    try:
        sample_img1 = test_subfolder_dir / "image-1.jpg"
        sample_img1.write_bytes(buf_res.getvalue())

        with patch(
            "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
            new_callable=AsyncMock,
        ) as mock_p_sub, patch(
            "app.tools.image_to_prompt.services.generate_image_openai",
            new_callable=AsyncMock,
        ) as mock_img_sub:
            mock_p_sub.return_value = {
                "title": (
                    "Cầm Tay Nhau Nhìn Nhau Khi Bước Đi Trước Xe Hơi Cổ Mui Trần\n"
                    "Ảnh Cưới Trong Vườn Xanh Với Bức Tường Cây Lá Dày Đặc\n"
                    "Ánh Sáng Ban Ngày Mềm Dịu Trên Bộ Trang Phục Trắng Ngà\n"
                    "Khoảnh Khắc Lãng Mạn Khi Hai Người Quay Lại Nhìn Nhau\n"
                    "Váy Cưới Dáng Ôm Xẻ Tà Và Bó Hoa Trắng Bên Bãi Cỏ"
                ),
                "slug": (
                    "1. cam-tay-nhau-nhin-nhau-khi-buoc-di-truoc-xe-hoi-co-mui-tran\n"
                    "2. anh-cuoi-trong-vuon-xanh-voi-buc-tuong-cay-la-day-dac\n"
                    "3. anh-sang-ban-ngay-mem-diu-tren-bo-trang-phuc-trang-nga\n"
                    "4. khoanh-khac-lang-man-khi-hai-nguoi-quay-lai-nhin-nhau\n"
                    "5. vay-cuoi-dang-om-xe-ta-va-bo-hoa-trang-ben-bai-co"
                ),
                "prompt": "Bức ảnh cưới toàn thân chụp ở ngoài trời...",
            }
            mock_img_sub.return_value = buf_res.getvalue()

            cfg_sub = PromptConfig(
                generate_image=True,
                image_model="gpt-image-2.5-flare",
                openai_api_key="sk-test-sub",
                overwrite=True,
            )
            res_sub = asyncio.run(process_image_file(sample_img1, cfg_sub))
            assert res_sub["status"] == "ok"
            expected_slug = "cam-tay-nhau-nhin-nhau-khi-buoc-di-truoc-xe-hoi-co-mui-tran.jpg"
            assert res_sub["result_image"] == expected_slug

            # 1. Thư mục con "image-1" đã được tạo
            item_folder = test_subfolder_dir / "image-1"
            assert item_folder.is_dir(), "Thư mục con image-1 phải tồn tại"

            # 2. Ảnh gốc giữ nguyên tên "image-1.jpg" trong thư mục con
            orig_in_sub = item_folder / "image-1.jpg"
            assert orig_in_sub.exists(), "Ảnh gốc image-1.jpg phải tồn tại bên trong thư mục con image-1/"

            # 3. File prompt được lưu tại image-1/image-1.txt
            txt_in_sub = item_folder / "image-1.txt"
            assert txt_in_sub.exists(), "File prompt image-1.txt phải tồn tại trong image-1/"
            txt_content = txt_in_sub.read_text(encoding="utf-8")
            assert "Cầm Tay Nhau Nhìn Nhau" in txt_content
            assert "Bức ảnh cưới toàn thân" in txt_content

            # 4. Ảnh tạo từ API được đặt tên theo slug của title số 1
            api_img_in_sub = item_folder / expected_slug
            assert api_img_in_sub.exists(), f"Ảnh API phải lưu với tên {expected_slug} trong image-1/"

            # 5. Kiểm tra scan_image_files không bị quét trùng ảnh kết quả API
            scanned_files = services.scan_image_files(test_subfolder_dir)
            assert len(scanned_files) == 1
            assert scanned_files[0].resolve() == orig_in_sub.resolve()
            print(f"   -> OK! Thư mục {item_folder.name}/ được tạo thành công, giữ nguyên {orig_in_sub.name}, prompt {txt_in_sub.name}, và ảnh API đặt tên slug {expected_slug}!")
    finally:
        shutil.rmtree(test_subfolder_dir, ignore_errors=True)

    print("28. Kiểm tra parse JSON định dạng mới {\"names\": [...], \"prompt\": \"...\"}...")
    new_json_raw = '''```json
{
  "names": [
    "Chân Dung Cô Gái Áo Dài Trắng",
    "Nét Duyên Dáng Bên Hồ Sen Sớm",
    "Ánh Nắng Mai Trên Tà Áo Dài",
    "Vẻ Đẹp Truyền Thống Việt Nam",
    "Khoảnh Khắc Thanh Xuân Dịu Dàng"
  ],
  "prompt": "A serene portrait of a young woman wearing a traditional white Ao Dai beside a lotus pond at sunrise, soft golden lighting, photorealistic, 85mm lens."
}
```'''
    parsed_new_json = parse_title_and_prompt(new_json_raw)
    name_lines = [ln for ln in parsed_new_json["title"].split("\n") if ln.strip()]
    assert len(name_lines) == 5, f"Expected 5 names, got: {name_lines}"
    assert name_lines[0] == "Chân Dung Cô Gái Áo Dài Trắng"
    assert name_lines[4] == "Khoảnh Khắc Thanh Xuân Dịu Dàng"
    slug_lines_new = [ln for ln in parsed_new_json["slug"].split("\n") if ln.strip()]
    assert len(slug_lines_new) == 5
    assert slug_lines_new[0] == "1. chan-dung-co-gai-ao-dai-trang"
    assert parsed_new_json["prompt"].startswith("A serene portrait of a young woman")
    from app.tools.image_to_prompt.services import extract_first_title_slug
    assert extract_first_title_slug(parsed_new_json["title"], parsed_new_json["slug"]) == "chan-dung-co-gai-ao-dai-trang"
    print("   -> OK! Đã trích xuất chuẩn xác names (5 tên), slugs và prompt từ JSON mới.")

    print("29. Kiểm tra provider DeepSeek API (Mock API + kiểm tra lỗi thiếu key + cấu hình /settings)...")
    from app.tools.image_to_prompt.services import generate_prompt_for_image_bytes
    # 29a. Missing API key raises ImageToPromptError
    try:
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            asyncio.run(
                generate_prompt_for_image_bytes(
                    buf_res.getvalue(),
                    PromptConfig(provider="deepseek", model="deepseek-chat", deepseek_api_key=""),
                )
            )
        assert False, "Phải báo lỗi khi thiếu DeepSeek API Key"
    except ImageToPromptError as key_err:
        assert "DeepSeek API Key" in str(key_err)

    # 29b. DeepSeek provider returns JSON {"names": [...], "prompt": "..."}
    with patch(
        "app.tools.image_to_prompt.services._call_deepseek_api",
        new_callable=AsyncMock,
    ) as mock_ds:
        mock_ds.return_value = json.dumps({
            "names": ["Tên 1", "Tên 2", "Tên 3", "Tên 4", "Tên 5"],
            "prompt": "Prompt from DeepSeek API",
        }, ensure_ascii=False)
        ds_res = asyncio.run(
            generate_prompt_for_image_bytes(
                buf_res.getvalue(),
                PromptConfig(
                    provider="deepseek",
                    model="deepseek-chat",
                    deepseek_api_key="sk-ds-test",
                    prompt="Return JSON with names and prompt",
                ),
            )
        )
        assert ds_res["prompt"] == "Prompt from DeepSeek API"
        assert "Tên 1" in ds_res["title"]
        assert "Tên 5" in ds_res["title"]
        assert "1. ten-1" in ds_res["slug"]
        assert mock_ds.called

    # 29c. UI and /settings contain DeepSeek options & config fields
    r_ui_ds = client.get("/tools/image-to-prompt")
    assert r_ui_ds.status_code == 200
    assert 'id="batch-provider"' in r_ui_ds.text
    assert 'value="ollama"' in r_ui_ds.text
    assert 'value="deepseek"' in r_ui_ds.text

    r_set_ds = client.get("/settings")
    assert r_set_ds.status_code == 200
    assert "deepseek_api_key" in r_set_ds.text
    assert "deepseek_base_url" in r_set_ds.text
    print("   -> OK! Provider DeepSeek API, kiểm tra API key, và giao diện lựa chọn Ollama/DeepSeek hoạt động chuẩn xác.")

    print("30. Kiểm tra endpoint /single nhận provider=deepseek...")
    with patch(
        "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
        new_callable=AsyncMock,
    ) as mock_single_ds:
        mock_single_ds.return_value = {
            "title": "Tên 1\nTên 2\nTên 3\nTên 4\nTên 5",
            "slug": "1. ten-1\n2. ten-2\n3. ten-3\n4. ten-4\n5. ten-5",
            "prompt": "DeepSeek single prompt",
            "aspect_ratio": "4:5",
        }
        r_single_ds = client.post(
            "/tools/image-to-prompt/single",
            files={"file": ("test.jpg", buf_res.getvalue(), "image/jpeg")},
            data={"provider": "deepseek", "model": "deepseek-chat"},
        )
        assert r_single_ds.status_code == 200
        assert mock_single_ds.call_args.args[1].provider == "deepseek"
        assert r_single_ds.json()["prompt"] == "DeepSeek single prompt"
    print("   -> OK! Endpoint /single truyền đúng provider=deepseek.")

    print("31. Kiểm tra tạo file article.html (WordPress) cho cả thư mục batch...")
    from app.tools.image_to_prompt.services import build_article_html, pick_random_title
    t_pick = pick_random_title("1. Tên A\n2. Tên B\n3. Tên C")
    assert t_pick in ("Tên A", "Tên B", "Tên C")
    html_out = build_article_html([
        {"title": "Tiêu đề 1", "image": "image-1/tieu-de-1.jpg", "prompt": "Prompt <one> & more"},
        {"title": "Tiêu đề 2", "image": "image-2/tieu-de-2.jpg", "prompt": "Prompt two"},
    ])
    assert html_out.count('<!-- wp:heading {"level":3} -->') == 2
    assert html_out.count('<h3 class="wp-block-heading">') == 2
    assert html_out.count("<!-- wp:code -->") == 2
    assert 'src="image-1/tieu-de-1.jpg"' in html_out
    assert "<code>Prompt &lt;one&gt; &amp; more</code>" in html_out
    assert html_out.index("Tiêu đề 1") < html_out.index("image-1/tieu-de-1.jpg") < html_out.index("Prompt &lt;one&gt;")

    article_dir = Path(tempfile.mkdtemp(prefix="test_article_"))
    try:
        (article_dir / "a.jpg").write_bytes(buf_res.getvalue())
        (article_dir / "b.jpg").write_bytes(buf_res.getvalue())
        with patch(
            "app.tools.image_to_prompt.services.generate_prompt_for_image_bytes",
            new_callable=AsyncMock,
        ) as mock_art:
            mock_art.return_value = {
                "title": "Tên X\nTên Y\nTên Z\nTên W\nTên V",
                "prompt": "Article prompt body",
            }
            r_art = client.post("/tools/image-to-prompt/process", data={
                "folder": str(article_dir), "auto_rename": "true", "overwrite": "true",
            })
            assert r_art.status_code == 200
            events = [json.loads(l) for l in r_art.text.strip().split("\n") if l.strip()]
            done_evt = [e for e in events if e["type"] == "done"][0]
            assert done_evt["article_count"] == 2
            art_file = article_dir / "article.html"
            assert art_file.exists() and done_evt["article_file"] == str(art_file)
            art_text = art_file.read_text(encoding="utf-8")
            assert art_text.count('<!-- wp:heading {"level":3} -->') == 2
            assert art_text.count('<h3 class="wp-block-heading">') == 2
            assert art_text.count("Article prompt body") == 2
            assert 'src="image-1/image-1.jpg"' in art_text
            assert 'src="image-2/image-2.jpg"' in art_text
    finally:
        shutil.rmtree(article_dir, ignore_errors=True)
    print("   -> OK! article.html được tạo với mỗi ảnh 1 mục: tiêu đề random, ảnh, prompt trong wp:code.")

finally:
    shutil.rmtree(temp_dir, ignore_errors=True)

print("\n=== TẤT CẢ SMOKE TESTS CHO TOOL IMAGE TO PROMPT ĐỀU THÀNH CÔNG! ===")
