import json

from atv_player.controllers.bilibili_controller import BilibiliController
from atv_player.models import (
    CategoryFilter,
    CategoryFilterOption,
    DoubanCategory,
    PlayChapter,
    PlayItem,
    PlaybackDetailAction,
    PlaybackDetailField,
    PlaybackDetailFieldAction,
    PlaybackDetailValuePart,
)


class TextResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeApiClient:
    def __init__(self) -> None:
        self.category_payload = {"class": []}
        self.items_payload = {"list": [], "total": 0}
        self.search_payload = {"list": [], "total": 0}
        self.detail_payload = {"list": []}
        self.playback_payload = {"url": ["Episode 1", "http://b/1.mp4"], "header": {"Referer": "https://www.bilibili.com/"}}
        self.detail_action_payload = {"actions": []}
        self.item_calls: list[tuple[str, int, dict[str, str] | None]] = []
        self.search_calls: list[tuple[str, int]] = []
        self.detail_calls: list[str] = []
        self.playback_source_calls: list[str] = []
        self.detail_action_calls: list[tuple[str, str]] = []

    def list_bilibili_categories(self) -> dict:
        return self.category_payload

    def list_bilibili_items(self, category_id: str, page: int, filters: dict[str, str] | None = None) -> dict:
        self.item_calls.append((category_id, page, None if filters is None else dict(filters)))
        return self.items_payload

    def search_bilibili_items(self, keyword: str, page: int) -> dict:
        self.search_calls.append((keyword, page))
        return self.search_payload

    def get_bilibili_detail(self, vod_id: str) -> dict:
        self.detail_calls.append(vod_id)
        return self.detail_payload

    def get_bilibili_playback_source(self, vod_id: str) -> dict:
        self.playback_source_calls.append(vod_id)
        return self.playback_payload

    def run_bilibili_detail_action(self, vod_id: str, action_id: str) -> dict:
        self.detail_action_calls.append((vod_id, action_id))
        return self.detail_action_payload


def test_load_categories_preserves_backend_provided_recommendation() -> None:
    api = FakeApiClient()
    api.category_payload = {
        "class": [
            {"type_id": "0", "type_name": "后端推荐"},
            {"type_id": "bangumi", "type_name": "番剧"},
            {"type_id": "movie", "type_name": "电影"},
        ]
    }
    controller = BilibiliController(api)

    categories = controller.load_categories()

    assert categories == [
        DoubanCategory(type_id="0", type_name="后端推荐"),
        DoubanCategory(type_id="bangumi", type_name="番剧"),
        DoubanCategory(type_id="movie", type_name="电影"),
    ]


def test_load_categories_preserves_numeric_zero_category_id() -> None:
    api = FakeApiClient()
    api.category_payload = {
        "class": [
            {"type_id": 0, "type_name": "后端推荐"},
            {"type_id": 2, "type_name": "番剧"},
        ]
    }
    controller = BilibiliController(api)

    categories = controller.load_categories()

    assert categories == [
        DoubanCategory(type_id="0", type_name="后端推荐"),
        DoubanCategory(type_id="2", type_name="番剧"),
    ]


def test_load_categories_maps_filter_groups() -> None:
    api = FakeApiClient()
    api.category_payload = {
        "class": [
            {"type_id": "0", "type_name": "推荐"},
            {"type_id": "bangumi", "type_name": "番剧"},
        ],
        "filters": {
            "bangumi": [
                {
                    "key": "season_status",
                    "name": "状态",
                    "value": [
                        {"n": "全部", "v": "0"},
                        {"n": "完结", "v": "1"},
                    ],
                }
            ]
        },
    }
    controller = BilibiliController(api)

    categories = controller.load_categories()

    assert categories[1].filters == [
        CategoryFilter(
            key="season_status",
            name="状态",
            options=[
                CategoryFilterOption(name="全部", value="0"),
                CategoryFilterOption(name="完结", value="1"),
            ],
        )
    ]


def test_search_items_maps_bilibili_search_payload() -> None:
    api = FakeApiClient()
    api.search_payload = {
        "list": [
            {
                "vod_id": "BV1xx411c7mD",
                "vod_name": "孤独摇滚",
                "vod_pic": "poster.jpg",
                "vod_year": "2022",
                "vod_remarks": "9.2",
            }
        ],
        "total": 8,
    }
    controller = BilibiliController(api)

    items, total = controller.search_items("孤独摇滚", page=1)

    assert api.search_calls == [("孤独摇滚", 1)]
    assert total == 1
    assert items[0].vod_id == "BV1xx411c7mD"
    assert items[0].vod_remarks == "2022 - 9.2"


