from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import threading

import httpx
import pytest
import atv_player.ui.poster_loader as poster_loader_module
from PySide6.QtCore import QSize
from PySide6.QtGui import QImage

from atv_player.image_headers import register_pic_headers
from atv_player.network_proxy import ProxyConfig, ProxyDecider
from atv_player.ui.poster_loader import (
    build_poster_request_headers,
    load_remote_poster_image,
    normalize_poster_url,
)


class FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


def _png_bytes(width: int = 20, height: int = 40) -> bytes:
    png = QImage(width, height, QImage.Format.Format_RGB32)
    png.fill(0x00FF00)

    from PySide6.QtCore import QBuffer, QByteArray, QIODeviceBase

    data = QByteArray()
    qbuffer = QBuffer(data)
    qbuffer.open(QIODeviceBase.OpenModeFlag.WriteOnly)
    png.save(qbuffer, "PNG")
    return bytes(data)


def _sample_image(width: int = 20, height: int = 40) -> QImage:
    image = QImage()
    image.loadFromData(_png_bytes(width, height))
    return image


def _heif_bytes(width: int = 20, height: int = 40) -> bytes:
    image_module = pytest.importorskip("PIL.Image")
    pillow_heif = pytest.importorskip("pillow_heif")
    pillow_heif.register_heif_opener()

    encoded = BytesIO()
    image_module.new("RGB", (width, height), (0, 255, 0)).save(encoded, format="HEIF")
    return encoded.getvalue()


def test_normalize_poster_url_upgrades_douban_ratio_path() -> None:
    result = normalize_poster_url("https://img3.doubanio.com/view/photo/s_ratio_poster/public/p123.jpg")
    assert result == "https://img3.doubanio.com/view/photo/m/public/p123.jpg"


def test_normalize_poster_url_decodes_javascript_escaped_remote_url() -> None:
    result = normalize_poster_url(
        "https:\\u002F\\u002Fimg.example\\u002Fposter.jpg?foo=1\\u0026bar=2"
    )

    assert result == "https://img.example/poster.jpg?foo=1&bar=2"


def test_build_poster_request_headers_uses_site_specific_referers() -> None:
    assert build_poster_request_headers("https://img3.doubanio.com/view/photo/m/public/p123.jpg")["Referer"] == "https://movie.douban.com/"
    assert build_poster_request_headers("https://i.ytimg.com/vi/123/maxresdefault.jpg")["Referer"] == "https://www.youtube.com/"
    assert build_poster_request_headers("https://cc.163.com/cover.png")["Referer"] == "https://cc.163.com/"


def test_build_poster_request_headers_uses_iqiyi_referer_for_iqiyi_cdn() -> None:
    headers = build_poster_request_headers("http://pic8.iqiyipic.com/image/demo.jpg")

    assert headers["Referer"] == "https://www.iqiyi.com/"
    assert headers["User-Agent"] == poster_loader_module.POSTER_USER_AGENT


def test_build_poster_request_headers_uses_tencent_referer_for_tencent_cdn() -> None:
    headers = build_poster_request_headers("https://inews.gtimg.com/om_ls/example/0")

    assert headers["Referer"] == "https://v.qq.com/"
    assert headers["User-Agent"] == poster_loader_module.POSTER_USER_AGENT


def test_build_poster_request_headers_omits_referer_for_guazi_cdn() -> None:
    headers = build_poster_request_headers("https://img.guazicdn.com/th/comics/cover/26/260501/cover.webp")

    assert headers["Referer"] == ""
    assert headers["User-Agent"] == poster_loader_module.POSTER_USER_AGENT


