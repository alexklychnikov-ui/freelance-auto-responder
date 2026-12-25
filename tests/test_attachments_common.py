from __future__ import annotations

from io import BytesIO
from unittest.mock import MagicMock, patch
from zipfile import ZipFile, ZipInfo

from src.adapters.attachments_common import (
    AttachmentRef,
    _VISION_OCR_EMPTY_NOTE,
    _VISION_REF_PHOTO_NOTE,
    enrich_with_downloaded,
    extract_text_from_bytes,
)


def test_extract_zip_text_members() -> None:
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr(ZipInfo("readme.txt"), "ТЗ: парсер каталога".encode("utf-8"))
        zf.writestr(ZipInfo("nested/notes.md"), "# scope\nбез цены".encode("utf-8"))
        zf.writestr(ZipInfo("skip.bin"), b"\x00\x01\x02")
    text = extract_text_from_bytes(buf.getvalue(), "pack.zip")
    assert "парсер каталога" in text
    assert "без цены" in text
    assert "skip.bin" not in text


def test_extract_rar_skipped() -> None:
    assert extract_text_from_bytes(b"Rar!\x00", "archive.rar") == ""


def test_enrich_with_downloaded_marker() -> None:
    refs = [AttachmentRef(name="a.txt", url="https://example.com/a.txt")]
    out = enrich_with_downloaded(
        "base",
        refs,
        lambda _att: "тело вложения".encode("utf-8"),
    )
    assert "base" in out
    assert "--- Вложение: a.txt ---" in out
    assert "тело вложения" in out


def test_extract_jpeg_via_vision_ocr() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    fake_settings = MagicMock()
    fake_settings.openai_model = "gpt-4o-mini"
    fake_settings.openai_base_url = "https://api.example.com/v1"
    fake_settings.openai_api_key = "sk-test"

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": "  Текст с фото ТЗ  "}}]
    }

    with (
        patch("src.adapters.attachments_common.get_settings", return_value=fake_settings),
        patch(
            "src.adapters.attachments_common.post_chat",
            return_value=fake_resp,
        ) as post,
        patch("src.adapters.attachments_common.httpx.Client") as client_cls,
    ):
        client_cls.return_value.__enter__.return_value = MagicMock()
        text = extract_text_from_bytes(jpeg, "photo_1.jpg")

    assert text == "Текст с фото ТЗ"
    assert post.called
    body = post.call_args.kwargs["body"]
    assert body["model"] == "gpt-4o-mini"
    content = body["messages"][0]["content"]
    assert any(
        isinstance(part, dict)
        and part.get("type") == "image_url"
        and str(part.get("image_url", {}).get("url", "")).startswith(
            "data:image/jpeg;base64,"
        )
        for part in content
    )


def test_extract_jpeg_vision_empty_returns_note() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    with patch(
        "src.adapters.attachments_common._extract_image_via_vision",
        return_value="",
    ):
        text = extract_text_from_bytes(jpeg, "scan.jpg")
    assert text == _VISION_OCR_EMPTY_NOTE


def test_extract_jpeg_vision_noise_returns_ref_photo_note() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    spam = "\n".join(["3.17"] * 10)
    with patch(
        "src.adapters.attachments_common._extract_image_via_vision",
        return_value=spam,
    ):
        text = extract_text_from_bytes(jpeg, "IMG_45890.jpg")
    assert text == _VISION_REF_PHOTO_NOTE


def test_extract_png_suffix_without_magic_empty() -> None:
    with patch(
        "src.adapters.attachments_common._extract_image_via_vision",
    ) as vision:
        text = extract_text_from_bytes(b"\x00\x01\x02", "photo.png")
    assert text == ""
    vision.assert_not_called()


def test_extract_truncated_png_magic_skips_vision() -> None:
    png = b"\x89PNG\r\n\x1a\n\x00\x01"
    with patch(
        "src.adapters.attachments_common._extract_image_via_vision",
    ) as vision:
        text = extract_text_from_bytes(png, "photo.png")
    assert text == ""
    vision.assert_not_called()


def test_extract_png_via_vision_ocr() -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with patch(
        "src.adapters.attachments_common._extract_image_via_vision",
        return_value="Текст с PNG",
    ) as vision:
        text = extract_text_from_bytes(png, "scan.png")
    vision.assert_called_once()
    assert text == "Текст с PNG"


def test_extract_jpeg_vision_refusal_returns_note() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    fake_settings = MagicMock()
    fake_settings.openai_model = "gpt-4o-mini"
    fake_settings.openai_base_url = "https://api.example.com/v1"
    fake_settings.openai_api_key = "sk-test"
    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": "Please upload the image you'd like me to transcribe."
                }
            }
        ]
    }
    with (
        patch("src.adapters.attachments_common.get_settings", return_value=fake_settings),
        patch(
            "src.adapters.attachments_common.post_chat",
            return_value=fake_resp,
        ),
        patch("src.adapters.attachments_common.httpx.Client") as client_cls,
    ):
        client_cls.return_value.__enter__.return_value = MagicMock()
        text = extract_text_from_bytes(jpeg, "photo_1.jpg")
    assert text == _VISION_OCR_EMPTY_NOTE
    assert "Please upload" not in text