def test_bilibili_controller_passes_optional_filters_argument() -> None:
    api = FakeApiClient()
    controller = BilibiliController(api)

    controller.load_items("bangumi", 1, filters={"season_status": "1"})

    assert api.item_calls[-1] == ("bangumi", 1, {"season_status": "1"})


def test_load_folder_items_uses_t_query_and_first_page() -> None:
    api = FakeApiClient()
    api.items_payload = {
        "list": [
            {
                "vod_id": "folder-1",
                "vod_name": "第一季",
                "vod_pic": "folder.jpg",
                "vod_tag": "folder",
                "vod_year": "2024",
            },
            {
                "vod_id": "BVchild1",
                "vod_name": "第1话",
                "vod_pic": "episode.jpg",
                "vod_tag": "file",
                "vod_year": "2024",
                "vod_remarks": "9.9",
            },
        ]
    }
    controller = BilibiliController(api)

    items, total = controller.load_folder_items("folder-1")

    assert api.item_calls == [("folder-1", 1, None)]
    assert api.detail_calls == []
    assert total == 1
    assert [(item.vod_id, item.vod_tag) for item in items] == [("folder-1", "folder"), ("BVchild1", "file")]
    assert [item.vod_remarks for item in items] == ["2024", "2024 - 9.9"]


def test_build_request_disables_remote_history_and_exposes_local_bilibili_history_hooks() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV1xx411c7mD",
                "vod_name": "孤独摇滚",
                "vod_pic": "poster.jpg",
                "vod_play_url": "第1话$BV1xx411c7mD#第2话$BV1yy522d8nE",
            }
        ]
    }
    load_calls: list[str] = []
    save_calls: list[tuple[str, dict[str, object]]] = []
    controller = BilibiliController(
        api,
        playback_history_loader=lambda vod_id: load_calls.append(vod_id) or None,
        playback_history_saver=lambda vod_id, payload: save_calls.append((vod_id, payload)),
    )

    request = controller.build_request("BV1xx411c7mD")
    first_item = request.playlist[0]

    assert request.use_local_history is False
    assert request.restore_history is False
    assert request.playback_loader is not None
    assert request.async_playback_loader is True
    assert request.playback_progress_reporter is None
    assert request.playback_stopper is None
    assert request.playback_history_loader is not None
    assert request.playback_history_saver is not None

    request.playback_history_loader()
    request.playback_history_saver({"position": 45000})
    request.playback_loader(first_item)

    assert load_calls == ["BV1xx411c7mD"]
    assert save_calls == [("BV1xx411c7mD", {"position": 45000})]
    assert first_item.url == "http://b/1.mp4"
    assert first_item.headers == {"Referer": "https://www.bilibili.com/"}
    assert api.playback_source_calls == ["BV1xx411c7mD"]


def test_load_playback_item_parses_java_map_style_header_string() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "data:application/dash+xml;base64,PE1QRD48L01QRD4=",
        "header": (
            "{Cookie=SESSDATA=627aa33b%2C1793512479%2Cd0aa8%2A51;"
            "bili_jct=d2487e6999b44715203ec3db8b4afd0a;sid=fq0q4ahm, "
            "Referer=https://www.bilibili.com, "
            "User-Agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36}"
        ),
    }
    controller = BilibiliController(api)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.url == "data:application/dash+xml;base64,PE1QRD48L01QRD4="
    assert item.headers == {
        "Cookie": "SESSDATA=627aa33b%2C1793512479%2Cd0aa8%2A51;bili_jct=d2487e6999b44715203ec3db8b4afd0a;sid=fq0q4ahm",
        "Referer": "https://www.bilibili.com",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
    }


def test_load_playback_item_loads_direct_bilibili_danmaku_xml_from_payload() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "header": {
            "Referer": "https://www.bilibili.com/video/BV1xx411c7mD",
            "User-Agent": "Mozilla/5.0 Test",
            "Cookie": "SESSDATA=test",
        },
        "danmaku": "https://comment.bilibili.com/38086313137.xml",
    }
    seen: list[tuple[str, dict[str, str], float, bool]] = []

    def fake_get(url: str, *, headers: dict[str, str], timeout: float, follow_redirects: bool) -> TextResponse:
        seen.append((url, headers, timeout, follow_redirects))
        return TextResponse('<?xml version="1.0" encoding="UTF-8"?><i><d p="1,1,25,16777215">测试弹幕</d></i>')

    controller = BilibiliController(api, http_get=fake_get)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD", media_title="孤独摇滚")

    controller.load_playback_item(item)

    assert item.url == "http://127.0.0.1:2323/dash/demo.mpd"
    assert item.danmaku_xml == '<?xml version="1.0" encoding="UTF-8"?><i><d p="1,1,25,16777215">测试弹幕</d></i>'
    assert item.selected_danmaku_provider == "bilibili"
    assert item.selected_danmaku_url == "https://comment.bilibili.com/38086313137.xml"
    assert item.bilibili_cid == "38086313137"
    assert item.selected_danmaku_title == "孤独摇滚"
    assert seen == [
        (
            "https://comment.bilibili.com/38086313137.xml",
            {
                "Referer": "https://www.bilibili.com/video/BV1xx411c7mD",
                "User-Agent": "Mozilla/5.0 Test",
                "Cookie": "SESSDATA=test",
            },
            10.0,
            True,
        )
    ]


