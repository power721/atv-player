from __future__ import annotations

import builtins
import importlib.util
import logging
import sys
import threading
import types
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

import atv_player.plugins.compat.base.spider as compat_spider_module
from atv_player.image_headers import (
    PIC_HEADERS_STORE_FILENAME,
    attach_pic_headers_store,
    forget_pic_headers,
    register_pic_headers,
)
from atv_player.models import SpiderPluginConfig
from atv_player.network_proxy import ProxyDecider, build_httpx_kwargs_for_url
from atv_player.plugins.compat.base.spider import Spider as CompatSpider
from atv_player.plugins.node_spider import NodeSpider
from atv_player.plugins.runtime import build_site_net
from atv_player.plugins.runtime.dialog import SpiderDialog, build_qt_presenter
from atv_player.plugins.runtime.loader import Runtime, SourceNotFoundError
from atv_player.plugins.runtime.net import JsBridge
from atv_player.plugins.spider_crypto.errors import (
    SecSpiderDecryptError,
    SecSpiderFormatError,
    SecSpiderHashError,
    SecSpiderKeyError,
    SecSpiderSignatureError,
)
from atv_player.plugins.spider_crypto.keyring import load_default_keyring
from atv_player.plugins.spider_crypto.package import SecSpiderPackage
from atv_player.plugins.spider_crypto.runtime import SecSpiderRuntime
from atv_player.request_headers import BROWSER_USER_AGENT

logger = logging.getLogger(__name__)


def _normalize_remote_source_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "github.com":
        return url
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 5 or parts[2] not in {"blob", "raw"}:
        return url
    owner, repo, _, branch, *source_parts = parts
    if not owner or not repo or not branch or not source_parts:
        return url
    return (
        f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"
        f"{'/'.join(source_parts)}"
    )


# 源码中出现任一标记即按新版 API 装配 Runtime(net/local/dialog/js/依赖加载)。
# 旧版爬虫零开销;误报只是白建一份隔离运行时,不影响行为。
_NEW_API_MARKERS = (
    "self.net",
    "self.local",
    "self.dialog",
    "self.js",
    "loadModule",
    "loadSpider",
    "getDependence",
)


def _source_uses_new_api(source_text: str) -> bool:
    return any(marker in source_text for marker in _NEW_API_MARKERS)


def _spider_declares_pic_headers(spider) -> bool:
    """getPicHeaders 覆写探测(基类默认不算,旧爬虫零开销)。"""
    getter = getattr(type(spider), "getPicHeaders", None)
    if not callable(getter):
        return False
    return getter is not CompatSpider.getPicHeaders


def _release_plugin_runtime_safe(runtime: Runtime | None) -> None:
    if runtime is None:
        return
    _release_plugin_runtime(runtime)


def _release_plugin_runtime(runtime: Runtime) -> None:
    """插件实例被回收后的机械清理(purge sys.modules/meta_path、删世代目录)。"""
    try:
        runtime.close()
    except BaseException:
        logger.warning("Spider runtime release failed", exc_info=True)


@dataclass(slots=True)
class LoadedSpiderPlugin:
    config: SpiderPluginConfig
    spider: object
    plugin_name: str
    search_enabled: bool
    initialize_spider: Callable[[], None] | None = None
    runtime: Runtime | None = None
    release: Callable[[], None] | None = None
    # 把爬虫声明的图片请求头同步到宿主注册表;未声明的爬虫是 no-op
    refresh_pic_headers: Callable[[], None] | None = None


