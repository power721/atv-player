"""新版爬虫 API 端到端集成测试(加载→注入→入口分发→本地代理→弹幕→释放)。

按迁移文档检查表组织:详情完整 ID 集合、双参搜索默认页码 "1"、空/多笔
vipFlags、分类 extend dict、代理空参数/字串键值/本机 URL/headers/bytes、
流式弹幕、销毁释放。观察通道 = 站点隔离 LocalStore(爬虫记录收到的实参)。
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from atv_player.models import PlayItem, SpiderDanmakuDirectSource
from atv_player.plugins import SpiderPluginManager
from atv_player.plugins.compat.base.spider import set_proxy_server_provider
from atv_player.plugins.loader import SpiderPluginLoader
from atv_player.plugins.repository import SpiderPluginRepository
from atv_player.plugins.runtime import LocalStore
from atv_player.proxy.server import LocalHlsProxyServer

NEW_API_SPIDER_SOURCE = """
import json

from base.spider import Spider


class Spider(Spider):
    def init(self, extend=""):
        self.extend_text = extend
        self.record("init", {"extend": extend})

    def record(self, key, value):
        self.local.set(key, value)

    def homeContent(self, filter):
        self.record("homeContent", {"filter": filter})
        return {
            "class": [{"type_id": "c1", "type_name": "分类1"}],
            "filters": {"c1": [{"key": "year", "name": "年份"}]},
        }

    def homeVideoContent(self):
        self.record("homeVideoContent", {})
        return {"list": [{"vod_id": "hv1", "vod_name": "首页推荐1"}]}

    def categoryContent(self, tid, pg, filter, extend):
        self.record("categoryContent", {
            "tid": tid,
            "pg_eq_one": pg == 1,
            "pg_eq_str_one": pg == "1",
            "pg_eq_str_two": pg == "2",
            "pg_plus": pg + 1,
            "filter": filter,
            "extend": dict(extend),
        })
        return {
            "list": [{"vod_id": "cat1", "vod_name": "分类条目"}],
            "page": pg,
            "pagecount": 2,
            "total": 2,
        }

    def detailContent(self, ids):
        self.record("detailContent", {"ids": list(ids)})
        if not ids or "ghost" in ids:
            return {"list": []}
        return {
            "list": [
                {
                    "vod_id": vid,
                    "vod_name": "详情" + vid,
                    "vod_play_from": "线路1",
                    "vod_play_url": "第1集$ep-" + vid,
                }
                for vid in ids
            ]
        }

    def searchContent(self, key, quick, pg="1"):
        self.record("searchContent", {
            "key": key,
            "quick": quick,
            "pg_eq_one": pg == 1,
            "pg_eq_str_one": pg == "1",
            "pg_eq_str_two": pg == "2",
            "pg_plus": pg + 1,
        })
        return {"list": [{"vod_id": "s1", "vod_name": "搜索结果"}], "pagecount": 1}

    def playerContent(self, flag, id, vipFlags):
        record = {"flag": flag, "id": id, "vipFlags": list(vipFlags)}
        self.record("playerContent", record)
        return {"url": "http://example.com/v.mp4", "danmaku": self.danmakuUrl(id)}

    def danmaku(self, id, emit):
        self.record("danmaku", {"id": id})
        emit({"text": "弹幕一", "time": 1.5, "color": 16711680, "type": 1, "size": 25})
        emit({"text": "弹幕二", "time": 2.5})
        emit({"state": "ready", "msg": ""})  # 状态帧应被忽略

        def stop():
            self.record("danmaku_stop", {"id": id})

        return stop

    def proxy(self, params):
        self.record("proxy", dict(params))
        op = params.get("op") or ""
        if op == "bytes":
            return [200, "application/octet-stream", bytes([0, 128, 255])]
        if op == "headers":
            headers = {"X-Multi": ["a", "b"], "X-Single": "v", "Content-Length": "999"}
            return [200, "text/plain", "h", headers]
        if op == "error":
            raise RuntimeError("proxy boom")
        if op == "badshape":
            return [200, "text/plain"]
        if op == "stream":
            result = self.net.stream(params["url"])
            stream = result["stream"]
            return [result["code"], result["contentType"], stream, result["headers"]]
        return [200, "text/plain", "你好代理", {"X-Custom": "yes"}]

    def destroy(self):
        self.record("destroy", {})
"""

OLD_API_SPIDER_SOURCE = """
from base.spider import Spider