def test_load_remote_poster_image_scales_downloaded_image() -> None:
    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        return FakeResponse(_png_bytes())

    loaded = load_remote_poster_image(
        "https://img3.doubanio.com/view/photo/m/public/p123.jpg",
        QSize(90, 130),
        get=fake_get,
    )

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def test_load_remote_poster_image_follows_redirects(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    calls: list[bool] = []

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        calls.append(follow_redirects)
        if follow_redirects:
            return FakeResponse(_png_bytes())
        return FakeResponse(b"<html>redirect</html>")

    loaded = load_remote_poster_image(
        "https://by1.430520.xyz/t/?id=1&url=xinlangtupian.com/cover/a11907c639c2c74de3a0b9eb7a4575e9.jpg",
        QSize(90, 130),
        get=fake_get,
    )

    assert loaded is not None
    assert loaded.isNull() is False
    assert calls == [True]


def test_load_remote_poster_image_passes_proxy_kwargs(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    seen: dict[str, object] = {}

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
        **kwargs,
    ) -> FakeResponse:
        seen.update({key: value for key, value in kwargs.items() if key in {"proxy", "trust_env"}})
        return FakeResponse(_png_bytes())

    loaded = load_remote_poster_image(
        "https://img3.doubanio.com/view/photo/m/public/p123.jpg",
        QSize(90, 130),
        get=fake_get,
        proxy_decider=ProxyDecider(
            ProxyConfig(mode="http", proxy_url="http://127.0.0.1:7890", bypass_rules=[])
        ),
    )

    assert loaded is not None
    assert seen["proxy"] == "http://127.0.0.1:7890"
    assert seen["trust_env"] is False


def test_load_remote_poster_image_reuses_cached_file(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    cache_dir.mkdir()
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)

    image_url = "https://img3.doubanio.com/view/photo/m/public/p123.jpg"
    cache_path = poster_loader_module.poster_cache_path(image_url)
    cache_path.write_bytes(_png_bytes())

    def fail_get(*args, **kwargs):
        raise AssertionError("network should not be used when cache file exists")

    loaded = load_remote_poster_image(image_url, QSize(90, 130), get=fail_get)

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def test_load_remote_poster_image_writes_downloaded_bytes_to_cache(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    poster_bytes = _png_bytes()

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        return FakeResponse(poster_bytes)

    image_url = "https://img3.doubanio.com/view/photo/m/public/p123.jpg"
    loaded = load_remote_poster_image(image_url, QSize(90, 130), get=fake_get)
    cache_path = poster_loader_module.poster_cache_path(image_url)

    assert loaded is not None
    assert loaded.isNull() is False
    assert cache_path.read_bytes() == poster_bytes


def test_load_remote_poster_image_refetches_when_cached_bytes_are_corrupt(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    cache_dir.mkdir()
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)

    image_url = "https://img3.doubanio.com/view/photo/m/public/p123.jpg"
    poster_loader_module.poster_cache_path(image_url).write_bytes(b"not-an-image")
    poster_bytes = _png_bytes()
    calls: list[str] = []

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        calls.append(url)
        return FakeResponse(poster_bytes)

    loaded = load_remote_poster_image(image_url, QSize(90, 130), get=fake_get)

    assert loaded is not None
    assert loaded.isNull() is False
    assert calls == ["https://img3.doubanio.com/view/photo/m/public/p123.jpg"]
    assert poster_loader_module.poster_cache_path(image_url).read_bytes() == poster_bytes


def test_load_remote_poster_image_refetches_when_cache_read_fails(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    cache_dir.mkdir()
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)

    image_url = "https://img3.doubanio.com/view/photo/m/public/p123.jpg"
    cache_path = poster_loader_module.poster_cache_path(image_url)
    cache_path.write_bytes(_png_bytes())
    poster_bytes = _png_bytes()
    calls: list[str] = []
    original_read_bytes = Path.read_bytes

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        calls.append(url)
        return FakeResponse(poster_bytes)

    def fake_read_bytes(self: Path) -> bytes:
        if self == cache_path:
            raise OSError("permission denied")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    loaded = load_remote_poster_image(image_url, QSize(90, 130), get=fake_get)

    assert loaded is not None
    assert loaded.isNull() is False
    assert calls == ["https://img3.doubanio.com/view/photo/m/public/p123.jpg"]


def test_load_remote_poster_image_returns_image_when_cache_write_fails(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    poster_bytes = _png_bytes()

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        return FakeResponse(poster_bytes)

    monkeypatch.setattr(
        poster_loader_module,
        "_write_poster_cache_bytes",
        lambda cache_path, image_bytes: (_ for _ in ()).throw(OSError("disk full")),
    )

    loaded = load_remote_poster_image(
        "https://img3.doubanio.com/view/photo/m/public/p123.jpg",
        QSize(90, 130),
        get=fake_get,
    )

    assert loaded is not None
    assert loaded.isNull() is False


def test_load_remote_poster_image_uses_fallback_decoder_when_qt_cannot_decode(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    fallback_image = _sample_image()

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        return FakeResponse(b"fake-heic-bytes")

    monkeypatch.setattr(
        poster_loader_module,
        "_decode_image_fallback_from_bytes",
        lambda image_bytes: fallback_image if image_bytes == b"fake-heic-bytes" else None,
        raising=False,
    )

    loaded = load_remote_poster_image(
        "https://img.example.com/poster.heic",
        QSize(90, 130),
        get=fake_get,
    )

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def test_load_local_poster_image_uses_fallback_decoder_when_qt_cannot_decode(tmp_path, monkeypatch) -> None:
    poster_path = tmp_path / "poster.heic"
    poster_path.write_bytes(b"fake-heic-bytes")
    fallback_image = _sample_image()

    monkeypatch.setattr(
        poster_loader_module,
        "_decode_image_fallback_from_bytes",
        lambda image_bytes: fallback_image if image_bytes == b"fake-heic-bytes" else None,
        raising=False,
    )

    loaded = poster_loader_module.load_local_poster_image(str(poster_path), QSize(90, 130))

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def test_load_remote_poster_image_decodes_real_heif_bytes(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    poster_bytes = _heif_bytes()

    def fake_get(
        url: str,
        headers: dict[str, str],
        timeout: float,
        follow_redirects: bool = False,
    ) -> FakeResponse:
        return FakeResponse(poster_bytes)

    loaded = load_remote_poster_image(
        "https://img.example.com/poster.heic",
        QSize(90, 130),
        get=fake_get,
    )

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def test_load_local_poster_image_decodes_real_heif_file(tmp_path) -> None:
    poster_path = tmp_path / "poster.heif"
    poster_path.write_bytes(_heif_bytes())

    loaded = poster_loader_module.load_local_poster_image(str(poster_path), QSize(90, 130))

    assert loaded is not None
    assert loaded.isNull() is False
    assert loaded.width() <= 90
    assert loaded.height() <= 130


def _webp_bytes(width: int = 20, height: int = 40) -> bytes:
    image_module = pytest.importorskip("PIL.Image")

    encoded = BytesIO()
    image_module.new("RGB", (width, height), (0, 255, 0)).save(encoded, format="WEBP")
    return encoded.getvalue()


def test_demask_masqueraded_webp_restores_riff_header() -> None:
    webp = _webp_bytes()

    # 有些漫画图床把 WebP 头 4 字节换成 JPEG 魔数, 其余字节原样。
    masqueraded = b"\xff\xd8\xff\xe0" + webp[4:]

    assert poster_loader_module._demask_masqueraded_webp(masqueraded) == webp


def test_demask_masqueraded_webp_leaves_real_files_untouched() -> None:
    image_module = pytest.importorskip("PIL.Image")

    encoded = BytesIO()
    image_module.new("RGB", (20, 40), (0, 255, 0)).save(encoded, format="JPEG")

    for raw in (encoded.getvalue(), b"\xff\xd8\xff\xe0" + b"\x00" * 8, _webp_bytes(), b""):
        assert poster_loader_module._demask_masqueraded_webp(raw) == raw


def test_decode_image_from_bytes_decodes_masqueraded_webp() -> None:
    webp = _webp_bytes()
    masqueraded = b"\xff\xd8\xff\xe0" + webp[4:]

    loaded = poster_loader_module._decode_image_from_bytes(masqueraded)

    assert loaded is not None
    assert loaded.isNull() is False
    assert (loaded.width(), loaded.height()) == (20, 40)


def test_poster_cache_dir_uses_shared_cache_helper(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(poster_loader_module, "app_cache_dir", lambda: tmp_path / "cache-root")

    cache_dir = poster_loader_module.poster_cache_dir()

    assert cache_dir == tmp_path / "cache-root" / "posters"
    assert cache_dir.is_dir()


def test_build_poster_request_headers_overrides_defaults_with_declared_headers() -> None:
    headers = build_poster_request_headers(
        "http://pic8.iqiyipic.com/image/demo.jpg",
        {"referer": "https://my.example/", "Cookie": "sid=abc", "X-Sign": "1"},
    )

    assert headers == {
        "referer": "https://my.example/",
        "User-Agent": poster_loader_module.POSTER_USER_AGENT,
        "Cookie": "sid=abc",
        "X-Sign": "1",
    }


def test_build_poster_request_headers_drops_header_declared_empty() -> None:
    headers = build_poster_request_headers("https://inews.gtimg.com/om_ls/example/0", {"Referer": ""})

    assert "Referer" not in headers
    assert headers["User-Agent"] == poster_loader_module.POSTER_USER_AGENT


def test_load_remote_poster_image_sends_headers_declared_for_image_host(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    register_pic_headers("7", {"img.example.com": {"Cookie": "sid=abc"}})
    seen: dict[str, object] = {}

    def fake_get(url: str, headers: dict[str, str], timeout: float, follow_redirects: bool = False, **kwargs):
        seen.update({"url": url, "headers": headers})
        return FakeResponse(_png_bytes())

    loaded = load_remote_poster_image("https://cdn.img.example.com/a.jpg", QSize(90, 130), get=fake_get)

    assert loaded is not None
    # 请求地址保持干净,声明的头只发给点名的图床(含子域名),其余沿用默认
    assert seen["url"] == "https://cdn.img.example.com/a.jpg"
    assert seen["headers"] == {
        "Referer": "https://movie.douban.com/",
        "User-Agent": poster_loader_module.POSTER_USER_AGENT,
        "Cookie": "sid=abc",
    }


def test_load_remote_poster_image_leaves_other_hosts_untouched(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    register_pic_headers("7", {"img.example.com": {"Cookie": "sid=abc"}})
    seen: dict[str, object] = {}

    def fake_get(url: str, headers: dict[str, str], timeout: float, follow_redirects: bool = False, **kwargs):
        seen.update({"headers": headers})
        return FakeResponse(_png_bytes())

    load_remote_poster_image("https://other.example.net/a.jpg", QSize(90, 130), get=fake_get)

    assert seen["headers"] == {
        "Referer": "https://movie.douban.com/",
        "User-Agent": poster_loader_module.POSTER_USER_AGENT,
    }


def test_load_remote_poster_image_scopes_cache_by_declared_headers(monkeypatch, tmp_path) -> None:
    cache_dir = tmp_path / "posters"
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: cache_dir)
    cookies_seen: list[str] = []

    def fake_get(url: str, headers: dict[str, str], timeout: float, follow_redirects: bool = False, **kwargs):
        cookies_seen.append(headers.get("Cookie", ""))
        return FakeResponse(_png_bytes())

    url = "https://img.example.com/a.jpg"
    register_pic_headers("7", {"img.example.com": {"Cookie": "sid=one"}})
    load_remote_poster_image(url, QSize(90, 130), get=fake_get)
    load_remote_poster_image(url, QSize(90, 130), get=fake_get)  # 同一份声明命中缓存

    register_pic_headers("7", {"img.example.com": {"Cookie": "sid=two"}})
    load_remote_poster_image(url, QSize(90, 130), get=fake_get)

    assert cookies_seen == ["sid=one", "sid=two"]


def test_load_remote_poster_image_fetches_cookie_protected_image(monkeypatch, tmp_path) -> None:
    png = _png_bytes()

    class CookieRequiredHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("Cookie") != "sid=abc":
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), CookieRequiredHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # trust_env=False:不让环境里的代理设置截走回环请求
    client = httpx.Client(trust_env=False)
    monkeypatch.setattr(poster_loader_module, "poster_cache_dir", lambda: tmp_path / "posters")
    url = f"http://127.0.0.1:{server.server_address[1]}/cover.png"
    try:
        assert load_remote_poster_image(url, QSize(90, 130), get=client.get) is None

        register_pic_headers("7", {"127.0.0.1": {"Cookie": "sid=abc"}})
        loaded = load_remote_poster_image(url, QSize(90, 130), get=client.get)
    finally:
        client.close()
        server.shutdown()
        server.server_close()

    assert loaded is not None
    assert loaded.isNull() is False
