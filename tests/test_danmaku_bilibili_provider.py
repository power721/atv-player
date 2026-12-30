import json
import threading
import time
import pytest
import httpx

from atv_player.danmaku.errors import DanmakuResolveError, DanmakuSearchError
from atv_player.danmaku.models import DanmakuSearchItem
from atv_player.danmaku.providers.bilibili import BilibiliDanmakuProvider


class JsonResponse:
    def __init__(self, payload, text="") -> None:
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


def _encode_varint(value: int) -> bytes:
    number = int(value)
    output = bytearray()
    while True:
        chunk = number & 0x7F
        number >>= 7
        if number:
            output.append(chunk | 0x80)
        else:
            output.append(chunk)
            return bytes(output)


def _encode_field_varint(field_number: int, value: int) -> bytes:
    return _encode_varint((field_number << 3) | 0) + _encode_varint(value)


def _encode_field_string(field_number: int, value: str) -> bytes:
    payload = value.encode("utf-8")
    return _encode_varint((field_number << 3) | 2) + _encode_varint(len(payload)) + payload


def _build_bilibili_seg_reply(*, progress_ms: int, mode: int, color: int, content: str) -> bytes:
    elem = b"".join(
        (
            _encode_field_varint(2, progress_ms),
            _encode_field_varint(3, mode),
            _encode_field_varint(5, color),
            _encode_field_string(7, content),
        )
    )
    return _encode_varint((1 << 3) | 2) + _encode_varint(len(elem)) + elem


def test_bilibili_search_orders_bangumi_and_ft_results_and_skips_normal_video_search() -> None:
    search_types: list[str] = []
    search_payloads = {
        "media_bangumi": {
            "code": 0,
            "data": {
                "result": [
                    {
                        "title": '<em class="keyword">凡人修仙传</em> 第1集',
                        "media_type": 1,
                        "season_id": 4001,
                        "ep_id": 5001,
                        "bvid": "BVbangumi1",
                        "url": "//www.bilibili.com/bangumi/play/ep5001",
                    }
                ]
            },
        },
        "media_ft": {
            "code": 0,
            "data": {
                "result": [
                    {
                        "title": "凡人修仙传 特别篇",
                        "season_id": 4002,
                        "ep_id": 5002,
                        "bvid": "BVft1",
                        "url": "//www.bilibili.com/bangumi/play/ep5002",
                    }
                ]
            },
        },
        "video": {
            "code": 0,
            "data": {
                "result": [
                    {
                        "title": '<em class="keyword">凡人修仙传</em> P1',
                        "bvid": "BVvideo1",
                        "aid": 9001,
                        "arcurl": "https://www.bilibili.com/video/BVvideo1",
                    }
                ]
            },
        },
    }

    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "search/type" in url:
            search_types.append(params["search_type"])
            return JsonResponse(search_payloads[params["search_type"]])
        if "nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("凡人修仙传 第1集")

    assert search_types == ["media_bangumi", "media_ft"]
    assert [item.search_type for item in items] == ["media_bangumi", "media_ft"]
    assert items[0].url == "https://www.bilibili.com/bangumi/play/ep5001"
    assert items[0].ep_id == 5001
    assert items[0].season_id == 4001
    assert items[0].bvid == "BVbangumi1"
    assert items[1].url == "https://www.bilibili.com/bangumi/play/ep5002"


def test_bilibili_search_skips_video_fallback_when_pgc_search_is_empty() -> None:
    search_types: list[str] = []

    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            search_types.append(params["search_type"])
            if params["search_type"] == "video":
                return JsonResponse(
                    {
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "title": "凡人修仙传 第1集",
                                    "bvid": "BVvideo1",
                                    "aid": 9001,
                                    "cid": 777001,
                                    "duration": "24:00",
                                    "arcurl": "https://www.bilibili.com/video/BVvideo1",
                                }
                            ]
                        },
                    }
                )
            return JsonResponse({"code": 0, "data": {"result": []}})
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("凡人修仙传 第1集")

    assert search_types == ["media_bangumi", "media_ft"]
    assert items == []


