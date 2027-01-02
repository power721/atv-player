from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from hashlib import sha256
import json
from pathlib import Path
import threading
from urllib.parse import urlparse

import httpx
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImage

from atv_player.image_headers import lookup_pic_headers
from atv_player.network_proxy import ProxyDecider, build_httpx_kwargs_for_url
from atv_player.paths import app_cache_dir

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError:  # pragma: no cover - exercised when optional decoder deps are absent.
    Image = None
    ImageOps = None
    UnidentifiedImageError = OSError

try:
    from pillow_heif import register_heif_opener
except ImportError:  # pragma: no cover - exercised when optional decoder deps are absent.
    register_heif_opener = None
else:
    register_heif_opener()

POSTER_REQUEST_TIMEOUT_SECONDS = 10.0
POSTER_LOAD_CONCURRENCY = 6
POSTER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
DEFAULT_POSTER_REFERER = "https://movie.douban.com/"
_YOUTUBE_PAGE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}
_proxy_decider_loader: Callable[[], ProxyDecider | None] | None = None
_poster_load_semaphore = threading.BoundedSemaphore(POSTER_LOAD_CONCURRENCY)


def poster_load_slot() -> threading.BoundedSemaphore:
    """进程级海报加载并发闸（各页面线程共享，配合 acquire/finally release 使用）。"""
    return _poster_load_semaphore


def _looks_like_unsupported_page_url(source: str) -> bool:
    parsed = urlparse(source)
    hostname = (parsed.hostname or "").lower()
    if hostname not in _YOUTUBE_PAGE_HOSTS:
        return False
    if hostname == "youtu.be":
        return True
    path = parsed.path.rstrip("/")
    return path in {"", "/watch", "/playlist"} or path.startswith("/shorts") or path.startswith("/live")


def normalize_poster_url(source: str) -> str:
    normalized = (source or "").strip()
    if "\\u" in normalized or "\\/" in normalized:
        try:
            normalized = json.loads(f'"{normalized}"')
        except json.JSONDecodeError:
            normalized = normalized.encode("utf-8").decode("unicode_escape")
        normalized = normalized.replace("\\/", "/")
    if _looks_like_unsupported_page_url(normalized):
        return ""
    if "doubanio.com" in normalized:
        normalized = normalized.replace("s_ratio_poster", "m")
    return normalized


def _default_poster_request_headers(image_url: str) -> dict[str, str]:
    referer = DEFAULT_POSTER_REFERER
    if "ytimg.com" in image_url:
        referer = "https://www.youtube.com/"
    elif "gtimg.com" in image_url or "qpic.cn" in image_url:
        referer = "https://v.qq.com/"
    elif "iqiyipic.com" in image_url:
        referer = "https://www.iqiyi.com/"
    elif "tutu.pm" in image_url:
        referer = ""
    elif "guazicdn.com" in image_url:
        referer = ""
    elif "acimg.cn" in image_url:
        referer = ""
    elif "netease.com" in image_url or "163.com" in image_url:
        referer = "https://cc.163.com/"
    elif "javbus.com" in image_url:
        return {
            "Referer": "https://www.javbus.com/",
            "Cookie": "existmag=mag; dv=1; age=verified",
            "User-Agent": POSTER_USER_AGENT,
        }
    return {
        "Referer": referer,
        "User-Agent": POSTER_USER_AGENT,
    }


def build_poster_request_headers(
    image_url: str, declared: dict[str, str] | None = None
) -> dict[str, str]:
    """按域名给默认 Referer/UA,再用爬虫声明的头覆盖(键不分大小写;空值=不发该头)。"""
    merged = dict(_default_poster_request_headers(image_url))
    for name, value in (declared or {}).items():
        for existing in [key for key in merged if key.lower() == name.lower()]:
            del merged[existing]
        if value != "":
            merged[name] = value
    return merged


