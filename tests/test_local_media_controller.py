from __future__ import annotations

from pathlib import Path

import pytest

from atv_player.controllers.local_media_controller import LocalMediaController
from atv_player.models import VodItem


class _FakeConfig:
    def __init__(self, roots: list[str], view: str = "browse") -> None:
        self.local_library_roots = roots
        self.local_library_view = view


def _write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _controller(tmp_path: Path, roots: list[Path] | None = None, view: str = "browse") -> LocalMediaController:
    """默认按目录浏览视图构造(一期的目录/文件条目形态)。"""
    return LocalMediaController(config_loader=lambda: _FakeConfig(
        [str(root) for root in (roots if roots is not None else [tmp_path])], view
    ))


def test_library_roots_dedupes_and_drops_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    controller = _controller(tmp_path, roots=[tmp_path, tmp_path, missing])
    assert controller.library_roots() == [tmp_path]


def test_load_categories_uses_root_names(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    categories = controller.load_categories()
    assert [c.type_id for c in categories] == [str(tmp_path)]
    assert categories[0].type_name == tmp_path.name


def test_load_items_maps_folders_and_files(tmp_path: Path) -> None:
    (tmp_path / "season 1").mkdir()
    _write(tmp_path / "Movie.S01E01.1080p.mkv")
    _write(tmp_path / "notes.txt")
    controller = _controller(tmp_path)
    items, page_count = controller.load_items(str(tmp_path), 1)
    assert page_count == 1
    assert [item.vod_tag for item in items] == ["folder", "file"]
    assert items[0].vod_tag == "folder" and items[0].vod_id == str(tmp_path / "season 1")
    file_item = items[1]
    assert file_item.vod_name == "Movie.S01E01.1080p.mkv"
    assert file_item.vod_remarks  # 大小 · 时间


def test_load_items_paginates(tmp_path: Path) -> None:
    for index in range(1, 4):
        _write(tmp_path / f"e{index:02d}.mp4")
    controller = _controller(tmp_path)
    items, page_count = controller.load_items(str(tmp_path), 1)
    assert len(items) == 3 and page_count == 1
    big = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)]))
    big._PAGE_SIZE = 2
    page1, page_count = big.load_items(str(tmp_path), 1)
    page2, _ = big.load_items(str(tmp_path), 2)
    assert len(page1) == 2 and page_count == 2 and len(page2) == 1
    assert page1[0].vod_name != page2[0].vod_name


def test_load_folder_items_same_as_load_items(tmp_path: Path) -> None:
    _write(tmp_path / "sub" / "e01.mkv")
    controller = _controller(tmp_path)
    items, page_count = controller.load_folder_items(str(tmp_path / "sub"), 1)
    assert [i.vod_name for i in items] == ["e01.mkv"]
    assert page_count == 1


def test_load_items_unreadable_directory_raises_value_error(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.load_items(str(tmp_path / "missing"), 1)


def test_search_items_scopes_to_root_and_matches_names(tmp_path: Path) -> None:
    _write(tmp_path / "Nirvana.mkv")
    _write(tmp_path / "Other.mp4")
    (tmp_path / "dir nirvana").mkdir()
    controller = _controller(tmp_path)
    items, page_count = controller.search_items("nirvana", 1)
    names = {item.vod_name for item in items}
    assert names == {"Nirvana.mkv", "dir nirvana"}
    assert page_count == 1
    assert controller.search_items("不存在的关键词xyz", 1) == ([], 0)
    assert controller.search_items("", 1) == ([], 0)


def test_build_request_from_file_builds_sibling_playlist_with_resume_fields(tmp_path: Path) -> None:
    _write(tmp_path / "第01集.mkv")
    _write(tmp_path / "第02集.mkv")
    _write(tmp_path / "第01集.srt")
    clicked = tmp_path / "第02集.mkv"
    saved: dict[str, object] = {}
    loaded: list[str] = []
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([]),
        playback_history_loader=lambda vod_id: loaded.append(vod_id) or None,
        playback_history_saver=lambda vod_id, payload: saved.update(payload, _id=vod_id),
    )
    request = controller.build_request_from_path(clicked)
    assert request.source_kind == "local"
    assert request.source_mode == "folder"
    assert request.source_path == str(tmp_path)
    assert request.source_vod_id == str(clicked)
    assert request.use_local_history is False
    assert request.playback_loader is None
    assert [item.title for item in request.playlist] == ["第01集", "第02集"]
    assert request.clicked_index == 1
    # 同名 sidecar 字幕带 spider 语义(自动挂载)与本地绝对路径
    first = request.playlist[0]
    assert [sub.url for sub in first.external_subtitles] == [str(tmp_path / "第01集.srt")]
    assert first.external_subtitles[0].source == "spider"
    # url 是完整路径,标题去扩展名
    assert first.url == str(tmp_path / "第01集.mkv")
    # 历史钩子绑定 vod_id 且 saver 强制 noSync
    assert request.playback_history_loader is not None
    request.playback_history_saver({"position": 1200})
    assert saved["noSync"] is True and saved["position"] == 1200


