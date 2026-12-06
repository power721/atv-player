import json

import httpx
import pytest

from atv_player.danmaku.errors import DanmakuResolveError, DanmakuSearchError
from atv_player.danmaku.providers.xigua import XiguaDanmakuProvider
from atv_player.danmaku.utils import match_provider


def _search_html(*cards: dict) -> str:
    card_html = "".join(
        f'<div class="s-long-video"><a href="/video/{card["item_id"]}">'
        f'<h3 class="s-long-video-info-title">'
        f'<span title="{card["title"]}"></span></h3>'
        f'<p>{card["type"]}/中国大陆/{card["year"]}</p>'
        "</div>"
        for card in cards
    )
    # 区块结构须与上游正则同构:卡片后紧跟三连 </div> 收口
    return (
        '<section class="search-section">'
        '<h2 class="search-section-title">搜索相关视频</h2>'
        f'<div class="s-long-video-card">{card_html}</div></div></div>'
        "</section>"
    )


def _detail_html(duration: float, episodes: list[dict] | None = None) -> str:
    episodes_json = ""
    if episodes is not None:
        episodes_json = '"episodes_list":' + json.dumps(episodes) + ","
    return (
        f'<script>var data = {{{episodes_json}"duration":{duration}}};</script>'
    )


def _danmaku_json(*rows: dict) -> dict:
    return {
        "data": list(rows),
        "count": str(len(rows)),
        "base_resp": {"status_code": 0},
    }


def test_xigua_search_expands_series_episodes() -> None:
    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "100",
                        "title": "大宋提刑官",
                        "type": "电视剧",
                        "year": "2003",
                    }
                ),
            )
        if url == "https://m.ixigua.com/video/100":
            return httpx.Response(
                200,
                text=_detail_html(
                    1420.5,
                    [
                        {"gid": "101", "seq_num": 1, "title": ""},
                        {"gid": "102", "seq_num": 2, "title": "第二案"},
                    ],
                ),
            )
        raise AssertionError(url)

    items = XiguaDanmakuProvider(get=fake_get).search("大宋提刑官")

    assert [(item.name, item.url, item.duration_seconds) for item in items] == [
        ("大宋提刑官 第1集", "https://m.ixigua.com/video/101", 1420),
        ("大宋提刑官 第2集 第二案", "https://m.ixigua.com/video/102", 1420),
    ]


def test_xigua_search_keeps_single_video_without_episodes() -> None:
    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "200",
                        "title": "流浪地球",
                        "type": "电影",
                        "year": "2019",
                    }
                ),
            )
        if url == "https://m.ixigua.com/video/200":
            return httpx.Response(200, text=_detail_html(12500.0))
        raise AssertionError(url)

    items = XiguaDanmakuProvider(get=fake_get).search("流浪地球")

    assert [(item.name, item.url, item.duration_seconds) for item in items] == [
        ("流浪地球", "https://m.ixigua.com/video/200", 12500)
    ]


def test_xigua_search_filters_sequel_mismatch_cards() -> None:
    expanded: list[str] = []

    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "201",
                        "title": "流浪地球2",
                        "type": "电影",
                        "year": "2024",
                    },
                    {
                        "item_id": "202",
                        "title": "流浪地球",
                        "type": "电影",
                        "year": "2019",
                    },
                ),
            )
        if url.startswith("https://m.ixigua.com/video/"):
            expanded.append(url.rsplit("/", 1)[-1])
            return httpx.Response(200, text=_detail_html(12500.0))
        raise AssertionError(url)

    items = XiguaDanmakuProvider(get=fake_get).search("流浪地球")

    assert expanded == ["202"]
    assert [item.url for item in items] == ["https://m.ixigua.com/video/202"]


def test_xigua_search_skips_cards_with_dead_detail_page() -> None:
    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "300",
                        "title": "庆余年",
                        "type": "电视剧",
                        "year": "2024",
                    }
                ),
            )
        if url == "https://m.ixigua.com/video/300":
            return httpx.Response(404, text="内容可能已删除")
        raise AssertionError(url)

    assert XiguaDanmakuProvider(get=fake_get).search("庆余年") == []


def test_xigua_search_retries_once_on_server_error() -> None:
    calls: list[str] = []

    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            calls.append(url)
            if len(calls) == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "400",
                        "title": "剑来",
                        "type": "动漫",
                        "year": "2026",
                    }
                ),
            )
        if url == "https://m.ixigua.com/video/400":
            return httpx.Response(200, text=_detail_html(1200.0))
        raise AssertionError(url)

    items = XiguaDanmakuProvider(get=fake_get).search("剑来")

    assert len(calls) == 2
    assert [item.name for item in items] == ["剑来"]