def _poster_cache_key(image_url: str, declared: dict[str, str]) -> str:
    """海报缓存键:无声明头就是地址本身;有则带声明摘要。

    海报缓存各 profile 共享,不同 cookie(换账号)不能共用同一张缓存图,登录前
    拿到的占位图也不会在登录后继续命中。
    """
    if not declared:
        return image_url
    digest = sha256(
        json.dumps(declared, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return f"{image_url}#{digest}"


def poster_cache_dir() -> Path:
    cache_dir = app_cache_dir() / "posters"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def poster_cache_path(image_url: str) -> Path:
    normalized_url = normalize_poster_url(image_url)
    digest = sha256(normalized_url.encode("utf-8")).hexdigest()
    return poster_cache_dir() / f"{digest}.img"


def set_proxy_decider_loader(loader: Callable[[], ProxyDecider | None] | None) -> None:
    global _proxy_decider_loader
    _proxy_decider_loader = loader


def _effective_proxy_decider(proxy_decider: ProxyDecider | None) -> ProxyDecider | None:
    if proxy_decider is not None:
        return proxy_decider
    if _proxy_decider_loader is None:
        return None
    return _proxy_decider_loader()


def _write_poster_cache_bytes(cache_path: Path, image_bytes: bytes) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(image_bytes)


def _decode_image_fallback_from_bytes(image_bytes: bytes) -> QImage | None:
    if Image is None or ImageOps is None:
        return None

    try:
        with Image.open(BytesIO(image_bytes)) as pil_image:
            normalized = ImageOps.exif_transpose(pil_image)
            has_alpha = "A" in normalized.getbands()
            converted = normalized.convert("RGBA" if has_alpha else "RGB")
            encoded = BytesIO()
            converted.save(encoded, format="PNG")
    except (OSError, UnidentifiedImageError, ValueError):
        return None

    image = QImage()
    image.loadFromData(encoded.getvalue())
    if image.isNull():
        return None
    return image


def _demask_masqueraded_webp(image_bytes: bytes) -> bytes:
    """还原被图床伪装成 JPEG 的 WebP。

    有些漫画图床(如漫屿 tong.zqykfz.cn)把 WebP 文件头 4 字节("RIFF")原位换成 JPEG 魔数
    (FF D8 FF E0)防直连解码, 其余字节原样——偏移 8 处仍是 "WEBP" 标识。真 JPEG 在偏移 8
    处是 "JFIF\\0"/"Exif" 段内容, 不会撞上这个组合, 只还原命中的文件。
    """
    if (
        len(image_bytes) > 12
        and image_bytes[:2] == b"\xff\xd8"
        and image_bytes[8:12] == b"WEBP"
    ):
        return b"RIFF" + image_bytes[4:]
    return image_bytes


def _decode_image_from_bytes(image_bytes: bytes) -> QImage | None:
    image_bytes = _demask_masqueraded_webp(image_bytes)
    image = QImage()
    image.loadFromData(image_bytes)
    if image.isNull():
        image = _decode_image_fallback_from_bytes(image_bytes)
    if image is None or image.isNull():
        return None
    return image


def _load_scaled_image_from_bytes(image_bytes: bytes, target_size: QSize) -> QImage | None:
    image = _decode_image_from_bytes(image_bytes)
    if image is None:
        return None
    return image.scaled(
        target_size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def _load_cached_poster_image(cache_path: Path, target_size: QSize) -> QImage | None:
    try:
        cached_bytes = cache_path.read_bytes()
    except OSError:
        return None
    return _load_scaled_image_from_bytes(cached_bytes, target_size)


def load_local_poster_image(source: str, target_size: QSize) -> QImage | None:
    if not source:
        return None
    source_path = Path(source)
    if not source_path.is_file():
        return None

    image = QImage(str(source_path))
    if image.isNull():
        try:
            return _load_scaled_image_from_bytes(source_path.read_bytes(), target_size)
        except OSError:
            return None
    return image.scaled(
        target_size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def load_remote_poster_image(
    image_url: str,
    target_size: QSize,
    timeout: float = POSTER_REQUEST_TIMEOUT_SECONDS,
    get=httpx.get,
    proxy_decider: ProxyDecider | None = None,
) -> QImage | None:
    normalized_url = normalize_poster_url(image_url)
    if not normalized_url:
        return None

    declared_headers = lookup_pic_headers(normalized_url)
    cache_path = poster_cache_path(_poster_cache_key(normalized_url, declared_headers))
    cached_image = _load_cached_poster_image(cache_path, target_size)
    if cached_image is not None:
        return cached_image

    try:
        response = get(
            normalized_url,
            headers=build_poster_request_headers(normalized_url, declared_headers),
            timeout=timeout,
            follow_redirects=True,
            **build_httpx_kwargs_for_url(_effective_proxy_decider(proxy_decider), normalized_url),
        )
        response.raise_for_status()
    except Exception:
        return None

    image = _load_scaled_image_from_bytes(response.content, target_size)
    if image is None:
        return None
    try:
        _write_poster_cache_bytes(cache_path, response.content)
    except OSError:
        pass
    return image


def fetch_poster_bytes(
    image_url: str,
    timeout: float = POSTER_REQUEST_TIMEOUT_SECONDS,
    get=httpx.get,
    proxy_decider: ProxyDecider | None = None,
    *,
    force_refresh: bool = False,
) -> bytes | None:
    """下载海报原始字节(本地媒体库把刮削海报落盘到媒体目录用)。

    共用封面请求头、代理和缓存;主动刮削可强制下载并更新缓存。
    """
    normalized_url = normalize_poster_url(image_url)
    if not normalized_url:
        return None
    declared_headers = lookup_pic_headers(normalized_url)
    cache_path = poster_cache_path(_poster_cache_key(normalized_url, declared_headers))
    if not force_refresh:
        try:
            cached_bytes = cache_path.read_bytes()
        except OSError:
            cached_bytes = None
        if cached_bytes is not None:
            return cached_bytes
    try:
        proxy_kwargs = build_httpx_kwargs_for_url(
            _effective_proxy_decider(proxy_decider), normalized_url
        )
        response = get(
            normalized_url,
            headers=build_poster_request_headers(normalized_url, declared_headers),
            timeout=timeout,
            follow_redirects=True,
            **proxy_kwargs,
        )
        response.raise_for_status()
    except Exception:
        return None
    try:
        _write_poster_cache_bytes(cache_path, response.content)
    except OSError:
        pass
    return response.content


def load_remote_sprite_sheet(
    image_url: str,
    timeout: float = POSTER_REQUEST_TIMEOUT_SECONDS,
    get=httpx.get,
    proxy_decider: ProxyDecider | None = None,
) -> QImage | None:
    """进度条悬停预览的雪碧图:原尺寸解码(裁剪按原图像素坐标,不能缩放)。

    与封面共用同一套域名请求头与磁盘缓存(缓存里存的是原始字节)。
    """
    normalized_url = normalize_poster_url(image_url)
    if not normalized_url:
        return None

    declared_headers = lookup_pic_headers(normalized_url)
    cache_path = poster_cache_path(_poster_cache_key(normalized_url, declared_headers))
    try:
        cached_bytes = cache_path.read_bytes()
    except OSError:
        cached_bytes = None
    if cached_bytes is not None:
        cached_image = _decode_image_from_bytes(cached_bytes)
        if cached_image is not None:
            return cached_image

    try:
        proxy_kwargs = build_httpx_kwargs_for_url(
            _effective_proxy_decider(proxy_decider), normalized_url
        )
        response = get(
            normalized_url,
            headers=build_poster_request_headers(normalized_url, declared_headers),
            timeout=timeout,
            follow_redirects=True,
            **proxy_kwargs,
        )
        response.raise_for_status()
    except Exception:
        return None

    image = _decode_image_from_bytes(response.content)
    if image is None:
        return None
    try:
        _write_poster_cache_bytes(cache_path, response.content)
    except OSError:
        pass
    return image