class SpiderPluginLoader:
    def __init__(
        self,
        cache_dir: Path,
        get=httpx.get,
        keyring=None,
        proxy_decider: ProxyDecider | None = None,
        dialog_presenter=None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._get = get
        self._keyring = keyring
        self._runtime = SecSpiderRuntime(keyring) if keyring is not None else None
        self._proxy_decider = proxy_decider
        self._dialog_presenter = dialog_presenter

    def load(
        self,
        config: SpiderPluginConfig,
        force_refresh: bool = False,
        *,
        initialize: bool = True,
    ) -> LoadedSpiderPlugin:
        compat_spider_module.set_cache_root(self._cache_dir / "spider-cache")
        self._install_compat_modules()
        # 图片请求头声明按 profile 的插件缓存目录落盘
        attach_pic_headers_store(self._cache_dir / PIC_HEADERS_STORE_FILENAME)
        source_path = self._resolve_source_path(config, force_refresh=force_refresh)
        module_name = f"spider_plugin_{config.id}_{source_path.stem}"
        source_language = self._detect_source_language(source_path)
        manifest_id = config.manifest_id
        categories = config.categories
        spider_runtime: Runtime | None = None
        if source_language == "js":
            spider = NodeSpider(
                plugin_path=source_path,
                cache_dir=self._cache_dir / "spider-cache",
                plugin_id=config.id,
            )
        else:
            package_format = self._detect_package_format(source_path)
            try:
                source_text = source_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                source_text = ""
            if _source_uses_new_api(source_text) or package_format == "secspider/1":
                spider_runtime = self._build_site_runtime(
                    config, source_path, module_name
                )
            import_hook = (
                spider_runtime._import if spider_runtime is not None else None
            )

            def load_entry_module():
                try:
                    if package_format == "secspider/1":
                        return self._load_secspider_module(
                            module_name, source_path, import_hook=import_hook
                        )
                    return self._load_plain_module(
                        module_name, source_path, import_hook=import_hook
                    )
                except ModuleNotFoundError as exc:
                    raise ValueError(f"缺少依赖: {exc.name}") from exc
                except SecSpiderFormatError as exc:
                    raise ValueError("插件格式不支持") from exc
                except SecSpiderSignatureError as exc:
                    raise ValueError("插件签名校验失败") from exc
                except SecSpiderKeyError as exc:
                    raise ValueError("插件密钥不可用") from exc
                except SecSpiderDecryptError as exc:
                    raise ValueError("插件解密失败") from exc
                except SecSpiderHashError as exc:
                    raise ValueError("插件源码校验失败") from exc

            try:
                module = load_entry_module()
                spider_cls = getattr(module, "Spider", None)
                if spider_cls is None:
                    raise ValueError("缺少 Spider 类")
            except BaseException:
                _release_plugin_runtime_safe(spider_runtime)
                raise
            manifest_id = (
                str(getattr(module, "PLUGIN_ID", "") or "").strip() or manifest_id
            )
            # 爬虫源码顶层 PLUGIN_CATEGORIES(加密包与明文 .py 同一条路),空/非法则保留库内旧值
            source_categories = getattr(module, "PLUGIN_CATEGORIES", None)
            if isinstance(source_categories, (list, tuple)):
                cleaned = [
                    str(item).strip()
                    for item in source_categories
                    if str(item).strip()
                ]
                if cleaned:
                    categories = ",".join(dict.fromkeys(cleaned))
            spider = spider_cls()
        declares_pic_headers = _spider_declares_pic_headers(spider)
        if not declares_pic_headers:
            # 从没声明/不再声明:清掉上次会话落盘的旧 cookie
            forget_pic_headers(str(config.id))

        def refresh_pic_headers() -> None:
            if not declares_pic_headers:
                return
            try:
                declarations = spider.getPicHeaders()
            except Exception:
                logger.warning(
                    "Spider pic headers declaration failed id=%s", config.id, exc_info=True
                )
                return
            if not isinstance(declarations, dict):
                # 形状不对只告警,沿用上一次的声明;空字典才算撤回
                logger.warning(
                    "Spider pic headers declaration failed id=%s: expected a dict, got %s",
                    config.id,
                    type(declarations).__name__,
                )
                return
            register_pic_headers(str(config.id), declarations)

        initialized = False
        initialize_lock = threading.Lock()

        def initialize_spider() -> None:
            nonlocal initialized
            if initialized:
                return
            with initialize_lock:
                if initialized:
                    return
                # 新版 API 资源注入在 init 前(net/local/dialog/js/siteKey 由
                # runtime.bind 落);旧爬虫不注入任何新属性,行为零变化
                if spider_runtime is not None:
                    self._inject_runtime_resources(spider, config, spider_runtime)
                if hasattr(spider, "init"):
                    spider.init(config.config_text)
                initialized = True
                refresh_pic_headers()

        if initialize:
            initialize_spider()

        release_done = False

        def release() -> None:
            # 确定性释放(插件删除等):destroy 是爬虫自释资源;runtime 关闭机械清理
            nonlocal release_done
            if release_done:
                return
            release_done = True
            try:
                destroy = getattr(spider, "destroy", None)
                if callable(destroy):
                    destroy()
            except BaseException:
                logger.warning("Spider destroy failed id=%s", config.id, exc_info=True)
            dialog = getattr(spider, "dialog", None)
            close_dialog = getattr(dialog, "close", None)
            if callable(close_dialog):
                try:
                    close_dialog()
                except BaseException:
                    logger.warning(
                        "Spider dialog close failed id=%s", config.id, exc_info=True
                    )
            if spider_runtime is not None:
                _release_plugin_runtime(spider_runtime)

        # 插件实例被回收(引用清零)后的机械清理;runtime 经 finalize 保持存活
        if spider_runtime is not None:
            weakref.finalize(spider, _release_plugin_runtime, spider_runtime)
        plugin_name = str(getattr(spider, "getName", lambda: "")() or "")
        supports_search = getattr(spider, "supports_search", None)
        search_enabled = (
            bool(supports_search())
            if callable(supports_search)
            else type(spider).searchContent is not CompatSpider.searchContent
        )
        updated_config = SpiderPluginConfig(
            id=config.id,
            source_type=config.source_type,
            source_value=config.source_value,
            display_name=config.display_name,
            enabled=config.enabled,
            sort_order=config.sort_order,
            cached_file_path=str(source_path) if config.source_type == "remote" else config.cached_file_path,
            last_loaded_at=config.last_loaded_at,
            last_error=config.last_error,
            config_text=config.config_text,
            plugin_version=config.plugin_version,
            category_overrides_json=config.category_overrides_json,
            manifest_id=manifest_id,
            categories=categories,
        )
        logger.info(
            "Loaded spider plugin id=%s name=%s source_type=%s search_enabled=%s",
            config.id,
            plugin_name or config.display_name or source_path.stem,
            config.source_type,
            search_enabled,
            extra={"log_category": "plugin", "log_source": "app"},
        )
        return LoadedSpiderPlugin(
            config=updated_config,
            spider=spider,
            plugin_name=plugin_name,
            search_enabled=search_enabled,
            initialize_spider=initialize_spider,
            runtime=spider_runtime,
            release=release,
            refresh_pic_headers=refresh_pic_headers,
        )

    def _build_site_runtime(
        self,
        config: SpiderPluginConfig,
        source_path: Path,
        module_name: str,
    ) -> Runtime:
        """按站点建 Runtime:入口源相对解析依赖,read 支持本地/远端。"""
        if config.source_type == "remote":
            source_url = _normalize_remote_source_url(config.source_value)
        else:
            source_url = str(Path(config.source_value))
        resolved_entry = source_path

        def read(target) -> bytes:
            if str(target) == source_url:
                # 入口已由主加载流程落盘,直接读缓存
                return Path(resolved_entry).read_bytes()
            parsed = urlparse(str(target))
            if parsed.scheme in ("http", "https"):
                url = _normalize_remote_source_url(str(target))
                response = self._get(
                    url,
                    timeout=15.0,
                    follow_redirects=True,
                    **build_httpx_kwargs_for_url(self._proxy_decider, url),
                )
                if response.status_code == 404:
                    raise SourceNotFoundError(f"HTTP 404: {url}")
                if response.status_code >= 300:
                    raise RuntimeError(f"HTTP {response.status_code}: {url}")
                return response.content
            if Path(str(target)).is_file():
                return Path(str(target)).read_bytes()
            raise SourceNotFoundError(str(target))

        return Runtime(
            self._cache_dir / "spider-runtime",
            source_url,
            str(config.id),
            read,
            entry_module_name=module_name,
        )

    def _inject_runtime_resources(self, spider, config, runtime: Runtime) -> None:
        """init 前注入新版 API 资源(参考 app.py 的 bindNet+init 语义)。"""
        site_dir = self._cache_dir / "spider-runtime" / f"site-{config.id}"
        site_dir.mkdir(parents=True, exist_ok=True)
        net = build_site_net(
            site_dir,
            user_agent=BROWSER_USER_AGENT,
            proxy_decider_loader=compat_spider_module._effective_proxy_decider,
        )
        presenter = self._dialog_presenter
        if presenter is None:
            presenter = build_qt_presenter()
        spider.runtime = runtime
        spider.net = net
        spider.local = net.local
        spider.dialog = SpiderDialog(presenter)
        spider.js = JsBridge()
        try:
            runtime.prepare(spider)
        except BaseException:
            logger.warning(
                "Spider dependency prepare failed id=%s", config.id, exc_info=True
            )
            raise
        runtime.bind(spider)

    def _install_compat_modules(self) -> None:
        base_package = types.ModuleType("base")
        spider_module = sys.modules["atv_player.plugins.compat.base.spider"]
        base_package.spider = spider_module
        sys.modules["base"] = base_package
        sys.modules["base.spider"] = spider_module

    def _detect_package_format(self, source_path: Path) -> str:
        for raw_line in source_path.read_text(encoding="utf-8").splitlines()[:16]:
            line = raw_line.strip()
            if line.startswith("//@format:"):
                return line.removeprefix("//@format:")
        return "plain"

    def _detect_source_language(self, source_path: Path) -> str:
        suffix = source_path.suffix.lower()
        if suffix in {".js", ".mjs", ".cjs"}:
            return "js"
        if suffix == ".py":
            return "python"
        text = source_path.read_text(encoding="utf-8", errors="replace")
        if self._detect_package_format(source_path) == "secspider/1":
            return "python"
        if any(marker in text for marker in ("from base.spider import Spider", "class Spider")):
            return "python"
        if any(
            marker in text
            for marker in (
                "export default",
                "__jsEvalReturn",
                "function home",
                "async function home",
                "module.exports",
                "app.get(",
                "opt.sites",
            )
        ):
            return "js"
        raise ValueError("插件格式不支持")

    def _source_cache_suffix(self, url: str, source_text: str) -> str:
        path_suffix = Path(urlparse(url).path).suffix.lower()
        if path_suffix in {".py", ".js", ".mjs", ".cjs"}:
            return ".js" if path_suffix in {".mjs", ".cjs"} else path_suffix
        if any(line.strip() == "//@format:secspider/1" for line in source_text.splitlines()[:16]):
            return ".py"
        if any(marker in source_text for marker in ("from base.spider import Spider", "class Spider")):
            return ".py"
        if any(
            marker in source_text
            for marker in (
                "export default",
                "__jsEvalReturn",
                "function home",
                "async function home",
                "module.exports",
                "app.get(",
                "opt.sites",
            )
        ):
            return ".js"
        raise ValueError("插件格式不支持")

    def _load_plain_module(self, module_name: str, source_path: Path, import_hook=None):
        spec = importlib.util.spec_from_file_location(module_name, source_path)
        if spec is None or spec.loader is None:
            raise ValueError(f"无法加载插件文件: {source_path}")
        module = importlib.util.module_from_spec(spec)
        if import_hook is not None:
            # 新版 API:入口模块的 import 走站点 Runtime(声明的依赖可路由)
            module.__dict__["__builtins__"] = {
                **vars(builtins),
                "__import__": import_hook,
            }
        sys.modules.pop(module_name, None)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    def _load_secspider_module(
        self, module_name: str, source_path: Path, import_hook=None
    ):
        if self._runtime is None:
            self._runtime = SecSpiderRuntime(self._keyring or load_default_keyring())
        package = SecSpiderPackage.parse(source_path.read_text(encoding="utf-8"))
        module = self._runtime.load_module(
            package, module_name, import_hook=import_hook
        )
        sys.modules.pop(module_name, None)
        sys.modules[module_name] = module
        return module

    def _fetch_remote_text(self, url: str) -> str:
        url = _normalize_remote_source_url(url)
        response = self._get(
            url,
            timeout=15.0,
            follow_redirects=True,
            **build_httpx_kwargs_for_url(self._proxy_decider, url),
        )
        if response.status_code >= 300:
            raise httpx.HTTPStatusError(
                f"Error response {response.status_code} while requesting {url}",
                request=response.request,
                response=response,
            )
        return response.text

    def _extract_indirect_url(self, text: str) -> str:
        candidate = text.strip()
        if not candidate.startswith(("http://", "https://")):
            return ""
        if any(char.isspace() for char in candidate):
            return ""
        return candidate

    def _resolve_remote_source_text(self, url: str) -> str:
        source_text = self._fetch_remote_text(url)
        indirect_url = self._extract_indirect_url(source_text)
        if not indirect_url:
            return source_text
        return self._fetch_remote_text(indirect_url)

    def _resolve_source_path(self, config: SpiderPluginConfig, force_refresh: bool) -> Path:
        if config.source_type == "local":
            return Path(config.source_value)
        cached = Path(config.cached_file_path) if config.cached_file_path else None
        if not force_refresh and cached is not None and cached.is_file() and cached.stat().st_size > 0:
            logger.info(
                "Use cached spider plugin id=%s path=%s",
                config.id,
                cached,
                extra={"log_category": "plugin", "log_source": "app"},
            )
            return cached
        try:
            logger.info(
                "Download spider plugin id=%s source=%s force_refresh=%s",
                config.id,
                config.source_value,
                force_refresh,
                extra={"log_category": "plugin", "log_source": "app"},
            )
            source_text = self._resolve_remote_source_text(config.source_value).strip("\ufeff")
            cache_path = self._cache_dir / f"plugin_{config.id}{self._source_cache_suffix(config.source_value, source_text)}"
            cache_path.write_text(source_text, encoding="utf-8")
            return cache_path
        except Exception:
            fallback_paths = [
                path
                for path in (cached, self._cache_dir / f"plugin_{config.id}.js", self._cache_dir / f"plugin_{config.id}.py")
                if path is not None
            ]
            for fallback_path in fallback_paths:
                if fallback_path.is_file() and fallback_path.stat().st_size > 0:
                    logger.warning(
                        "Spider plugin refresh failed, fallback to cache id=%s path=%s",
                        config.id,
                        fallback_path,
                        extra={"log_category": "plugin", "log_source": "app"},
                    )
                    return fallback_path
            raise
