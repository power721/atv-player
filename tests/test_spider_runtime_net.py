"""新版爬虫 API `self.net` / `self.local` / `self.dialog` 合约测试。"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atv_player.plugins.runtime import (
    LocalStore,
    Net,
    SiteRuntimeError,
    coerce_spider_proxy_response,
)
from atv_player.plugins.runtime.dialog import SpiderDialog
from atv_player.plugins.runtime.net import StreamReader


@pytest.fixture()
def upstream(tmp_path):
    """本地假上游:text/json/binary/状态码/POST 回显/Cookie。"""
    calls: list[tuple[str, str, str]] = []  # (method, path, body)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args) -> None:
            return None

        def _respond(
            self, status: int, body: bytes, content_type: str, extra_headers=()
        ):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for key, value in extra_headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            calls.append(("GET", self.path, ""))
            if self.path.startswith("/text"):
                self._respond(
                    200, "你好 world".encode(), "text/plain; charset=utf-8"
                )
            elif self.path.startswith("/json"):
                self._respond(200, b'{"ok": true, "value": 42}', "application/json")
            elif self.path.startswith("/bin"):
                self._respond(200, bytes(range(256)), "application/octet-stream")
            elif self.path.startswith("/denied"):
                self._respond(
                    403, b"member only", "text/plain; charset=utf-8"
                )
            elif self.path.startswith("/badjson"):
                self._respond(200, b"not-json{", "application/json")
            elif self.path.startswith("/setcookie"):
                self._respond(
                    200,
                    b"{}",
                    "application/json",
                    extra_headers=[("Set-Cookie", "session=abc; Path=/")],
                )
            elif self.path.startswith("/big"):
                self._respond(200, b"x" * 300000, "application/octet-stream")
            else:
                self._respond(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            calls.append(("POST", self.path, body.decode("utf-8", "replace")))
            self._respond(
                200,
                json.dumps(
                    {
                        "echo": body.decode("utf-8", "replace"),
                        "type": self.headers.get("Content-Type", ""),
                    }
                ).encode("utf-8"),
                "application/json",
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield {"base": f"http://{host}:{port}", "calls": calls}
    server.shutdown()
    server.server_close()


@pytest.fixture()
def net(tmp_path):
    return Net(
        cookie_jar=None,
        cache_persist_dir=tmp_path / "net-cache",
        local_store=LocalStore(tmp_path / "local"),
    )


# ── req / json ────────────────────────────────────────────────────────────────


def test_net_req_returns_text_content(upstream, net) -> None:
    result = net.req(upstream["base"] + "/text", {"timeout": 5000})
    assert result["code"] == 200
    assert not result.get("error")
    assert result["content"] == "你好 world"
    assert result["contentType"].startswith("text/plain")


def test_net_req_network_error_writes_error_field(net) -> None:
    result = net.req("http://127.0.0.1:1/none", {"timeout": 500})
    assert result["code"] == 0
    assert result["error"]
    assert result["content"] == ""


def test_net_req_keeps_non_2xx_response(upstream, net) -> None:
    result = net.req(upstream["base"] + "/denied", {"timeout": 5000})
    assert result["code"] == 403
    assert not result.get("error")
    assert result["content"] == "member only"


def test_net_json_parses_automatically(upstream, net) -> None:
    data = net.json(upstream["base"] + "/json")
    assert data == {"ok": True, "value": 42}


def test_net_json_raises_on_non_2xx(upstream, net) -> None:
    with pytest.raises(SiteRuntimeError, match="HTTP 403"):
        net.json(upstream["base"] + "/denied")


def test_net_json_raises_on_invalid_payload(upstream, net) -> None:
    with pytest.raises(SiteRuntimeError, match="Invalid JSON"):
        net.json(upstream["base"] + "/badjson")


def test_net_req_buffer_modes(upstream, net) -> None:
    text_mode = net.req(upstream["base"] + "/bin", {"buffer": 0, "timeout": 5000})
    assert isinstance(text_mode["content"], str)
    signed = net.req(upstream["base"] + "/bin", {"buffer": 1, "timeout": 5000})
    assert isinstance(signed["content"], list)
    assert signed["content"][128] == -128  # 128 超过有号上限折为 -128
    assert min(signed["content"]) >= -128 and max(signed["content"]) <= 127
    b64 = net.req(upstream["base"] + "/bin", {"buffer": 2, "timeout": 5000})
    assert base64.b64decode(b64["content"]) == bytes(range(256))
    raw = net.req(upstream["base"] + "/bin", {"buffer": 3, "timeout": 5000})
    assert raw["content"] == bytes(range(256))


def test_net_req_buffer_rejects_out_of_range(upstream, net) -> None:
    with pytest.raises(ValueError):
        net.req(upstream["base"] + "/json", {"buffer": 4})


# ── POST 正文格式 ─────────────────────────────────────────────────────────────


def test_net_post_form_encodes_fields(upstream, net) -> None:
    data = net.json(
        upstream["base"] + "/echo",
        {
            "method": "POST",
            "postType": "form",
            "data": {"kw": "中文 保留 ", "page": 2},
            "timeout": 5000,
        },
    )
    assert data["type"].startswith("application/x-www-form-urlencoded")
    assert "kw=" in data["echo"] and "page=2" in data["echo"]


def test_net_post_json_is_default(upstream, net) -> None:
    data = net.json(
        upstream["base"] + "/echo",
        {"method": "POST", "data": {"a": 1}, "timeout": 5000},
    )
    assert data["type"].startswith("application/json")
    assert json.loads(data["echo"]) == {"a": 1}


def test_net_post_form_data_sends_multipart_text_fields(upstream, net) -> None:
    data = net.json(
        upstream["base"] + "/echo",
        {
            "method": "POST",
            "postType": "form-data",
            "data": {"name": "abc"},
            "timeout": 5000,
        },
    )
    assert "multipart/form-data" in data["type"]
    assert "name" in data["echo"] and "abc" in data["echo"]


def test_net_post_raw_body_string_and_bytes(upstream, net) -> None:
    data = net.json(
        upstream["base"] + "/echo",
        {
            "method": "POST",
            "body": "raw-text",
            "headers": {"Content-Type": "text/plain"},
            "timeout": 5000,
        },
    )
    assert data["echo"] == "raw-text"
    data = net.json(
        upstream["base"] + "/echo",
        {
            "method": "POST",
            "body": [0x61, 0x62, 300],  # 300 应被 & 0xFF 折为 44(',')
            "headers": {"Content-Type": "application/octet-stream"},
            "timeout": 5000,
        },
    )
    assert data["echo"] == "ab,"


def test_net_data_and_body_are_mutually_exclusive(upstream, net) -> None:
    with pytest.raises(TypeError):
        net.req(
            upstream["base"] + "/echo",
            {"method": "POST", "data": {"a": 1}, "body": "x"},
        )


def test_net_get_rejects_body(upstream, net) -> None:
    with pytest.raises(TypeError):
        net.req(upstream["base"] + "/json", {"body": "x"})


def test_net_params_list_values_expand_same_name(upstream, net) -> None:
    net.req(
        upstream["base"] + "/text",
        {"params": {"tag": ["a", "b"], "skip": None, "kw": "x"}, "timeout": 5000},
    )
    get_calls = [call for call in upstream["calls"] if call[0] == "GET"]
    assert "tag=a" in get_calls[-1][1]
    assert "tag=b" in get_calls[-1][1]
    assert "kw=x" in get_calls[-1][1]
    assert "skip" not in get_calls[-1][1]


# ── batch / map ───────────────────────────────────────────────────────────────


def test_net_batch_preserves_order_and_reports_errors(upstream, net) -> None:
    results = net.batch(
        [
            {"url": upstream["base"] + "/json", "options": {"timeout": 5000}},
            {"url": upstream["base"] + "/denied", "options": {"timeout": 5000}},
            {"url": "http://127.0.0.1:1/none", "options": {"timeout": 500}},
        ],
        4,
    )
    assert results[0]["code"] == 200
    assert results[1]["code"] == 403
    assert results[2]["error"]


def test_net_batch_validates_entries(net) -> None:
    with pytest.raises(ValueError):
        net.batch(["not-a-request"], 4)


def test_net_map_passes_item_and_index_in_order(net) -> None:
    def mapper(item, index):
        return (item, index)

    assert net.map(["a", "b", "c"], mapper, 2) == [("a", 0), ("b", 1), ("c", 2)]


def test_net_map_captures_item_errors_as_error_dict(net) -> None:
    def mapper(item, _index):
        if item == "bad":
            raise RuntimeError("boom")
        return item

    results = net.map(["ok", "bad"], mapper, 2)
    assert results[0] == "ok"
    assert results[1]["error"] == "boom"


# ── Session / Cookie ──────────────────────────────────────────────────────────


def test_net_session_isolates_cookies(upstream, tmp_path) -> None:
    net = Net(cookie_jar=None, local_store=None)
    with net.session() as session:
        response = session.req(
            upstream["base"] + "/setcookie", {"cookie": True, "timeout": 5000}
        )
        assert response["code"] == 200
        cookie_header = session.getCookie(upstream["base"] + "/text")
        assert "session=abc" in cookie_header
    # 会话关闭后共享 net 不受影响;再次请求不带该 Cookie
    response = net.req(upstream["base"] + "/setcookie", {"timeout": 5000})
    assert response["code"] == 200
    assert net.getCookie(upstream["base"] + "/text") == ""


def test_net_site_cookie_set_and_header(upstream, tmp_path) -> None:
    from atv_player.plugins.runtime.net import _SiteCookieJar

    jar = _SiteCookieJar(tmp_path / "cookies.json")
    assert jar.set_cookie(upstream["base"] + "/text", "sid=1; Path=/")
    net = Net(cookie_jar=jar)
    net.req(upstream["base"] + "/setcookie", {"cookie": True, "timeout": 5000})
    header = net.getCookie(upstream["base"] + "/text")
    assert "sid=1" in header


def test_net_set_cookie_requires_name_value(net) -> None:
    with pytest.raises(ValueError):
        net.setCookie("http://example.com/", "novalue")


# ── TTL 快取 / Local ──────────────────────────────────────────────────────────


def test_net_cached_hits_ttl_and_loader_once(net) -> None:
    calls: list[int] = []

    def loader():
        calls.append(1)
        return {"v": len(calls)}

    key_options = {"ttl": 60000, "stale": False}
    assert net.cached("k", key_options, loader) == {"v": 1}
    assert net.cached("k", key_options, loader) == {"v": 1}
    assert len(calls) == 1


def test_net_cached_zero_ttl_always_loads(net) -> None:
    calls: list[int] = []

    def loader():
        calls.append(1)
        return {"v": len(calls)}

    assert net.cached("k", {"ttl": 0}, loader) == {"v": 1}
    assert net.cached("k", {"ttl": 0}, loader) == {"v": 2}
    assert len(calls) == 2


def test_net_cached_expires_and_stale_returns_then_refreshes(net, monkeypatch) -> None:
    import atv_player.plugins.runtime.net as net_module

    clock = {"now": 1000.0}
    monkeypatch.setattr(net_module.time, "time", lambda: clock["now"])
    calls: list[int] = []

    def loader():
        calls.append(1)
        return {"v": len(calls)}

    options = {"ttl": 1000, "stale": True}
    assert net.cached("k", options, loader) == {"v": 1}
    clock["now"] += 5.0
    assert net.cached("k", options, loader) == {"v": 1}  # 过期先回旧值
    for _ in range(50):
        if len(calls) >= 2:
            break
        net_module.time.sleep(0.02) if hasattr(net_module.time, "sleep") else None
        import time as real_time

        real_time.sleep(0.02)
    assert len(calls) >= 2  # 背景刷新发生


def test_net_peek_returns_value_without_ttl_check(net) -> None:
    net.cached("k", {"ttl": 60000, "stale": False}, lambda: "value")
    assert net.peek("k") == "value"


def test_net_clear_cache_single_and_all(net) -> None:
    net.cached("a", {"ttl": 60000, "stale": False}, lambda: 1)
    net.cached("b", {"ttl": 60000, "stale": False}, lambda: 2)
    net.clearCache("a")
    assert net.peek("a") is None and net.peek("b") == 2
    net.clearCache()
    assert net.peek("b") is None


def test_net_cached_persist_across_instances(tmp_path) -> None:
    first = Net(cache_persist_dir=tmp_path / "cache")
    first.cached("k", {"ttl": 60000, "stale": False, "persist": True}, lambda: {"v": 9})
    second = Net(cache_persist_dir=tmp_path / "cache")
    assert second.peek("k") == {"v": 9}


def test_net_cached_validates_options(net) -> None:
    with pytest.raises(TypeError):  # 缺 ttl
        net.cached("k", {}, lambda: 1)
    with pytest.raises(TypeError):  # ttl 非整数
        net.cached("k", {"ttl": "100"}, lambda: 1)
    with pytest.raises(TypeError):  # loader 非可调用
        net.cached("k", {"ttl": 100}, "nope")


def test_session_cache_rejects_persist(tmp_path) -> None:
    with Net().session() as session:
        with pytest.raises(ValueError):
            session.cached("k", {"ttl": 100, "persist": True}, lambda: 1)


def test_local_store_json_values_roundtrip(tmp_path) -> None:
    store = LocalStore(tmp_path)
    store.set("preferences", {"category": "movie", "page": 1})
    assert store.get("preferences") == {"category": "movie", "page": 1}
    assert store.get("missing", {"default": True}) == {"default": True}
    store.set("names", ["a", "b"])
    assert store.get("names") == ["a", "b"]
    store.delete("names")
    assert store.get("names") is None


# ── 串流 ─────────────────────────────────────────────────────────────────────


def test_net_open_stream_reads_chunks_and_eof(upstream, net) -> None:
    with net.openStream(upstream["base"] + "/big", {"timeout": 5000}) as reader:
        assert isinstance(reader, StreamReader)
        first = reader.read(65536)
        assert first == b"x" * 65536
        reader.read(65536)
        reader.read(65536)
        reader.read(65536)
        reader.read(65536)
        assert reader.read(65536) is None or reader.read(65536) == b""
    with pytest.raises(ValueError):
        reader.read(0)


def test_net_stream_generator_body_chunks(upstream, net) -> None:
    def gen():
        yield b"ab"
        yield bytearray(b"cd")
        yield memoryview(b"ef")

    result = net.stream(gen())
    assert result["code"] == 200
    body = result["stream"]
    assert body.pull(2) == b"ab"
    assert body.pull(3) == b"cd"
    assert body.pull(10) == b"ef"
    assert body.pull(1) is None


def test_net_stream_generator_rejects_options(net) -> None:
    with pytest.raises(TypeError):
        net.stream((b"x" for _ in [1]), {"timeout": 1000})


# ── proxy 结果整形 ────────────────────────────────────────────────────────────


def test_coerce_proxy_response_accepts_text_bytes_and_headers() -> None:
    status, mime, body, headers = coerce_spider_proxy_response(
        [200, "text/plain", "hi", {"X-A": "1"}]
    )
    assert (status, mime, body, headers) == (200, "text/plain", "hi", {"X-A": "1"})
    status, mime, body, headers = coerce_spider_proxy_response(
        [200, "application/octet-stream", bytes([0, 128, 255])]
    )
    assert body == bytes([0, 128, 255])
    assert headers is None


def test_coerce_proxy_response_merges_header_lists_and_drops_managed() -> None:
    _, _, _, headers = coerce_spider_proxy_response(
        [
            200,
            "text/plain",
            "x",
            {
                "X-Multi": ["a", "b"],
                "Content-Length": "9",
                "Transfer-Encoding": "chunked",
            },
        ]
    )
    assert headers == {"X-Multi": "a, b"}


def test_coerce_proxy_response_validates_shape() -> None:
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([200, "text/plain"])
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([99, "text/plain", "x"])
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([200, "", "x"])
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([200, "text/plain", 42])
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([200, "text/plain", "x", "headers-not-dict"])
    with pytest.raises(ValueError):
        coerce_spider_proxy_response([200, "text/plain", "x", {"X": 42}])


def test_coerce_proxy_response_accepts_stream_reader(net, upstream) -> None:
    reader = net.openStream(upstream["base"] + "/text", {"timeout": 5000})
    try:
        status, mime, body, headers = coerce_spider_proxy_response(
            [200, "text/plain", reader]
        )
        assert status == 200 and body is reader and headers is None
    finally:
        reader.close()


# ── dialog 桥 ────────────────────────────────────────────────────────────────


class _FakePresenter:
    def __init__(self, result):
        self.result = result
        self.seen: list[dict] = []

    def __call__(self, options, tracker):
        self.seen.append(options)
        return dict(self.result) if self.result is not None else None


def test_dialog_returns_button_values_and_runs_callback() -> None:
    presenter = _FakePresenter({"button": "ok", "values": ["u", "p"]})
    dialog = SpiderDialog(presenter)
    received: list[dict] = []

    def callback(event):
        received.append(event)
        return {"button": "ok", "values": ["u2"]}

    result = dialog({"title": "登录", "values": ["u", "p"]}, callback)
    assert result == {"button": "ok", "values": ["u2"]}
    assert received == [{"button": "ok", "values": ["u", "p"]}]


def test_dialog_without_callback_returns_raw_result() -> None:
    dialog = SpiderDialog(_FakePresenter({"button": "ok", "values": ["x"]}))
    assert dialog({"title": "t"}) == {"button": "ok", "values": ["x"]}


def test_dialog_cancel_returns_none_and_notifies_callback() -> None:
    presenter = _FakePresenter(None)
    dialog = SpiderDialog(presenter)
    received: list[dict] = []

    assert dialog({"title": "t"}, received.append) is None
    assert received == [{"button": "cancel", "values": []}]


def test_dialog_close_is_idempotent_then_rejects() -> None:
    dialog = SpiderDialog(_FakePresenter({"button": "ok", "values": []}))
    dialog.close()
    dialog.close()
    with pytest.raises(RuntimeError):
        dialog({"title": "t"})


def test_dialog_validates_arguments() -> None:
    dialog = SpiderDialog(_FakePresenter(None))
    with pytest.raises(TypeError):
        dialog("options-not-dict")
    with pytest.raises(TypeError):
        dialog({"title": "t"}, callback="not-callable")


# ── WebSocket ────────────────────────────────────────────────────────────────


def test_net_ws_to_dead_port_raises(net) -> None:
    import websocket

    with pytest.raises((websocket.WebSocketException, OSError)):
        net.ws("ws://127.0.0.1:1/", {"timeout": 500})


def test_net_connect_emits_error_without_reconnect(net) -> None:
    events: list[dict] = []
    socket = net.connect(
        "ws://127.0.0.1:1/", {"timeout": 500}, lambda sock, event: events.append(event)
    )
    for _ in range(100):
        if events:
            break
        import time as real_time

        real_time.sleep(0.05)
    socket.close()
    assert events and events[0]["type"] == "error"