def test_build_request_from_directory_builds_playlist_and_uses_poster(tmp_path: Path) -> None:
    _write(tmp_path / "show" / "poster.jpg")
    _write(tmp_path / "show" / "第01集.mkv")
    _write(tmp_path / "show" / "第02集.mkv")
    controller = _controller(tmp_path)
    request = controller.build_request_from_path(tmp_path / "show")
    assert request.source_vod_id == str(tmp_path / "show")
    assert request.vod.vod_pic == str(tmp_path / "show" / "poster.jpg")
    assert request.clicked_index == 0
    assert len(request.playlist) == 2


def test_build_request_missing_file_raises(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_path(tmp_path / "gone.mkv")


@pytest.mark.parametrize("open_file", [False, True])
def test_playback_request_reads_directory_nfo(tmp_path: Path, open_file: bool) -> None:
    show = tmp_path / "3A10"
    first = _write(show / "3A10.E01.720p.mp4")
    _write(show / "3A10.E02.720p.mp4")
    poster = _write(show / "poster.jpg")
    _write(
        show / "tvshow.nfo",
        '<tvshow><title>3年A班：从现在起，大家都是人</title><year>2019</year>'
        '<plot>NFO 简介</plot><rating>8.0</rating><genre>悬疑</genre>'
        '<country>日本</country><language>日语</language>'
        '<director>NFO 导演</director><actor><name>NFO 演员</name></actor>'
        '<uniqueid type="tmdb">85529</uniqueid>'
        '<uniqueid type="imdb">tt9899068</uniqueid></tvshow>',
    )

    controller = _controller(tmp_path, view="poster")
    if open_file:
        request = controller.build_request_from_path(first)
    else:
        cards, _ = controller.load_items(str(tmp_path), 1)
        assert cards[0].vod_name == "3年A班：从现在起，大家都是人"
        request = controller.build_request(cards[0].vod_id)

    assert request.vod.vod_name == "3年A班：从现在起，大家都是人"
    assert request.vod.vod_year == "2019"
    assert request.vod.vod_content == "NFO 简介"
    assert request.vod.vod_remarks == "8.0"
    assert request.vod.vod_lang == "日语"
    assert request.vod.category_name == "剧集"
    assert request.vod.vod_pic == str(poster)
    assert request.vod.path == str(show)
    labels = {field.label for field in request.vod.detail_fields}
    assert labels >= {"TMDB ID", "IMDb ID"}
    assert all(item.media_title == request.vod.vod_name for item in request.playlist)


def test_open_episode_writes_poster_to_series_directory(tmp_path: Path) -> None:
    show = tmp_path / "3A10"
    first = _write(show / "3A10.E01.720p.mp4")
    _write(show / "3A10.E02.720p.mp4")
    poster = _write(show / "poster.jpg", "old-poster")
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)]),
        write_back_enabled_loader=lambda: True,
        poster_loader=lambda url: b"selected-poster",
    )
    request = controller.build_request_from_path(first)
    request.vod.vod_pic = "http://img/selected.jpg"

    request.local_metadata_writer(request.vod, overwrite_poster=True)

    assert poster.read_bytes() == b"selected-poster"
    assert (show / "tvshow.nfo").is_file()
    assert not first.with_name(f"{first.stem}-poster.jpg").exists()


def test_automatic_session_write_back_preserves_existing_nfo(tmp_path: Path) -> None:
    show = _write(tmp_path / "Show" / "e01.mp4").parent
    xml = '<tvshow><title>NFO 标题</title><custom>用户信息</custom></tvshow>'
    nfo = _write(show / "tvshow.nfo", xml)
    controller = LocalMediaController(
        config_loader=lambda: None, write_back_enabled_loader=lambda: True,
    )
    request = controller.build_request(str(show))

    request.local_metadata_writer(request.vod)

    assert nfo.read_text(encoding="utf-8") == xml