def test_load_playback_item_loads_danmaku_xml_from_tvbox_danmaku_list_payload() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "danmaku": [
            {"name": "哔哩哔哩弹幕", "url": "https://comment.bilibili.com/38086313137.xml"},
        ],
    }
    danmaku_xml = '<?xml version="1.0"?><i><d p="1,1,25,16777215">列表弹幕</d></i>'

    def fake_get(url: str, **kwargs: object) -> TextResponse:
        return TextResponse(danmaku_xml)

    controller = BilibiliController(api, http_get=fake_get)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.danmaku_xml == danmaku_xml
    assert item.selected_danmaku_provider == "bilibili"
    assert item.selected_danmaku_url == "https://comment.bilibili.com/38086313137.xml"


def test_load_playback_item_skips_danmaku_list_without_valid_bilibili_url() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "danmaku": [
            {"name": "站外弹幕", "url": "https://danmaku.example.com/1.xml"},
            {"name": "空条目", "url": ""},
        ],
    }
    seen: list[str] = []

    def fake_get(url: str, **kwargs: object) -> TextResponse:
        seen.append(url)
        return TextResponse("<i></i>")

    controller = BilibiliController(api, http_get=fake_get)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.danmaku_xml == ""
    assert seen == []


def test_load_playback_item_attaches_preview_thumbs_declaration() -> None:
    # 后端 /play 响应带 preview_thumbs(B站 videoshot 雪碧图,times 形态)时挂到条目;
    # 声明缺失/不全回退 None(悬停只出文字提示)
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "preview_thumbs": {
            "urls": ["https://i0.hdslb.com/bfs/videoshot/38086313137.jpg"],
            "cols": 10,
            "rows": 10,
            "w": 160,
            "h": 90,
            "times": [0, 5, 11, 17],
            "num": 32,
        },
    }
    controller = BilibiliController(api, http_get=lambda *a, **k: TextResponse("<i></i>"))
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    thumbs = item.preview_thumbs
    assert thumbs is not None
    assert thumbs.interval == 0.0
    assert thumbs.times == [0.0, 5.0, 11.0, 17.0]
    assert thumbs.frame_at(0) == ("https://i0.hdslb.com/bfs/videoshot/38086313137.jpg", 0, 0, 160, 90)
    assert thumbs.frame_at(7) == ("https://i0.hdslb.com/bfs/videoshot/38086313137.jpg", 160, 0, 160, 90)

    # 缺 times 也没 interval → 无法定位帧,不挂
    api.playback_payload = {"url": "http://127.0.0.1:2323/dash/demo.mpd", "preview_thumbs": {
        "urls": ["https://i0.hdslb.com/bfs/videoshot/38086313137.jpg"],
        "cols": 10, "rows": 10, "w": 160, "h": 90,
    }}
    plain = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")
    controller.load_playback_item(plain)
    assert plain.preview_thumbs is None

    # 响应根本没带该字段 → None
    api.playback_payload = {"url": "http://127.0.0.1:2323/dash/demo.mpd"}
    absent = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")
    controller.load_playback_item(absent)
    assert absent.preview_thumbs is None


def test_load_playback_item_maps_bilibili_subtitles_from_playback_payload() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "header": {"Referer": "https://www.bilibili.com/video/BV1xx411c7mD"},
        "subs": [
            {"url": "", "name": "关闭", "lang": "", "format": "application/x-subrip"},
            {"url": "http://127.0.0.1:4567/subtitles?lang=zh", "name": "中文", "lang": "ai-zh", "format": "application/x-subrip"},
            {"url": "http://127.0.0.1:4567/subtitles?lang=en", "name": "English", "lang": "ai-en", "format": "application/x-subrip"},
        ],
    }
    controller = BilibiliController(api)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.url == "http://127.0.0.1:2323/dash/demo.mpd"
    assert [(sub.name, sub.lang, sub.url, sub.format) for sub in item.external_subtitles] == [
        ("中文 [B站]", "ai-zh", "http://127.0.0.1:4567/subtitles?lang=zh", "application/x-subrip"),
        ("English [B站]", "ai-en", "http://127.0.0.1:4567/subtitles?lang=en", "application/x-subrip"),
    ]


