"""新版爬虫 API 的网络合约(requests 实现)。

对齐 TVBox 新版 Python 契约的 `self.net` / `self.local` 表面:
- `req(url, options)` 回 `{code, content, headers, contentType[, error]}` 字典,
  网络错误不抛、写 `error` 字段;HTTP 非 2xx 仍保留响应。
- `json(url, options)` 直接回解析结果,网络失败 / 非 2xx / 非法 JSON 抛错。
- `batch` / `map` 固定并发、保序;`session()` 隔离 Cookie 的上下文管理器。
- `cached` / `cachedText` / `peek` / `refresh` / `clearCache` 为毫秒 TTL 快取。
- `openStream` / `stream` 支撑分块读与代理流;`ws` / `connect` 为 WebSocket。
- `LocalStore` 为站点隔离的 JSON 值持久化(对应 `self.local`)。
- `JsBridge` 对应 `self.js`,未配备 QuickJS 模块时 `eval` 明确报错。

时间参数一律毫秒;options 接受 None(视为空 dict)。
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from urllib.parse import urlsplit

import requests

from atv_player.network_proxy import ProxyDecider, build_requests_proxies_for_url

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_MS = 10000
_STREAM_CHUNK_MIN = 1
_STREAM_CHUNK_MAX = 1048576
_HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


class SiteRuntimeError(RuntimeError):
    """新版 API 宿主侧错误(json 非法响应、缺少模块等)。"""


def _invalid_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def _parse_json(text: str):
    return json.loads(text, parse_constant=_invalid_constant)


def _milliseconds(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} requires integer milliseconds")
    if value < 0:
        raise ValueError(f"{name} must be nonnegative milliseconds")
    return value


def _option_bool(options: dict, key: str, default: bool) -> bool:
    if key not in options:
        return default
    value = options[key]
    if not isinstance(value, bool):
        raise TypeError(f"option {key} requires a boolean")
    return value


def _cache_options(options: dict, name: str) -> tuple[int, bool, bool]:
    """校验 cached/refresh 的 options:ttl 必填毫秒,stale/persist 默认见下。"""
    if "ttl" not in options:
        raise TypeError(f"{name} requires a ttl in milliseconds")
    ttl = _milliseconds(options["ttl"], f"{name} ttl")
    stale = _option_bool(options, "stale", True)
    persist = _option_bool(options, "persist", False)
    return ttl, stale, persist


def _json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class LocalStore:
    """站点隔离的小型持久化(`self.local`):直接存取 JSON 值,不解析过期字段。"""

    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        import hashlib

        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._directory / f"{digest}.json"

    def get(self, key, default=None):
        if not isinstance(key, str) or not key:
            raise ValueError("local key requires a nonempty string")
        with self._lock:
            try:
                text = self._path(key).read_text(encoding="utf-8")
            except OSError:
                return default
        try:
            return json.loads(text)
        except ValueError:
            logger.warning("Spider local store entry is corrupted, ignored key=%s", key)
            return default

    def set(self, key, value) -> None:
        if not isinstance(key, str) or not key:
            raise ValueError("local key requires a nonempty string")
        payload = _json_text(value)
        with self._lock:
            self._directory.mkdir(parents=True, exist_ok=True)
            self._path(key).write_text(payload, encoding="utf-8")

    def delete(self, key) -> None:
        if not isinstance(key, str) or not key:
            raise ValueError("local key requires a nonempty string")
        with self._lock:
            try:
                self._path(key).unlink()
            except OSError:
                pass


class _TtlCache:
    """net.cached 的毫秒 TTL 快取:内存条目+持久化文件,过期条目按 stale 策略复用。"""

    def __init__(self, persist_dir: Path | None) -> None:
        self._persist_dir = persist_dir
        self._entries: dict[
            str, tuple[float, bool, str]
        ] = {}  # key -> (expiresAt, persist, json text)
        self._refresh_locks: dict[str, threading.RLock] = {}
        self._lock = threading.Lock()

    def _persist_path(self, key: str) -> Path | None:
        if self._persist_dir is None:
            return None
        import hashlib

        return (
            self._persist_dir
            / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"
        )

    def _load_persisted(self, key: str) -> tuple[float, str] | None:
        path = self._persist_path(key)
        if path is None:
            return None
        try:
            text = path.read_text(encoding="utf-8")
            payload = json.loads(text)
            return float(payload["expiresAt"]), payload["value"]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _store_persisted(self, key: str, expires_at: float, value_text: str) -> None:
        path = self._persist_path(key)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"expiresAt": expires_at, "value": value_text}, ensure_ascii=False
                ),
                encoding="utf-8",
            )
        except OSError:
            logger.warning(
                "Spider net cache persist write failed key=%s", key, exc_info=True
            )

    def lookup(self, key: str) -> tuple[float, str] | None:
        """读取条目(含过期);内存未命中时机会性加载持久化文件。"""
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None:
            return entry[0], entry[2]
        persisted = self._load_persisted(key)
        if persisted is not None:
            with self._lock:
                self._entries[key] = (persisted[0], True, persisted[1])
            return persisted
        return None

    def store(
        self, key: str, expires_at: float, persist: bool, value_text: str
    ) -> None:
        with self._lock:
            self._entries[key] = (expires_at, persist, value_text)
            self._refresh_locks.pop(key, None)
        if persist:
            self._store_persisted(key, expires_at, value_text)

    def drop(self, key: str | None) -> None:
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)
        if self._persist_dir is not None:
            if key is None:
                try:
                    self._persist_dir.mkdir(parents=True, exist_ok=True)
                    for item in self._persist_dir.iterdir():
                        if item.is_file():
                            item.unlink()
                except OSError:
                    logger.warning("Spider net cache clear failed", exc_info=True)
                return
            path = self._persist_path(key)
            try:
                path.unlink()
            except OSError:
                pass

    def refresh_lock(self, key: str) -> threading.RLock:
        with self._lock:
            return self._refresh_locks.setdefault(key, threading.RLock())

    def start_background_refresh(
        self, key: str, loader: Callable[[], object], persist: bool, ttl: int
    ) -> None:
        lock = self.refresh_lock(key)

        def run() -> None:
            if not lock.acquire(blocking=False):
                return
            try:
                value_text = _json_text(loader())
                self.store(key, time.time() * 1000 + ttl, persist, value_text)
            except BaseException:
                logger.warning(
                    "Spider net cache background refresh failed key=%s",
                    key,
                    exc_info=True,
                )

        threading.Thread(target=run, daemon=True).start()


class _SiteCookieJar:
    """站点 Cookie 罐:内存 requests CookieJar + JSON 文件持久化。"""

    def __init__(self, persist_path: Path | None = None) -> None:
        self._jar = requests.cookies.RequestsCookieJar()
        self._persist_path = persist_path
        self._loaded = False
        self._lock = threading.Lock()

    def _ensure_loaded(self) -> None:
        if self._loaded or self._persist_path is None:
            return
        self._loaded = True
        try:
            payload = json.loads(self._persist_path.read_text(encoding="utf-8"))
            for entry in payload or []:
                self._jar.set(
                    str(entry["name"]),
                    str(entry["value"]),
                    domain=str(entry.get("domain") or ""),
                    path=str(entry.get("path") or "/"),
                )
        except (OSError, ValueError, TypeError, KeyError):
            return

    def _persist(self) -> None:
        if self._persist_path is None:
            return
        try:
            payload = [
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                }
                for cookie in self._jar
            ]
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            self._persist_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except (OSError, ValueError):
            logger.warning("Spider cookie persist write failed", exc_info=True)

    def header_value(self, url: str) -> str:
        with self._lock:
            self._ensure_loaded()
            hostname = (urlsplit(url).hostname or "").lower()
            matches = [
                cookie
                for cookie in self._jar
                if (cookie.domain or "").lstrip(".").lower() == hostname
                or hostname.endswith((cookie.domain or "").lstrip(".").lower())
            ]
            if not matches:
                return ""
            return "; ".join(f"{cookie.name}={cookie.value}" for cookie in matches)

    def update_from_response(self, response: requests.Response) -> None:
        with self._lock:
            self._ensure_loaded()
            try:
                self._jar.update(response.cookies)
            except Exception:
                logger.warning("Spider cookie update failed", exc_info=True)
                return
            self._persist()

    def set_cookie(self, url: str, cookie: str) -> bool:
        from http.cookiejar import Cookie

        with self._lock:
            self._ensure_loaded()
            hostname = (urlsplit(url).hostname or "").lower()
            if not hostname:
                raise ValueError("setCookie requires a URL with a host")
            pieces = [
                piece.strip() for piece in str(cookie).split(";") if piece.strip()
            ]
            if not pieces or "=" not in pieces[0]:
                raise ValueError("setCookie requires a 'name=value' pair")
            name, _, value = pieces[0].partition("=")
            if not name:
                raise ValueError("setCookie requires a cookie name")
            domain = hostname
            path = "/"
            expires = None
            for piece in pieces[1:]:
                key, _, raw = piece.partition("=")
                lowered = key.strip().lower()
                if lowered == "domain":
                    domain = raw.strip().lstrip(".").lower() or hostname
                elif lowered == "path":
                    path = raw.strip() or "/"
                elif lowered == "expires":
                    from email.utils import parsedate_to_datetime

                    try:
                        expires = int(parsedate_to_datetime(raw.strip()).timestamp())
                    except (TypeError, ValueError, OverflowError):
                        return False
            self._jar.set_cookie(
                Cookie(
                    version=0,
                    name=name,
                    value=value,
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=domain.startswith("."),
                    path=path,
                    path_specified=True,
                    secure=False,
                    expires=expires,
                    discard=False,
                    comment=None,
                    comment_url=None,
                    rest={},
                )
            )
            self._persist()
            return True


class StreamReader:
    """net.openStream / net.stream 返回的分块读取器:read(size) → bytes,EOF → None。"""

    def __init__(
        self,
        reader: Callable[[int], bytes | None],
        closer: Callable[[], None] | None = None,
    ) -> None:
        self._reader = reader
        self._closer = closer

    def read(self, size: int = 65536):
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or not _STREAM_CHUNK_MIN <= size <= _STREAM_CHUNK_MAX
        ):
            raise ValueError("Chunk size must be 1..1048576 bytes")
        return self._reader(size)

    def close(self) -> None:
        if self._closer is not None:
            self._closer()
            self._closer = None

    def __enter__(self) -> StreamReader:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()


class _GeneratorBody:
    """生成器正文的分块拉取(对应 FongMi _StreamBody:每块 bytes/bytearray/mv)。"""

    def __init__(self, source: Iterable) -> None:
        self._iterator = iter(source)
        self._chunk: memoryview | None = None

    def pull(self, size: int) -> bytes | None:
        if self._chunk is None or not self._chunk:
            try:
                value = next(self._iterator)
            except StopIteration:
                return None
            if not isinstance(value, (bytes, bytearray, memoryview)):
                raise TypeError("Stream body must yield bytes")
            self._chunk = memoryview(value).cast("B")
        result = self._chunk[:size].tobytes()
        self._chunk = self._chunk[size:]
        return result

    def close(self) -> None:
        self._chunk = None
        close = getattr(self._iterator, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                logger.debug("Stream body close failed", exc_info=True)


class Net:
    """`self.net` 的站点实现;子爬虫与 Session 共享或隔离同一合约。"""

    def __init__(
        self,
        *,
        proxy_decider_loader: Callable[[], ProxyDecider | None] | None = None,
        user_agent: str = "",
        cookie_jar: _SiteCookieJar | None = None,
        cache_persist_dir: Path | None = None,
        local_store: LocalStore | None = None,
    ) -> None:
        self._proxy_decider_loader = proxy_decider_loader
        self._user_agent = str(user_agent or "")
        # 未显式提供 Cookie 罐时用进程内罐(不持久化),保证 get/setCookie 合约恒可用
        self._cookie_jar = (
            cookie_jar if cookie_jar is not None else _SiteCookieJar(None)
        )
        self._local_store = local_store
        self._cache = _TtlCache(cache_persist_dir)
        self._closed = False

    # ── 基础请求 ─────────────────────────────────────────────────────────────

    def _proxy_kwargs(self, url: str) -> dict:
        if self._proxy_decider_loader is None:
            return {}
        try:
            decider = self._proxy_decider_loader()
        except Exception:
            logger.warning("Spider proxy decider failed", exc_info=True)
            return {}
        proxies = build_requests_proxies_for_url(decider, url)
        return {"proxies": proxies} if proxies else {}

    def _build_request_kwargs(self, url: str, options: dict) -> tuple[str, dict]:
        if not isinstance(url, str) or not url:
            raise TypeError("Request requires a URL string")
        method = str(options.get("method") or "GET").upper()
        if method not in _HTTP_METHODS:
            raise ValueError(f"Unsupported request method: {method}")
        kwargs: dict = {"allow_redirects": options.get("redirect", 1) != 0}
        timeout_ms = options.get("timeout", _DEFAULT_TIMEOUT_MS)
        timeout_ms = _milliseconds(timeout_ms, "timeout")
        if "callTimeout" in options:
            call_timeout_ms = _milliseconds(options["callTimeout"], "callTimeout")
            timeout_ms = min(timeout_ms, call_timeout_ms)
        if timeout_ms <= 0:
            timeout_ms = 1
        kwargs["timeout"] = timeout_ms / 1000
        params = options.get("params")
        if params is not None:
            if not isinstance(params, dict):
                raise TypeError("params requires a dict")
            # 列表值展开为同名参数;None 值略过(契约:None 會略過)
            pairs: list[tuple[str, object]] = []
            for key, value in params.items():
                if isinstance(value, list):
                    for item in value:
                        if item is None:
                            continue
                        pairs.append((str(key), item))
                elif value is not None:
                    pairs.append((str(key), value))
            kwargs["params"] = pairs
        headers = options.get("headers")
        if headers is not None:
            if not isinstance(headers, dict):
                raise TypeError("headers requires a dict")
            kwargs["headers"] = {str(key): str(value) for key, value in headers.items()}
        data = options.get("data")
        body = options.get("body")
        if data is not None and body is not None:
            raise TypeError("data and body are mutually exclusive")
        if body is not None:
            if method in ("GET", "HEAD"):
                raise TypeError(f"{method} does not accept a body")
            if isinstance(body, str):
                kwargs["data"] = body
            elif isinstance(body, (list, tuple)):
                try:
                    kwargs["data"] = bytes(int(value) & 0xFF for value in body)
                except (TypeError, ValueError):
                    raise TypeError("Raw body requires a list of byte values") from None
            else:
                raise TypeError("body requires text or a byte value list")
        elif data is not None:
            if method in ("GET", "HEAD"):
                raise TypeError(f"{method} does not accept a body")
            post_type = str(options.get("postType") or "json").lower()
            if post_type == "json":
                kwargs["json"] = data
            elif post_type == "form":
                if not isinstance(data, dict):
                    raise TypeError("form data requires a dict")
                kwargs["data"] = {
                    str(key): str(value).strip() for key, value in data.items()
                }
            elif post_type == "form-data":
                if not isinstance(data, dict):
                    raise TypeError("form-data requires a dict")
                kwargs["files"] = {
                    str(key): (None, str(value).strip()) for key, value in data.items()
                }
            else:
                raise ValueError(f"Unsupported postType: {post_type}")
        return method, kwargs

    def _send(self, url: str, options: dict) -> requests.Response:
        method, kwargs = self._build_request_kwargs(url, options)
        kwargs.update(self._proxy_kwargs(url))
        if self._cookie_jar is not None and options.get("cookie") is True:
            cookie_header = self._cookie_jar.header_value(url)
            if cookie_header:
                headers = dict(kwargs.get("headers") or {})
                existing = headers.get("Cookie") or headers.get("cookie")
                headers["Cookie"] = (
                    f"{existing}; {cookie_header}" if existing else cookie_header
                )
                kwargs["headers"] = headers
            response = requests.request(method, url, **kwargs)
            self._cookie_jar.update_from_response(response)
            return response
        return requests.request(method, url, **kwargs)

    @staticmethod
    def _content(response: requests.Response, buffer: int):
        if buffer == 3:
            return response.content
        if buffer == 2:
            return base64.b64encode(response.content).decode("ascii")
        if buffer == 1:
            return [value - 256 if value > 127 else value for value in response.content]
        return response.text

    @staticmethod
    def _buffer_mode(options: dict) -> int:
        buffer = options.get("buffer", 0)
        if (
            isinstance(buffer, bool)
            or not isinstance(buffer, int)
            or not 0 <= buffer <= 3
        ):
            raise ValueError("buffer requires an integer from 0 to 3")
        return buffer

    def req(self, url, options=None) -> dict:
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise TypeError("Request options must be a dict")
        buffer = self._buffer_mode(options)
        default_content = b"" if buffer == 3 else ("" if buffer != 1 else [])
        try:
            response = self._send(url, options)
        except requests.RequestException as exc:
            return {
                "error": str(exc),
                "code": 0,
                "headers": {},
                "contentType": "",
                "content": default_content,
            }
        return {
            "code": response.status_code,
            "headers": dict(response.headers),
            "contentType": response.headers.get("Content-Type", ""),
            "content": self._content(response, buffer),
        }

    def json(self, url, options=None):
        options = {} if options is None else options
        buffer = self._buffer_mode(options)
        if buffer != 0:
            raise ValueError("net.json requires text mode")
        response = self.req(url, options)
        if response.get("error"):
            raise SiteRuntimeError(str(response["error"]))
        if not 200 <= response["code"] < 300:
            raise SiteRuntimeError(f"HTTP {response['code']}")
        try:
            return _parse_json(response["content"])
        except ValueError as exc:
            raise SiteRuntimeError(f"Invalid JSON: {exc}") from exc

    # ── 批量 ────────────────────────────────────────────────────────────────

    def batch(self, requests_list, limit: int = 4) -> list[dict]:
        if (
            not isinstance(requests_list, list)
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
        ):
            raise ValueError("batch requires a request list and positive limit")
        for item in requests_list:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("url"), str)
                or (
                    item.get("options") is not None
                    and not isinstance(item["options"], dict)
                )
            ):
                raise ValueError("Invalid batch request")
        return self._run_pool(
            [
                (item["url"], {} if item.get("options") is None else item["options"])
                for item in requests_list
            ],
            limit,
            lambda url, options: self.req(url, options),
        )

    def map(self, items, mapper, limit: int = 4) -> list:
        if not isinstance(items, list) or not callable(mapper):
            raise ValueError("map requires a list and callable mapper")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 2147483647
        ):
            raise ValueError("map requires a positive limit")
        return self._run_pool(
            [(item, index) for index, item in enumerate(list(items))],
            limit,
            mapper,
            per_item_error={"error": ""},
        )

    @staticmethod
    def _run_pool(
        entries: list, limit: int, runner: Callable, per_item_error: dict | None = None
    ) -> list:
        from concurrent.futures import ThreadPoolExecutor

        results: list = [None] * len(entries)
        if not entries:
            return results
        with ThreadPoolExecutor(max_workers=min(limit, len(entries))) as executor:
            futures = {
                executor.submit(runner, *entry): index
                for index, entry in enumerate(entries)
            }
            for future, index in futures.items():
                try:
                    results[index] = future.result()
                except Exception as exc:
                    if per_item_error is None:
                        raise
                    results[index] = {**per_item_error, "error": str(exc)}
        return results

    # ── Session ─────────────────────────────────────────────────────────────

    def session(self) -> NetSession:
        return NetSession(
            proxy_decider_loader=self._proxy_decider_loader,
            user_agent=self._user_agent,
            local_store=self._local_store,
        )

    # ── 串流 ─────────────────────────────────────────────────────────────────

    def _open_raw_stream(self, url: str, options: dict) -> requests.Response:
        if not isinstance(url, str) or not isinstance(options, dict):
            raise TypeError("Stream requires a URL and options dict")
        method, kwargs = self._build_request_kwargs(url, options)
        kwargs.update(self._proxy_kwargs(url))
        kwargs["stream"] = True
        response = requests.request(method, url, **kwargs)
        return response

    def openStream(self, url, options=None):
        options = {} if options is None else options
        response = self._open_raw_stream(url, options)

        def read(size: int) -> bytes | None:
            try:
                chunk = response.raw.read(size, decode_content=True)
            except Exception as exc:
                raise SiteRuntimeError(str(exc)) from exc
            if not chunk:
                return None
            return bytes(chunk)

        def close() -> None:
            try:
                response.close()
            except Exception:
                logger.debug("Stream close failed", exc_info=True)

        return StreamReader(read, close)

    def stream(self, source, options=None):
        if isinstance(source, str):
            response = self._open_raw_stream(source, {} if options is None else options)

            def read(size: int) -> bytes | None:
                chunk = response.raw.read(size, decode_content=True)
                if not chunk:
                    return None
                return bytes(chunk)

            def close() -> None:
                try:
                    response.close()
                except Exception:
                    logger.debug("Stream close failed", exc_info=True)

            return {
                "code": response.status_code,
                "headers": dict(response.headers),
                "contentType": response.headers.get("Content-Type", ""),
                "stream": StreamReader(read, close),
            }
        if options is not None and (not isinstance(options, dict) or options):
            raise TypeError("Stream body does not accept request options")
        if isinstance(source, (bytes, bytearray, memoryview, dict)):
            raise TypeError("Stream body requires a byte iterable")
        body = _GeneratorBody(source)
        return {
            "code": 200,
            "headers": {},
            "contentType": "application/octet-stream",
            "stream": body,
        }

    def download(self, url, path, options=None) -> None:
        reader = self.openStream(url, {} if options is None else options)
        target = Path(str(path))
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(target, "wb") as stream:
                while True:
                    chunk = reader.read()
                    if chunk is None:
                        break
                    stream.write(chunk)
        finally:
            reader.close()

    # ── 杂项 ────────────────────────────────────────────────────────────────

    def getUserAgent(self) -> str:
        return self._user_agent

    def sleep(self, ms) -> None:
        time.sleep(_milliseconds(ms, "sleep") / 1000)

    # ── TTL 快取 ────────────────────────────────────────────────────────────

    def cached(self, key, options, loader):
        return _parse_json(self.cachedText(key, options, loader))

    def cachedText(self, key, options, loader) -> str:
        if not isinstance(key, str) or not key:
            raise ValueError("cached requires a nonempty string key")
        if not isinstance(options, dict):
            raise TypeError("cached requires an options dict")
        if not callable(loader):
            raise TypeError("cached requires a callable loader")
        ttl, stale, persist = _cache_options(options, "cached")
        if persist and not self._cache_allows_persist():
            raise ValueError("Session cache does not support persist")
        entry = self._cache.lookup(key)
        now_ms = time.time() * 1000
        if entry is not None and entry[0] > now_ms:
            return entry[1]
        if ttl == 0:
            return _json_text(loader())
        if entry is not None and stale:
            self._cache.start_background_refresh(key, loader, persist, ttl)
            return entry[1]
        with self._cache.refresh_lock(key):
            entry = self._cache.lookup(key)
            if entry is not None and entry[0] > now_ms:
                return entry[1]
            value_text = _json_text(loader())
            self._cache.store(key, time.time() * 1000 + ttl, persist, value_text)
            return value_text

    def peek(self, key):
        if not isinstance(key, str) or not key:
            raise ValueError("peek requires a nonempty string key")
        entry = self._cache.lookup(key)
        if entry is None:
            return None
        try:
            return _parse_json(entry[1])
        except ValueError:
            return None

    def clearCache(self, key=None) -> None:
        if key is not None and (not isinstance(key, str) or not key):
            raise ValueError("clearCache requires a nonempty string key or None")
        self._cache.drop(key)

    def refresh(self, key, options, loader) -> None:
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(options, dict)
            or not callable(loader)
        ):
            raise ValueError("refresh requires a key, options and callable loader")
        ttl, _stale, persist = _cache_options(options, "refresh")
        if persist and not self._cache_allows_persist():
            raise ValueError("Session cache does not support persist")
        if ttl == 0:
            return
        self._cache.start_background_refresh(key, loader, persist, ttl)

    def _cache_allows_persist(self) -> bool:
        return True

    # ── Cookie / WebSocket ──────────────────────────────────────────────────

    def getCookie(self, url) -> str:
        if self._cookie_jar is None:
            return ""
        return self._cookie_jar.header_value(url)

    def setCookie(self, url, cookie) -> bool:
        if self._cookie_jar is None:
            return False
        return self._cookie_jar.set_cookie(url, cookie)

    def ws(self, url, options=None):
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise TypeError("ws options must be a dict")
        sock = _connect_websocket(url, options)
        try:
            return _websocket_result(sock)
        finally:
            sock.close()

    def connect(self, url, options, callback):
        if not callable(callback):
            raise TypeError("connect requires a callable listener")
        options = {} if options is None else options
        if not isinstance(options, dict):
            raise TypeError("connect options must be a dict")
        return _PersistentSocket(url, options, callback)

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> Net:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    @property
    def local(self) -> LocalStore | None:
        return self._local_store


class NetSession(Net):
    """隔离 Cookie 的请求会话:基于 requests.Session,关闭只释放自己的资源。"""

    def __init__(
        self,
        *,
        proxy_decider_loader=None,
        user_agent: str = "",
        local_store: LocalStore | None = None,
    ) -> None:
        super().__init__(
            proxy_decider_loader=proxy_decider_loader,
            user_agent=user_agent,
            local_store=local_store,
        )
        self._requests_session = requests.Session()

    def _send(self, url: str, options: dict) -> requests.Response:
        method, kwargs = self._build_request_kwargs(url, options)
        kwargs.update(self._proxy_kwargs(url))
        return self._requests_session.request(method, url, **kwargs)

    def _cache_allows_persist(self) -> bool:
        return False

    def getCookie(self, url) -> str:
        jar = self._requests_session.cookies
        hostname = (urlsplit(url).hostname or "").lower()
        matches = [
            cookie
            for cookie in jar
            if (cookie.domain or "").lstrip(".").lower() == hostname
            or hostname.endswith((cookie.domain or "").lstrip(".").lower())
        ]
        if not matches:
            return ""
        return "; ".join(f"{cookie.name}={cookie.value}" for cookie in matches)

    def setCookie(self, url, cookie) -> bool:
        jar = _SiteCookieJar()
        jar.set_cookie(url, cookie)
        for cookie in jar._jar:
            self._requests_session.cookies.set_cookie(cookie)
        return True

    def close(self) -> None:
        super().close()
        try:
            self._requests_session.close()
        except Exception:
            logger.debug("Session close failed", exc_info=True)


def _connect_websocket(url: str, options: dict):
    try:
        import websocket
    except ImportError as exc:  # pragma: no cover - 环境缺模块
        raise SiteRuntimeError("WebSocket module is unavailable") from exc
    headers = {
        str(key): str(value) for key, value in (options.get("headers") or {}).items()
    }
    timeout_ms = options.get("timeout", _DEFAULT_TIMEOUT_MS)
    timeout_seconds = _milliseconds(timeout_ms, "timeout") / 1000
    sock = websocket.create_connection(
        url,
        header=headers,
        timeout=max(timeout_seconds, 0.001),
        sockopt=None,
    )
    return sock


def _websocket_result(sock) -> dict:
    """单次 WebSocket 交换:成功 code=101,收首个完整消息后关闭。"""
    try:
        opcode, data = sock.recv_data()
    except Exception as exc:
        raise SiteRuntimeError(str(exc)) from exc
    if opcode == 8:  # opcode 8 = close frame
        return {"code": 101, "headers": {}, "content": ""}
    if isinstance(data, bytes):
        try:
            content: str | bytes = data.decode("utf-8")
        except UnicodeDecodeError:
            content = data
    else:
        content = str(data)
    return {"code": 101, "headers": {}, "content": content}


class _PersistentSocket:
    """net.connect 的持续收讯 socket:send/close/cancel;reconnect 时重发 open 事件。"""

    def __init__(self, url: str, options: dict, callback: Callable) -> None:
        self._url = url
        self._options = options
        self._callback = callback
        self._reconnect = bool(options.get("reconnect"))
        self._closed = False
        self._cancelled = False
        self._sock = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        retry_seconds = 3.0
        while not self._closed and not self._cancelled:
            sock = None
            try:
                sock = _connect_websocket(self._url, self._options)
            except SiteRuntimeError as exc:
                self._emit({"type": "error", "error": str(exc)})
                if not self._reconnect:
                    return
                if self._sleep_interruptible(retry_seconds):
                    return
                continue
            except Exception as exc:
                self._emit({"type": "error", "error": str(exc)})
                if not self._reconnect:
                    return
                if self._sleep_interruptible(retry_seconds):
                    return
                continue
            with self._lock:
                if self._closed or self._cancelled:
                    sock.close()
                    return
                self._sock = sock
            self._emit({"type": "open"})
            try:
                while not self._closed and not self._cancelled:
                    try:
                        opcode, data = sock.recv_data()
                    except Exception as exc:
                        if not self._reconnect and not self._closed:
                            self._emit({"type": "error", "error": str(exc)})
                        break
                    if opcode == 8:
                        break
                    if isinstance(data, bytes):
                        try:
                            content: str | bytes = data.decode("utf-8")
                            binary = False
                        except UnicodeDecodeError:
                            content = data
                            binary = True
                    else:
                        content = str(data)
                        binary = False
                    self._emit(
                        {"type": "message", "binary": binary, "content": content}
                    )
            finally:
                with self._lock:
                    self._sock = None
                try:
                    sock.close()
                except Exception:
                    pass
            if not self._reconnect or self._closed or self._cancelled:
                break
            if self._sleep_interruptible(retry_seconds):
                return
        if not self._cancelled:
            self._emit({"type": "closed"})

    def _sleep_interruptible(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._closed or self._cancelled:
                return True
            time.sleep(0.1)
        return self._closed or self._cancelled

    def _emit(self, event: dict) -> None:
        try:
            self._callback(self, event)
        except Exception:
            logger.warning("Spider socket callback failed", exc_info=True)

    def send(self, data):
        if not isinstance(data, (str, bytes, bytearray)):
            raise TypeError("send requires text or bytes")
        with self._lock:
            sock = self._sock
        if sock is None:
            raise SiteRuntimeError("socket is not open")
        sock.send(data)

    def close(self) -> None:
        self._closed = True
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def cancel(self) -> None:
        self._cancelled = True
        self.close()

    def __enter__(self) -> _PersistentSocket:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()


class JsBridge:
    """`self.js` 的桩实现:未配备 QuickJS 模块时 eval 明确报错。"""

    def __init__(self) -> None:
        self._engine = None
        try:  # pragma: no cover - 可选依赖
            import quickjs  # noqa: F401

            self._engine = quickjs
        except ImportError:
            self._engine = None

    def eval(self, source, options=None):
        if (
            not isinstance(source, str)
            or options is not None
            and not isinstance(options, dict)
        ):
            raise TypeError("Script requires source and an options dict")
        if self._engine is None:
            raise SiteRuntimeError("Script bridge is unavailable")
        settings = {} if options is None else options
        globals_value = settings.get("globals") or {}
        timeout = settings.get("timeout", 5000)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ValueError("Script timeout requires positive milliseconds")
        context = self._engine.Context()
        context.set_time_limit(timeout / 1000)
        for key, value in globals_value.items():
            context.set(str(key), value)
        try:
            result = context.eval(source)
            return json.loads(json.dumps(result, allow_nan=False))
        finally:
            context.close()


def coerce_spider_proxy_response(value):
    """校验并整形 spider.proxy() 的 `[status, mime, body, headers?]` 返回。

    - status:100-599 整数;mime:非空字符串;body:文本/bytes/bytearray/流读取器。
    - headers 值为字符串或字符串序列(以 ", " 合并);Content-Length 与
      Transfer-Encoding 由本地服务管理,静默丢弃。
    - 形状非法抛 ValueError,由调用方转 500。
    """
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise ValueError("Proxy response requires status, MIME and body")
    status = value[0]
    if (
        isinstance(status, bool)
        or not isinstance(status, int)
        or not 100 <= status <= 599
    ):
        raise ValueError("Proxy response status requires an integer from 100 to 599")
    mime = value[1]
    if not isinstance(mime, str) or not mime:
        raise ValueError("Proxy response MIME requires a string")
    body = value[2]
    if body is None:
        raise ValueError("Proxy body requires text, bytes or a stream")
    if not isinstance(body, (str, bytes, bytearray)) and not (
        callable(getattr(body, "read", None))
    ):
        raise ValueError("Proxy body requires text, bytes or a stream")
    headers: dict[str, str] | None = None
    if len(value) > 3 and value[3] is not None:
        if not isinstance(value[3], dict):
            raise ValueError("Proxy response headers require a dict")
        headers = {}
        for key, raw in value[3].items():
            name = str(key)
            if name.lower() in ("content-length", "transfer-encoding"):
                continue
            if isinstance(raw, str):
                headers[name] = raw
            elif isinstance(raw, (list, tuple)):
                parts = []
                for item in raw:
                    if not isinstance(item, str):
                        raise ValueError("Proxy response header values require text")
                    parts.append(item)
                headers[name] = ", ".join(parts)
            else:
                raise ValueError("Proxy response header values require text")
    return status, mime, body, headers


__all__ = [
    "JsBridge",
    "LocalStore",
    "Net",
    "NetSession",
    "SiteRuntimeError",
    "StreamReader",
    "coerce_spider_proxy_response",
]
