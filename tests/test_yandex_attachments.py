from __future__ import annotations

from unittest.mock import MagicMock, patch

from src.adapters.yandex_attachments import (
    enrich_description_with_attachments,
    list_attachments_from_html,
    normalize_get_ydo_download_url,
)


def test_list_attachments_file_ext_and_yadi() -> None:
    html = """
    <main>
      <a href="/files/order/abc/tz.docx" download="tz.docx">ТЗ.docx</a>
      <a href="https://yadi.sk/i/ExamplePublicKey">файл на Диске</a>
      <a href="/order/11111111-2222-3333-4444-555555555555">не файл</a>
    </main>
    """
    refs = list_attachments_from_html(html)
    urls = [r.url for r in refs]
    assert any(u.endswith(".docx") or "tz.docx" in u for u in urls)
    assert any("yadi.sk" in u for u in urls)
    assert not any("/order/" in u and "docx" not in u for u in urls)


def test_list_photogallery_get_ydo_normalized_to_orig() -> None:
    html = """
    <div class="PhotoGallery">
      <img class="PhotoGallery-Thumb"
           src="https://avatars.mds.yandex.net:443/get-ydo/12345/abcdef012345/face_mini" />
      <img class="PhotoGallery-Thumb"
           src="https://avatars.mds.yandex.net/get-ydo/99999/fedcba987654/face_mini" />
    </div>
    """
    refs = list_attachments_from_html(html)
    assert len(refs) == 2
    assert all("/orig" in r.url for r in refs)
    assert all("face_mini" not in r.url for r in refs)
    assert all(":443" not in r.url for r in refs)
    assert all("get-ydo" in r.url for r in refs)
    assert refs[0].name == "photo_1.jpg"
    assert refs[1].name == "photo_2.jpg"


def test_disk_login_menu_not_listed() -> None:
    html = """
    <a href="https://disk.yandex.ru/?source=main-loginmenu&utm=1">Disk</a>
    <a href="https://disk.yandex.ru/?utm_source=header">Disk home</a>
    <a href="https://yadi.sk/i/ExamplePublicKey">реальный файл</a>
    """
    refs = list_attachments_from_html(html)
    urls = [r.url for r in refs]
    assert not any("source=main-loginmenu" in u for u in urls)
    assert not any(
        "disk.yandex.ru" in u and ("source=main-loginmenu" in u or u.rstrip("/").endswith("disk.yandex.ru"))
        for u in urls
    )
    assert any("yadi.sk/i/ExamplePublicKey" in u for u in urls)


def test_normalize_get_ydo_appends_orig() -> None:
    bare = "https://avatars.mds.yandex.net/get-ydo/1/abc"
    assert normalize_get_ydo_download_url(bare).endswith("/orig")
    sized = "https://avatars.mds.yandex.net:443/get-ydo/1/abc/face_mini"
    out = normalize_get_ydo_download_url(sized)
    assert out.endswith("/orig")
    assert ":443" not in out
    assert "face_mini" not in out


def test_enrich_with_mock_download() -> None:
    html = '<a href="https://uslugi.yandex.ru/files/x/brief.txt">brief.txt</a>'
    browser = MagicMock()
    with patch(
        "src.adapters.yandex_attachments.download_attachment",
        return_value="Сделать сайт-каталог".encode("utf-8"),
    ):
        out = enrich_description_with_attachments(
            "см. файл", html=html, browser=browser
        )
    assert "--- Вложение:" in out
    assert "сайт-каталог" in out


def test_enrich_gallery_with_mocked_download_and_ocr() -> None:
    html = """
    <img class="PhotoGallery-Thumb"
         src="https://avatars.mds.yandex.net/get-ydo/42/hash1/face_mini" />
    """
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    browser = MagicMock()
    with (
        patch(
            "src.adapters.yandex_attachments.download_attachment",
            return_value=jpeg,
        ),
        patch(
            "src.adapters.attachments_common._extract_image_via_vision",
            return_value="ТЗ: 140 заказов в месяц",
        ),
    ):
        out = enrich_description_with_attachments(
            "см. вложение", html=html, browser=browser
        )
    assert "--- Вложение: photo_1.jpg ---" in out
    assert "140 заказов" in out


def test_enrich_without_browser_keeps_base() -> None:
    html = '<a href="https://uslugi.yandex.ru/files/x/brief.txt">brief.txt</a>'
    out = enrich_description_with_attachments("только текст", html=html, browser=None)
    assert out == "только текст"