def test_load_playback_item_maps_bilibili_detail_actions() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": ["Episode 1", "http://b/1.mp4"],
        "header": {"Referer": "https://www.bilibili.com/"},
        "actions": [
            {"id": "favorite_collection", "label": "收藏歌单", "active": True},
            {"id": "like_track", "label": "点赞", "enabled": False},
            {"id": "", "label": "bad"},
        ],
    }
    controller = BilibiliController(api)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.detail_actions == [
        PlaybackDetailAction(id="favorite_collection", label="收藏歌单", active=True),
        PlaybackDetailAction(id="like_track", label="点赞", enabled=False),
    ]


def test_build_request_splits_bilibili_routes_by_play_source_without_cross_group_id_corruption() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV1ebREBmEha",
                "vod_name": "和AI玩猜历史人物游戏，又被它给耍了",
                "vod_pic": "poster.jpg",
                "vod_play_from": "BiliBili$$$相关视频$$$UP主视频",
                "vod_play_url": (
                    "视频$BV1ebREBmEha$$$"
                    "和AI玩历史猜人物游戏，差点吵起来$116225338313894-36684630727#"
                    "当朋友恋爱脑发作，就让他看这个视频$116458038368774-37773577100$$$"
                    "和AI玩猜历史人物游戏，又被它给耍了$BV1ebREBmEha#"
                    "读“野史”笑了就吃柠檬挑战（3）$BV1YgRKBGELF"
                ),
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV1ebREBmEha")

    assert request.playlist_index == 0
    assert len(request.playlists) == 3
    assert request.playlist is request.playlists[0]
    assert [item.play_source for item in request.playlists[0]] == ["BiliBili"]
    assert [item.play_source for item in request.playlists[1]] == ["相关视频", "相关视频"]
    assert [item.play_source for item in request.playlists[2]] == ["UP主视频", "UP主视频"]
    assert [item.vod_id for item in request.playlists[0]] == ["BV1ebREBmEha"]
    assert [item.vod_id for item in request.playlists[1]] == [
        "116225338313894-36684630727",
        "116458038368774-37773577100",
    ]
    assert [item.vod_id for item in request.playlists[2]] == ["BV1ebREBmEha", "BV1YgRKBGELF"]
    assert request.vod.detail_style == "bilibili"