def test_bilibili_search_maps_duration_from_search_payload() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url and params["search_type"] == "media_bangumi":
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "result": [
                            {
                                "title": "疯狂动物城2",
                                "season_id": 4001,
                                "ep_id": 5001,
                                "bvid": "BVbangumi1",
                                "duration": "01:38:55",
                                "url": "//www.bilibili.com/bangumi/play/ep5001",
                            }
                        ]
                    },
                }
            )
        if "search/type" in url:
            return JsonResponse({"code": 0, "data": {"result": []}})
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("疯狂动物城2")

    assert [(item.name, item.duration_seconds) for item in items] == [("疯狂动物城2", 5935)]


def test_bilibili_search_retries_once_after_ticket_refresh() -> None:
    calls: list[str] = []
    search_attempts = {"count": 0}

    def fake_get(url: str, **kwargs):
        calls.append(url)
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "GenWebTicket" in url:
            return JsonResponse({"code": 0, "data": {"ticket": "ok"}})
        if "search/type" in url:
            search_attempts["count"] += 1
            if search_attempts["count"] == 1:
                return JsonResponse({"code": -352, "message": "risk control"})
            return JsonResponse({"code": 0, "data": {"result": []}})
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("凡人修仙传 第1集")

    assert items == []
    assert search_attempts["count"] == 3
    assert any("GenWebTicket" in url for url in calls)


def test_bilibili_search_expands_season_result_into_episode_candidates() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            if params["search_type"] == "media_bangumi":
                return JsonResponse(
                    {
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "title": "牧神记",
                                    "season_id": 45969,
                                    "url": "//www.bilibili.com/bangumi/play/ss45969",
                                }
                            ]
                        },
                    }
                )
            return JsonResponse({"code": 0, "data": {"result": []}})
        if "pgc/view/web/season" in url and params.get("season_id") == 45969:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "title": "牧神记",
                        "episodes": [],
                        "section": [
                            {
                                "title": "正片",
                                "episodes": [
                                    {
                                        "ep_id": 9001,
                                        "cid": 7001,
                                        "bvid": "BVep9001",
                                        "share_copy": "牧神记 第1集",
                                        "duration": 1440,
                                    },
                                    {
                                        "ep_id": 9002,
                                        "cid": 7002,
                                        "bvid": "BVep9002",
                                        "share_copy": "牧神记 第2集",
                                        "duration": 1500,
                                    },
                                ],
                            }
                        ],
                    },
                }
            )
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("牧神记")

    assert [(item.name, item.url, item.ep_id, item.cid, item.duration_seconds) for item in items] == [
        ("牧神记 第1集", "https://www.bilibili.com/bangumi/play/ep9001", 9001, 7001, 1440),
        ("牧神记 第2集", "https://www.bilibili.com/bangumi/play/ep9002", 9002, 7002, 1500),
    ]


def test_bilibili_search_expands_main_section_episode_candidates() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            if params["search_type"] == "media_bangumi":
                return JsonResponse(
                    {
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "title": "灵笼",
                                    "season_id": 98765,
                                    "url": "//www.bilibili.com/bangumi/play/ss98765",
                                }
                            ]
                        },
                    }
                )
            return JsonResponse({"code": 0, "data": {"result": []}})
        if "pgc/view/web/season" in url and params.get("season_id") == 98765:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "title": "灵笼",
                        "main_section": {
                            "episodes": [
                                {
                                    "ep_id": 88001,
                                    "cid": 77001,
                                    "share_copy": "灵笼 第1集",
                                    "duration": 1440,
                                }
                            ]
                        },
                    },
                }
            )
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("灵笼")

    assert [(item.name, item.url, item.ep_id, item.cid, item.duration_seconds) for item in items] == [
        ("灵笼 第1集", "https://www.bilibili.com/bangumi/play/ep88001", 88001, 77001, 1440),
    ]


def test_bilibili_search_raises_after_second_risk_control_failure() -> None:
    def fake_get(url: str, **kwargs):
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "GenWebTicket" in url:
            return JsonResponse({"code": 0, "data": {"ticket": "ok"}})
        if "search/type" in url:
            return JsonResponse({"code": -352, "message": "risk control"})
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    with pytest.raises(DanmakuSearchError, match="Bilibili search failed"):
        provider.search("凡人修仙传 第1集")