def test_build_request_unsupported_type_raises(tmp_path: Path) -> None:
    notes = _write(tmp_path / "notes.txt")
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_path(notes)


def test_build_request_from_paths_single_file_degrades_to_directory_playlist(tmp_path: Path) -> None:
    _write(tmp_path / "a.mkv")
    _write(tmp_path / "b.mkv")
    controller = _controller(tmp_path)
    request = controller.build_request_from_paths([str(tmp_path / "a.mkv")])
    assert [item.title for item in request.playlist] == ["a", "b"]
    assert request.clicked_index == 0


def test_build_request_from_paths_multiple_inputs_keep_order_without_siblings(tmp_path: Path) -> None:
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    _write(folder_a / "a1.mkv")
    _write(folder_a / "a2.mkv")
    _write(folder_b / "b1.mkv")
    _write(tmp_path / "loose.mp4")
    controller = _controller(tmp_path)
    request = controller.build_request_from_paths([str(folder_a / "a2.mkv"), str(folder_b), str(tmp_path / "loose.mp4")])
    # 多入口:多路径按给定展开,单文件不再掺入兄弟文件
    assert [item.title for item in request.playlist] == ["a2", "b1", "loose"]
    assert request.clicked_index == 0


def test_build_request_from_paths_all_rejected_raises(tmp_path: Path) -> None:
    playlist_file = _write(tmp_path / "list.m3u")
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_paths([str(playlist_file)])


def test_build_request_from_path_falls_back_to_single_item_when_directory_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 文件本身可播但目录列不出来(如权限):collect_media_files 吞掉 OSError 返回空,
    # 请求退化为只播这一个,而不是拒绝播放。
    video = _write(tmp_path / "solo.mp4")
    monkeypatch.setattr(
        "atv_player.controllers.local_media_controller.collect_media_files",
        lambda directory: [],
    )
    controller = _controller(tmp_path)
    request = controller.build_request_from_path(video)
    assert [item.url for item in request.playlist] == [str(video)]
    assert request.clicked_index == 0


def test_history_callbacks_survive_absent_repository(tmp_path: Path) -> None:
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([]))
    request = controller.build_request_from_path(_write(tmp_path / "movie.mp4"))
    assert request.playback_history_loader is None
    assert request.playback_history_saver is None


def test_search_items_scoped_to_category_directory(tmp_path: Path) -> None:
    root = tmp_path / "library"
    _write(root / "alpha" / "Alpha.mkv")
    _write(root / "beta" / "Alpha.mkv")
    controller = _controller(root)
    items, _page_count = controller.search_items("alpha", 1, category_id=str(root / "alpha"))
    assert [item.vod_name for item in items] == ["Alpha.mkv"]


# ── 海报墙(作品识别 + 缓存优先元数据) ────────────────────────────────────


class _RecordingWorkMetadata:
    """元数据入口替身:记录调用,enrich 只给有"缓存"的作品填海报。"""

    def __init__(self, cached: dict[str, str] | None = None) -> None:
        self.cached = cached or {}
        self.enriched: list[str] = []
        self.hydrated: list[str] = []
        self.detail_calls: list[str] = []

    def enrich_cached(self, item):
        self.enriched.append(item.vod_id)
        poster = self.cached.get(item.vod_id)
        if poster:
            item.vod_pic = poster
            item.vod_name = f"《{item.vod_name}》"

    def detail_identity(self, item):
        self.detail_calls.append(item.vod_id)
        if item.vod_id in self.cached:
            return ("tv", "12345")
        return None

    def hydrate(self, item):
        self.hydrated.append(item.vod_id)
        return item


def _poster_controller(tmp_path: Path, work_metadata=None) -> LocalMediaController:
    return LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"),
        work_metadata=work_metadata,
    )


def test_poster_wall_treats_directories_with_media_as_works(tmp_path: Path) -> None:
    _write(tmp_path / "Show.S01" / "Show.S01E01.mkv")
    _write(tmp_path / "Show.S01" / "Show.S01E02.mkv")
    _write(tmp_path / "Movie.2019.1080p" / "Movie.2019.1080p.mkv")
    _write(tmp_path / "Standalone.2020.mkv")
    (tmp_path / "empty").mkdir()
    (tmp_path / "shell" / "nested").mkdir(parents=True)  # 只有子目录的壳,不进海报墙

    items, page_count = _poster_controller(tmp_path).load_items(str(tmp_path), 1)

    # 目录名经 release_parser 解析:点分隔转空格,裸 "S01" 不是季标记(只有 SxxExx 才是)会留下
    assert [item.vod_name for item in items] == ["Movie", "Show S01", "Standalone"]
    assert [item.vod_tag for item in items] == ["work", "work", "file"]
    assert [item.vod_year for item in items] == ["2019", "", "2020"]
    # 多集目录标集数+电视剧;单文件目录是电影,不标"1 集"
    assert items[1].vod_remarks == "2 集" and items[1].type_name == "电视剧"
    assert items[0].vod_remarks == "" and items[0].type_name == ""
    assert items[2].type_name == "电影"
    assert page_count == 1