def test_build_request_exposes_bilibili_detail_action_runner() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV1xx411c7mD",
                "vod_name": "孤独摇滚",
                "vod_play_url": "第1话$BV1xx411c7mD",
            }
        ]
    }
    api.detail_action_payload = {
        "actions": [
            {"id": "favorite_collection", "label": "已收藏歌单", "active": True},
            {"id": "favorite_track", "label": "已收藏歌曲", "active": True},
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV1xx411c7mD")

    assert request.detail_action_runner is not None
    refreshed = request.detail_action_runner(request.playlist[0], "favorite_track")

    assert api.detail_action_calls == [("BV1xx411c7mD", "favorite_track")]
    assert refreshed == [
        PlaybackDetailAction(id="favorite_collection", label="已收藏歌单", active=True),
        PlaybackDetailAction(id="favorite_track", label="已收藏歌曲", active=True),
    ]


def test_build_request_maps_bilibili_stat_ext_into_vod_detail_fields() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV14rd3BJEDV",
                "vod_name": "你是我的哆啦A梦-AI",
                "vod_play_url": "正片$BV14rd3BJEDV",
                "ext": {
                    "coin": 11058,
                    "danmaku": 774,
                    "favorite": 23111,
                    "like": 41129,
                    "reply": 962,
                    "share": 2047,
                    "view": 2387191,
                },
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV14rd3BJEDV")

    assert request.vod.detail_fields == [
        PlaybackDetailField(
            label="BVID",
            value_parts=[
                PlaybackDetailValuePart(
                    label="BV14rd3BJEDV",
                    action=PlaybackDetailFieldAction(type="link", value="BV14rd3BJEDV", target="bilibili"),
                )
            ],
        ),
        PlaybackDetailField(label="投币", value="1.1万"),
        PlaybackDetailField(label="点赞", value="4.1万"),
        PlaybackDetailField(label="收藏", value="2.3万"),
        PlaybackDetailField(
            label="回复",
            value_parts=[
                PlaybackDetailValuePart(
                    label="962",
                    action=PlaybackDetailFieldAction(type="comments", value="BV14rd3BJEDV", target="bilibili"),
                )
            ],
        ),
        PlaybackDetailField(label="弹幕", value="774"),
    ]


def test_build_request_maps_bilibili_tags_into_clickable_detail_field() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV14rd3BJEDV",
                "vod_name": "你是我的哆啦A梦-AI",
                "vod_play_url": "正片$BV14rd3BJEDV",
                "ext": {"reply": 962, "tags": ["搞笑", "日常:随笔", "  "]},
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV14rd3BJEDV")

    # 标签行置于统计字段之后:每个 tag 独立可点,跳 B站搜索该关键词(search: 前缀,含冒号 tag 原样);空白 tag 滤除
    assert request.vod.detail_fields[-1] == PlaybackDetailField(
        label="标签",
        value_parts=[
            PlaybackDetailValuePart(
                label="搞笑",
                action=PlaybackDetailFieldAction(type="category", value="search:搞笑", target="bilibili"),
            ),
            PlaybackDetailValuePart(
                label="日常:随笔",
                action=PlaybackDetailFieldAction(type="category", value="search:日常:随笔", target="bilibili"),
            ),
        ],
    )


def test_build_request_omits_tags_field_without_usable_tags() -> None:
    for ext_payload in ({}, {"tags": []}, {"tags": ["  ", None]}, {"reply": 962}):
        api = FakeApiClient()
        api.detail_payload = {
            "list": [
                {
                    "vod_id": "BV14rd3BJEDV",
                    "vod_name": "你是我的哆啦A梦-AI",
                    "vod_play_url": "正片$BV14rd3BJEDV",
                    "ext": ext_payload,
                }
            ]
        }
        controller = BilibiliController(api)

        request = controller.build_request("BV14rd3BJEDV")

        assert all(field.label != "标签" for field in request.vod.detail_fields), ext_payload


def test_build_request_maps_bilibili_dict_tags_payload() -> None:
    # 后端未来直透上游对象形态({tag_name: ...})时同样取值成功
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV14rd3BJEDV",
                "vod_name": "你是我的哆啦A梦-AI",
                "vod_play_url": "正片$BV14rd3BJEDV",
                "ext": {"tags": [{"tag_name": "搞笑"}, {"tag_name": "猫猫"}]},
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV14rd3BJEDV")

    tags_field = request.vod.detail_fields[-1]
    assert tags_field.label == "标签"
    assert [part.label for part in tags_field.value_parts] == ["搞笑", "猫猫"]


def test_build_request_keeps_ss_reply_stat_plain_without_comments_action() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "ss142986",
                "vod_name": "番剧详情",
                "vod_play_url": "正片$ss142986",
                "ext": {"reply": 333402},
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("ss142986")

    assert request.vod.detail_fields == [
        PlaybackDetailField(
            label="Season ID",
            value_parts=[
                PlaybackDetailValuePart(
                    label="142986",
                    action=PlaybackDetailFieldAction(type="link", value="ss142986", target="bilibili"),
                )
            ],
        ),
        PlaybackDetailField(label="回复", value="33.3万"),
    ]


def test_build_request_maps_bilibili_web_ids_into_clickable_detail_fields() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV14rd3BJEDV",
                "vod_name": "你是我的哆啦A梦-AI",
                "vod_play_url": "正片$BV14rd3BJEDV",
                "ext": {"ids": "season$142986"},
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("BV14rd3BJEDV")

    assert request.vod.detail_fields == [
        PlaybackDetailField(
            label="BVID",
            value_parts=[
                PlaybackDetailValuePart(
                    label="BV14rd3BJEDV",
                    action=PlaybackDetailFieldAction(type="link", value="BV14rd3BJEDV", target="bilibili"),
                )
            ],
        ),
        PlaybackDetailField(
            label="Season ID",
            value_parts=[
                PlaybackDetailValuePart(
                    label="142986",
                    action=PlaybackDetailFieldAction(type="link", value="season$142986", target="bilibili"),
                )
            ],
        ),
    ]


def test_build_request_maps_ss_vod_id_into_clickable_bilibili_season_field() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "ss142986",
                "vod_name": "番剧详情",
                "vod_play_url": "正片$ss142986",
            }
        ]
    }
    controller = BilibiliController(api)

    request = controller.build_request("ss142986")

    assert request.vod.detail_fields == [
        PlaybackDetailField(
            label="Season ID",
            value_parts=[
                PlaybackDetailValuePart(
                    label="142986",
                    action=PlaybackDetailFieldAction(type="link", value="ss142986", target="bilibili"),
                )
            ],
        )
    ]


def test_resolve_playlist_item_marks_bilibili_detail_style() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [
            {
                "vod_id": "BV1ebREBmEha",
                "vod_name": "和AI玩猜历史人物游戏，又被它给耍了",
                "vod_content": "发布于2026-05-02 17:26:35",
            }
        ]
    }
    controller = BilibiliController(api)

    resolved = controller.resolve_playlist_item(PlayItem(title="视频", url="", vod_id="BV1ebREBmEha"))

    assert resolved is not None
    assert resolved.detail_style == "bilibili"