def test_xigua_search_raises_on_permanent_http_error() -> None:
    def fake_get(url: str, **kwargs):
        return httpx.Response(404, text="not found")

    with pytest.raises(DanmakuSearchError):
        XiguaDanmakuProvider(get=fake_get).search("剑来")


def test_xigua_resolve_fetches_segments_and_parses_records() -> None:
    api_calls: list[dict] = []

    def fake_get(url: str, **kwargs):
        if url == "https://m.ixigua.com/video/100":
            return httpx.Response(
                200,
                text=_detail_html(
                    620.5,
                    [
                        {"gid": "101", "seq_num": 1, "title": ""},
                        {"gid": "102", "seq_num": 2, "title": ""},
                    ],
                ),
            )
        if url == "https://api.ixigua.com/vapp/danmaku/list/v1/":
            params = kwargs["params"]
            api_calls.append(dict(params))
            if params["start_time"] == 0:
                return httpx.Response(
                    200,
                    json=_danmaku_json(
                        {"text": "开场", "offset_time": "0"},
                        {
                            "text": "前方高能",
                            "offset_time": "1500",
                            "text_color": "0xff6969",
                        },
                        {"text": "前方高能", "offset_time": "1500"},
                    ),
                )
            if params["start_time"] == 300000:
                return httpx.Response(500, json=_danmaku_json())
            return httpx.Response(
                200,
                json=_danmaku_json({"text": "结尾", "offset_time": "600500"}),
            )
        raise AssertionError(url)

    records = XiguaDanmakuProvider(get=fake_get).resolve("https://m.ixigua.com/video/100")

    assert api_calls == [
        {"item_id": "100", "start_time": 0, "end_time": 300000, "format": "json"},
        {"item_id": "100", "start_time": 300000, "end_time": 600000, "format": "json"},
        {"item_id": "100", "start_time": 600000, "end_time": 620500, "format": "json"},
    ]
    assert [(r.time_offset, r.pos, r.color, r.content) for r in records] == [
        (0.0, 1, "16777215", "开场"),
        (1.5, 1, str(int("0xff6969", 16)), "前方高能"),
        (600.5, 1, "16777215", "结尾"),
    ]


def test_xigua_resolve_reuses_duration_cached_during_search() -> None:
    detail_calls: list[str] = []

    def fake_get(url: str, **kwargs):
        if url.startswith("https://m.ixigua.com/s/"):
            return httpx.Response(
                200,
                text=_search_html(
                    {
                        "item_id": "500",
                        "title": "流浪地球",
                        "type": "电影",
                        "year": "2019",
                    }
                ),
            )
        if url == "https://m.ixigua.com/video/500":
            detail_calls.append(url)
            return httpx.Response(200, text=_detail_html(610.0))
        if url == "https://api.ixigua.com/vapp/danmaku/list/v1/":
            return httpx.Response(
            200, json=_danmaku_json({"text": "hi", "offset_time": "500"})
        )
        raise AssertionError(url)

    provider = XiguaDanmakuProvider(get=fake_get)
    provider.search("流浪地球")

    records = provider.resolve("https://m.ixigua.com/video/500")

    # search 已缓存时长,resolve 不再重复拉详情页
    assert detail_calls == ["https://m.ixigua.com/video/500"]
    assert [(r.time_offset, r.content) for r in records] == [(0.5, "hi")]


def test_xigua_resolve_returns_empty_when_duration_missing() -> None:
    def fake_get(url: str, **kwargs):
        if url == "https://m.ixigua.com/video/600":
            return httpx.Response(200, text="<script>var x = 1;</script>")
        raise AssertionError(url)

    records = XiguaDanmakuProvider(get=fake_get).resolve(
        "https://m.ixigua.com/video/600"
    )

    assert records == []


def test_xigua_resolve_rejects_invalid_url() -> None:
    def no_request(*args, **kwargs):
        raise AssertionError("no request expected")

    provider = XiguaDanmakuProvider(get=no_request)

    with pytest.raises(DanmakuResolveError):
        provider.resolve("https://m.ixigua.com/other/abc")


def test_xigua_supports_and_match_provider() -> None:
    def no_request(*args, **kwargs):
        raise AssertionError("no request expected")

    provider = XiguaDanmakuProvider(get=no_request)

    assert provider.supports("https://m.ixigua.com/video/123") is True
    assert provider.supports("https://www.ixigua.com/video/123") is True
    assert provider.supports("https://m.ixigua.com/other/1") is False
    assert provider.supports("https://v.qq.com/x/cover/1") is False
    assert match_provider("https://m.ixigua.com/video/123") == "xigua"
    assert match_provider("https://www.ixigua.com/video/123") == "xigua"