def test_poster_wall_prefers_directory_poster_file(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "poster.jpg")
    _write(tmp_path / "Show" / "e01.mkv")
    items, _ = _poster_controller(tmp_path).load_items(str(tmp_path), 1)
    assert items[0].vod_pic == str(tmp_path / "Show" / "poster.jpg")


def test_poster_wall_enriches_from_cache_without_metadata_backend(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Show"): "http://img/poster.jpg"})
    items, _ = _poster_controller(tmp_path, work_metadata=metadata).load_items(str(tmp_path), 1)
    assert items[0].vod_pic == "http://img/poster.jpg"
    assert items[0].vod_name == "《Show》"
    assert metadata.enriched == [str(tmp_path / "Show")]


def test_poster_wall_works_without_metadata_backend(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    items, _ = _poster_controller(tmp_path).load_items(str(tmp_path), 1)
    assert items[0].vod_pic == ""
    controller = _poster_controller(tmp_path)
    assert controller.work_needs_scrape(items[0]) is False
    assert controller.scrape_work(items[0]) is None
    assert controller.work_detail_identity(items[0]) is None


def test_poster_wall_scrape_queue_based_on_nfo_not_card_looks(tmp_path: Path) -> None:
    """排队看"本地有没有 nfo",不看卡片有没有图。

    回归:曾按"有海报+有详情身份就不刮"判定,缓存命中的作品永远不排进队列,
    nfo 和 poster 永远不落盘。
    """
    _write(tmp_path / "Cached" / "e01.mkv")
    _write(tmp_path / "Bare" / "e01.mkv")
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Cached"): "http://img/c.jpg"})
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"), work_metadata=metadata
    )
    items, _ = controller.load_items(str(tmp_path), 1)
    by_name = {item.vod_name.strip("《》"): item for item in items}

    # 缓存已有海报的作品也要排(为了落盘);光着的更要排
    assert by_name["Cached"].vod_pic == "http://img/c.jpg"
    assert controller.work_needs_scrape(by_name["Cached"]) is True
    assert controller.work_needs_scrape(by_name["Bare"]) is True

    # 刮一次(成功失败都算)就不再排,防止看一页刮一页死循环
    assert controller.scrape_work(by_name["Bare"]) is by_name["Bare"]
    assert metadata.hydrated == [str(tmp_path / "Bare")]
    assert controller.work_needs_scrape(by_name["Bare"]) is False
    assert controller.scrape_work(by_name["Bare"]) is None  # 不重复刮

    # 手动刷新清掉记忆,又能再试(这条测试没开落盘,所以磁盘上没 nfo)
    controller.reset_scrape_memory()
    assert controller.work_needs_scrape(by_name["Bare"]) is True


def test_scrape_with_write_back_on_lands_nfo_then_never_scrapes_again(tmp_path: Path) -> None:
    """开落盘时:刮成功 → nfo 落盘 → 从此"本地已整理"不再刮;删掉 nfo 又会排。"""
    _write(tmp_path / "Show" / "e01.mkv")
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"),
        work_metadata=_HydratingMetadata(),
        write_back_enabled_loader=lambda: True,
    )
    items, _ = controller.load_items(str(tmp_path), 1)
    work = items[0]
    assert controller.work_needs_scrape(work) is True
    assert controller.scrape_work(work) is not None
    assert (tmp_path / "Show" / "movie.nfo").is_file()

    controller.reset_scrape_memory()
    assert controller.work_needs_scrape(work) is False  # 有 nfo 就永不刮
    (tmp_path / "Show" / "movie.nfo").unlink()
    assert controller.work_needs_scrape(work) is True  # 删掉 nfo 又会排