def test_load_playback_item_raises_when_vod_id_missing() -> None:
    controller = BilibiliController(FakeApiClient())

    item = PlayItem(title="第1话", url="")

    try:
        controller.load_playback_item(item)
    except ValueError as exc:
        assert str(exc) == "缺少 B站 播放 ID"
    else:
        raise AssertionError("expected ValueError")


def test_load_playback_item_parses_chapters_from_payload() -> None:
    api = FakeApiClient()
    api.playback_payload = {
        "url": "http://127.0.0.1:2323/dash/demo.mpd",
        "header": {"Referer": "https://www.bilibili.com"},
        "chapters": [
            {"from": 522, "to": 1039, "title": "第二集"},
            {"from": 0, "to": 37, "title": " 片头 "},
            {"from": "bad"},
            {"title": "无起点"},
            "junk",
            {"from": 999, "to": 1200, "title": "  "},
        ],
    }
    controller = BilibiliController(api)
    item = PlayItem(title="视频", url="", vod_id="BV195KY6YEeY")

    controller.load_playback_item(item)

    assert item.chapters == [
        PlayChapter(title="片头", start_seconds=0.0, end_seconds=37.0),
        PlayChapter(title="第二集", start_seconds=522.0, end_seconds=1039.0),
    ]


def test_load_playback_item_without_chapters_key_keeps_empty_list() -> None:
    api = FakeApiClient()
    controller = BilibiliController(api)
    item = PlayItem(title="视频", url="", vod_id="BV1xx411c7mD")

    controller.load_playback_item(item)

    assert item.chapters == []


def test_build_request_detail_action_runner_uses_current_item_vod_id() -> None:
    """相关/UP 主播放组逐条播放时,点赞/投币/收藏必须作用于当前播放条目而非打开时的视频。"""
    api = FakeApiClient()
    api.detail_payload = {
        "list": [{"vod_id": "BV1xx411c7mD", "vod_name": "孤独摇滚", "vod_play_url": "第1话$BV1xx411c7mD"}]
    }
    controller = BilibiliController(api)
    request = controller.build_request("BV1xx411c7mD")
    related = PlayItem(title="相关视频", url="http://b/2.mp4", vod_id="111-222")

    request.detail_action_runner(related, "like")

    assert api.detail_action_calls == [("111-222", "like")]


def test_map_detail_actions_parses_icon_field() -> None:
    from atv_player.controllers.bilibili_controller import _map_detail_actions

    actions = _map_detail_actions(
        [
            {"id": "like", "label": "已点赞", "active": True, "icon": "like"},
            {"id": "coin", "label": "投币", "icon": 123},
            {"id": "favorite", "label": "收藏"},
        ]
    )

    assert actions[0].icon == "like"
    assert actions[1].icon == "123"
    assert actions[2].icon == ""


class RecordingViewApi:
    """假的 B站 view 接口(客户端直连):记录请求,按序返回预置响应。"""

    def __init__(self, *responses: str | Exception) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []

    def __call__(self, url: str, headers=None, timeout=None, follow_redirects=False):
        self.urls.append(url)
        response = self.responses.pop(0) if self.responses else "{}"
        if isinstance(response, Exception):
            raise response
        return TextResponse(response)


_BVID = "BV134411f7c1"
_WEB_URL = f"https://www.bilibili.com/video/{_BVID}"
_VIEW_API = "https://api.bilibili.com/x/web-interface/view"


def test_sponsor_query_filters_hash_collisions_parts_and_invalid_segments() -> None:
    bvid = "BV1bY4y1v7Mb"
    ad = {"cid": "42", "actionType": "skip", "category": "sponsor"}
    segments = [
        {**ad, "segment": [30, 35]},
        {**ad, "segment": [18.913, 32.876]},
        {**ad, "segment": [61.609, 75.363], "cid": 42},
        {**ad, "segment": [0, 90], "cid": "43"},
        {**ad, "segment": [0, 90], "category": "filler"},
        {**ad, "segment": [0, 90], "actionType": "mute"},
        {**ad, "segment": [0, 90], "actionType": "full"},
        None,
        *[
            {**ad, "segment": parts}
            for parts in ([-1, 9], [5, 2], [1], [True, 10], ["a", 9], [0, float("inf")])
        ],
    ]
    response = [
        {"videoID": "BV1xx411c7mD", "segments": [{**ad, "segment": [0, 90]}]},
        {"videoID": bvid, "segments": segments},
    ]
    api = RecordingViewApi(json.dumps(response))
    controller = BilibiliController(FakeApiClient(), http_get=api)

    assert controller.load_sponsor_segments(bvid, "42") == [(19, 35), (62, 76)]
    assert api.urls == [
        "https://bsb.prts.cc/api/skipSegments/7520?category=sponsor&actionType=skip"
    ]


