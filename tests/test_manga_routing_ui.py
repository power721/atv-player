"""主窗口对漫画会话的路由:占位/真实会话分流、两类窗口互换、兜底移交、恢复。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal

import atv_player.ui.main_window as main_window_module
from atv_player.controllers.player_controller import PlayerController, PlayerSession
from atv_player.manga import MANGA_VOD_TAG
from atv_player.models import AppConfig, HistoryRecord, OpenPlayerRequest, PlayItem, VodItem
from atv_player.ui.main_window import MainWindow
from atv_player.ui.manga_page_loader import MangaPageLoader
from atv_player.ui.manga_window import MangaWindow
from tests.test_main_window_ui import (
    FakeFavoritesController,
    FakeHeatController,
    FakeSpiderController,
    FakeStaticController,
)
from tests.test_manga_window_ui import FakeGet, FakePageLoader, GatedPlaybackLoader, _png_bytes, make_session, pages_of


class StubPlayerWindow(QObject):
    """只保留 PlayerWindow 与路由相关的行为:会话在身时 close() = 回主界面(隐藏),不是销毁。"""

    closed_to_main = Signal()
    global_search_requested = Signal(str)
    manga_handoff_requested = Signal()

    def __init__(self, controller, config, save_config, **kwargs) -> None:
        super().__init__()
        self.controller = controller
        self.config = config
        self.session = None
        self.opened: list[object] = []
        self.logs: list[str] = []
        self.hidden = True

    def open_session(self, session, start_paused: bool = False) -> None:
        self.session = session
        self.opened.append(session)

    def append_status_log(
        self,
        message: str,
        *,
        subject_vod_id: str = "",
        subject_vod_name: str = "",
    ) -> None:
        self.logs.append(message)

    def show(self) -> None:
        self.hidden = False

    def hide(self) -> None:
        self.hidden = True

    def isVisible(self) -> bool:
        return not self.hidden

    def raise_(self) -> None:
        return None

    def activateWindow(self) -> None:
        return None

    def close(self) -> bool:
        if self.session is not None:
            self.hide()
            self.closed_to_main.emit()
        return True


class StubMangaWindow(main_window_module.MangaWindow):
    def __init__(self, controller, config=None, save_config=None, **kwargs) -> None:
        super().__init__(controller, config, save_config, page_loader=FakePageLoader(), **kwargs)


class RecordingFavoritesController(FakeFavoritesController):
    """按 (来源, 密钥, vod_id) 记住收藏了什么:阅读窗口的图标状态要从这里读回来。"""

    def __init__(self) -> None:
        super().__init__()
        self.saved: set[tuple[str, str, str]] = set()

    def is_favorited(self, *, source_kind: str, source_key: str, vod_id: str) -> bool:
        return (source_kind, source_key, vod_id) in self.saved

    def add_favorite(self, payload: dict[str, object]) -> None:
        super().add_favorite(payload)
        self.saved.add((str(payload["source_kind"]), str(payload["source_key"]), str(payload["vod_id"])))

    def remove_favorite(self, records) -> None:
        super().remove_favorite(records)
        for record in records:
            self.saved.discard((record.source_kind, record.source_key, record.vod_id))


class RecordingPlayerController(PlayerController):
    """真实的 create_session(产出 PlayerSession),但不读本地历史,并记录漫画进度上报。"""

    def __init__(self) -> None:
        super().__init__(object())
        self.manga_reports: list[tuple[str, int, int, int]] = []

    def create_session(self, *args, **kwargs):
        kwargs["use_local_history"] = False
        kwargs["restore_history"] = False
        return super().create_session(*args, **kwargs)

    def report_manga_progress(self, session, current_index, page_index, page_count, page_fraction=0.0) -> None:
        self.manga_reports.append((session.vod.vod_id, current_index, page_index, page_count))


class MangaPluginController(FakeSpiderController):
    def __init__(self, *, tag_list: bool = True, tag_detail: bool = True) -> None:
        super().__init__("拷贝漫画")
        self.tag_list = tag_list
        self.tag_detail = tag_detail

    def build_request(self, vod_id: str) -> OpenPlayerRequest:
        self.open_calls.append(vod_id)
        return OpenPlayerRequest(
            vod=VodItem(vod_id=vod_id, vod_name="测试漫画", vod_tag=MANGA_VOD_TAG if self.tag_detail else ""),
            playlist=[PlayItem(title="第1话", url="", vod_id="c1", play_id="c1", manga_pages=pages_of("c1"))],
            clicked_index=0,
            source_mode="detail",
            source_vod_id=vod_id,
        )


def make_main_window(
    qtbot, monkeypatch, favorites_controller=None, spider_plugins=None, **config_kwargs
) -> tuple[MainWindow, AppConfig, RecordingPlayerController]:
    monkeypatch.setattr(main_window_module, "PlayerWindow", StubPlayerWindow)
    monkeypatch.setattr(main_window_module, "MangaWindow", StubMangaWindow)
    config = AppConfig(**config_kwargs)
    player_controller = RecordingPlayerController()
    extra: dict[str, object] = {}
    if favorites_controller is not None:
        extra["favorites_controller"] = favorites_controller
    if spider_plugins is not None:
        extra["spider_plugins"] = spider_plugins
    window = MainWindow(
        douban_controller=FakeStaticController(),
        telegram_controller=FakeStaticController(),
        live_controller=FakeStaticController(),
        emby_controller=FakeStaticController(),
        jellyfin_controller=FakeStaticController(),
        browse_controller=FakeStaticController(),
        history_controller=FakeStaticController(),
        player_controller=player_controller,
        config=config,
        save_config=lambda: None,
        **extra,
    )
    qtbot.addWidget(window)
    return window, config, player_controller


def _video_request() -> OpenPlayerRequest:
    return OpenPlayerRequest(
        vod=VodItem(vod_id="v1", vod_name="剧"),
        playlist=[PlayItem(title="第1集", url="https://media.example/1.m3u8")],
        clicked_index=0,
        source_kind="plugin",
        source_key="plugin-2",
        source_mode="detail",
        source_vod_id="v1",
    )


def _manga_placeholder() -> OpenPlayerRequest:
    return OpenPlayerRequest(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag=MANGA_VOD_TAG),
        playlist=[],
        clicked_index=0,
        source_kind="plugin",
        source_key="plugin-1",
        source_vod_id="m1",
        is_placeholder=True,
    )


def _real_session_arrives(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(
        lambda: window.manga_window is not None
        and window.manga_window.session is not None
        and not window.manga_window.session.is_placeholder,
        timeout=3000,
    )


def test_tagged_list_item_opens_manga_window_without_ever_creating_player_window(qtbot, monkeypatch) -> None:
    window, config, player_controller = make_main_window(qtbot, monkeypatch)
    controller = MangaPluginController()
    errors: list[str] = []
    monkeypatch.setattr(window, "show_error", lambda message: errors.append(message))

    window._open_spider_item(controller, "plugin-1", VodItem(vod_id="m1", vod_name="测试漫画", vod_tag=MANGA_VOD_TAG))

    # 占位会话直接进阅读窗口:不先闪播放窗口
    assert window.player_window is None
    assert window.manga_window is not None
    assert window.manga_window.session is not None and window.manga_window.session.is_placeholder
    assert window.config.last_active_window == "manga"
    _real_session_arrives(qtbot, window)

    manga_window = window.manga_window
    assert window.player_window is None
    assert controller.open_calls == ["m1"]
    assert manga_window.title_label.text() == "测试漫画"
    assert manga_window.page_label.text() == "1 / 2"
    assert player_controller.manga_reports == [("m1", 0, 0, 2)]
    assert config.last_active_window == "manga"
    assert (config.last_playback_source, config.last_playback_source_key) == ("plugin", "plugin-1")
    assert (config.last_playback_mode, config.last_playback_vod_id) == ("detail", "m1")
    assert errors == []


def test_manga_reading_progress_history_opens_placeholder_in_manga_window(qtbot, monkeypatch) -> None:
    controller = MangaPluginController()
    window, _config, _player_controller = make_main_window(
        qtbot,
        monkeypatch,
        spider_plugins=[{"id": "plugin-1", "title": "拷贝漫画", "controller": controller, "search_enabled": False}],
    )
    errors: list[str] = []
    monkeypatch.setattr(window, "show_error", lambda message: errors.append(message))

    window.open_history_detail(
        HistoryRecord(
            id=0,
            key="m1",
            vod_name="测试漫画",
            vod_pic="",
            vod_remarks="1 / 2 页",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
            source_kind="spider_plugin",
            source_key="plugin-1",
            no_sync=True,
        )
    )

    # 漫画阅读进度(no_sync 记录)的占位直接进阅读窗口: 不先闪播放窗口
    assert window.player_window is None
    assert window.manga_window is not None
    assert window.manga_window.session is not None and window.manga_window.session.is_placeholder
    _real_session_arrives(qtbot, window)

    assert window.player_window is None
    assert controller.open_calls == ["m1"]
    assert errors == []


@pytest.mark.parametrize("layout", ["single_page", "continuous"])
def test_manga_restart_reads_disk_before_detail_and_keeps_page_during_refresh(
    qtbot, monkeypatch, tmp_path, layout
) -> None:
    window, config, controller = make_main_window(
        qtbot, monkeypatch, manga_reading_layout=layout, last_active_window="manga",
        last_playback_source="plugin", last_playback_source_key="7", last_playback_vod_id="m1",
    )
    urls = pages_of("c2", 4)
    chapters = (("c1", "第1话"), ("c2", "第2话"))
    image = _png_bytes(300, 2400)
    first_loader = MangaPageLoader(cache_dir=tmp_path, get=FakeGet(dict.fromkeys(urls, image)))
    first = MangaWindow(controller, config, page_loader=first_loader)
    qtbot.addWidget(first)
    first.open_session(make_session(chapters=chapters, resolved=("c2",), pages=4, start_index=1, start_position=1))
    qtbot.waitUntil(lambda: all(first_loader.cached_image(url) is not None for url in urls))
    first._shutdown()
    controller.manga_reports.clear()

    record = HistoryRecord(
        id=0, key="m1", vod_name="测试漫画", vod_pic="", vod_remarks="第2话",
        episode=1, episode_url="c2@0@1", position=1400, duration=4000, opening=0, ending=0,
        speed=1.0, create_time=1, source_kind="spider_plugin", source_key="7", no_sync=True,
    )
    get = FakeGet({})
    fresh = MangaPageLoader(cache_dir=tmp_path, get=get)
    reader = MangaWindow(controller, config, page_loader=fresh)
    monkeypatch.setattr(window, "_create_manga_window", lambda: reader)
    if layout == "single_page":
        window._open_history_placeholder(replace(record, episode_url="other@0@1"))
        assert not reader._pages
        window._open_history_placeholder(replace(record, source_key="8"))
        assert not reader._pages
        window._open_history_placeholder(record)
    else:
        monkeypatch.setattr(window, "_find_restorable_history_record", lambda **kwargs: record)
        window._open_restore_placeholder_if_needed()
    assert reader.session.is_placeholder
    assert reader._page_index == 1
    assert reader.layout_combo.currentData() == layout
    qtbot.waitUntil(lambda: abs(reader._active_view().page_fraction() - 0.4) < 0.005)
    assert not controller.manga_reports
    assert get.calls == []

    gate = GatedPlaybackLoader(page_counts={"c2": 4})
    try:
        reader.open_session(make_session(chapters=chapters, start_index=1, start_position=1, playback_loader=gate))
        qtbot.waitUntil(lambda: gate.calls == ["c2"])
        assert reader._page_index == 1
        reader._turn_page_to(2)
        assert reader._page_index == 2
    finally:
        gate.gate("c2").set()
    qtbot.waitUntil(lambda: reader._pages == urls)
    assert reader._page_index == 2
    assert controller.manga_reports[-1] == ("m1", 1, 2, 4)
    assert get.calls == []


def _favorite_session(vod_id: str = "m1", source_key: str = "plugin-1") -> PlayerSession:
    """真实会话口径的漫画会话:作品 id 与章节条目的 id 故意不同(收藏身份必须是前者)。"""
    return PlayerSession(
        vod=VodItem(vod_id=vod_id, vod_name="测试漫画" if vod_id == "m1" else vod_id, vod_tag=MANGA_VOD_TAG),
        playlist=[PlayItem(title="第1话", url="", vod_id="c1", play_id="c1")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="plugin",
        source_key=source_key,
    )


def test_manga_window_favorite_saves_the_work_of_the_manga_session(qtbot, monkeypatch) -> None:
    favorites = RecordingFavoritesController()
    window, _config, _player_controller = make_main_window(qtbot, monkeypatch, favorites_controller=favorites)
    controller = MangaPluginController()

    window._open_spider_item(controller, "plugin-1", VodItem(vod_id="m1", vod_name="测试漫画", vod_tag=MANGA_VOD_TAG))

    # 详情加载途中(占位会话)没有收藏入口
    manga_window = window.manga_window
    assert manga_window.synopsis_panel.isHidden()
    assert manga_window.favorite_button.isHidden()
    _real_session_arrives(qtbot, window)
    favorite_button = manga_window.favorite_button
    assert window.player_window is None  # 阅读窗口的收藏只认阅读窗口自己的会话
    assert not favorite_button.isHidden()
    assert favorite_button.toolTip() == "加入收藏"

    favorite_button.click()

    assert len(favorites.add_calls) == 1
    payload = favorites.add_calls[0]
    assert payload["vod_id"] == "m1"  # 作品 id,不是章节条目的 c1
    assert payload["source_kind"] == "plugin"
    assert payload["source_key"] == "plugin-1"
    assert payload["latest_vod_name"] == "测试漫画"
    assert favorite_button.property("favorite_active") is True
    assert favorite_button.toolTip() == "取消收藏"

    favorite_button.click()

    assert favorites.saved == set()
    assert [[(record.source_kind, record.source_key, record.vod_id) for record in records] for records in favorites.remove_calls] == [
        [("plugin", "plugin-1", "m1")]
    ]
    assert favorite_button.property("favorite_active") is False
    assert favorite_button.toolTip() == "加入收藏"


def test_manga_window_favorite_does_not_record_a_heat_event(qtbot, monkeypatch) -> None:
    # 热度推荐按影视元数据归并,漫画没有对应的 TMDB/豆瓣身份
    favorites = RecordingFavoritesController()
    heat = FakeHeatController()
    monkeypatch.setattr(main_window_module, "PlayerWindow", StubPlayerWindow)
    monkeypatch.setattr(main_window_module, "MangaWindow", StubMangaWindow)
    window = MainWindow(
        browse_controller=FakeStaticController(),
        history_controller=FakeStaticController(),
        player_controller=RecordingPlayerController(),
        config=AppConfig(),
        favorites_controller=favorites,
        heat_controller=heat,
    )
    qtbot.addWidget(window)

    window._toggle_manga_session_favorite(_favorite_session())

    assert [payload["vod_id"] for payload in favorites.add_calls] == ["m1"]
    assert heat.media_events == []


def test_manga_window_favorite_only_trusts_the_session_it_was_given(qtbot, monkeypatch) -> None:
    # 收藏身份只认传进来的阅读会话:播放窗口身上哪怕还挂着别的会话,也不拿它当漫画的收藏身份
    favorites = RecordingFavoritesController()
    window, _config, _player_controller = make_main_window(qtbot, monkeypatch, favorites_controller=favorites)
    window.player_window = SimpleNamespace(session=_favorite_session("other", "plugin-9"))
    manga_session = _favorite_session()

    assert window._manga_session_is_favorited(manga_session) is False
    window._toggle_manga_session_favorite(manga_session)

    assert [(payload["source_kind"], payload["source_key"], payload["vod_id"]) for payload in favorites.add_calls] == [
        ("plugin", "plugin-1", "m1")
    ]
    assert window._manga_session_is_favorited(manga_session) is True
    assert window._manga_session_is_favorited(_favorite_session("other", "plugin-9")) is False


def test_untagged_list_item_with_tagged_detail_moves_session_from_player_placeholder(qtbot, monkeypatch) -> None:
    window, config, _player_controller = make_main_window(qtbot, monkeypatch)
    controller = MangaPluginController(tag_list=False, tag_detail=True)

    window._open_spider_item(controller, "plugin-1", VodItem(vod_id="m1", vod_name="测试漫画"))

    # 列表项没标记:占位先落在播放窗口
    player_window = window.player_window
    assert player_window is not None
    assert window.manga_window is None
    assert window._session_is_placeholder(player_window.session)
    _real_session_arrives(qtbot, window)

    # 详情带标记:真实会话换到阅读窗口,播放窗口的占位被关掉
    assert window.player_window is None
    assert player_window.hidden
    assert window.manga_window.session.vod.vod_id == "m1"
    assert window.manga_window.page_label.text() == "1 / 2"
    assert config.last_active_window == "manga"


def test_video_session_retires_manga_placeholder_and_opens_player_window(qtbot, monkeypatch) -> None:
    window, config, player_controller = make_main_window(qtbot, monkeypatch)

    window._open_player_immediately(_manga_placeholder())
    manga_window = window.manga_window
    assert window.player_window is None
    assert manga_window.session is not None and manga_window.session.is_placeholder

    request = _video_request()
    session = player_controller.create_session(
        request.vod, request.playlist, 0, source_kind=request.source_kind, source_key=request.source_key
    )
    window._apply_open_player(request, session)

    assert window.manga_window is None
    assert manga_window.isHidden()
    assert window.player_window is not None
    assert window.player_window.session is session
    assert config.last_active_window == "player"
    assert window._last_playback_window_kind == "player"


def test_handoff_moves_live_player_session_with_resolved_pages_to_manga_window(qtbot, monkeypatch) -> None:
    window, config, player_controller = make_main_window(qtbot, monkeypatch)
    request = OpenPlayerRequest(
        vod=VodItem(vod_id="m2", vod_name="未声明漫画"),
        playlist=[PlayItem(title="第1话", url="", vod_id="c1", play_id="c1")],
        clicked_index=0,
        source_kind="plugin",
        source_key="plugin-3",
        source_mode="detail",
        source_vod_id="m2",
    )
    session = player_controller.create_session(
        request.vod, request.playlist, 0, source_kind=request.source_kind, source_key=request.source_key
    )
    window._apply_open_player(request, session)
    player_window = window.player_window
    assert window.manga_window is None

    # 播放窗口解析章节后才出现图片页(插件没声明,只在 playerContent 返回 pics://)
    session.playlist[0].manga_pages = pages_of("c1")
    player_window.manga_handoff_requested.emit()

    manga_window = window.manga_window
    assert window.player_window is None
    assert player_window.hidden
    assert manga_window.session is session  # 同一会话对象,图片页不必重新解析
    assert manga_window.page_label.text() == "1 / 2"
    assert config.last_active_window == "manga"
    # 兜底移交没有新的 request:来源信息沿用该会话打开时记下的
    assert (config.last_playback_source_key, config.last_playback_vod_id) == ("plugin-3", "m2")
    assert player_controller.manga_reports == [("m2", 0, 0, 2)]


def test_handoff_signal_is_ignored_for_plain_video_sessions(qtbot, monkeypatch) -> None:
    window, config, player_controller = make_main_window(qtbot, monkeypatch)
    request = _video_request()
    session = player_controller.create_session(
        request.vod, request.playlist, 0, source_kind=request.source_kind, source_key=request.source_key
    )
    window._apply_open_player(request, session)

    window.player_window.manga_handoff_requested.emit()

    assert window.manga_window is None
    assert window.player_window.session is session
    assert config.last_active_window == "player"


def test_show_or_restore_player_returns_to_manga_window_when_it_was_last_used(qtbot, monkeypatch) -> None:
    window, config, _player_controller = make_main_window(qtbot, monkeypatch)
    window._open_player_immediately(_manga_placeholder())
    manga_window = window.manga_window
    config.last_active_window = "main"  # 用户已回过主界面,阅读窗口仍留着会话

    assert window.show_or_restore_player() is manga_window

    assert config.last_active_window == "manga"
    assert window.isHidden()


def test_restore_placeholder_goes_to_manga_window_when_last_active_was_manga(qtbot, monkeypatch) -> None:
    window, config, player_controller = make_main_window(
        qtbot,
        monkeypatch,
        last_active_window="manga",
        last_playback_source="plugin",
        last_playback_source_key="plugin-1",
        last_playback_mode="detail",
        last_playback_vod_id="m1",
    )

    request = window._build_restore_placeholder_request()

    assert request.vod.vod_tag == MANGA_VOD_TAG
    assert request.initial_log_message == "正在恢复阅读..."
    window._open_restore_placeholder_if_needed()
    assert window.player_window is None
    assert window.manga_window.session is not None and window.manga_window.session.is_placeholder
    assert window.config.last_active_window == "manga"

    # 恢复失败:占位窗口被丢弃,回到主界面
    window._handle_restore_failed(window._restore_request_id)
    assert window.manga_window is None
    assert config.last_active_window == "main"

    # 上次是普通视频时恢复占位仍是播放窗口
    config.last_active_window = "player"
    assert window._build_restore_placeholder_request().vod.vod_tag == ""
    window._open_restore_placeholder_if_needed()
    assert window.manga_window is None
    assert window.player_window is not None
    assert player_controller.manga_reports == []


def test_plugin_detail_failure_is_shown_in_manga_window_not_hidden_main_window(qtbot, monkeypatch) -> None:
    window, _config, _player_controller = make_main_window(qtbot, monkeypatch)
    errors: list[str] = []
    monkeypatch.setattr(window, "show_error", lambda message: errors.append(message))
    window._open_player_immediately(_manga_placeholder())

    window._handle_plugin_open_request_failed(window._plugin_open_request_id, "上游 502")

    assert "详情加载失败: 上游 502" in window.manga_window._active_view()._status_label.text()
    assert errors == []


def test_returning_to_main_from_manga_placeholder_drops_the_in_flight_request(qtbot, monkeypatch) -> None:
    window, config, _player_controller = make_main_window(qtbot, monkeypatch)
    controller = MangaPluginController()
    window._open_spider_item(controller, "plugin-1", VodItem(vod_id="m1", vod_name="测试漫画", vod_tag=MANGA_VOD_TAG))
    manga_window = window.manga_window
    stale_request_id = window._plugin_open_request_id
    stale_request = controller.build_request("m1")

    manga_window._return_to_main()  # 用户在详情加载途中就退回主界面

    assert window.manga_window is None
    assert manga_window.isHidden()
    assert config.last_active_window == "main"

    # 迟到的详情结果不得把用户重新拉进阅读窗口
    window._handle_plugin_open_request_succeeded(stale_request_id, stale_request)
    assert window.manga_window is None
    assert window.player_window is None