def test_poster_wall_detail_identity_only_with_tmdb_record(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Show"): "http://img/s.jpg"})
    controller = _poster_controller(tmp_path, work_metadata=metadata)
    items, _ = controller.load_items(str(tmp_path), 1)
    assert controller.work_detail_identity(items[0]) == ("tv", "12345")


def test_poster_wall_search_matches_raw_and_scraped_titles(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    _write(tmp_path / "别的剧" / "e01.mkv")
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Show"): "http://img/s.jpg"})
    controller = _poster_controller(tmp_path, work_metadata=metadata)
    assert [i.vod_name for i in controller.search_items("show", 1)[0]] == ["《Show》"]  # 原始目录名
    assert [i.vod_name for i in controller.search_items("《show》", 1)[0]] == ["《Show》"]  # 刮削后的标题
    assert controller.search_items("别的", 1)[0][0].vod_tag == "work"


def test_folder_drill_down_always_uses_directory_listing(tmp_path: Path) -> None:
    # 海报墙下钻进作品目录后看的是文件列表,不再把里面的子目录当作品
    _write(tmp_path / "Show" / "Season 1" / "e01.mkv")
    controller = _poster_controller(tmp_path)
    items, _ = controller.load_folder_items(str(tmp_path / "Show"), 1)
    assert [item.vod_tag for item in items] == ["folder"]
    assert items[0].vod_id == str(tmp_path / "Show" / "Season 1")


def test_browse_view_still_lists_folders(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "browse"))
    items, _ = controller.load_items(str(tmp_path), 1)
    assert [item.vod_tag for item in items] == ["folder"]


# ── 刮削结果落盘(nfo + poster)与 nfo 读盘 ─────────────────────────────


class _HydratingMetadata(_RecordingWorkMetadata):
    """hydrate 给作品填上刮削结果(海报 URL、简介、TMDB ID)。"""

    def hydrate(self, item):
        self.hydrated.append(item.vod_id)
        item.vod_pic = "http://img/poster.jpg"
        item.vod_content = "刮出来的简介"
        item.vod_remarks = "8.7"
        from atv_player.models import PlaybackDetailField
        item.detail_fields = [PlaybackDetailField("TMDB ID", "42")]
        return item


def test_scrape_work_writes_nfo_and_poster_when_enabled(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    _write(tmp_path / "Show" / "e02.mkv")
    downloaded: list[str] = []
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"),
        work_metadata=_HydratingMetadata(),
        poster_loader=lambda url: downloaded.append(url) or b"poster-bytes",
        write_back_enabled_loader=lambda: True,
    )
    items, _ = controller.load_items(str(tmp_path), 1)
    controller.scrape_work(items[0])

    nfo = tmp_path / "Show" / "tvshow.nfo"
    assert nfo.is_file() and "<tvshow>" in nfo.read_text(encoding="utf-8")
    assert "刮出来的简介" in nfo.read_text(encoding="utf-8")
    assert 'type="tmdb"' in nfo.read_text(encoding="utf-8")
    assert (tmp_path / "Show" / "poster.jpg").read_bytes() == b"poster-bytes"
    assert downloaded == ["http://img/poster.jpg"]


def test_scrape_work_write_back_disabled_writes_nothing(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"),
        work_metadata=_HydratingMetadata(),
        poster_loader=lambda url: b"poster-bytes",
        write_back_enabled_loader=lambda: False,
    )
    items, _ = controller.load_items(str(tmp_path), 1)
    controller.scrape_work(items[0])
    assert not (tmp_path / "Show" / "movie.nfo").exists()
    assert not (tmp_path / "Show" / "poster.jpg").exists()
    # 没有开关读取器时默认不写(别在没人同意的情况下往用户目录里写文件)
    bare = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"))
    assert bare.write_back_enabled() is False


def test_existing_nfo_is_used_before_scraping(tmp_path: Path) -> None:
    # Kodi/Jellyfin 已经整理过的库:目录里有 nfo 就直接读,不用等刮削
    _write(tmp_path / "Oldboy" / "Oldboy.mkv")
    _write(
        tmp_path / "Oldboy" / "movie.nfo",
        '<movie><title>老男孩</title><year>2003</year><plot>被囚禁十五年</plot>'
        '<rating>8.4</rating><actor><name>崔岷植</name></actor></movie>',
    )
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"))
    items, _ = controller.load_items(str(tmp_path), 1)
    work = items[0]
    assert work.vod_name == "老男孩" and work.vod_year == "2003"  # nfo 标题盖过目录名猜的
    assert work.vod_content == "被囚禁十五年" and work.vod_remarks == "8.4"
    assert work.local_query_title == "Oldboy"  # 查询锚不变,刮削缓存仍按原始名


def test_broken_nfo_does_not_break_listing(tmp_path: Path) -> None:
    _write(tmp_path / "Broken" / "Broken.mkv")
    _write(tmp_path / "Broken" / "movie.nfo", "<movie><title>nope")
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"))
    items, _ = controller.load_items(str(tmp_path), 1)
    assert items[0].vod_name == "Broken"


def test_session_request_carries_write_back_callback(tmp_path: Path) -> None:
    """播放窗口"应用刮削结果"时调请求上的回调:本地会话才带,nfo 落盘不打断应用。"""
    _write(tmp_path / "Show" / "e01.mkv")
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"),
        write_back_enabled_loader=lambda: True,
    )
    request = controller.build_request_from_path(tmp_path / "Show" / "e01.mkv")
    assert callable(request.local_metadata_writer)
    applied = VodItem(
        vod_id=str(tmp_path / "Show"), vod_name="手动纠正的标题", path=str(tmp_path / "Show"),
        vod_content="手动选的简介",
    )
    request.local_metadata_writer(applied)
    assert "手动纠正的标题" in (tmp_path / "Show" / "movie.nfo").read_text(encoding="utf-8")
    # 远端来源的会话不带回调(没有本地路径可写)
    remote = LocalMediaController(config_loader=lambda: _FakeConfig([], "poster"))
    assert remote.build_request_from_path(_write(tmp_path / "loose.mp4")).local_metadata_writer is not None
    assert remote.write_back_work(VodItem(vod_id="tmdb:tv:1", vod_name="x")) == (None, None)