def test_sponsor_query_uses_explicit_cid_and_resolves_missing_ids_only() -> None:
    view = json.dumps({"code": 0, "data": {"bvid": _BVID, "cid": 111}})
    ad = {"cid": "222", "actionType": "skip", "category": "sponsor", "segment": [1, 9]}
    response = json.dumps([{"videoID": _BVID, "segments": [ad]}])
    api = RecordingViewApi(response, view, response, view, response)
    controller = BilibiliController(FakeApiClient(), http_get=api)

    assert controller.load_sponsor_segments(f"{_BVID}-222", "") == [(1, 9)]
    assert controller.load_sponsor_segments("64142497-222", "") == [(1, 9)]
    assert controller.load_sponsor_segments(_BVID, "") == []
    assert api.urls[1] == f"{_VIEW_API}?aid=64142497"
    assert api.urls[3] == f"{_VIEW_API}?bvid={_BVID}"


def test_sponsor_reopen_reuses_only_successful_ranges_for_same_server_and_part() -> None:
    ad = {"cid": "42", "actionType": "skip", "category": "sponsor", "segment": [1, 9]}
    response = json.dumps([{"videoID": _BVID, "segments": [ad]}])
    api = RecordingViewApi("[]", response, "[]", "[]")
    controller = BilibiliController(FakeApiClient(), http_get=api)
    assert controller.load_sponsor_segments(_BVID, "42") == []
    first = controller.load_sponsor_segments(_BVID, "42")
    assert first == [(1, 9)]
    first.clear()
    assert controller.load_sponsor_segments(_BVID, "42") == [(1, 9)]
    assert controller.load_sponsor_segments(_BVID, "43") == []
    assert controller.load_sponsor_segments(_BVID, "42", "https://other.example") == []
    assert len(api.urls) == 4


def test_sponsor_query_recovers_from_transient_timeout() -> None:
    ad = {"cid": "42", "actionType": "skip", "category": "sponsor", "segment": [1, 9]}
    response = json.dumps([{"videoID": _BVID, "segments": [ad]}])
    api = RecordingViewApi(TimeoutError(), response)
    controller = BilibiliController(FakeApiClient(), http_get=api)
    assert controller.load_sponsor_segments(_BVID, "42") == [(1, 9)]
    assert len(api.urls) == 2 and api.urls[0] == api.urls[1]


def test_sponsor_query_ignores_unrelated_ids_and_unavailable_service() -> None:
    api = RecordingViewApi(TimeoutError(), "invalid", "{}")
    controller = BilibiliController(FakeApiClient(), http_get=api)
    assert controller.load_sponsor_segments("season$123", "") == []
    assert not api.urls
    for _ in range(3):
        assert controller.load_sponsor_segments(_BVID, "123") == []


def test_sponsor_query_only_contacts_selected_server() -> None:
    api = RecordingViewApi(TimeoutError(), TimeoutError())
    controller = BilibiliController(FakeApiClient(), http_get=api)
    assert controller.load_sponsor_segments(
        "BV1bY4y1v7Mb", "123", "https://example.org/bsb/"
    ) == []
    assert api.urls == [
        "https://example.org/bsb/api/skipSegments/7520?category=sponsor&actionType=skip"
    ] * 2


def _view_payload(bvid: str, is_stein_gate: int = 1, videos: int = 68) -> str:
    return json.dumps(
        {
            "code": 0,
            "data": {"bvid": bvid, "videos": videos, "rights": {"is_stein_gate": is_stein_gate}},
        }
    )


def _probing_controller(
    api: FakeApiClient, *responses: str | Exception
) -> tuple[BilibiliController, RecordingViewApi]:
    """探测开启的控制器 + 假 view 接口(未预置响应时返回 `{}`)。"""
    view_api = RecordingViewApi(*responses)
    controller = BilibiliController(api, http_get=view_api, probe_interactive_video=True)
    return controller, view_api


def _detail_payload(vod_id: str = _BVID) -> dict:
    return {
        "list": [
            {
                "vod_id": vod_id,
                "vod_name": "[互动视频]【杨超越传】完整版",
                "vod_play_from": "BiliBili$$$相关视频",
                "vod_play_url": f"视频(01:24:51)${vod_id}$$$相关(05:00)$47690872-83537309",
                "ext": {"tags": ["杨超越", "互动"]},
            }
        ]
    }


def _interactive_field(node_count: int = 68) -> PlaybackDetailField:
    value_parts: list[PlaybackDetailValuePart] = []
    if node_count > 0:
        value_parts.append(
            PlaybackDetailValuePart(label=f"{node_count} 个节点")
        )
    value_parts.append(
        PlaybackDetailValuePart(
            label="网页观看",
            action=PlaybackDetailFieldAction(type="link", value=_WEB_URL, target="bilibili"),
        )
    )
    return PlaybackDetailField(label="互动视频", value_parts=value_parts)