def test_bilibili_search_primes_spi_before_nav_and_uses_browser_headers() -> None:
    seen: list[tuple[str, dict]] = []

    def fake_get(url: str, **kwargs):
        seen.append((url, kwargs))
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            return JsonResponse({"code": 0, "data": {"result": []}})
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    provider.search("凡人修仙传 第1集")

    assert [url for url, _ in seen[:3]] == [
        "https://api.bilibili.com/x/frontend/finger/spi",
        "https://api.bilibili.com/x/web-interface/nav",
        "https://api.bilibili.com/x/web-interface/wbi/search/type",
    ]
    for _, kwargs in seen[:3]:
        headers = kwargs["headers"]
        assert headers["user-agent"].startswith("Mozilla/5.0")
        assert headers["referer"] == "https://www.bilibili.com/"


def test_bilibili_search_raises_clear_error_when_nav_returns_html_412() -> None:
    class Html412Response:
        status_code = 412
        text = "<html><body>412 Precondition Failed</body></html>"

        def json(self):
            raise json.JSONDecodeError("Expecting value", self.text, 0)

    def fake_get(url: str, **kwargs):
        if "x/frontend/finger/spi" in url:
            return JsonResponse({"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}})
        if "x/web-interface/nav" in url:
            return Html412Response()
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    with pytest.raises(DanmakuSearchError, match="Bilibili nav request failed with HTTP 412"):
        provider.search("凡人修仙传 第1集")


def test_bilibili_resolve_uses_browser_headers_for_season_request() -> None:
    seen: list[tuple[str, dict]] = []

    def fake_get(url: str, **kwargs):
        seen.append((url, kwargs))
        params = kwargs.get("params") or {}
        if "pgc/view/web/season" in url and params.get("season_id") == 45969:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "episodes": [
                            {
                                "ep_id": 9001,
                                "cid": 7001,
                                "share_copy": "牧神记 第1集",
                            }
                        ]
                    },
                }
            )
        if "comment.bilibili.com/7001.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">ok</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/bangumi/play/ss45969"] = DanmakuSearchItem(
        provider="bilibili",
        name="牧神记",
        url="https://www.bilibili.com/bangumi/play/ss45969",
        season_id=45969,
        search_type="media_bangumi",
    )

    provider.resolve("https://www.bilibili.com/bangumi/play/ss45969")

    season_headers = next(kwargs["headers"] for url, kwargs in seen if "pgc/view/web/season" in url)
    assert season_headers["user-agent"].startswith("Mozilla/5.0")
    assert season_headers["referer"] == "https://www.bilibili.com/"
    assert season_headers["origin"] == "https://www.bilibili.com"
    assert season_headers["accept-language"].startswith("en-US,en;q=0.9")
    assert season_headers["accept"] == "*/*"
    assert "cookie" not in season_headers


def test_bilibili_resolve_accepts_direct_comment_xml_url() -> None:
    seen: list[tuple[str, dict]] = []

    def fake_get(url: str, **kwargs):
        seen.append((url, kwargs))
        if url == "https://comment.bilibili.com/38086313137.xml":
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">直连弹幕</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    records = provider.resolve("https://comment.bilibili.com/38086313137.xml")

    assert len(records) == 1
    assert records[0].content == "直连弹幕"
    assert seen == [
        (
            "https://comment.bilibili.com/38086313137.xml",
            {
                "headers": {
                    "user-agent": "Mozilla/5.0",
                    "referer": "https://www.bilibili.com/",
                },
                "timeout": 10.0,
                "follow_redirects": True,
            },
        )
    ]


def test_bilibili_resolve_prefers_cached_candidate_cid_and_parses_xml() -> None:
    def fake_get(url: str, **kwargs):
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "result": [
                            {
                                "title": "凡人修仙传 第1集",
                                "url": "//www.bilibili.com/bangumi/play/ep5001",
                                "cid": 777001,
                                "ep_id": 5001,
                                "season_id": 4001,
                            }
                        ]
                    },
                }
            )
        if "comment.bilibili.com/777001.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.5,1,25,16777215,0,0,0,0">第一条</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    items = provider.search("凡人修仙传 第1集")

    records = provider.resolve(items[0].url)

    assert len(records) == 1
    assert records[0].time_offset == 1.5
    assert records[0].pos == 1
    assert records[0].color == "16777215"
    assert records[0].content == "第一条"