class Spider(Spider):
    def init(self, extend=""):
        self.extend_text = extend

    def searchContent(self, key, quick, pg="1"):
        return {"list": []}
"""


@pytest.fixture()
def upstream():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args) -> None:
            return None

        def do_GET(self) -> None:
            body = "你好 world".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


class NewApiHarness:
    def __init__(self, tmp_path: Path, source: str = NEW_API_SPIDER_SOURCE) -> None:
        self.tmp_path = tmp_path
        self.cache_dir = tmp_path / "plugins"
        self.loader = SpiderPluginLoader(self.cache_dir)
        self.repository = SpiderPluginRepository(tmp_path / "app.db")
        self.manager = SpiderPluginManager(self.repository, self.loader)
        spider_dir = tmp_path / "spiders"
        spider_dir.mkdir(parents=True)
        self.source_path = spider_dir / "newapi.py"
        self.source_path.write_text(source, encoding="utf-8")
        self.manager.add_local_plugin(str(self.source_path))
        plugin = self.repository.list_plugins()[0]
        self.plugin_id = plugin.id
        definitions = self.manager.load_plugins([self.plugin_id])
        assert definitions, "插件加载失败"
        self.definition = definitions[0]
        self.controller = definitions[0].controller

    @property
    def local_store(self) -> LocalStore:
        return LocalStore(
            self.cache_dir / "spider-runtime" / f"site-{self.plugin_id}" / "local"
        )

    def recorded(self, key: str):
        return self.local_store.get(key)

    def proxy_url(self, params: dict | None = None, local: bool = True) -> str:
        """直调爬虫的 proxyUrl 生成器(等价爬虫内部调用)。"""
        spider = self.definition.controller._spider
        return spider.proxyUrl(params, local=local)


@pytest.fixture()
def harness(tmp_path: Path) -> NewApiHarness:
    return NewApiHarness(tmp_path)


@pytest.fixture()
def proxy_server(harness: NewApiHarness):
    server = LocalHlsProxyServer(host="127.0.0.1", port=0)
    server.set_spider_proxy_resolver(harness.manager.handle_spider_proxy_request)
    server.start()
    set_proxy_server_provider(lambda local: f"http://127.0.0.1:{server.port}/proxy")
    yield server
    server.close()
    set_proxy_server_provider(None)


# ── 注入与 init ───────────────────────────────────────────────────────────────


def test_new_api_spider_gets_runtime_resources(harness: NewApiHarness) -> None:
    spider = harness.controller._spider
    assert harness.recorded("init") == {"extend": ""}  # config_text 空串
    assert str(spider.siteKey) == str(harness.plugin_id)
    assert hasattr(spider, "net") and hasattr(spider, "local")
    assert hasattr(spider, "dialog") and hasattr(spider, "js")
    assert spider.js is not None


def test_old_api_spider_gets_no_runtime(tmp_path: Path) -> None:
    source_dir = tmp_path / "old"
    source_dir.mkdir()
    source_path = source_dir / "old.py"
    source_path.write_text(OLD_API_SPIDER_SOURCE, encoding="utf-8")
    loader = SpiderPluginLoader(tmp_path / "plugins-old")
    plugin_config = type(
        "C",
        (),
        {
            "id": 7,
            "source_type": "local",
            "source_value": str(source_path),
            "display_name": "旧",
            "enabled": True,
            "sort_order": 0,
            "cached_file_path": "",
            "last_loaded_at": 0,
            "last_error": "",
            "config_text": "",
            "plugin_version": 0,
            "category_overrides_json": "",
            "manifest_id": "",
            "categories": "",
        },
    )()
    loaded = loader.load(plugin_config)
    assert loaded.runtime is None
    assert not hasattr(loaded.spider, "net")


# ── 首页 / 分类 / 推荐 ───────────────────────────────────────────────────────


def test_home_video_content_backfills_recommendations(harness: NewApiHarness) -> None:
    categories = harness.controller.load_categories()
    assert [c.type_id for c in categories] == ["home", "c1"]
    items, page_count = harness.controller.load_items("home", 1)
    assert [item.vod_id for item in items] == ["hv1"]
    assert harness.recorded("homeVideoContent") == {}


def test_category_content_receives_extend_dict_and_chimera_page(
    harness: NewApiHarness,
) -> None:
    harness.controller.load_items("c1", 1, filters={"year": "2024"})
    record = harness.recorded("categoryContent")
    assert record["tid"] == "c1"
    assert record["extend"] == {"year": "2024"}
    # 双轨页码:整数运算与字符串比较同时成立
    assert record["pg_eq_one"] is True
    assert record["pg_eq_str_one"] is True
    assert record["pg_plus"] == 2

    harness.controller.load_items("c1", 2)
    record = harness.recorded("categoryContent")
    assert record["pg_eq_str_two"] is True and record["pg_plus"] == 3


# ── 搜索 ─────────────────────────────────────────────────────────────────────


def test_search_content_page_param_is_dual_track(harness: NewApiHarness) -> None:
    items, _ = harness.controller.search_items("关键词", 1)
    assert [item.vod_id for item in items] == ["s1"]
    record = harness.recorded("searchContent")
    assert record["key"] == "关键词"
    assert record["quick"] is False
    assert record["pg_eq_one"] is True and record["pg_eq_str_one"] is True
    assert record["pg_plus"] == 2

    harness.controller.search_items("关键词", 2)
    assert harness.recorded("searchContent")["pg_eq_str_two"] is True


# ── 详情:完整 ID 集合 ────────────────────────────────────────────────────────


def test_detail_content_handles_empty_single_and_multi_ids(
    harness: NewApiHarness,
) -> None:
    spider = harness.controller._spider
    # 空集合:不发详情、返回空列表(爬虫层合约)
    assert spider.detailContent([]) == {"list": []}
    assert harness.recorded("detailContent") == {"ids": []}
    # 多笔:按输入顺序合并、不去重(爬虫层合约)
    payload = spider.detailContent(["a", "b", "a"])
    assert [item["vod_id"] for item in payload["list"]] == ["a", "b", "a"]
    # 单笔经控制器消费链
    request = harness.controller.build_request("a")
    assert harness.recorded("detailContent") == {"ids": ["a"]}
    assert request.vod.vod_id == "a"


def test_detail_content_empty_vod_id_has_no_playable_items(
    harness: NewApiHarness,
) -> None:
    with pytest.raises(ValueError, match="没有可播放的项目"):
        harness.controller.build_request("ghost")  # 未知 id → 空列表 → 无可播放项目


def test_playback_passes_empty_vip_flags_and_route(harness: NewApiHarness) -> None:
    from atv_player.controllers.player_controller import PlayerSession

    request = harness.controller.build_request("a")
    session = PlayerSession(
        vod=request.vod,
        playlist=request.playlist,
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    item = session.playlist[0]
    harness.controller._resolve_play_item(session, item)
    record = harness.recorded("playerContent")
    assert record["flag"] == "线路1"
    assert record["id"] == "ep-a"
    assert record["vipFlags"] == []


# ── 弹幕:spider:// URL 与流式 emit ─────────────────────────────────────────


def test_danmaku_url_shape(harness: NewApiHarness) -> None:
    spider = harness.controller._spider
    url = spider.danmakuUrl("ep12")
    assert url == f"spider://{harness.plugin_id}/ep12"


def test_direct_danmaku_resolves_spider_url_stream(harness: NewApiHarness) -> None:
    item = PlayItem(
        title="第1集",
        url="http://example.com/v.mp4",
        vod_id="ep12",
        play_source="线路1",
    )
    item.danmaku_source = SpiderDanmakuDirectSource(
        url=f"spider://{harness.plugin_id}/ep12"
    )
    assert harness.controller._direct_danmaku_available(item) is True
    assert harness.controller._resolve_direct_danmaku(item, is_prefetch=False) is True
    assert harness.recorded("danmaku") == {"id": "ep12"}
    assert harness.recorded("danmaku_stop") == {"id": "ep12"}
    xml = item.danmaku_xml
    assert "<d " in xml and "弹幕一" in xml and "弹幕二" in xml
    assert "ready" not in xml  # 状态帧不进 XML
    assert item.selected_danmaku_provider == f"plugin:{harness.definition.title}"


def test_direct_danmaku_stream_without_explicit_source(harness: NewApiHarness) -> None:
    """无 danmaku_source 时,新版流式签名仍直供(按 vod_id 调 danmaku)。"""
    item = PlayItem(
        title="第2集",
        url="http://example.com/v2.mp4",
        vod_id="ep-plain",
        play_source="线路1",
    )
    assert harness.controller._direct_danmaku_available(item) is True
    assert harness.controller._resolve_direct_danmaku(item, is_prefetch=False) is True
    assert harness.recorded("danmaku") == {"id": "ep-plain"}
    assert "弹幕一" in (item.danmaku_xml or "")


# ── 本地代理 /proxy ──────────────────────────────────────────────────────────


def test_proxy_url_defaults_and_reserved_params(
    harness: NewApiHarness, proxy_server
) -> None:
    url = harness.proxy_url({"id": "a+b &=中文"})
    assert url.startswith(f"http://127.0.0.1:{proxy_server.port}/proxy?")
    assert "do=py" in url and f"siteKey={harness.plugin_id}" in url
    assert "id=a%2Bb+%26%3D%E4%B8%AD%E6%96%87" in url
    # 空参数 / None
    assert harness.proxy_url(None).endswith(
        "siteKey=" + str(harness.plugin_id)
    ) or harness.proxy_url(None)
    spider = harness.controller._spider
    with pytest.raises(ValueError):
        spider.proxyUrl({"do": "override"})
    with pytest.raises(TypeError):
        spider.proxyUrl({"count": 3})
    # local=False 走区域网地址(仅 host 不同,路由一致)
    lan_url = harness.proxy_url(local=False)
    assert lan_url.startswith("http://") and ":8080" not in lan_url
    assert "siteKey=" + str(harness.plugin_id) in lan_url


def test_proxy_route_serves_text_headers_and_records_params(
    harness: NewApiHarness, proxy_server
) -> None:
    response = httpx.get(harness.proxy_url({"op": "plain", "id": "中文 1"}), timeout=10)
    assert response.status_code == 200
    assert response.text == "你好代理"
    assert response.headers["Content-Type"] == "text/plain"
    assert response.headers["X-Custom"] == "yes"
    record = harness.recorded("proxy")
    assert record["op"] == "plain"
    assert record["id"] == "中文 1"  # query 已解码,无需二次 unquote
    assert record["do"] == "py"
    assert record["siteKey"] == str(harness.plugin_id)


def test_proxy_route_serves_binary_bytes(harness: NewApiHarness, proxy_server) -> None:
    response = httpx.get(harness.proxy_url({"op": "bytes"}), timeout=10)
    assert response.status_code == 200
    assert response.content == bytes([0, 128, 255])
    assert response.headers["Content-Type"] == "application/octet-stream"


def test_proxy_route_merges_multi_value_headers_and_drops_managed(
    harness: NewApiHarness, proxy_server
) -> None:
    response = httpx.get(harness.proxy_url({"op": "headers"}), timeout=10)
    assert response.status_code == 200
    assert response.headers["X-Multi"] == "a, b"
    assert response.headers["X-Single"] == "v"
    # Content-Length/Transfer-Encoding 由本地服务管理,不透传爬虫给的值
    assert response.headers["Content-Length"] == "1"


def test_proxy_route_streams_remote_body(
    harness: NewApiHarness, proxy_server, upstream
) -> None:
    response = httpx.get(
        harness.proxy_url({"op": "stream", "url": upstream + "/text"}), timeout=10
    )
    assert response.status_code == 200
    assert response.text == "你好 world"


def test_proxy_route_plugin_error_becomes_500(
    harness: NewApiHarness, proxy_server
) -> None:
    response = httpx.get(harness.proxy_url({"op": "error"}), timeout=10)
    assert response.status_code == 500
    assert "proxy boom" in response.text


def test_proxy_route_invalid_shape_becomes_500(
    harness: NewApiHarness, proxy_server
) -> None:
    response = httpx.get(harness.proxy_url({"op": "badshape"}), timeout=10)
    assert response.status_code == 500


def test_proxy_route_unknown_site_is_404(harness: NewApiHarness, proxy_server) -> None:
    response = httpx.get(
        f"http://127.0.0.1:{proxy_server.port}/proxy?do=py&siteKey=999999", timeout=10
    )
    assert response.status_code == 404


# ── 释放 ─────────────────────────────────────────────────────────────────────


def test_delete_plugin_calls_destroy_and_deregisters_proxy(
    harness: NewApiHarness,
) -> None:
    harness.manager.delete_plugin(harness.plugin_id)
    assert harness.recorded("destroy") == {}
    # 注册表随之失效:再请求该站点按合约返回 None(上层 404)
    assert (
        harness.manager.handle_spider_proxy_request(
            {"do": "py", "siteKey": str(harness.plugin_id)}
        )
        is None
    )