def test_existing_nfo_means_never_scrape_and_wins_over_cache(tmp_path: Path) -> None:
    """回归:有 nfo 的作品每次进海报墙都重新刮削。nfo 存在 = 本地已整理,不再刮、
    也不拿缓存里的标题盖掉 nfo 的。"""
    _write(tmp_path / "Show" / "e01.mkv")
    _write(tmp_path / "Show" / "e02.mkv")
    _write(
        tmp_path / "Show" / "tvshow.nfo",
        '<tvshow><title>nfo 里的标题</title><year>2008</year>'
        '<uniqueid type="tmdb" default="true">1396</uniqueid></tvshow>',
    )
    # 缓存里有另一套结果(标题不同),不该盖过 nfo
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Show"): "http://img/cached.jpg"})
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"), work_metadata=metadata)
    items, _ = controller.load_items(str(tmp_path), 1)
    work = items[0]

    assert work.vod_name == "nfo 里的标题" and work.vod_year == "2008"
    assert work.vod_pic == ""  # 缓存 enrich 被跳过
    assert "Show" not in metadata.enriched
    # 不排刮削队列;重复进页面(重新 load)也不排
    assert controller.work_needs_scrape(work) is False
    items2, _ = controller.load_items(str(tmp_path), 1)
    assert controller.work_needs_scrape(items2[0]) is False
    assert controller.scrape_work(work) is None  # 直接调也不刮
    assert metadata.hydrated == []
    # 详情身份直接从 nfo 读,不翻缓存
    assert controller.work_detail_identity(work) == ("tv", "1396")


def test_nfo_written_by_player_window_stops_scraping_on_same_page(tmp_path: Path) -> None:
    """播放窗口"应用结果"写了 nfo 后,同一页卡片(没重新 load)也不再排队。"""
    _write(tmp_path / "Show" / "e01.mkv")
    _write(tmp_path / "Show" / "e02.mkv")
    metadata = _RecordingWorkMetadata()
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"), work_metadata=metadata)
    items, _ = controller.load_items(str(tmp_path), 1)
    work = items[0]
    assert controller.work_needs_scrape(work) is True  # 还没 nfo

    _write(tmp_path / "Show" / "tvshow.nfo", "<tvshow><title>X</title></tvshow>")
    assert controller.work_needs_scrape(work) is False  # 磁盘上有了,查得到


def test_no_nfo_enriches_from_cache_and_still_queues_for_write_back(tmp_path: Path) -> None:
    _write(tmp_path / "Show" / "e01.mkv")
    metadata = _RecordingWorkMetadata(cached={str(tmp_path / "Show"): "http://img/c.jpg"})
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)], "poster"), work_metadata=metadata)
    items, _ = controller.load_items(str(tmp_path), 1)
    work = items[0]
    assert work.vod_pic == "http://img/c.jpg" and metadata.enriched  # 没有 nfo 才走缓存
    # 缓存有图也照样排队:这一遍是为了把 nfo/poster 落盘
    assert controller.work_needs_scrape(work) is True