def test_bilibili_resolve_uses_seg_api_and_preserves_colors() -> None:
    seen: list[str] = []

    def fake_get(url: str, **kwargs):
        seen.append(url)
        if "x/v2/dm/web/seg.so" in url:
            return httpx.Response(
                200,
                content=b"".join(
                    (
                        _build_bilibili_seg_reply(progress_ms=1000, mode=1, color=16777215, content="白色"),
                        _build_bilibili_seg_reply(progress_ms=2500, mode=4, color=16711680, content="红色"),
                    )
                ),
            )
        if "comment.bilibili.com" in url:
            raise AssertionError("seg.so 已命中时不应回退 comment XML")
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/video/BVseg1"] = DanmakuSearchItem(
        provider="bilibili",
        name="测试视频",
        url="https://www.bilibili.com/video/BVseg1",
        cid=4321001,
        duration_seconds=180,
        search_type="video",
    )

    records = provider.resolve("https://www.bilibili.com/video/BVseg1")

    assert [(record.time_offset, record.pos, record.color, record.content) for record in records] == [
        (1.0, 1, "16777215", "白色"),
        (2.5, 4, "16711680", "红色"),
    ]
    assert any("x/v2/dm/web/seg.so" in url for url in seen)


def test_bilibili_resolve_uses_season_api_then_pagelist_then_html_fallback() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "pgc/view/web/season" in url and params.get("ep_id") == 5002:
            return JsonResponse({"code": 0, "result": {"episodes": [{"ep_id": 5002, "cid": 888002, "bvid": "BVep5002"}]}})
        if "x/player/pagelist" in url and params.get("bvid") == "BVvideo2":
            return JsonResponse({"code": 0, "data": [{"cid": 999003, "part": "第1集"}]})
        if "video/BVhtml1" in url:
            return JsonResponse({"code": 0}, text='<script>window.__INITIAL_STATE__={"videoData":{"cid":666004}}</script>')
        if "comment.bilibili.com/888002.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="2.0,1,25,255,0,0,0,0">season</d></i>',
            )
        if "comment.bilibili.com/999003.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="3.0,1,25,65280,0,0,0,0">pagelist</d></i>',
            )
        if "comment.bilibili.com/666004.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="4.0,1,25,16711680,0,0,0,0">html</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/bangumi/play/ep5002"] = DanmakuSearchItem(
        provider="bilibili",
        name="凡人修仙传 第2集",
        url="https://www.bilibili.com/bangumi/play/ep5002",
        ep_id=5002,
        season_id=4002,
    )
    provider._metadata_by_url["https://www.bilibili.com/video/BVvideo2"] = DanmakuSearchItem(
        provider="bilibili",
        name="凡人修仙传 第1集",
        url="https://www.bilibili.com/video/BVvideo2",
        bvid="BVvideo2",
        search_type="video",
    )
    provider._metadata_by_url["https://www.bilibili.com/video/BVhtml1"] = DanmakuSearchItem(
        provider="bilibili",
        name="凡人修仙传 PV",
        url="https://www.bilibili.com/video/BVhtml1",
        bvid="BVhtml1",
        search_type="video",
    )

    assert provider.resolve("https://www.bilibili.com/bangumi/play/ep5002")[0].content == "season"
    assert provider.resolve("https://www.bilibili.com/video/BVvideo2")[0].content == "pagelist"
    assert provider.resolve("https://www.bilibili.com/video/BVhtml1")[0].content == "html"


