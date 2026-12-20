"""爬虫声明的图片请求头注册表(无 Qt 依赖)。

爬虫覆写 `getPicHeaders()` 声明 `{图片域名: {头: 值}}`;宿主加载图片前按图片
域名查这张表,命中就把头带上(封面、剧照、评论图片等所有经 poster_loader 的图)。

声明按插件 id 登记:init 完成后与每次返回内容后刷新;同时落盘,未初始化的
插件(Windows 启动不初始化插件)重启后先用上次的声明,初始化后自动换新。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

PIC_HEADERS_STORE_FILENAME = "pic-headers.json"


def coerce_pic_headers(declarations: object) -> dict[str, dict[str, str]]:
    """整形爬虫的声明:域名 → {头: 值};域名小写去前导点,值转字符串。"""
    cleaned: dict[str, dict[str, str]] = {}
    if not isinstance(declarations, dict):
        return cleaned
    for raw_host, raw_headers in declarations.items():
        host = str(raw_host or "").strip().lower().lstrip(".")
        if not host or not isinstance(raw_headers, dict):
            continue
        headers: dict[str, str] = {}
        for raw_name, raw_value in raw_headers.items():
            name = str(raw_name or "").strip()
            if not name or raw_value is None or isinstance(raw_value, (dict, list, tuple)):
                continue
            headers[name] = str(raw_value).strip()
        if headers:
            cleaned[host] = headers
    return cleaned


def _hostname(url: str) -> str:
    try:
        hostname = (urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return ""
    return hostname.rstrip(".")


class PicHeaderRegistry:
    """插件 id → {图片域名: {头: 值}};按图片域名(含子域名)匹配。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._declarations: dict[str, dict[str, dict[str, str]]] = {}
        self._store_path: Path | None = None

    def reset(self, path: Path | None = None) -> None:
        with self._lock:
            self._declarations.clear()
            self._store_path = None
        if path is not None:
            self.attach(path)

    def attach(self, path: Path) -> None:
        """绑定落盘文件;换了文件就读回其中的声明(内存里已有的优先)。"""
        path = Path(path)
        with self._lock:
            if self._store_path == path:
                return
            self._store_path = path
        persisted = self._read(path)
        with self._lock:
            for owner, declarations in persisted.items():
                self._declarations.setdefault(owner, declarations)

    def register(self, owner, declarations) -> None:
        """覆盖该插件的声明并落盘;声明为空等同 forget。"""
        owner = str(owner)
        cleaned = coerce_pic_headers(declarations)
        with self._lock:
            if cleaned:
                self._declarations[owner] = cleaned
            else:
                self._declarations.pop(owner, None)
            self._write()

    def forget(self, owner) -> None:
        """清掉该插件的声明,连落盘一起清(插件删除/不再声明)。"""
        with self._lock:
            if self._declarations.pop(str(owner), None) is None:
                return
            self._write()

    def lookup(self, url: str) -> dict[str, str]:
        """按图片域名取声明头;多个插件命中时按登记先后合并,后者覆盖同名头。"""
        host = _hostname(url)
        if not host:
            return {}
        with self._lock:
            declarations = list(self._declarations.values())
        matched: dict[str, str] = {}
        lowered: dict[str, str] = {}
        for owner_declarations in declarations:
            for declared_host, headers in owner_declarations.items():
                if host != declared_host and not host.endswith("." + declared_host):
                    continue
                for name, value in headers.items():
                    previous = lowered.get(name.lower())
                    if previous is not None:
                        del matched[previous]
                    matched[name] = value
                    lowered[name.lower()] = name
        return matched

    # ── 落盘 ────────────────────────────────────────────────────────────────

    @staticmethod
    def _read(path: Path) -> dict[str, dict[str, dict[str, str]]]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            str(owner): cleaned
            for owner, raw in payload.items()
            if (cleaned := coerce_pic_headers(raw))
        }

    def _write(self) -> None:
        """调用方须已持有 self._lock。"""
        path = self._store_path
        if path is None:
            return
        payload = json.dumps(self._declarations, ensure_ascii=False)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_name(path.name + ".tmp")
            temp_path.write_text(payload, encoding="utf-8")
            os.replace(temp_path, path)
        except OSError:
            logger.warning("Spider pic headers persist write failed", exc_info=True)


_registry = PicHeaderRegistry()


def reset_pic_headers(path: Path | None = None) -> None:
    """清空进程级注册表(测试隔离用);给了路径则重新绑定落盘文件。"""
    _registry.reset(path)


def attach_pic_headers_store(path: Path) -> None:
    _registry.attach(path)


def register_pic_headers(owner, declarations) -> None:
    _registry.register(owner, declarations)


def forget_pic_headers(owner) -> None:
    _registry.forget(owner)


def lookup_pic_headers(url: str) -> dict[str, str]:
    return _registry.lookup(url)


__all__ = [
    "PIC_HEADERS_STORE_FILENAME",
    "PicHeaderRegistry",
    "attach_pic_headers_store",
    "coerce_pic_headers",
    "forget_pic_headers",
    "lookup_pic_headers",
    "register_pic_headers",
    "reset_pic_headers",
]
