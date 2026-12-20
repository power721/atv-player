from __future__ import annotations

import json
import re
import time
from abc import ABCMeta
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode

import requests
from lxml import etree

from atv_player.network_proxy import ProxyDecider, build_requests_proxies_for_url

_CACHE_ROOT = Path.home() / ".cache" / "atv-player" / "plugins" / "spider-cache"
_proxy_decider_loader: Callable[[], ProxyDecider | None] | None = None
# 本地代理服务地址提供器:local=True → 127.0.0.1;False → 区域网 IP。
# 由 app 在服务启动后装配(生成 http://host:port 基址,不含 query)。
_proxy_server_provider: Callable[[bool], str] | None = None


def set_cache_root(path: Path | str) -> None:
    global _CACHE_ROOT
    _CACHE_ROOT = Path(path)
    _CACHE_ROOT.mkdir(parents=True, exist_ok=True)


def set_proxy_decider_loader(loader: Callable[[], ProxyDecider | None] | None) -> None:
    global _proxy_decider_loader
    _proxy_decider_loader = loader


def set_proxy_server_provider(provider: Callable[[bool], str] | None) -> None:
    global _proxy_server_provider
    _proxy_server_provider = provider


def _effective_proxy_decider() -> ProxyDecider | None:
    if _proxy_decider_loader is None:
        return None
    return _proxy_decider_loader()


def _cache_path(key: str) -> Path:
    _CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    return _CACHE_ROOT / f"{sha256(key.encode('utf-8')).hexdigest()}.cache"


def _buffer_and_close_response(response):
    try:
        if hasattr(response, "content"):
            _ = response.content
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    return response


def _request_proxy_kwargs(url: str) -> dict[str, dict[str, str]]:
    proxies = build_requests_proxies_for_url(_effective_proxy_decider(), url)
    return {"proxies": proxies} if proxies else {}


class Spider(metaclass=ABCMeta):
    def __init__(self) -> None:
        self.extend = ""

    def init(self, extend: str = "") -> None:
        self.extend = extend

    def homeContent(self, filter):
        return {"class": [], "list": []}

    # ── 新版 API 默认入口(旧版子类语义不变) ─────────────────────────────────

    def homeVideoContent(self):
        return {"list": []}

    def liveContent(self, url):
        return ""

    def proxy(self, params):
        return [404, "text/plain", ""]

    def isVideoFormat(self, url):
        return False

    def manualVideoCheck(self):
        return False

    def action(self, action):
        return {}

    def getDependence(self):
        return []

    def loadModule(self, name):
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            raise RuntimeError("Python spider runtime is unavailable")
        return runtime.load_reference(name)

    def loadSpider(self, name):
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            raise RuntimeError("Python spider runtime is unavailable")
        spider = runtime.spider(name)
        # 子爬虫共用目前站点的 net/local/js/dialog(参考实现语义,不自动 init)
        for attr in ("net", "local", "js", "dialog"):
            if hasattr(self, attr):
                setattr(spider, attr, getattr(self, attr))
        return spider

    def proxyUrl(self, params=None, local=True):
        if params is None:
            params = {}
        if not isinstance(params, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in params.items()
        ):
            raise TypeError(
                "Proxy parameters require a dict with string keys and values"
            )
        if not isinstance(local, bool):
            raise TypeError("Proxy local flag requires a boolean")
        if "do" in params or "siteKey" in params:
            raise ValueError("Reserved proxy parameter")
        if _proxy_server_provider is None:
            raise RuntimeError("Proxy server is unavailable")
        site_key = str(getattr(self, "siteKey", "") or "")
        if not site_key:
            raise ValueError("Proxy requires a site key")
        base = str(_proxy_server_provider(local))
        query = urlencode({"do": "py", "siteKey": site_key, **params})
        return base + "?" + query

    def danmakuUrl(self, id):
        site_key = str(getattr(self, "siteKey", "") or "")
        danmaku_id = str(id or "")
        if not site_key or not danmaku_id:
            raise ValueError("Danmaku requires a site key and ID")
        return f"spider://{site_key}/{danmaku_id}"

    def categoryContent(self, tid, pg, filter, extend):
        return {"list": [], "page": pg, "pagecount": 1, "total": 0}

    def detailContent(self, ids):
        return {"list": []}

    def searchContent(self, key, quick, pg="1", category=""):
        raise NotImplementedError

    def playerContent(self, flag, id, vipFlags):
        raise NotImplementedError

    def getName(self):
        return ""

    def getPicHeaders(self):
        """声明图片(封面/剧照等)需要的请求头:`{图片域名: {"头": "值"}}`。

        域名含子域名;宿主加载命中域名的图片时带上,覆盖默认的 Referer/UA,
        空值表示不发该头。必须是轻量 getter(不发网络请求):init 完成后与
        每次返回内容后都会被调用。
        """
        return {}

    def danmaku(self):
        return False

    def getManagerActions(self):
        return []

    def runManagerAction(self, action_id, context):
        raise ValueError(f"unsupported action: {action_id}")

    def destroy(self):
        pass

    def fetch(
            self,
            url,
            params=None,
            cookies=None,
            headers=None,
            timeout=5,
            verify=True,
            stream=False,
            allow_redirects=True,
    ):
        response = requests.get(
            url,
            params=params,
            cookies=cookies,
            headers=headers,
            timeout=timeout,
            verify=verify,
            stream=stream,
            allow_redirects=allow_redirects,
            **_request_proxy_kwargs(url),
        )
        response.encoding = "utf-8"
        return _buffer_and_close_response(response)

    def post(
            self,
            url,
            params=None,
            data=None,
            json=None,
            cookies=None,
            headers=None,
            timeout=5,
            verify=True,
            stream=False,
            allow_redirects=True,
    ):
        response = requests.post(
            url,
            params=params,
            data=data,
            json=json,
            cookies=cookies,
            headers=headers,
            timeout=timeout,
            verify=verify,
            stream=stream,
            allow_redirects=allow_redirects,
            **_request_proxy_kwargs(url),
        )
        response.encoding = "utf-8"
        return _buffer_and_close_response(response)

    def regStr(self, reg, src, group=1):
        match = re.search(reg, src)
        return match.group(group) if match else ""

    def removeHtmlTags(self, src):
        return re.sub(re.compile("<.*?>"), "", src)

    def html(self, content):
        return etree.HTML(content)

    def cleanText(self, src):
        return re.sub(
            "[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF\U0001F1E0-\U0001F1FF]",
            "",
            src,
        )

    def log(self, msg):
        if isinstance(msg, (dict, list)):
            print(json.dumps(msg, ensure_ascii=False))
            return
        print(str(msg))

    def getCache(self, key):
        try:
            value = _cache_path(str(key)).read_text(encoding="utf-8")
        except OSError:
            return None
        if len(value) > 0:
            if (value.startswith("{") and value.endswith("}")) or (
                    value.startswith("[") and value.endswith("]")
            ):
                value = json.loads(value)
                if isinstance(value, dict):
                    if "expiresAt" not in value or value["expiresAt"] >= int(time.time()):
                        return value
                    self.delCache(key)
                    return None
            return value
        return None

    def setCache(self, key, value):
        if isinstance(value, (int, float)):
            value = str(value)
        elif isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        else:
            value = str(value)
        if len(value) == 0:
            return "failed"
        try:
            _cache_path(str(key)).write_text(value, encoding="utf-8")
        except OSError:
            return "failed"
        return "succeed"

    def delCache(self, key):
        path = _cache_path(str(key))
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return "failed"
        return "succeed"