def test_bilibili_resolve_falls_back_to_html_when_pagelist_returns_non_json() -> None:
    class HtmlResponse:
        status_code = 200
        text = "<html><body>risk control</body></html>"

        def json(self):
            raise json.JSONDecodeError("Expecting value", self.text, 0)

    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/player/pagelist" in url and params.get("bvid") == "BVhtmlfallback":
            return HtmlResponse()
        if "video/BVhtmlfallback" in url:
            return JsonResponse(
                {"code": 0},
                text='<script>window.__INITIAL_STATE__={"videoData":{"cid":666777888}}</script>',
            )
        if "comment.bilibili.com/666777888.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="6.0,1,25,16777215,0,0,0,0">html-fallback</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/video/BVhtmlfallback"] = DanmakuSearchItem(
        provider="bilibili",
        name="哈哈哈哈哈第六季 第1期",
        url="https://www.bilibili.com/video/BVhtmlfallback",
        bvid="BVhtmlfallback",
        search_type="video",
    )

    records = provider.resolve("https://www.bilibili.com/video/BVhtmlfallback")

    assert [record.content for record in records] == ["html-fallback"]


def test_bilibili_resolve_uses_section_episodes_for_season_only_candidate() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "pgc/view/web/season" in url and params.get("season_id") == 45969:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "title": "牧神记",
                        "episodes": [],
                        "section": [
                            {
                                "title": "正片",
                                "episodes": [
                                    {
                                        "ep_id": 9001,
                                        "cid": 7001,
                                        "bvid": "BVep9001",
                                        "share_copy": "牧神记 第1集",
                                    }
                                ],
                            }
                        ],
                    },
                }
            )
        if "comment.bilibili.com/7001.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="5.0,1,25,16777215,0,0,0,0">season-section</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/bangumi/play/ss45969"] = DanmakuSearchItem(
        provider="bilibili",
        name="牧神记",
        url="https://www.bilibili.com/bangumi/play/ss45969",
        season_id=45969,
        search_type="media_bangumi",
    )

    records = provider.resolve("https://www.bilibili.com/bangumi/play/ss45969")

    assert [record.content for record in records] == ["season-section"]


def test_bilibili_resolve_prefers_matching_pagelist_part_before_first_entry() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/player/pagelist" in url and params.get("bvid") == "BVmatch1":
            return JsonResponse(
                {
                    "code": 0,
                    "data": [
                        {"cid": 123001, "part": "预告"},
                        {"cid": 123002, "part": "第1集"},
                    ],
                }
            )
        if "comment.bilibili.com/123002.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">matched</d></i>',
            )
        if "comment.bilibili.com/123001.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">wrong</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/video/BVmatch1"] = DanmakuSearchItem(
        provider="bilibili",
        name="凡人修仙传 第1集",
        url="https://www.bilibili.com/video/BVmatch1",
        bvid="BVmatch1",
        search_type="video",
    )

    records = provider.resolve("https://www.bilibili.com/video/BVmatch1")

    assert [record.content for record in records] == ["matched"]


def test_bilibili_resolve_extracts_cid_from_bangumi_initial_state_ep_info() -> None:
    def fake_get(url: str, **kwargs):
        if "bangumi/play/ep2401902" in url:
            return JsonResponse(
                {"code": 0},
                text=(
                    '<script>window.__INITIAL_STATE__='
                    '{"epInfo":{"id":2401902,"cid":987654321,"bvid":"BV1ep2401902"}}'
                    "</script>"
                ),
            )
        if "comment.bilibili.com/987654321.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">ep-info</d></i>',
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)

    records = provider.resolve("https://www.bilibili.com/bangumi/play/ep2401902")

    assert [record.content for record in records] == ["ep-info"]


def test_bilibili_resolve_extracts_ep_id_from_bare_bangumi_url_when_cached_metadata_is_missing() -> None:
    seen: list[tuple[str, dict]] = []

    def fake_get(url: str, **kwargs):
        seen.append((url, kwargs))
        params = kwargs.get("params") or {}
        if "pgc/view/web/season" in url and params.get("ep_id") == 2401902:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "episodes": [
                            {
                                "ep_id": 2401902,
                                "cid": 987654321,
                                "share_copy": "玄界之门 第4集",
                            }
                        ]
                    },
                }
            )
        if "comment.bilibili.com/987654321.xml" in url:
            return JsonResponse(
                {"code": 0},
                text='<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,16777215,0,0,0,0">season-api</d></i>',
            )
        raise AssertionError(f"unexpected url: {url}")

    provider = BilibiliDanmakuProvider(get=fake_get)

    records = provider.resolve("https://www.bilibili.com/bangumi/play/ep2401902")

    assert [record.content for record in records] == ["season-api"]
    season_request = next(kwargs for url, kwargs in seen if "pgc/view/web/season" in url)
    assert season_request["params"]["ep_id"] == 2401902