def test_build_request_marks_interactive_video_and_links_to_web_player() -> None:
    """互动视频(rights.is_stein_gate):详情出「互动视频」行,只标记本视频条目。"""
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    controller, view_api = _probing_controller(api, _view_payload(_BVID))

    request = controller.build_request(_BVID)

    assert view_api.urls == [f"{_VIEW_API}?bvid={_BVID}"]
    # BVID 行之后、标签行之前:标签动辄十来个,排在其后等于看不见
    labels = [field.label for field in request.vod.detail_fields]
    assert labels == ["BVID", "互动视频", "标签"]
    assert request.vod.detail_fields[1] == _interactive_field()
    assert (request.vod.interactive_video_url, request.vod.interactive_node_count) == (_WEB_URL, 68)
    # 同会话的相关视频各有各的判定,不跟着本视频一起标记
    video_item, related_item = request.playlist[0], request.playlists[1][0]
    assert (video_item.interactive_video_url, video_item.interactive_node_count) == (_WEB_URL, 68)
    assert (related_item.interactive_video_url, related_item.interactive_node_count) == ("", 0)


def test_build_request_treats_regular_video_as_non_interactive() -> None:
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    controller, _view_api = _probing_controller(api, _view_payload(_BVID, is_stein_gate=0))

    request = controller.build_request(_BVID)

    assert [field.label for field in request.vod.detail_fields] == ["BVID", "标签"]
    assert request.vod.interactive_video_url == ""
    assert request.playlist[0].interactive_video_url == ""


def test_build_request_without_probe_flag_never_calls_view_api() -> None:
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    view_api = RecordingViewApi(_view_payload(_BVID))
    controller = BilibiliController(api, http_get=view_api)

    request = controller.build_request(_BVID)

    assert view_api.urls == []
    assert request.playlist[0].interactive_video_url == ""


def test_build_request_survives_view_api_failure() -> None:
    """探测只是提示用途:接口挂了/超时/返回垃圾都不影响详情与播放列表。"""
    failures = (OSError("timeout"), "not json", json.dumps({"code": -404, "data": None}), "")
    for failure in failures:
        api = FakeApiClient()
        api.detail_payload = _detail_payload()
        controller, _view_api = _probing_controller(api, failure)

        request = controller.build_request(_BVID)

        assert request.vod.vod_name == "[互动视频]【杨超越传】完整版"
        assert request.playlist[0].vod_id == _BVID
        assert request.playlist[0].interactive_video_url == ""
        assert "互动视频" not in {field.label for field in request.vod.detail_fields}


def test_build_request_probes_aid_cid_by_aid() -> None:
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    controller, view_api = _probing_controller(api, _view_payload(_BVID))

    request = controller.build_request("64142497-111372370")

    assert view_api.urls == [f"{_VIEW_API}?aid=64142497"]
    assert request.vod.detail_fields[1] == _interactive_field()
    assert request.playlist[0].interactive_video_url == _WEB_URL


def test_build_request_skips_view_api_for_non_video_ids() -> None:
    api = FakeApiClient()
    api.detail_payload = {
        "list": [{"vod_id": "ss142986", "vod_name": "番剧详情", "vod_play_url": "正片$ss142986"}]
    }
    controller, view_api = _probing_controller(api, _view_payload(_BVID))

    request = controller.build_request("ss142986")

    assert view_api.urls == []
    assert request.vod.interactive_video_url == ""


def test_build_request_ignores_probe_of_a_different_video() -> None:
    """探测结果与详情对不上时宁可不提示。"""
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    controller, _view_api = _probing_controller(api, _view_payload("BV1other"))

    request = controller.build_request(_BVID)

    assert request.vod.interactive_video_url == ""
    assert request.playlist[0].interactive_video_url == ""


def test_resolve_playlist_item_marks_interactive_tree_item() -> None:
    """树里切到的相关视频是 aid-cid 条目:解析详情时顺带标记,播放窗口据此出提示。"""
    api = FakeApiClient()
    api.detail_payload = _detail_payload()
    controller, view_api = _probing_controller(api, _view_payload(_BVID, videos=0))
    item = PlayItem(title="相关(01:24:51)", url="", vod_id="64142497-111372370")

    resolved = controller.resolve_playlist_item(item)

    assert view_api.urls == [f"{_VIEW_API}?aid=64142497"]
    assert resolved is not None
    # 节点数未知时只剩「网页观看」链接
    assert resolved.detail_fields[1] == _interactive_field(node_count=0)
    assert (item.interactive_video_url, item.interactive_node_count) == (_WEB_URL, 0)
