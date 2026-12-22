from pathlib import Path

import atv_player.custom_live_service as custom_live_service_module
from atv_player.custom_live_service import CustomLiveService
from atv_player.live_source_repository import LiveSourceRepository


class FakeHttpClient:
    def __init__(self, text: str = "", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[str] = []

    def get_text(self, url: str) -> str:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        return self.text


def test_custom_live_service_lists_enabled_sources_as_categories(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    remote = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        remote.id,
        display_name="自定义远程",
        enabled=True,
        source_value=remote.source_value,
        cache_text="#EXTM3U",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    categories = service.load_categories()

    assert [(item.type_id, item.type_name) for item in categories if item.type_name == "自定义远程"] == [
        (f"custom:{remote.id}", "自定义远程")
    ]


def test_custom_live_service_prefers_cache_and_maps_groups_and_channels(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1 group-title=\"央视频道\",CCTV-1\nhttps://live.example/cctv1.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    http = FakeHttpClient()
    service = CustomLiveService(repo, http_client=http)

    items, total = service.load_items(f"custom:{source.id}", 1)

    assert total == 1
    assert http.calls == []
    assert [(item.vod_id, item.vod_name, item.vod_tag) for item in items] == [
        (f"custom-folder:{source.id}:group-0", "央视频道", "folder")
    ]


def test_custom_live_service_loads_group_channels_and_builds_request(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1 group-title=\"央视频道\",CCTV-1\nhttps://live.example/cctv1.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_folder_items(f"custom-folder:{source.id}:group-0")
    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert total == 1
    assert [(item.vod_id, item.vod_name, item.vod_tag) for item in items] == [
        (f"custom-channel:{source.id}:channel-0", "CCTV-1", "file")
    ]
    assert request.vod.vod_name == "CCTV-1"
    assert request.playlist[0].url == "https://live.example/cctv1.m3u8"
    assert request.source_mode == "custom"
    assert request.source_vod_id == f"custom-channel:{source.id}:channel-0"
    assert request.use_local_history is False


def test_custom_live_service_builds_tv_channel_list_from_one_source_parse(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value=source.source_value,
        cache_text=(
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-1\nhttps://live.example/1.m3u8\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-2\nhttps://live.example/2.m3u8\n'
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    parse_calls = 0
    parse_live_playlist = custom_live_service_module.parse_live_playlist

    def count_parse_calls(text):
        nonlocal parse_calls
        parse_calls += 1
        return parse_live_playlist(text)

    monkeypatch.setattr(custom_live_service_module, "parse_live_playlist", count_parse_calls)

    request = service.build_tv_source_request(source.id)

    assert request.vod.vod_name == "CCTV-1"
    assert [item.title for item in request.playlist] == ["CCTV-1", "CCTV-2"]
    assert [item.url for item in request.playlist] == [
        "https://live.example/1.m3u8",
        "https://live.example/2.m3u8",
    ]
    assert all(item.vod_id.startswith(f"custom-channel:{source.id}:") for item in request.playlist)
    assert request.source_vod_id == request.playlist[0].vod_id
    assert parse_calls == 1


def test_custom_live_service_tv_request_starts_at_requested_channel(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value=source.source_value,
        cache_text=(
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-1\nhttps://live.example/1.m3u8\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-2\nhttps://live.example/2.m3u8\n'
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    first = service.build_tv_source_request(source.id)
    second_channel_id = first.playlist[1].vod_id.split(":", 2)[2]

    request = service.build_tv_source_request(source.id, second_channel_id)

    # 起播信息(标题/EPG)与起播下标都对准指定频道, 频道表本身不变
    assert request.vod.vod_name == "CCTV-2"
    assert request.clicked_index == 1
    assert request.source_vod_id == first.playlist[1].vod_id
    assert [item.vod_id for item in request.playlist] == [item.vod_id for item in first.playlist]

    missing = service.build_tv_source_request(source.id, "no-such-channel")

    assert missing.vod.vod_name == "CCTV-1"
    assert missing.clicked_index == 0


def test_custom_live_service_tv_request_carries_channel_groups(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value=source.source_value,
        cache_text=(
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-1\nhttps://live.example/1.m3u8\n'
            '#EXTINF:-1,测试台\nhttps://live.example/9.m3u8\n'
            '#EXTINF:-1 group-title="央视频道",CCTV-2\nhttps://live.example/2.m3u8\n'
            '#EXTINF:-1 group-title="卫视频道",湖南卫视\nhttps://live.example/3.m3u8\n'
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    request = service.build_tv_source_request(source.id)

    # 每个频道带着所属分组(没分组的留空), 播放窗口的频道树按它分组
    assert [(item.title, item.live_group_name) for item in request.playlist] == [
        ("CCTV-1", "央视频道"),
        ("CCTV-2", "央视频道"),
        ("湖南卫视", "卫视频道"),
        ("测试台", ""),
    ]


def test_custom_live_service_tv_request_carries_every_line_of_a_channel(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value=source.source_value,
        cache_text=(
            "#EXTM3U\n"
            "#EXTINF:-1 group-title=\"央视频道\" "
            "http-header=\"Referer=https://origin-a.example/\",CCTV1综合\n"
            "https://live.example/cctv1-main.m3u8\n"
            "#EXTINF:-1 group-title=\"央视频道\" http-user-agent=\"UA-2\",CCTV1综合\n"
            "https://live.example/cctv1-backup.m3u8\n"
            "#EXTINF:-1 group-title=\"央视频道\" "
            "http-header=\"Referer=https://origin-a.example/\",CCTV1综合\n"
            "https://live.example/cctv1-main.m3u8\n"
            "#EXTINF:-1 group-title=\"央视频道\",CCTV-2\nhttps://live.example/2.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    request = service.build_tv_source_request(source.id)

    cctv1, cctv2 = request.playlist
    # 频道表还是一个频道一项、播第一条线路; 同名频道的其余线路(带各自的请求头)挂在条目上
    assert [item.title for item in request.playlist] == ["CCTV1综合", "CCTV-2"]
    assert cctv1.url == "https://live.example/cctv1-main.m3u8"
    assert cctv1.headers == {"Referer": "https://origin-a.example/"}
    assert [(line.url, line.headers) for line in cctv1.live_lines] == [
        ("https://live.example/cctv1-main.m3u8", {"Referer": "https://origin-a.example/"}),
        ("https://live.example/cctv1-backup.m3u8", {"User-Agent": "UA-2"}),
    ]
    # 地址和请求头都一样的重复线路只留一条
    assert [(line.url, line.headers) for line in cctv2.live_lines] == [("https://live.example/2.m3u8", {})]


def test_custom_live_service_moves_source_and_lists_in_new_order(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    first = service.add_remote_source("https://example.com/a.m3u", "甲")
    second = service.add_local_source("/tmp/b.m3u", "乙")
    assert [source.id for source in service.list_sources()][-2:] == [first.id, second.id]

    # 直播源管理里的上移/下移: 新顺序落库, 之后都按它列(电视模式也按它加载)
    service.move_source(second.id, -1)

    assert [source.id for source in service.list_sources()][-2:] == [second.id, first.id]
    assert [
        source.id
        for source in LiveSourceRepository(tmp_path / "app.db").list_sources()
    ][-2:] == [second.id, first.id]


def test_parse_custom_channel_vod_id() -> None:
    assert custom_live_service_module.parse_custom_channel_vod_id("custom-channel:12:cctv-1") == (12, "cctv-1")
    assert custom_live_service_module.parse_custom_channel_vod_id("custom-channel:12:a:b") == (12, "a:b")
    assert custom_live_service_module.parse_custom_channel_vod_id("custom-folder:12:group") is None
    assert custom_live_service_module.parse_custom_channel_vod_id("custom-channel:12") is None
    assert custom_live_service_module.parse_custom_channel_vod_id("") is None


def test_custom_live_service_refresh_failure_preserves_old_cache(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://live.example/cctv1.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient(error=RuntimeError("timeout")))

    items, total = service.load_items(f"custom:{source.id}", 1)

    assert total == 1
    saved = repo.get_source(source.id)
    assert items[0].vod_name == "CCTV-1"
    assert saved.cache_text.startswith("#EXTM3U")
    assert saved.last_error == ""


def test_custom_live_service_refresh_source_stores_last_error_and_keeps_cache(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://live.example/cctv1.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient(error=RuntimeError("timeout")))

    try:
        service.refresh_source(source.id)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected refresh_source to raise")

    saved = repo.get_source(source.id)
    assert saved.cache_text.startswith("#EXTM3U")
    assert saved.last_error == "timeout"


def test_custom_live_service_refresh_source_stores_current_unix_timestamp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    service = CustomLiveService(repo, http_client=FakeHttpClient(text="#EXTM3U\n"))
    monkeypatch.setattr("atv_player.custom_live_service.time.time", lambda: 1_713_168_000)

    service.refresh_source(source.id)

    assert repo.get_source(source.id).last_refreshed_at == 1_713_168_000


def test_custom_live_service_load_items_stores_current_unix_timestamp_when_fetching_uncached_source(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    service = CustomLiveService(
        repo,
        http_client=FakeHttpClient(text="#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://live.example/cctv1.m3u8\n"),
    )
    monkeypatch.setattr("atv_player.custom_live_service.time.time", lambda: 1_713_168_600)

    service.load_items(f"custom:{source.id}", 1)

    assert repo.get_source(source.id).last_refreshed_at == 1_713_168_600


def test_custom_live_service_build_request_copies_channel_headers(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text=(
            "#EXTM3U\n"
            "#EXTINF:-1 http-user-agent=\"AptvPlayer-UA\" "
            "http-header=\"Referer=https://site.example/&Origin=https://origin.example\",江苏卫视\n"
            "https://live.example/jsws.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert request.playlist[0].headers == {
        "User-Agent": "AptvPlayer-UA",
        "Referer": "https://site.example/",
        "Origin": "https://origin.example",
    }


def test_custom_live_service_merges_duplicate_group_channels_into_one_item_and_request(
    tmp_path: Path,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text=(
            "#EXTM3U\n"
            "#EXTINF:-1 group-title=\"央视频道\" "
            "http-header=\"Referer=https://origin-a.example/\",CCTV1综合\n"
            "https://live.example/cctv1-main.m3u8\n"
            "#EXTINF:-1 group-title=\"央视频道\" http-user-agent=\"UA-2\",CCTV1综合\n"
            "https://live.example/cctv1-backup.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_folder_items(f"custom-folder:{source.id}:group-0")
    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert total == 1
    assert [(item.vod_id, item.vod_name, item.vod_tag) for item in items] == [
        (f"custom-channel:{source.id}:channel-0", "CCTV1综合", "file")
    ]
    assert [item.title for item in request.playlist] == ["CCTV1综合 1", "CCTV1综合 2"]
    assert [item.url for item in request.playlist] == [
        "https://live.example/cctv1-main.m3u8",
        "https://live.example/cctv1-backup.m3u8",
    ]
    assert request.playlist[0].headers == {"Referer": "https://origin-a.example/"}
    assert request.playlist[1].headers == {"User-Agent": "UA-2"}


def test_custom_live_service_keeps_single_line_channel_title_without_suffix(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1 group-title=\"卫视频道\",江苏卫视\nhttps://live.example/jsws.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert [item.title for item in request.playlist] == ["江苏卫视"]


def test_custom_live_service_merges_duplicate_ungrouped_channels(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text=(
            "#EXTM3U\n"
            "#EXTINF:-1 tvg-logo=\"\",CCTV1综合\n"
            "https://live.example/cctv1-main.m3u8\n"
            "#EXTINF:-1 tvg-logo=\"https://img.example/cctv1.png\",CCTV1综合\n"
            "https://live.example/cctv1-backup.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_items(f"custom:{source.id}", 1)
    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert total == 1
    assert [(item.vod_name, item.vod_pic) for item in items] == [("CCTV1综合", "https://img.example/cctv1.png")]
    assert [item.title for item in request.playlist] == ["CCTV1综合 1", "CCTV1综合 2"]


def test_custom_live_service_does_not_merge_same_name_across_groups(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text=(
            "#EXTM3U\n"
            "#EXTINF:-1 group-title=\"央视频道\",CCTV1综合\n"
            "https://live.example/cctv1-main.m3u8\n"
            "#EXTINF:-1 group-title=\"收藏\",CCTV1综合\n"
            "https://live.example/cctv1-favorite.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    root_items, root_total = service.load_items(f"custom:{source.id}", 1)
    cctv_items, cctv_total = service.load_folder_items(f"custom-folder:{source.id}:group-0")
    favorite_items, favorite_total = service.load_folder_items(f"custom-folder:{source.id}:group-1")

    assert root_total == 2
    assert [item.vod_name for item in root_items] == ["央视频道", "收藏"]
    assert cctv_total == 1
    assert favorite_total == 1
    assert [item.vod_name for item in cctv_items] == ["CCTV1综合"]
    assert [item.vod_name for item in favorite_items] == ["CCTV1综合"]


def test_custom_live_service_merges_duplicate_manual_entries_into_switchable_lines(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    source = service.add_manual_source("手动源")
    first = service.add_manual_entry(
        source.id,
        group_name="",
        channel_name="CCTV1综合",
        stream_url="https://live.example/cctv1-main.m3u8",
        logo_url="",
    )
    service.add_manual_entry(
        source.id,
        group_name="",
        channel_name="CCTV1综合",
        stream_url="https://live.example/cctv1-backup.m3u8",
        logo_url="https://img.example/cctv1.png",
    )

    items, total = service.load_items(f"custom:{source.id}", 1)
    request = service.build_request(f"custom-channel:{source.id}:manual-{first.id}")

    assert total == 1
    assert [(item.vod_name, item.vod_pic) for item in items] == [("CCTV1综合", "https://img.example/cctv1.png")]
    assert [item.title for item in request.playlist] == ["CCTV1综合 1", "CCTV1综合 2"]
    assert [item.url for item in request.playlist] == [
        "https://live.example/cctv1-main.m3u8",
        "https://live.example/cctv1-backup.m3u8",
    ]


def test_custom_live_service_build_request_defers_epg_lookup_to_player(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("manual", "", "手动源")
    entry = repo.add_manual_entry(
        source.id,
        group_name="",
        channel_name="CCTV-1",
        stream_url="https://live.example/cctv1.m3u8",
    )

    class FakeEpgService:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_schedule(self, channel_name: str):
            self.calls.append(channel_name)
            return type(
                "Schedule",
                (),
                {
                    "current": "09:00-10:00 朝闻天下",
                    "upcoming": ["10:00-11:00 新闻30分", "11:00-12:00 今日说法"],
                },
            )()

    epg_service = FakeEpgService()
    service = CustomLiveService(repo, http_client=FakeHttpClient(), epg_service=epg_service)

    request = service.build_request(f"custom-channel:{source.id}:manual-{entry.id}")

    # 建请求时不查节目单(起播不等它), 只把查询器和频道名交给播放窗口
    assert epg_service.calls == []
    assert request.vod.epg_current == ""
    assert request.epg_loader == epg_service.get_schedule
    assert [item.live_channel_name for item in request.playlist] == ["CCTV-1"]
    schedule = request.epg_loader(request.playlist[0].live_channel_name)
    assert schedule.current == "09:00-10:00 朝闻天下"


def test_custom_live_service_loads_local_txt_source_and_lists_groups(tmp_path: Path) -> None:
    playlist_path = tmp_path / "iptv.txt"
    playlist_path.write_text(
        "🇨🇳IPV4线路,#genre#\n"
        "CCTV-1,http://live.example/cctv1-main.m3u8\n"
        "CCTV-2,http://live.example/cctv2.m3u8\n",
        encoding="utf-8",
    )
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("local", str(playlist_path), "本地 TXT")
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_items(f"custom:{source.id}", 1)

    assert total == 1
    assert [(item.vod_id, item.vod_name, item.vod_tag) for item in items] == [
        (f"custom-folder:{source.id}:group-0", "🇨🇳IPV4线路", "folder")
    ]


def test_custom_live_service_merges_duplicate_txt_channels_into_switchable_lines(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.txt", "远程 TXT")
    repo.update_source(
        source.id,
        display_name="远程 TXT",
        enabled=True,
        source_value="https://example.com/live.txt",
        cache_text=(
            "🇨🇳IPV4线路,#genre#\n"
            "CCTV-1,http://live.example/cctv1-main.m3u8\n"
            "CCTV-1,http://live.example/cctv1-backup.m3u8\n"
        ),
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_folder_items(f"custom-folder:{source.id}:group-0")
    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert total == 1
    assert [item.vod_name for item in items] == ["CCTV-1"]
    assert [item.title for item in request.playlist] == ["CCTV-1 1", "CCTV-1 2"]
    assert [item.url for item in request.playlist] == [
        "http://live.example/cctv1-main.m3u8",
        "http://live.example/cctv1-backup.m3u8",
    ]


def test_custom_live_service_falls_back_to_default_poster_for_ungrouped_m3u_channels(
    tmp_path: Path,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "自定义远程")
    repo.update_source(
        source.id,
        display_name="自定义远程",
        enabled=True,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U\n#EXTINF:-1,CCTV1综合\nhttps://live.example/cctv1.m3u8\n",
        last_error="",
        last_refreshed_at=1,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    items, total = service.load_items(f"custom:{source.id}", 1)
    request = service.build_request(f"custom-channel:{source.id}:channel-0")

    assert total == 1
    assert items[0].vod_pic == str(service._DEFAULT_POSTER_PATH)
    assert request.vod.vod_pic == str(service._DEFAULT_POSTER_PATH)


def test_custom_live_service_falls_back_to_default_poster_for_grouped_manual_channels(
    tmp_path: Path,
) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    source = service.add_manual_source("手动源")
    entry = service.add_manual_entry(
        source.id,
        group_name="央视频道",
        channel_name="CCTV1综合",
        stream_url="https://live.example/cctv1.m3u8",
        logo_url="",
    )

    items, total = service.load_folder_items(f"custom-folder:{source.id}:group-0")
    request = service.build_request(f"custom-channel:{source.id}:manual-{entry.id}")

    assert total == 1
    assert items[0].vod_pic == str(service._DEFAULT_POSTER_PATH)
    assert request.vod.vod_pic == str(service._DEFAULT_POSTER_PATH)


def test_custom_live_service_keeps_explicit_logo_instead_of_default_poster(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    source = service.add_manual_source("手动源")
    entry = service.add_manual_entry(
        source.id,
        group_name="",
        channel_name="CCTV1综合",
        stream_url="https://live.example/cctv1.m3u8",
        logo_url="https://img.example/cctv1.png",
    )

    items, total = service.load_items(f"custom:{source.id}", 1)
    request = service.build_request(f"custom-channel:{source.id}:manual-{entry.id}")

    assert total == 1
    assert items[0].vod_pic == "https://img.example/cctv1.png"
    assert request.vod.vod_pic == "https://img.example/cctv1.png"


def test_custom_live_service_exposes_live_source_management_methods(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    service.add_remote_source("https://example.com/live.m3u", "远程源")
    service.add_local_source("/tmp/local.m3u", "本地源")
    manual = service.add_manual_source("手动源")

    sources = [item for item in service.list_sources() if item.display_name in {"远程源", "本地源", "手动源"}]

    assert [(item.source_type, item.source_value, item.display_name) for item in sources] == [
        ("remote", "https://example.com/live.m3u", "远程源"),
        ("local", "/tmp/local.m3u", "本地源"),
        ("manual", "", "手动源"),
    ]
    assert service.list_manual_entries(manual.id) == []


def test_custom_live_service_renames_source_without_changing_other_fields(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("remote", "https://example.com/live.m3u", "旧名称")
    repo.update_source(
        source.id,
        display_name="旧名称",
        enabled=False,
        source_value="https://example.com/live.m3u",
        cache_text="#EXTM3U",
        last_error="timeout",
        last_refreshed_at=9,
    )
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    service.rename_source(source.id, "新名称")

    saved = repo.get_source(source.id)
    assert saved.display_name == "新名称"
    assert saved.enabled is False
    assert saved.source_value == "https://example.com/live.m3u"
    assert saved.cache_text == "#EXTM3U"
    assert saved.last_error == "timeout"
    assert saved.last_refreshed_at == 9


def test_custom_live_service_deletes_source(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    source = repo.add_source("manual", "", "手动源")
    service = CustomLiveService(repo, http_client=FakeHttpClient())

    service.delete_source(source.id)

    assert [item.id for item in service.list_sources()] == [1]


def test_custom_live_service_manages_manual_entries(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    source = service.add_manual_source("手动源")
    first = service.add_manual_entry(
        source.id,
        group_name="央视",
        channel_name="CCTV-1",
        stream_url="https://live.example/1.m3u8",
    )
    second = service.add_manual_entry(
        source.id,
        group_name="央视",
        channel_name="CCTV-2",
        stream_url="https://live.example/2.m3u8",
    )

    service.update_manual_entry(
        first.id,
        group_name="央视频道",
        channel_name="CCTV-1综合",
        stream_url="https://live.example/cctv1hd.m3u8",
    )
    service.move_manual_entry(second.id, -1)
    service.delete_manual_entry(first.id)

    entries = service.list_manual_entries(source.id)

    assert [(item.id, item.channel_name, item.sort_order) for item in entries] == [
        (second.id, "CCTV-2", 0)
    ]


def test_custom_live_service_propagates_manual_entry_logo_to_items_and_request(tmp_path: Path) -> None:
    repo = LiveSourceRepository(tmp_path / "app.db")
    service = CustomLiveService(repo, http_client=FakeHttpClient())
    source = service.add_manual_source("手动源")
    entry = service.add_manual_entry(
        source.id,
        group_name="",
        channel_name="CCTV-1",
        stream_url="https://live.example/cctv1.m3u8",
        logo_url="https://img.example/cctv1.png",
    )

    items, total = service.load_items(f"custom:{source.id}", 1)
    request = service.build_request(f"custom-channel:{source.id}:manual-{entry.id}")

    assert total == 1
    assert items[0].vod_pic == "https://img.example/cctv1.png"
    assert request.vod.vod_pic == "https://img.example/cctv1.png"
