from __future__ import annotations

from dataclasses import replace

import pytest

from atv_player.cache_management import CACHE_CATEGORIES
from atv_player.controllers.history_controller import HistoryController
from atv_player.controllers.player_controller import PlayerController, PlayerSession
from atv_player.local_playback_history import LocalPlaybackHistoryRepository
from atv_player.manga import is_manga_session, is_manga_vod, is_pics_url, parse_pics_url
from atv_player.models import HistoryRecord, PlayItem, VodItem
from atv_player.playback_sync_service import PlaybackHistorySyncService
from atv_player.plugins.controller import SpiderPluginController
from atv_player.ui.history_page import HistoryPage
from tests.test_playback_sync_service import FakeApi, FakeRepository, _record

# ── pics:// 协议 ──────────────────────────────────────────────────────────


def test_parse_pics_url_splits_pages_and_drops_blanks() -> None:
    value = "pics://https://img.example/1.jpg&& https://img.example/2.jpg &&&&https://img.example/3.jpg"

    assert parse_pics_url(value) == [
        "https://img.example/1.jpg",
        "https://img.example/2.jpg",
        "https://img.example/3.jpg",
    ]
    assert is_pics_url("PICS://https://img.example/1.jpg")
    assert parse_pics_url("PICS://https://img.example/1.jpg") == ["https://img.example/1.jpg"]


@pytest.mark.parametrize("value", ["https://img.example/1.jpg", "pics://", "", None, 42])
def test_parse_pics_url_returns_empty_for_non_pics_or_pageless_input(value) -> None:
    assert parse_pics_url(value) == []


