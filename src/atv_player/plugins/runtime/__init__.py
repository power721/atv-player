"""Python 爬虫新版 API 宿主桥(atv_player.plugins.runtime)。

对应 TVBox 新版 Python 爬虫契约(docs/python-spider-plugin-development-guide.md
「新版 API」章节):`self.net`、`self.local`、`self.dialog`、`self.js` 与
`loadModule`/`loadSpider`/`getDependence` 的站点隔离实现。

模块划分与参考实现(FongMi/TV chaquo)对齐:
- `net.py`    NetAdapter/LocalAdapter 对应的 requests 原生实现
- `dialog.py` Dialog 桥(Qt 主线程)
- `loader.py` 站点隔离的 Runtime(依赖与子爬虫加载、生命周期)
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from atv_player.plugins.runtime.net import (
    JsBridge,
    LocalStore,
    Net,
    SiteRuntimeError,
    coerce_spider_proxy_response,
)

__all__ = [
    "JsBridge",
    "LocalStore",
    "Net",
    "SiteRuntimeError",
    "build_site_net",
    "coerce_spider_proxy_response",
]


def build_site_net(
    site_dir: Path,
    *,
    user_agent: str = "",
    proxy_decider_loader: Callable[[], object] | None = None,
) -> Net:
    """按站点目录装配 Net:Cookie 持久化 + TTL 持久快取,按 Site.key 隔离。"""
    from atv_player.plugins.runtime.net import _SiteCookieJar

    site_dir = Path(site_dir)
    return Net(
        proxy_decider_loader=proxy_decider_loader,
        user_agent=user_agent,
        cookie_jar=_SiteCookieJar(site_dir / "cookies.json"),
        cache_persist_dir=site_dir / "net-cache",
        local_store=LocalStore(site_dir / "local"),
    )