def test_bilibili_resolve_raises_clear_error_when_no_cid_can_be_found() -> None:
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/player/pagelist" in url and params.get("bvid") == "BVnone":
            return JsonResponse({"code": 0, "data": []})
        if "video/BVnone" in url:
            return JsonResponse({"code": 0}, text="<html><body>missing cid</body></html>")
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/video/BVnone"] = DanmakuSearchItem(
        provider="bilibili",
        name="空页面",
        url="https://www.bilibili.com/video/BVnone",
        bvid="BVnone",
        search_type="video",
    )

    with pytest.raises(DanmakuResolveError, match="missing cid"):
        provider.resolve("https://www.bilibili.com/video/BVnone")


def test_bilibili_resolve_downloads_segments_with_max_concurrency_of_four() -> None:
    state = {"active": 0, "max_active": 0}
    lock = threading.Lock()

    def fake_get(url: str, **kwargs):
        if "x/v2/dm/web/seg.so" in url:
            segment_index = int((kwargs.get("params") or {})["segment_index"])
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.05)
            with lock:
                state["active"] -= 1
            return httpx.Response(
                200,
                content=_build_bilibili_seg_reply(
                    progress_ms=segment_index * 1000,
                    mode=1,
                    color=16777215,
                    content=f"第{segment_index}段",
                ),
            )
        return JsonResponse({"code": 0, "data": {}})

    provider = BilibiliDanmakuProvider(get=fake_get)
    provider._metadata_by_url["https://www.bilibili.com/video/BVseg6"] = DanmakuSearchItem(
        provider="bilibili",
        name="测试视频",
        url="https://www.bilibili.com/video/BVseg6",
        cid=4321006,
        duration_seconds=1801,
        search_type="video",
    )

    records = provider.resolve("https://www.bilibili.com/video/BVseg6")

    assert len(records) == 6
    assert state["max_active"] == 4


def test_expand_page_url_expands_season_from_douban_ss_url() -> None:
    # 豆瓣发现给的是 ss{seasonId} 播放页 URL；expand_page_url 应展开整季分集。
    provider = BilibiliDanmakuProvider(get=lambda *a, **k: None)

    def fake_season_payload(ep_id, season_id):
        assert ep_id is None
        assert season_id == 26801
        return {
            "result": {
                "main_section": {
                    "episodes": [
                        {"ep_id": 1001, "cid": 5001, "title": "1", "long_title": "第一集"},
                        {"ep_id": 1002, "cid": 5002, "title": "2", "long_title": "第二集"},
                    ]
                }
            }
        }

    provider._season_payload = fake_season_payload

    items = provider.expand_page_url("https://www.bilibili.com/bangumi/play/ss26801", "鬼灭之刃")

    ep_ids = [item.ep_id for item in items]
    assert 1001 in ep_ids and 1002 in ep_ids
    # 展开的 item 应写入 _metadata_by_url，供 resolve 复用
    assert all(provider._metadata_by_url.get(item.url) is item for item in items if item.ep_id)