def test_is_manga_session_matches_tagged_vod_or_resolved_pages() -> None:
    assert is_manga_vod(VodItem(vod_id="m1", vod_name="漫画", vod_tag="manga"))
    assert not is_manga_vod(VodItem(vod_id="v1", vod_name="剧", vod_tag="folder"))
    assert not is_manga_session(None)

    tagged = PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="漫画", vod_tag="manga"),
        playlist=[PlayItem(title="第1话", url="")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    late_detected = PlayerSession(
        vod=VodItem(vod_id="m2", vod_name="未声明"),
        playlist=[PlayItem(title="第1话", url="", manga_pages=["https://img.example/1.jpg"])],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    plain = PlayerSession(
        vod=VodItem(vod_id="v1", vod_name="剧"),
        playlist=[PlayItem(title="第1集", url="https://media.example/1.m3u8")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )

    assert is_manga_session(tagged)
    assert is_manga_session(late_detected)
    assert not is_manga_session(plain)


# ── 插件控制器 ────────────────────────────────────────────────────────────


class MangaSpider:
    def __init__(self) -> None:
        self.player_calls: list[tuple[str, str]] = []

    def homeContent(self, filter):
        return {"class": [{"type_id": "hot", "type_name": "热门"}], "list": []}

    def detailContent(self, ids):
        return {
            "list": [
                {
                    "vod_id": ids[0],
                    "vod_name": "测试漫画",
                    "vod_tag": "manga",
                    "vod_play_from": "单行本$$$番外",
                    "vod_play_url": "第1话$c1#第2话$c2$$$番外1话$e1",
                }
            ]
        }

    def categoryContent(self, tid, pg, filter, extend):
        return {
            "list": [{"vod_id": "/comic/demo", "vod_name": "测试漫画", "vod_pic": "cover", "vod_tag": "manga"}],
            "page": pg,
            "pagecount": 1,
            "total": 1,
        }

    def playerContent(self, flag, id, vipFlags):
        self.player_calls.append((flag, id))
        if id == "c2":
            return {"parse": 0, "url": "pics:// && "}
        return {
            "parse": 0,
            "url": f"pics://https://img.example/{id}-1.jpg&&https://img.example/{id}-2.jpg",
            "header": {"Referer": "https://manga.example/"},
        }


def test_controller_resolves_pics_url_into_manga_pages() -> None:
    spider = MangaSpider()
    controller = SpiderPluginController(spider, plugin_name="拷贝漫画", search_enabled=False)

    request = controller.build_request("/comic/demo")
    item = request.playlist[0]

    assert is_manga_vod(request.vod)
    assert [chapter.title for chapter in request.playlist] == ["第1话", "第2话"]
    assert request.playback_loader is not None
    assert request.playback_loader(item) is None
    assert item.manga_pages == ["https://img.example/c1-1.jpg", "https://img.example/c1-2.jpg"]
    assert item.url == ""  # 图片页不能留在 url 上,否则会被当成媒体地址送进播放器
    assert item.headers == {"Referer": "https://manga.example/"}

    # 已解析过的章节再次进入不再调 playerContent
    request.playback_loader(item)
    assert spider.player_calls == [("单行本", "c1")]


def test_controller_rejects_pics_url_without_pages() -> None:
    controller = SpiderPluginController(MangaSpider(), plugin_name="拷贝漫画", search_enabled=False)
    request = controller.build_request("/comic/demo")
    blank = request.playlist[1]

    assert blank.title == "第2话"
    with pytest.raises(ValueError, match="插件未返回漫画图片"):
        request.playback_loader(blank)
    assert blank.manga_pages == []


def test_controller_keeps_manga_tag_on_list_items() -> None:
    controller = SpiderPluginController(MangaSpider(), plugin_name="拷贝漫画", search_enabled=False)

    items, _total = controller.load_items("hot", 1)

    assert items[0].vod_tag == "manga"
    assert is_manga_vod(items[0])


# ── 进度:只落本地 ─────────────────────────────────────────────────────────


def _manga_session() -> PlayerSession:
    return PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag="manga"),
        playlist=[
            PlayItem(title="第1话", url="", play_id="c1", index=0),
            PlayItem(title="第2话", url="", play_id="c2", index=1),
        ],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="plugin",
        source_key="7",
    )


def test_report_manga_progress_writes_local_only_history() -> None:
    saved: list[dict] = []
    reported: list[tuple] = []
    session = _manga_session()
    session.playback_history_saver = saved.append
    session.playback_progress_reporter = lambda *args: reported.append(args)

    PlayerController(object()).report_manga_progress(session, current_index=1, page_index=3, page_count=12)

    assert reported == []  # 不上报追剧/远端进度
    assert len(saved) == 1
    payload = saved[0]
    assert payload["noSync"] is True
    assert payload["key"] == "m1"
    assert payload["episode"] == 1
    assert payload["episodeUrl"] == "c2@0@1"
    assert payload["vodRemarks"] == "第2话"
    assert payload["position"] == 3000  # 单位是页
    assert payload["duration"] == 12000
    assert payload["speed"] == 1.0


def test_report_manga_progress_ignores_out_of_range_chapter() -> None:
    saved: list[dict] = []
    session = _manga_session()
    session.playback_history_saver = saved.append

    PlayerController(object()).report_manga_progress(session, current_index=9, page_index=0, page_count=3)

    assert saved == []


def test_video_progress_payload_never_sets_no_sync() -> None:
    saved: list[dict] = []
    session = PlayerSession(
        vod=VodItem(vod_id="v1", vod_name="剧"),
        playlist=[PlayItem(title="第1集", url="https://media.example/1.m3u8", play_id="p1")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    session.playback_history_saver = saved.append

    PlayerController(object()).report_progress(
        session, 0, 1000, 1.0, 0, 0, False, duration_seconds=1200
    )

    assert "noSync" not in saved[0]
    assert saved[0]["position"] == 1_000_000
    assert saved[0]["duration"] == 1_200_000


def test_create_session_resumes_manga_chapter_and_page_from_history() -> None:
    history = HistoryRecord(
        id=0,
        key="m1",
        vod_name="测试漫画",
        vod_pic="",
        vod_remarks="第2话",
        episode=1,
        episode_url="c2@0@1",
        position=3375,
        opening=0,
        ending=0,
        speed=1.0,
        create_time=1,
        no_sync=True,
    )

    session = PlayerController(object()).create_session(
        VodItem(vod_id="m1", vod_name="测试漫画", vod_tag="manga"),
        _manga_session().playlist,
        clicked_index=0,
        playback_history_loader=lambda: history,
    )

    assert session.start_index == 1
    assert session.start_position_seconds == 3  # 即续读页下标
    assert session.manga_page_fraction == 0.375
    saved = []
    session.playback_history_saver = saved.append
    PlayerController(object()).report_manga_progress(session, 1, 3, 12, session.manga_page_fraction)
    assert saved[0]["position"] == 3375


# ── 本地历史库 ────────────────────────────────────────────────────────────


def _save(repo: LocalPlaybackHistoryRepository, vod_id: str, *, no_sync: bool) -> None:
    payload = {"vodName": vod_id, "episode": 1, "position": 3000, "duration": 9000, "createTime": 5}
    if no_sync:
        payload["noSync"] = True
    repo.save_history("spider_plugin", vod_id, payload, source_key="7", source_name="拷贝漫画")


def test_history_repository_round_trips_no_sync(tmp_path) -> None:
    repo = LocalPlaybackHistoryRepository(tmp_path / "app.db")
    _save(repo, "manga", no_sync=True)
    _save(repo, "video", no_sync=False)

    listed = {record.key: record for record in repo.list_histories()}
    assert listed["manga"].no_sync is True
    assert listed["video"].no_sync is False
    assert listed["manga"].position == 3000
    assert listed["manga"].create_time == 5
    assert listed["manga"].source_plugin_id == 7
    assert repo.get_history("spider_plugin", "manga", source_key="7").no_sync is True


def test_history_repository_bulk_deletes_keep_no_sync_records(tmp_path) -> None:
    repo = LocalPlaybackHistoryRepository(tmp_path / "app.db")
    _save(repo, "manga", no_sync=True)
    _save(repo, "video", no_sync=False)

    assert repo.delete_all_histories(0) == [("spider_plugin", "7", "video")]
    assert [record.key for record in repo.list_histories()] == ["manga"]

    _save(repo, "video", no_sync=False)
    assert repo.delete_site_history("spider_plugin", "7", 0) == [("spider_plugin", "7", "video")]
    assert [record.key for record in repo.list_histories()] == ["manga"]

    # 用户在本机显式删除仍然生效
    repo.delete_history("spider_plugin", "manga", "7")
    assert repo.list_histories() == []


def test_history_repository_migrates_old_table_without_no_sync(tmp_path) -> None:
    import sqlite3

    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE media_playback_history (
            account_namespace TEXT NOT NULL DEFAULT '', source_kind TEXT NOT NULL,
            source_key TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '',
            vod_id TEXT NOT NULL, vod_name TEXT NOT NULL DEFAULT '', vod_pic TEXT NOT NULL DEFAULT '',
            vod_remarks TEXT NOT NULL DEFAULT '', episode INTEGER NOT NULL DEFAULT 0,
            episode_url TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0,
            duration INTEGER NOT NULL DEFAULT 0, opening INTEGER NOT NULL DEFAULT 0,
            ending INTEGER NOT NULL DEFAULT 0, speed REAL NOT NULL DEFAULT 1.0,
            playlist_index INTEGER NOT NULL DEFAULT 0, source_group_index INTEGER NOT NULL DEFAULT 0,
            source_index INTEGER NOT NULL DEFAULT 0, source_subgroup_index INTEGER NOT NULL DEFAULT 0,
            source_subgroup_name TEXT NOT NULL DEFAULT '', drive_dir_id TEXT NOT NULL DEFAULT '',
            drive_share_key TEXT NOT NULL DEFAULT '', drive_path TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (account_namespace, source_kind, source_key, vod_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO media_playback_history(source_kind, source_key, vod_id, vod_name, position, updated_at)"
        " VALUES ('browse', '', 'v1', '旧记录', 7000, 9)"
    )
    conn.commit()
    conn.close()

    records = LocalPlaybackHistoryRepository(db_path).list_histories()

    assert [(record.key, record.no_sync, record.position, record.create_time) for record in records] == [
        ("v1", False, 7000, 9)
    ]


# ── 多端同步:漫画进度不参与 ───────────────────────────────────────────────


def test_playback_sync_push_skips_no_sync_records() -> None:
    manga = replace(_record(key="manga", source_kind="spider_plugin", source_key="copymanga", updated_at=300, position=5000), no_sync=True)
    video = _record(key="video", source_kind="emby", updated_at=100)
    api = FakeApi()
    service = PlaybackHistorySyncService(api, FakeRepository([manga, video]))

    service._push()

    assert [[payload["vodId"] for payload in batch] for batch in api.pushed] == [["video"]]


def test_history_delete_skips_sync_tombstone_for_no_sync_record(tmp_path) -> None:
    repo = LocalPlaybackHistoryRepository(tmp_path / "app.db")
    _save(repo, "manga", no_sync=True)
    _save(repo, "video", no_sync=False)
    controller = HistoryController(None, repo)
    records = {record.key: record for record in repo.list_histories()}

    controller.delete_one(records["manga"])
    assert [record.key for record in repo.list_histories()] == ["video"]
    assert repo.list_pending_deletions() == []

    controller.delete_one(records["video"])
    assert repo.list_histories() == []
    assert [identity[:3] for identity in repo.list_pending_deletions()] == [("spider_plugin", "7", "video")]


def test_history_page_shows_pages_instead_of_time_for_no_sync_record(qtbot) -> None:
    page = HistoryPage(HistoryController(None))
    qtbot.addWidget(page)

    manga = replace(_record(key="manga", updated_at=1, position=3000), no_sync=True, duration=12000)
    video = _record(key="video", updated_at=1, position=125_000)

    assert page._format_progress(manga) == "4/12 页"
    assert page._format_progress(replace(manga, duration=0)) == "4 页"
    assert page._format_progress(video) == "02:05"


def test_manga_page_cache_is_a_managed_cache_category() -> None:
    assert any(category.id == "manga" and category.relative_paths == ("manga",) for category in CACHE_CATEGORIES)