def test_bilibili_season_expansion_sorts_episodes_by_number() -> None:
    # 详情接口返回顺序与集号不一致时按集号升序(ep_id 还常与集号反向),
    # 对齐 danmu_api #565
    def fake_get(url: str, **kwargs):
        params = kwargs.get("params") or {}
        if "x/frontend/finger/spi" in url:
            return JsonResponse(
                {"code": 0, "data": {"b_3": "buvid3-demo", "b_4": "buvid4-demo"}}
            )
        if "x/web-interface/nav" in url:
            return JsonResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/abc123.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/def456.png",
                        }
                    },
                }
            )
        if "search/type" in url:
            if params["search_type"] == "media_bangumi":
                return JsonResponse(
                    {
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "title": "乱序番",
                                    "season_id": 111,
                                    "url": "//www.bilibili.com/bangumi/play/ss111",
                                }
                            ]
                        },
                    }
                )
            return JsonResponse({"code": 0, "data": {"result": []}})
        if "pgc/view/web/season" in url and params.get("season_id") == 111:
            return JsonResponse(
                {
                    "code": 0,
                    "result": {
                        "title": "乱序番",
                        "main_section": {
                            "episodes": [
                                {
                                    "ep_id": 92003,
                                    "cid": 3003,
                                    "share_copy": "乱序番 第3集",
                                    "duration": 1400,
                                },
                                {
                                    "ep_id": 92001,
                                    "cid": 3001,
                                    "share_copy": "乱序番 第1集",
                                    "duration": 1300,
                                },
                                {
                                    "ep_id": 92002,
                                    "cid": 3002,
                                    "share_copy": "乱序番 第2集",
                                    "duration": 1350,
                                },
                            ]
                        },
                    },
                }
            )
        return JsonResponse({"code": 0, "data": {}}, text="")

    provider = BilibiliDanmakuProvider(get=fake_get)

    items = provider.search("乱序番")

    assert [item.name for item in items] == [
        "乱序番 第1集",
        "乱序番 第2集",
        "乱序番 第3集",
    ]
    assert [item.ep_id for item in items] == [92001, 92002, 92003]


def test_bilibili_season_expansion_excludes_preview_episodes_but_keeps_plot_titles() -> None:
    # 对齐 danmu_api #589:预告与正片共用集号,排除判据为 badge 标注"预告"或
    # 整串"预告/第N集预告"形态;正片标题含"预告"二字(来自杀手的预告)保留。
    item = DanmakuSearchItem(
        provider="bilibili",
        name="杀手番",
        url="https://www.bilibili.com/bangumi/play/ss222",
        season_id=222,
    )
    payload = {
        "result": {
            "main_section": {
                "episodes": [
                    {
                        "ep_id": 93001,
                        "cid": 3101,
                        "share_copy": "杀手番 第1集",
                        "duration": 1300,
                    },
                    {
                        # badge 标注的预告
                        "ep_id": 93002,
                        "cid": 3102,
                        "badge": "预告",
                        "share_copy": "杀手番 第2集",
                        "duration": 60,
                    },
                    {
                        # 形态命中的预告(share_copy 缺失时看 long_title)
                        "ep_id": 93003,
                        "cid": 3103,
                        "long_title": "第3集预告",
                        "duration": 90,
                    },
                    {
                        # 正片标题含"预告"二字,不因粗筛误杀
                        "ep_id": 93004,
                        "cid": 3104,
                        "share_copy": "杀手番 第4集 来自杀手的预告",
                        "duration": 1400,
                    },
                    {
                        # 整串仅"预告"二字
                        "ep_id": 93005,
                        "cid": 3105,
                        "long_title": "预告",
                        "duration": 45,
                    },
                ]
            }
        }
    }

    provider = BilibiliDanmakuProvider()
    items = provider._season_search_items_from_payload(item, payload, "杀手番")

    assert [item.ep_id for item in items] == [93001, 93004]
    assert [item.name for item in items] == [
        "杀手番 第1集",
        "杀手番 第4集 来自杀手的预告",
    ]


def test_bilibili_season_expansion_keeps_api_order_when_number_missing() -> None:
    # 任一分集提取不到集号时保持接口返回顺序,不做部分排序
    def no_request(*args, **kwargs):
        raise AssertionError("no request expected")

    provider = BilibiliDanmakuProvider(get=no_request)
    payload = {
        "result": {
            "main_section": {
                "episodes": [
                    {
                        "ep_id": 93002,
                        "cid": 3102,
                        "share_copy": "无号番 后篇",
                        "duration": 1400,
                    },
                    {
                        "ep_id": 93001,
                        "cid": 3101,
                        "share_copy": "无号番 第1集",
                        "duration": 1300,
                    },
                ]
            }
        }
    }
    item = DanmakuSearchItem(
        provider="bilibili",
        name="无号番",
        url="https://www.bilibili.com/bangumi/play/ss222",
        season_id=222,
    )

    items = provider._season_search_items_from_payload(item, payload, "无号番")

    assert [entry.name for entry in items] == ["无号番 后篇", "无号番 第1集"]
