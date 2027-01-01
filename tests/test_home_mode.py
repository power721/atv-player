from types import SimpleNamespace

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QPushButton, QSizePolicy, QStackedWidget, QWidget

from atv_player.controllers.player_controller import PlayerController
from atv_player.following_models import FollowingCardItem, FollowingRecord
from atv_player.models import (
    AppConfig,
    DoubanCategory,
    FavoriteCardItem,
    FavoriteRecord,
    HistoryRecord,
    LiveChannelLine,
    LiveSourceConfig,
    OpenPlayerRequest,
    PlayItem,
    PlaybackSource,
    PlaybackSourceGroup,
    VodItem,
)
from atv_player.ui import main_window as main_window_module
from atv_player.ui.main_window import MainWindow

from tests.test_main_window_ui import (
    FakeStaticController,
    DummyHistoryController,
    FakePlayerController,
    FakePluginManager,
    SearchableController,
    _vod,
)


class ClassicCategoryController:
    def __init__(self) -> None:
        self.item_calls: list[tuple[str, int]] = []

    def load_categories(self):
        return [
            DoubanCategory(type_id="movie", type_name="电影"),
            DoubanCategory(type_id="tv", type_name="电视剧"),
        ]

    def load_items(self, category_id: str, page: int, filters=None):
        del filters
        self.item_calls.append((category_id, page))
        return [], 0


class SimplifiedRecommendationController:
    def __init__(self) -> None:
        self.item_calls: list[tuple[str, int]] = []

    def load_categories(self):
        return [
            DoubanCategory(type_id="movie", type_name="电影"),
            DoubanCategory(type_id="hot", type_name="热门推荐"),
        ]

    def load_items(self, category_id: str, page: int, filters=None):
        del filters
        self.item_calls.append((category_id, page))
        return [
            VodItem(
                vod_id="hot-1",
                vod_name="漫长的季节",
                vod_pic="",
                vod_remarks="9.4",
            ),
        ], 1


class MediaHistoryController(DummyHistoryController):
    def load_page(self, page: int, size: int, **kwargs):
        del page, size, kwargs
        return [
            HistoryRecord(
                id=1,
                key="history-1",
                vod_name="边水往事",
                vod_pic="",
                vod_remarks="第 2 集",
                episode=1,
                episode_url="https://media.example/2.m3u8",
                position=120,
                opening=0,
                ending=0,
                speed=1.0,
                create_time=1,
                source_kind="telegram",
            )
        ], 1


class MediaFollowingController:
    def load_page(self, *, page: int, size: int, keyword: str, only_updates: bool):
        del page, size, keyword, only_updates
        record = FollowingRecord(
            id=7,
            title="凡人修仙传",
            poster="",
            current_episode=128,
        )
        return [
            FollowingCardItem(
                record=record,
                display_title="凡人修仙传",
                subtitle="动画",
                progress_text="看到第 128 集",
                update_text="更新 1 集",
                updated_hint=True,
            )
        ], 1

    def load_homepage_prompts(self):
        return []

    def clear_homepage_prompt(self, following_id: int) -> None:
        del following_id


class MediaFavoritesController:
    def load_page(self, *, page: int, size: int, keyword: str):
        del page, size, keyword
        record = FavoriteRecord(
            source_kind="emby",
            source_key="",
            source_name="Emby",
            vod_id="favorite-1",
            vod_name_snapshot="繁花",
            latest_vod_name="繁花",
            vod_pic="",
            vod_remarks="收藏",
            title_changed=False,
            created_at=1,
            updated_at=1,
        )
        return [
            FavoriteCardItem(
                record=record,
                display_title="繁花",
                source_label="Emby",
                updated_hint=False,
                secondary_text="",
            )
        ], 1

    def is_favorited(self, *, source_kind: str, source_key: str, vod_id: str) -> bool:
        del source_kind, source_key, vod_id
        return False

    def add_favorite(self, payload: dict[str, object]) -> None:
        del payload

    def remove_favorite(self, records: list[FavoriteRecord]) -> None:
        del records

    def clear_filtered(self, *, keyword: str) -> None:
        del keyword


def test_main_window_apply_home_mode_browse_shows_nav_tabs(qtbot) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(),
    )
    qtbot.addWidget(window)

    window.apply_home_mode("browse")

    assert hasattr(window, "_home_stack")
    assert isinstance(window._home_stack, QStackedWidget)
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.home_button.isHidden()


def test_main_window_apply_home_mode_tv_shows_live_page_without_navigation(qtbot) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="browse"),
    )
    qtbot.addWidget(window)

    window.apply_home_mode("tv")

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert window.nav_tabs.currentWidget() is window.live_page
    assert window.nav_tabs.nav_row_widget.isHidden()
    assert not window.home_button.isHidden()
    assert window.global_search_container.isHidden()


def test_main_window_tv_mode_keeps_live_page_after_saved_plugin_tab_restores(qtbot, monkeypatch) -> None:
    from atv_player.ui.main_window import _TabDefinition

    config = AppConfig(home_mode="tv", last_selected_tab="plugin:1")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window._startup_pending_tab_restore_key = "plugin:1"
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "上次使用的插件", QWidget()),
    ]
    monkeypatch.setattr(window, "_available_plugin_tab_width", lambda: 1000)

    window._refresh_navigation_tabs()

    assert window.nav_tabs.currentWidget() is window.live_page


def test_main_window_tv_mode_defers_startup_plugin_loading(qtbot) -> None:
    plugin_load_calls = []

    def plugin_loader_task():
        plugin_load_calls.append("started")
        yield from ()

    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="tv"),
        plugin_loader_task=plugin_loader_task,
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(50)

    assert plugin_load_calls == []
    assert window._startup_plugin_load_state == "idle"


def test_main_window_tv_request_prefers_default_and_skips_unplayable_channels(qtbot) -> None:
    class LiveService:
        def list_sources(self):
            return [
                LiveSourceConfig(id=1, display_name="按序在前", sort_order=0),
                LiveSourceConfig(id=2, display_name="默认源", sort_order=1, is_default=True),
            ]

        def refresh_source(self, source_id):
            del source_id

    class LiveController:
        def __init__(self):
            self.tv_source_calls = []
            self.build_request_calls = []

        def load_items(self, category_id, page):
            del page
            if category_id == "custom:2":
                return [
                    VodItem(vod_id="notice", vod_name="公告", vod_tag="file"),
                    VodItem(vod_id="invalid", vod_name="错误地址", vod_tag="file"),
                    VodItem(vod_id="group", vod_name="央视", vod_tag="folder"),
                ], 3
            return [VodItem(vod_id="backup", vod_name="备用台")], 1

        def load_folder_items(self, vod_id):
            assert vod_id == "group"
            return [VodItem(vod_id="cctv1", vod_name="CCTV1")], 1

        def build_request(self, vod_id):
            self.build_request_calls.append(vod_id)
            if vod_id == "notice":
                raise ValueError("notice")
            url = "not a stream" if vod_id == "invalid" else f"https://live.example/{vod_id}.m3u8"
            return OpenPlayerRequest(
                vod=VodItem(vod_id=vod_id, vod_name=vod_id),
                playlist=[PlayItem(title=vod_id, url=url)],
                clicked_index=0,
                source_kind="live",
                source_mode="custom",
                source_vod_id=vod_id,
            )

        def build_tv_source_request(self, source_id, channel_id=""):
            del channel_id
            self.tv_source_calls.append(source_id)
            channel_id = "custom-channel:2:cctv1" if source_id == 2 else "custom-channel:1:backup"
            channel_name = "CCTV1" if source_id == 2 else "备用台"
            return OpenPlayerRequest(
                vod=VodItem(vod_id=channel_id, vod_name=channel_name),
                playlist=[PlayItem(title=channel_name, url=f"https://live.example/{source_id}.m3u8", vod_id=channel_id)],
                clicked_index=0,
                source_kind="live",
                source_mode="custom",
                source_vod_id=channel_id,
            )

    controller = LiveController()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(),
        live_controller=controller,
        live_source_manager=LiveService(),
    )
    qtbot.addWidget(window)

    request = window._build_tv_mode_request()

    assert request.vod.vod_name == "CCTV1"
    assert request.source_mode == "tv"
    assert request.source_display_name == "默认源"
    assert [item.title for item in request.playlist] == ["CCTV1"]
    assert [group.label for group in request.source_groups] == ["默认源"]
    assert controller.tv_source_calls == [2]
    assert controller.build_request_calls == []

    other_groups = window._build_tv_mode_source_groups(
        [LiveSourceConfig(id=1, display_name="按序在前", sort_order=0)]
    )
    assert other_groups[0].sources[0].playlist[0].title == "备用台"
    assert controller.tv_source_calls == [2, 1]


class _TvLiveStub:
    """两个启用的自定义直播源(2 是默认源), 同时充当直播源管理器; 记下两种打开方式各自走了哪些调用。"""

    def __init__(self) -> None:
        self.tv_source_calls: list[tuple[int, str]] = []
        self.single_request_calls: list[str] = []
        self.channels = {2: ["CCTV1", "CCTV5"], 1: ["备用台"]}
        self.unplayable: set[str] = set()

    def list_sources(self):
        return [
            LiveSourceConfig(id=1, display_name="备用源", sort_order=0),
            LiveSourceConfig(id=2, display_name="默认源", sort_order=1, is_default=True),
        ]

    def load_categories(self):
        return []

    def load_items(self, category_id: str, page: int):
        del category_id, page
        return [], 0

    def build_request(self, vod_id: str):
        self.single_request_calls.append(vod_id)
        return OpenPlayerRequest(
            vod=VodItem(vod_id=vod_id, vod_name=vod_id),
            playlist=[PlayItem(title=vod_id, url=f"https://live.example/{vod_id}.m3u8", vod_id=vod_id)],
            clicked_index=0,
            source_kind="live",
            source_mode="custom",
            source_vod_id=vod_id,
        )

    def build_tv_source_request(self, source_id: int, channel_id: str = ""):
        self.tv_source_calls.append((source_id, channel_id))
        names = self.channels[source_id]
        start = channel_id if channel_id in names else names[0]
        return OpenPlayerRequest(
            vod=VodItem(vod_id=start, vod_name=start),
            playlist=[
                PlayItem(
                    title=name,
                    url="#genre#" if name in self.unplayable else f"https://live.example/{source_id}-{index}.m3u8",
                    vod_id=f"custom-channel:{source_id}:{name}",
                )
                for index, name in enumerate(names)
            ],
            clicked_index=names.index(start),
            source_kind="live",
            source_mode="custom",
            source_vod_id=f"custom-channel:{source_id}:{start}",
        )


def _tv_capable_window(qtbot, stub: _TvLiveStub) -> MainWindow:
    # 以浏览模式建窗: 电视模式的自动起播会延后发起, 测试里不想让它真的去开播放器。
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="browse"),
        live_controller=stub,
        live_source_manager=stub,
    )
    # "返回电视"= 回到配置的首页模式, 所以配置得是电视模式
    window.config.home_mode = "tv"
    qtbot.addWidget(window)
    return window


def _capture_open_requests(qtbot, monkeypatch, window: MainWindow) -> list:
    builders: list = []
    monkeypatch.setattr(window, "_start_open_request", lambda builder: builders.append(builder))
    return builders


def test_main_window_live_page_tv_button_without_live_sources_only_shows_in_tv_mode(qtbot) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="browse"),
    )
    qtbot.addWidget(window)

    # 没有直播源就没有电视可看: 浏览模式不摆入口
    assert window.tv_mode_return_button.isHidden()
    assert window.home_button.toolTip() == "首页"

    window.apply_home_mode("tv")

    assert not window.tv_mode_return_button.isHidden()
    assert window.tv_mode_return_button.text() == "▶ 返回电视"
    assert window.home_button.toolTip() == "返回电视"

    window.apply_home_mode("browse")

    assert window.tv_mode_return_button.isHidden()


def test_main_window_tv_mode_hides_off_topic_header_buttons(qtbot) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="browse"),
        open_profile_picker=lambda: None,
    )
    qtbot.addWidget(window)
    hidden_in_tv = (
        window.browse_button,
        window.favorites_button,
        window.following_button,
        window.history_button,
        window.plugin_manager_button,
    )
    kept_in_tv = (
        window.home_button,
        window.live_source_manager_button,
        window.advanced_settings_button,
        window.profile_button,
        window.logout_button,
    )
    assert all(not button.isHidden() for button in hidden_in_tv)
    # browse 模式下首页按钮本来就藏着(首页就是当前页), 这里只看其余保留项
    assert all(
        not button.isHidden()
        for button in kept_in_tv
        if button is not window.home_button
    )

    window.apply_home_mode("tv")

    # 电视模式的顶栏只留: 返回电视、直播源管理、高级设置、profile、退出登录
    assert all(button.isHidden() for button in hidden_in_tv)
    assert all(not button.isHidden() for button in kept_in_tv)

    window.apply_home_mode("browse")

    assert all(not button.isHidden() for button in hidden_in_tv)
    assert not window.profile_button.isHidden()


def test_main_window_tv_return_button_resumes_last_channel(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    window.apply_home_mode("tv")
    window._tv_mode_last_channel = "custom-channel:2:CCTV5"

    window.tv_mode_return_button.click()
    status_after_click = window.live_page.status_label.text()
    # 进电视模式时的那次自动起播被按钮发起的请求作废, 最终只发出一个打开请求
    qtbot.waitUntil(lambda: len(builders) == 1)

    assert status_after_click == "正在打开上次的频道…"
    request = builders[-1]()
    assert request.source_mode == "tv"
    assert request.vod.vod_name == "CCTV5"
    assert request.clicked_index == 1
    assert request.source_vod_id == "custom-channel:2:CCTV5"
    assert request.source_key == "2"
    assert stub.tv_source_calls[-1] == (2, "CCTV5")
    assert stub.single_request_calls == []


def test_main_window_tv_request_ignores_unusable_last_channel(qtbot) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)

    gone_source = window._build_tv_mode_request("custom-channel:9:gone")
    assert gone_source.vod.vod_name == "CCTV1"
    assert gone_source.clicked_index == 0
    assert gone_source.source_key == "2"

    gone_channel = window._build_tv_mode_request("custom-channel:2:CCTV9")
    assert gone_channel.vod.vod_name == "CCTV1"
    assert gone_channel.clicked_index == 0
    assert gone_channel.source_vod_id == "custom-channel:2:CCTV1"


def test_main_window_tv_request_drops_last_channel_that_cannot_play(qtbot) -> None:
    stub = _TvLiveStub()
    stub.channels[2] = ["CCTV1", "CCTV5", "公告"]
    stub.unplayable.add("公告")
    window = _tv_capable_window(qtbot, stub)

    request = window._build_tv_mode_request("custom-channel:2:公告")

    # 起播信息不能还指着被滤掉的"公告": 该源重新按第一个频道生成一次
    assert [item.title for item in request.playlist] == ["CCTV1", "CCTV5"]
    assert request.vod.vod_name == "CCTV1"
    assert request.clicked_index == 0
    assert stub.tv_source_calls == [(2, "公告"), (2, "")]


def test_main_window_tv_request_filters_channels_by_their_lines(qtbot) -> None:
    class MultiLineStub(_TvLiveStub):
        """CCTV1 的第一条线路不是流地址、第二条才是; CCTV5 的线路全都不是流地址。"""

        def build_tv_source_request(self, source_id: int, channel_id: str = ""):
            request = super().build_tv_source_request(source_id, channel_id)
            cctv1, cctv5 = request.playlist
            cctv1.live_lines = [
                LiveChannelLine(url="#genre#"),
                LiveChannelLine(url="https://live.example/2-0.m3u8", headers={"Referer": "https://r.example/"}),
            ]
            cctv1.url = "#genre#"
            cctv5.live_lines = [LiveChannelLine(url="rtp://239.0.0.1:5000")]
            cctv5.url = "rtp://239.0.0.1:5000"
            return request

    window = _tv_capable_window(qtbot, MultiLineStub())

    request = window._build_tv_mode_request()

    # 有能播的线路的频道留下: 不可播的线路丢掉, 起播落到留下的第一条; 一条都播不了的频道整个滤掉
    (cctv1,) = request.playlist
    assert cctv1.title == "CCTV1"
    assert cctv1.url == "https://live.example/2-0.m3u8"
    assert cctv1.headers == {"Referer": "https://r.example/"}
    assert [(line.url, line.headers) for line in cctv1.live_lines] == [
        ("https://live.example/2-0.m3u8", {"Referer": "https://r.example/"})
    ]


def test_main_window_tv_request_tells_player_how_many_sources_are_coming(qtbot) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)

    request = window._build_tv_mode_request()

    # 起播只带一个源, 但会话知道最终有几个源: 频道树的层级(要不要"源"这一层)据此一次定型
    assert [group.label for group in request.source_groups] == ["默认源"]
    assert request.expected_source_group_count == 2

    window.player_controller = PlayerController(SimpleNamespace())
    session = window._create_player_session(request)

    # 两样都跟到会话上: 播放窗口只认会话
    assert session.source_mode == "tv"
    assert session.expected_source_group_count == 2


def test_main_window_tv_additional_sources_merge_in_configured_order(qtbot) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)
    window.show()
    session = SimpleNamespace()
    merged: list = []
    window.player_window = SimpleNamespace(session=session, merge_tv_source_groups=merged.append)
    # 起播源(默认源 2)在建请求时已经加载好
    start_group = PlaybackSourceGroup(label="默认源", sources=[PlaybackSource(label="默认源", playlist=[])])
    request = SimpleNamespace(source_key="2", source_groups=[start_group])

    window._start_tv_additional_sources(request, session)
    qtbot.waitUntil(lambda: bool(merged))

    # 并入的是"到现在加载好的全部源"(含起播源), 按直播源管理里的顺序: 备用源排在默认源前面
    assert [[group.label for group in groups] for groups in merged] == [["备用源", "默认源"]]
    assert merged[0][1] is start_group
    assert merged[0][0].sources[0].playlist[0].title == "备用台"


def test_main_window_tv_additional_sources_load_one_by_one_in_order(qtbot) -> None:
    stub = _TvLiveStub()
    stub.channels[3] = ["第三台"]
    original_list_sources = stub.list_sources
    stub.list_sources = lambda: [*original_list_sources(), LiveSourceConfig(id=3, display_name="第三源", sort_order=5)]
    window = _tv_capable_window(qtbot, stub)
    window.show()
    session = SimpleNamespace()
    merged: list = []
    window.player_window = SimpleNamespace(session=session, merge_tv_source_groups=merged.append)
    start_group = PlaybackSourceGroup(label="默认源", sources=[PlaybackSource(label="默认源", playlist=[])])
    request = SimpleNamespace(source_key="2", source_groups=[start_group])

    window._start_tv_additional_sources(request, session)
    qtbot.waitUntil(lambda: len(merged) == 2)

    # 按顺序一个一个加载, 每加载好一个就并入一次; 每次交出的都是到现在为止按顺序排好的全部源
    assert [[group.label for group in groups] for groups in merged] == [
        ["备用源", "默认源"],
        ["备用源", "默认源", "第三源"],
    ]
    assert [source_id for source_id, _channel_id in stub.tv_source_calls[-2:]] == [1, 3]


def test_main_window_tv_mode_channel_click_opens_tv_session(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    window.apply_home_mode("tv")
    qtbot.waitUntil(lambda: len(builders) == 1)

    window._handle_live_item_open_requested(
        VodItem(vod_id="custom-channel:2:CCTV5", vod_name="CCTV5", vod_tag="file")
    )
    qtbot.waitUntil(lambda: len(builders) == 2)

    request = builders[-1]()
    assert request.source_mode == "tv"
    assert request.vod.vod_name == "CCTV5"
    assert request.clicked_index == 1
    assert [item.title for item in request.playlist] == ["CCTV1", "CCTV5"]
    assert stub.single_request_calls == []


def test_main_window_browse_mode_channel_click_keeps_single_channel_session(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _tv_capable_window(qtbot, stub)
    builders = _capture_open_requests(qtbot, monkeypatch, window)

    window._handle_live_item_open_requested(
        VodItem(vod_id="custom-channel:2:CCTV5", vod_name="CCTV5", vod_tag="file")
    )

    request = builders[-1]()
    assert request.source_mode == "custom"
    assert stub.tv_source_calls == []


def test_main_window_remembers_tv_channel_when_player_returns_to_main(qtbot) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="tv"),
    )
    qtbot.addWidget(window)
    session = SimpleNamespace(
        playlist=[
            PlayItem(title="CCTV1", url="https://live.example/1.m3u8", vod_id="custom-channel:2:CCTV1"),
            PlayItem(title="CCTV5", url="https://live.example/5.m3u8", vod_id="custom-channel:2:CCTV5"),
        ],
        start_index=1,
    )
    window.player_window = SimpleNamespace(session=session, current_index=1)

    # 不是电视会话(比如后端的单个直播频道): 不记
    window._show_main_again()
    assert window._tv_mode_last_channel == ""
    assert "上次观看" not in window.live_page.status_label.text()

    window._tv_mode_session = session
    window._show_main_again()
    assert window._tv_mode_last_channel == "custom-channel:2:CCTV5"
    assert window.live_page.status_label.text() == "上次观看：CCTV5。点「返回电视」继续播放，或点频道换台"

    # 播放窗口报不出当前下标时, 退回会话记下的起播下标
    session.start_index = 0
    window.player_window = SimpleNamespace(session=session)
    window._show_main_again()
    assert window._tv_mode_last_channel == "custom-channel:2:CCTV1"
    # 记下的频道跟着落盘, 重启后从这里续播
    assert (window.config.tv_mode_last_channel, window.config.tv_mode_last_channel_name) == ("custom-channel:2:CCTV1", "CCTV1")


def _tv_playlist() -> list[PlayItem]:
    return [
        PlayItem(title="CCTV1", url="https://live.example/1.m3u8", vod_id="custom-channel:2:CCTV1"),
        PlayItem(title="CCTV5", url="https://live.example/5.m3u8", vod_id="custom-channel:2:CCTV5"),
    ]


def test_main_window_tv_mode_resumes_channel_persisted_before_restart(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    stub.channels[1] = ["备用台", "备用台2"]
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(
            tv_mode_last_channel="custom-channel:1:备用台2",
            tv_mode_last_channel_name="备用台2",
        ),
        live_controller=stub,
        live_source_manager=stub,
    )
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    qtbot.addWidget(window)

    # 重启后, 上次看的直播源和频道从配置里读回来
    assert (window._tv_mode_last_channel, window._tv_mode_last_channel_name) == ("custom-channel:1:备用台2", "备用台2")

    window.apply_home_mode("tv")
    assert window.live_page.status_label.text() == "正在打开上次的频道…"
    qtbot.waitUntil(lambda: len(builders) == 1)

    request = builders[-1]()
    # 上次的源(不是默认源)先加载, 从上次的频道(不是第一个频道)起播
    assert request.source_mode == "tv"
    assert request.source_key == "1"
    assert request.vod.vod_name == "备用台2"
    assert request.clicked_index == 1
    assert request.source_vod_id == "custom-channel:1:备用台2"
    assert [group.label for group in request.source_groups] == ["备用源"]


def test_main_window_tv_mode_falls_back_to_default_source_when_persisted_source_is_gone(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(tv_mode_last_channel="custom-channel:9:CCTV5", tv_mode_last_channel_name="CCTV5"),
        live_controller=stub,
        live_source_manager=stub,
    )
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    qtbot.addWidget(window)

    window.apply_home_mode("tv")
    qtbot.waitUntil(lambda: len(builders) == 1)

    # 上次的源已停用或删掉: 退回默认直播源
    request = builders[-1]()
    assert request.source_key == "2"
    assert request.source_vod_id == "custom-channel:2:CCTV1"


def test_main_window_persists_tv_channel_as_soon_as_player_starts_it(qtbot) -> None:
    saves: list[int] = []
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="tv"),
        save_config=lambda: saves.append(1),
    )
    qtbot.addWidget(window)
    saved = len(saves)
    session = SimpleNamespace(playlist=_tv_playlist(), start_index=0)
    window.player_window = SimpleNamespace(session=session, current_index=1)
    window._tv_mode_session = session

    # 播放窗口报"起播了当前条目"(换台): 当场落盘, 不等回主窗口——开着播放器直接退出也记得住
    window._handle_player_item_started()
    assert (window.config.tv_mode_last_channel, window.config.tv_mode_last_channel_name) == ("custom-channel:2:CCTV5", "CCTV5")
    assert len(saves) == saved + 1

    # 还是同一个频道(换线路、回播放器重新起播): 不重复写盘
    window._handle_player_item_started()
    assert len(saves) == saved + 1

    # 不是电视会话(点播、直播页的单个直播间): 不记
    window._tv_mode_session = SimpleNamespace()
    window.player_window = SimpleNamespace(session=session, current_index=0)
    window._handle_player_item_started()
    assert len(saves) == saved + 1
    assert window.config.tv_mode_last_channel == "custom-channel:2:CCTV5"


def test_main_window_opening_tv_session_persists_channel_started_at_open(qtbot, monkeypatch) -> None:
    saves: list[int] = []

    class SignallingPlayerWindow(QObject):
        item_started = Signal(object, int)

        def __init__(self, controller, config, save_config) -> None:
            super().__init__()
            self.session = None
            self.current_index = 0
            self.saves_when_item_started = -1

        def open_session(self, session, start_paused: bool = False) -> None:
            self.session = session
            self.current_index = session.start_index
            # 真实的播放窗口在起播的过程里就发这个信号
            self.saves_when_item_started = len(saves)
            self.item_started.emit(session, self.current_index)

        def show(self) -> None:
            return None

        def raise_(self) -> None:
            return None

        def activateWindow(self) -> None:
            return None

    monkeypatch.setattr(main_window_module, "PlayerWindow", SignallingPlayerWindow)
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(tv_mode_last_channel="custom-channel:2:CCTV1", tv_mode_last_channel_name="CCTV1"),
        save_config=lambda: saves.append(1),
    )
    qtbot.addWidget(window)
    playlist = _tv_playlist()
    session = SimpleNamespace(playlist=playlist, start_index=1)
    request = OpenPlayerRequest(
        vod=VodItem(vod_id="custom-channel:2:CCTV5", vod_name="CCTV5"),
        playlist=list(playlist),
        clicked_index=1,
        source_mode="tv",
        source_key="2",
        source_vod_id="custom-channel:2:CCTV5",
    )

    window._apply_open_player(request, session)

    # 起播的过程里不写库(排队连接): 等这趟打开调用退出来才落盘。在直播页点的频道就此成为"上次的频道"
    player = window.player_window
    assert player.saves_when_item_started >= 0
    assert len(saves) == player.saves_when_item_started
    qtbot.waitUntil(lambda: len(saves) == player.saves_when_item_started + 1)
    assert (window.config.tv_mode_last_channel, window.config.tv_mode_last_channel_name) == ("custom-channel:2:CCTV5", "CCTV5")


def _live_capable_window(qtbot, stub, home_mode: str = "browse") -> MainWindow:
    # 按给定的首页模式建窗并停在该模式; 不像 _tv_capable_window 那样事后把配置改成电视模式
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode=home_mode),
        live_controller=stub,
        live_source_manager=stub,
    )
    qtbot.addWidget(window)
    return window


class _RecordingPlayerWindow(QObject):
    """播放窗口替身: 记下开的会话和并入的直播源; 返回主窗口走和真窗口一样的 closed_to_main 信号。"""

    closed_to_main = Signal()
    item_started = Signal(object, int)

    def __init__(self, controller, config, save_config) -> None:
        super().__init__()
        self.session = None
        self.current_index = 0
        self.opened: list = []
        self.merged: list = []

    def open_session(self, session, start_paused: bool = False) -> None:
        self.session = session
        self.current_index = session.start_index
        self.opened.append(session)
        self.item_started.emit(session, self.current_index)

    def merge_tv_source_groups(self, groups) -> None:
        self.merged.append([group.label for group in groups])

    def show(self) -> None:
        return None

    def raise_(self) -> None:
        return None

    def activateWindow(self) -> None:
        return None


def test_main_window_tv_live_header_button_is_the_first_header_icon(qtbot) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub)
    window.show()

    button = window.tv_live_button
    assert button.toolTip() == "电视直播"
    assert not button.icon().isNull()
    assert not button.isHidden()
    index = window.header_layout.indexOf(button)
    assert index < window.header_layout.indexOf(window.browse_button)
    # 它前面只有藏着的首页按钮和"重试加载插件": 浏览模式下它是顶栏第一个看得见的图标
    for position in range(index):
        widget = window.header_layout.itemAt(position).widget()
        if isinstance(widget, QPushButton):
            assert widget.isHidden()


def test_main_window_tv_live_entries_show_in_browse_and_classic_only(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub)
    _capture_open_requests(qtbot, monkeypatch, window)

    # 浏览模式: 顶栏图标 + 直播页顶部的"▶ 电视直播"
    assert not window.tv_live_button.isHidden()
    assert not window.tv_mode_return_button.isHidden()
    assert window.tv_mode_return_button.text() == "▶ 电视直播"

    window.apply_home_mode("classic")
    # 经典模式不用 live_page, 直播页那个按钮不出来; 入口在顶栏, 以及经典首页切到"网络直播"时的那一页上
    assert not window.tv_live_button.isHidden()
    assert window.tv_mode_return_button.isHidden()
    assert window.classic_tv_live_button.isHidden()

    for mode in ("simplified", "media"):
        window.apply_home_mode(mode)
        assert window.tv_live_button.isHidden()
        assert window.tv_mode_return_button.isHidden()

    window.apply_home_mode("tv")
    # 电视模式的首页就是返回电视, 不再摆入口; 直播页顶部的按钮改回"返回电视"
    assert window.tv_live_button.isHidden()
    assert window.tv_mode_return_button.text() == "▶ 返回电视"
    assert not window.tv_mode_return_button.isHidden()


def test_main_window_tv_live_entries_hide_without_enabled_live_sources(qtbot) -> None:
    class OnlyDisabledSourceManager(_TvLiveStub):
        def list_sources(self):
            return [LiveSourceConfig(id=1, display_name="停用的源", enabled=False)]

    def build(live_source_manager) -> MainWindow:
        window = MainWindow(
            FakeStaticController(),
            DummyHistoryController(),
            FakePlayerController(),
            AppConfig(home_mode="browse"),
            live_controller=_TvLiveStub(),
            live_source_manager=live_source_manager,
        )
        qtbot.addWidget(window)
        return window

    # 没有直播源管理器 / 没有启用的源 / 管理器根本列不了源: 都不摆入口, 点了也只会报错
    for manager in (None, OnlyDisabledSourceManager(), object()):
        window = build(manager)
        assert window.tv_live_button.isHidden()
        assert window.tv_mode_return_button.isHidden()

    # 经典模式的"网络直播"页上也不挂
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="classic"),
    )
    qtbot.addWidget(window)
    window._classic_home_page.select_source_key("live")
    # 经典模式的"网络直播"页上: 按钮照样挂在那一页上, 只是不显示
    assert window._classic_home_page.grid_page._leading_action is window.classic_tv_live_button
    assert window.classic_tv_live_button.isHidden()


def test_main_window_tv_live_entries_refresh_after_live_source_manager_closes(qtbot, monkeypatch) -> None:
    sources: list = []

    class Manager(_TvLiveStub):
        def list_sources(self):
            return list(sources)

    window = _live_capable_window(qtbot, Manager())
    assert window.tv_live_button.isHidden()
    assert window.tv_mode_return_button.isHidden()

    class FakeDialog:
        def __init__(self, manager, parent) -> None:
            pass

        def exec(self) -> int:
            sources.append(LiveSourceConfig(id=1, display_name="新加的源"))
            return 0

    monkeypatch.setattr(main_window_module, "LiveSourceManagerDialog", FakeDialog)

    # 在直播源管理里加了一个启用的源: 关掉对话框, 入口就出来
    window._open_live_source_manager()

    assert not window.tv_live_button.isHidden()
    assert not window.tv_mode_return_button.isHidden()


def test_main_window_tv_live_header_button_opens_tv_session_and_keeps_browse_mode(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub)
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    window._tv_mode_last_channel = "custom-channel:2:CCTV5"

    window.tv_live_button.click()
    qtbot.waitUntil(lambda: len(builders) == 1)

    request = builders[-1]()
    assert request.source_mode == "tv"
    assert request.vod.vod_name == "CCTV5"
    assert stub.single_request_calls == []
    # 看电视不改首页模式: 退出播放回来还是浏览模式
    assert window._active_home_mode == "browse"
    assert window.config.home_mode == "browse"


def test_main_window_tv_live_header_button_opens_tv_session_from_classic_mode(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub, home_mode="classic")
    builders = _capture_open_requests(qtbot, monkeypatch, window)

    window.tv_live_button.click()
    qtbot.waitUntil(lambda: len(builders) == 1)

    assert builders[-1]().source_mode == "tv"
    assert window._active_home_mode == "classic"
    assert window.config.home_mode == "classic"


def test_main_window_live_page_tv_button_opens_tv_in_browse_and_returns_in_tv_mode(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub)
    _capture_open_requests(qtbot, monkeypatch, window)
    opened: list[int] = []
    returned: list[int] = []
    monkeypatch.setattr(window, "_open_tv_live", lambda: opened.append(1))
    monkeypatch.setattr(window, "_return_to_configured_home", lambda: returned.append(1))

    window.tv_mode_return_button.click()
    assert (opened, returned) == ([1], [])

    window.apply_home_mode("tv")
    window.tv_mode_return_button.click()
    assert (opened, returned) == ([1], [1])


def test_main_window_tv_session_opened_from_browse_returns_to_browse_page(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(main_window_module, "PlayerWindow", _RecordingPlayerWindow)
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub)
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    window.player_controller = PlayerController(SimpleNamespace())

    window.tv_live_button.click()
    qtbot.waitUntil(lambda: bool(builders))
    request = builders[-1]()
    session = window._create_player_session(request)
    window._apply_open_player(request, session)

    player = window.player_window
    assert player.opened == [session]
    assert window.config.last_active_window == "player"
    # 其余启用的直播源照常在起播后按顺序并入
    qtbot.waitUntil(lambda: bool(player.merged))
    assert player.merged[0] == ["备用源", "默认源"]
    # 换过的台记进"上次观看", 和电视模式共用
    assert (window.config.tv_mode_last_channel, window.config.tv_mode_last_channel_name) == ("custom-channel:2:CCTV1", "CCTV1")

    # 退出播放(播放窗口藏起自己后发的信号): 主窗口回到浏览模式, 还停在原来那一页
    player.closed_to_main.emit()

    assert window._active_home_mode == "browse"
    assert window.config.home_mode == "browse"
    assert window.config.last_active_window == "main"
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert window.tv_mode_return_button.text() == "▶ 电视直播"
    # 会话像漫画窗口那样留着: Ctrl+P 直接回播放器
    assert player.session is session


def test_main_window_tv_session_opened_from_classic_returns_to_classic_source(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(main_window_module, "PlayerWindow", _RecordingPlayerWindow)
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub, home_mode="classic")
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    window.player_controller = PlayerController(SimpleNamespace())
    window._classic_home_page.select_source_key("live")

    window.tv_live_button.click()
    qtbot.waitUntil(lambda: bool(builders))
    request = builders[-1]()
    window._apply_open_player(request, window._create_player_session(request))

    window.player_window.closed_to_main.emit()

    assert window._active_home_mode == "classic"
    assert window.config.home_mode == "classic"
    assert window._home_stack.currentWidget() is window._classic_home_page
    assert window._classic_home_page.current_source_key() == "live"
    assert not window.classic_tv_live_button.isHidden()


def test_main_window_classic_live_source_carries_tv_live_button(qtbot, monkeypatch) -> None:
    stub = _TvLiveStub()
    window = _live_capable_window(qtbot, stub, home_mode="classic")
    builders = _capture_open_requests(qtbot, monkeypatch, window)
    classic = window._classic_home_page
    button = window.classic_tv_live_button

    # 经典首页一打开停在别的源: 按钮藏着
    assert classic.current_source_key() != "live"
    assert button.isHidden()

    classic.select_source_key("live")
    assert classic.grid_page._leading_action is button
    assert button.text() == "▶ 电视直播"
    assert not button.isHidden()

    button.click()
    qtbot.waitUntil(lambda: len(builders) == 1)
    assert builders[-1]().source_mode == "tv"

    # 换到别的源: 按钮从那一页收回来
    classic.select_source_key("douban")
    assert classic.grid_page._leading_action is None
    assert button.isHidden()


def test_main_window_browse_mode_header_browse_keeps_nav_tabs_visible(qtbot) -> None:
    config = AppConfig(home_mode="browse")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    window.douban_page.setFocus()
    window.browse_button.click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert not window.nav_tabs.nav_row_widget.isHidden()
    assert window.nav_tabs.currentWidget() is window.browse_page


def test_main_window_default_home_mode_is_browse(qtbot) -> None:
    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    assert hasattr(window, "_home_stack")
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert window.home_button.isHidden()


def test_main_window_applies_home_mode_after_config_change(qtbot) -> None:
    config = AppConfig()
    config.home_mode = "browse"
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    # Simulate what happens after advanced settings closes with a mode change
    config.home_mode = "media"
    window.apply_home_mode("media")

    # Media mode shows the media-center style home page (not nav_tabs)
    assert window._home_stack is not None
    assert hasattr(window, "_media_home_page")
    assert window._home_stack.currentWidget() is window._media_home_page
    assert window.nav_tabs.isHidden()
    # Switching back to browse restores nav_tabs
    window.apply_home_mode("browse")
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert not hasattr(window, "_classic_home_page") or window.header_layout.indexOf(
        window._classic_home_page.source_button
    ) < 0


def test_main_window_apply_home_mode_media_shows_local_media_sections(qtbot, tmp_path) -> None:
    poster_path = tmp_path / "current-poster.png"
    image = QImage(80, 120, QImage.Format.Format_RGB32)
    image.fill(QColor("#3d8bff"))
    assert image.save(str(poster_path))
    window = MainWindow(
        FakeStaticController(),
        MediaHistoryController(),
        FakePlayerController(),
        AppConfig(),
        favorites_controller=MediaFavoritesController(),
        following_controller=MediaFollowingController(),
    )
    qtbot.addWidget(window)
    window.player_window = SimpleNamespace(
        session=SimpleNamespace(
            vod=VodItem(
                vod_id="playing-1",
                vod_name="正在看的剧",
                vod_pic=str(poster_path),
            ),
            playlist=[PlayItem(title="第 3 集", url="https://media.example/3.m3u8")],
        ),
        current_index=0,
    )

    window.apply_home_mode("media")

    assert hasattr(window, "_media_home_page")
    page = window._media_home_page
    assert window._home_stack.currentWidget() is page
    assert window.nav_tabs.isHidden()
    assert not window.global_search_container.isHidden()
    assert page.content_container.maximumWidth() > 100000
    qtbot.waitUntil(lambda: page.current_playing_button is not None)
    qtbot.waitUntil(lambda: len(page.continue_buttons) == 1)
    qtbot.waitUntil(lambda: len(page.following_buttons) == 1)
    qtbot.waitUntil(lambda: len(page.favorite_buttons) == 1)
    assert "正在看的剧" in page.current_playing_button.text()
    qtbot.waitUntil(lambda: not page.current_playing_button.icon().isNull())
    assert "边水往事" in page.continue_buttons[0].toolTip()
    assert "第 2 集" in page.continue_buttons[0].toolTip()
    assert "第 2 集" in page.continue_buttons[0].text()
    assert "凡人修仙传" in page.following_buttons[0].toolTip()
    assert "繁花" in page.favorite_buttons[0].toolTip()


def test_main_window_media_home_following_card_opens_visible_detail(
    qtbot,
    monkeypatch,
) -> None:
    window = MainWindow(
        FakeStaticController(),
        MediaHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="media"),
        favorites_controller=MediaFavoritesController(),
        following_controller=MediaFollowingController(),
    )
    qtbot.addWidget(window)
    page = window._media_home_page
    qtbot.waitUntil(lambda: len(page.following_buttons) == 1)

    loaded_ids: list[int] = []
    monkeypatch.setattr(
        window.following_detail_page,
        "load_record",
        lambda following_id: loaded_ids.append(following_id),
    )

    page.following_buttons[0].click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.nav_tabs.currentWidget() is window.following_detail_page
    qtbot.waitUntil(lambda: loaded_ids == [7])


def test_main_window_pansou_resolve_keeps_browse_path_visible_in_media_mode(
    qtbot,
    monkeypatch,
) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="media"),
    )
    qtbot.addWidget(window)

    loaded_paths: list[str] = []
    monkeypatch.setattr(
        window.browse_page,
        "load_path",
        lambda path: loaded_paths.append(path),
    )
    window._global_search_active = True
    window._pansou_resolve_request_id = 3

    window._handle_pansou_resolve_succeeded(3, "/Movies/Resolved")

    assert loaded_paths == ["/Movies/Resolved"]
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.nav_tabs.currentWidget() is window.browse_page


def test_main_window_media_home_global_search_opens_results_and_clears_back(
    qtbot,
) -> None:
    telegram = SearchableController([_vod("Telegram One")], total=1)
    config = AppConfig(home_mode="media")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        telegram_controller=telegram,
    )
    qtbot.addWidget(window)

    page = window._media_home_page
    assert window._home_stack.currentWidget() is page
    assert not window.global_search_container.isHidden()

    window.global_search_edit.setText("庆余年")
    window.global_search_button.click()

    qtbot.waitUntil(lambda: window.nav_tabs.count() == 1)
    assert telegram.search_calls == [("庆余年", 1)]
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()

    window.global_search_edit.clear()

    assert window._home_stack.currentWidget() is page
    assert window.nav_tabs.isHidden()
    assert not window.global_search_container.isHidden()


def test_main_window_media_home_refreshes_current_playing_after_player_returns(
    qtbot,
    monkeypatch,
) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="media"),
    )
    qtbot.addWidget(window)
    page = window._media_home_page
    qtbot.waitUntil(lambda: page.status_label.text() == "暂无媒体内容")

    monkeypatch.setattr(window, "_restore_main_window_after_player", lambda: None)
    window.player_window = SimpleNamespace(
        session=SimpleNamespace(
            vod=VodItem(vod_id="playing-2", vod_name="回来的剧", vod_pic=""),
            playlist=[
                PlayItem(title="第 1 集", url="https://media.example/1.m3u8"),
                PlayItem(title="第 2 集", url="https://media.example/2.m3u8"),
            ],
            initial_vod_name="",
        ),
        current_index=1,
    )

    window._show_main_again()

    qtbot.waitUntil(lambda: page.current_playing_button is not None)
    assert "回来的剧" in page.current_playing_button.text()
    assert "第 2 集" in page.current_playing_button.text()
    assert "2/2" in page.current_playing_button.text()


def test_main_window_media_home_shows_restorable_playback_as_current(qtbot) -> None:
    config = AppConfig(
        home_mode="media",
        last_playback_source="telegram",
        last_playback_mode="detail",
        last_playback_vod_id="history-1",
    )
    window = MainWindow(
        FakeStaticController(),
        MediaHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    page = window._media_home_page

    qtbot.waitUntil(lambda: page.current_playing_button is not None)

    assert "边水往事" in page.current_playing_button.text()
    assert "第 2 集" in page.current_playing_button.text()
    assert "可恢复播放" not in page.current_playing_button.text()


def test_main_window_home_button_returns_from_builtin_page_to_media_home(qtbot) -> None:
    config = AppConfig(home_mode="media")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    assert not window.home_button.icon().isNull()
    assert window.home_button.iconSize().width() == 22
    assert not window.home_button.isHidden()
    window.browse_button.click()
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert window.nav_tabs.currentWidget() is window.browse_page

    window.home_button.click()

    assert window._home_stack.currentWidget() is window._media_home_page
    assert window.nav_tabs.isHidden()


def test_main_window_media_mode_header_browse_hides_nav_tabs(qtbot) -> None:
    config = AppConfig(home_mode="media")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    window.browse_button.click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.nav_tabs.nav_row_widget.isHidden()
    assert window.nav_tabs.currentWidget() is window.browse_page


def test_main_window_apply_home_mode_simplified_shows_search_home(qtbot) -> None:
    douban_controller = SimplifiedRecommendationController()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(),
        douban_controller=douban_controller,
        global_search_hotkey_loader=lambda source, hot_type: [
            {"title": f"{source}-{hot_type}-热搜", "query": "热搜查询"},
        ],
    )
    qtbot.addWidget(window)

    window.apply_home_mode("simplified")

    assert hasattr(window, "_simplified_home_page")
    assert window._home_stack.currentWidget() is window._simplified_home_page
    assert window.nav_tabs.isHidden()
    assert window.global_search_container.isHidden()
    qtbot.waitUntil(lambda: len(window._simplified_home_page.hotword_buttons) == 1)
    qtbot.waitUntil(
        lambda: len(window._simplified_home_page.recommendation_buttons) == 1
    )
    assert ("hot", 1) in douban_controller.item_calls


def test_main_window_simplified_search_box_starts_global_search(
    qtbot,
    monkeypatch,
) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(),
        global_search_hotkey_loader=lambda source, hot_type: [],
    )
    qtbot.addWidget(window)
    window.apply_home_mode("simplified")
    started_keywords: list[str] = []
    monkeypatch.setattr(
        window,
        "_start_global_search",
        lambda: started_keywords.append(window.global_search_edit.text()),
    )

    window._simplified_home_page.search_edit.setText("庆余年")
    window._simplified_home_page.search_button.click()

    assert started_keywords == ["庆余年"]
    assert window.global_search_edit.text() == "庆余年"
    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert not window.global_search_container.isHidden()


def test_simplified_global_search_category_uses_same_plugin_dropdown(qtbot) -> None:
    film = SearchableController([_vod("电影")])
    other = SearchableController([])
    window = MainWindow(
        FakeStaticController(), DummyHistoryController(), FakePlayerController(),
        AppConfig(home_mode="simplified"),
        global_search_hotkey_loader=lambda source, hot_type: [],
        spider_plugins=[
            {"id": "1", "title": "电影", "controller": film, "categories": "影视"},
            {"id": "2", "title": "动漫", "controller": other, "categories": "动漫"},
        ],
    )
    qtbot.addWidget(window)
    page = window._simplified_home_page
    combo = window.plugin_category_combo
    assert page.isAncestorOf(combo)
    combo.setCurrentText("影视")
    page.search_edit.setText("三体")
    page.search_button.click()
    qtbot.waitUntil(lambda: not window._global_search_in_progress)
    assert film.search_calls == [("三体", 1)]
    assert other.search_calls == []
    assert window.nav_tabs.nav_row_widget.isAncestorOf(combo)
    assert combo.currentText() == "影视"
    combo.setCurrentText("动漫")
    window.global_search_edit.clear()
    assert page.isAncestorOf(combo)
    assert combo.currentText() == "动漫"


def test_main_window_simplified_clear_search_returns_to_search_home(
    qtbot,
    monkeypatch,
) -> None:
    config = AppConfig(home_mode="simplified")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        global_search_hotkey_loader=lambda source, hot_type: [],
    )
    qtbot.addWidget(window)
    window.apply_home_mode("simplified")

    def mark_search_active() -> None:
        window._global_search_active = True

    monkeypatch.setattr(window, "_start_global_search", mark_search_active)
    window._simplified_home_page.search_edit.setText("庆余年")
    window._simplified_home_page.search_button.click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.global_search_container.isHidden()

    window.global_search_edit.clear()

    assert window._home_stack.currentWidget() is window._simplified_home_page
    assert window.nav_tabs.isHidden()
    assert window.global_search_container.isHidden()
    assert window.global_search_edit.text() == ""
    assert window._simplified_home_page.search_edit.text() == ""


def test_main_window_simplified_hotword_and_recommendation_start_global_search(
    qtbot,
    monkeypatch,
) -> None:
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(),
        global_search_hotkey_loader=lambda source, hot_type: [],
    )
    qtbot.addWidget(window)
    window.apply_home_mode("simplified")
    page = window._simplified_home_page
    page.set_hotwords([{"title": "热搜一", "query": "热搜查询"}])
    page.set_recommendations(
        [VodItem(vod_id="rec-1", vod_name="繁花", vod_pic="", vod_remarks="热门")]
    )
    started_keywords: list[str] = []
    monkeypatch.setattr(
        window,
        "_start_global_search",
        lambda: started_keywords.append(window.global_search_edit.text()),
    )

    page.hotword_buttons[0].click()
    window.apply_home_mode("simplified")
    page.set_recommendations(
        [VodItem(vod_id="rec-1", vod_name="繁花", vod_pic="", vod_remarks="热门")]
    )
    page.recommendation_buttons[0].click()

    assert started_keywords == ["热搜查询", "繁花"]


def test_main_window_simplified_recommendation_shows_poster_cover(
    qtbot,
    tmp_path,
) -> None:
    poster_path = tmp_path / "poster.png"
    image = QImage(80, 120, QImage.Format.Format_RGB32)
    image.fill(QColor("#ff6a3d"))
    assert image.save(str(poster_path))

    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(home_mode="simplified"),
        global_search_hotkey_loader=lambda source, hot_type: [],
    )
    qtbot.addWidget(window)
    window.apply_home_mode("simplified")
    qtbot.waitUntil(
        lambda: window._simplified_home_page.recommendations_status_label.text()
        == "暂无热门推荐"
    )

    window._simplified_home_page.set_recommendations(
        [
            VodItem(
                vod_id="rec-1",
                vod_name="繁花",
                vod_pic=str(poster_path),
                vod_remarks="热门",
            )
        ]
    )

    qtbot.waitUntil(
        lambda: not window._simplified_home_page.recommendation_buttons[0]
        .icon()
        .isNull()
    )


def test_main_window_switching_from_classic_to_browse_starts_deferred_plugin_load(qtbot) -> None:
    config = AppConfig(home_mode="classic")
    load_calls = []

    def plugin_loader_task():
        load_calls.append("load")
        yield {
            "id": "plugin-1",
            "title": "插件一",
            "controller": FakeStaticController(),
            "search_enabled": True,
            "sort_order": 0,
        }

    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        spider_plugins=[],
        plugin_loader_task=plugin_loader_task,
        plugin_manager=FakePluginManager(),
    )
    qtbot.addWidget(window)

    assert load_calls == []
    assert window._startup_plugin_load_state == "idle"

    window.apply_home_mode("browse")
    qtbot.waitUntil(lambda: window._startup_plugin_load_state == "idle")

    assert load_calls == ["load"]
    assert any(definition.key == "plugin:plugin-1" for definition in window._plugin_tab_definitions)


def test_main_window_apply_home_mode_classic_shows_classic_page(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition

    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    # Inject a fake plugin tab definition so _build_plugin_source_entries finds one
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", None, FakeStaticController()),
    ]

    window.apply_home_mode("classic")

    assert hasattr(window, "_classic_home_page")
    assert window._home_stack.currentWidget() is window._classic_home_page
    assert window.nav_tabs.isHidden()
    assert window.home_button.isHidden()
    assert (
        window.header_layout.indexOf(window._classic_home_page.source_button)
        < window.header_layout.indexOf(window.global_search_container)
    )
    assert window.header_layout.indexOf(window._classic_home_page.source_button) == 0


def test_main_window_classic_keeps_global_search_centered(qtbot) -> None:
    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    window.apply_home_mode("classic")

    search_index = window.header_layout.indexOf(window.global_search_container)
    leading_spacer = window.header_layout.itemAt(search_index - 1).spacerItem()
    center_spacer = window.header_layout.itemAt(search_index + 1).spacerItem()
    assert leading_spacer is not None
    assert center_spacer is not None
    assert leading_spacer.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding
    assert center_spacer.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding


def test_main_window_classic_source_picker_includes_builtin_and_plugin_sources(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition

    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", None, FakeStaticController()),
    ]

    window.apply_home_mode("classic")

    keys = list(window._classic_home_page.source_popup.source_buttons)
    assert "douban" in keys
    assert "telegram" in keys
    assert "live" in keys
    assert "browse" in keys
    assert "favorites" in keys
    assert "following" in keys
    assert "history" in keys
    assert "plugin:1" in keys


def test_main_window_classic_selecting_builtin_non_grid_source_opens_builtin_page(qtbot) -> None:
    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._classic_home_page.source_popup.source_button("favorites").click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.nav_tabs.nav_row_widget.isHidden()
    assert window.header_layout.indexOf(window._classic_home_page.source_button) == 0
    assert window.nav_tabs.currentWidget() is window.favorites_page
    assert config.last_selected_tab == "favorites"


def test_main_window_classic_douban_card_starts_global_search(qtbot) -> None:
    config = AppConfig(home_mode="classic", last_selected_tab="douban")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._classic_home_page.item_open_requested.emit(VodItem(vod_id="douban-1", vod_name="漫长的季节"))

    assert window.global_search_edit.text() == "漫长的季节"


def test_main_window_classic_live_folder_card_opens_folder(qtbot) -> None:
    class LiveFolderController(FakeStaticController):
        def __init__(self) -> None:
            self.folder_calls: list[str] = []

        def load_folder_items(self, vod_id: str):
            self.folder_calls.append(vod_id)
            return [VodItem(vod_id="live-child", vod_name="直播子频道")], 1

    controller = LiveFolderController()
    config = AppConfig(home_mode="classic", last_selected_tab="live")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        live_controller=controller,
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._classic_home_page.item_open_requested.emit(
        VodItem(vod_id="folder-1", vod_name="央视频道", vod_tag="folder")
    )

    qtbot.waitUntil(lambda: controller.folder_calls == ["folder-1"], timeout=2000)


def test_main_window_classic_header_builtin_shortcut_opens_builtin_page(qtbot) -> None:
    config = AppConfig()
    save_calls = []
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        save_config=lambda: save_calls.append(config.last_selected_tab),
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window.following_button.click()

    assert window._home_stack.currentWidget() is window.nav_tabs
    assert not window.nav_tabs.isHidden()
    assert window.nav_tabs.nav_row_widget.isHidden()
    assert window.header_layout.indexOf(window._classic_home_page.source_button) == 0
    assert window.nav_tabs.currentWidget() is window.following_page
    assert window._classic_home_page.current_source_key() == "following"
    assert window._classic_home_page.source_button.text() == "我的追更"
    assert window._classic_home_page.source_popup.source_button("following").isChecked()
    assert config.last_selected_tab == "following"
    assert save_calls[-1] == "following"


def test_main_window_classic_source_picker_uses_builtin_source_overrides(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition

    config = AppConfig(
        builtin_tab_overrides_json=(
            '{"order":["telegram","douban"],"hidden":["douban"],"renames":{"telegram":"纸飞机"}}'
        )
    )
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", None, FakeStaticController()),
    ]

    window.apply_home_mode("classic")

    buttons = window._classic_home_page.source_popup.source_buttons
    keys = list(buttons)
    assert "douban" not in keys
    assert keys[0] == "telegram"
    assert keys.index("plugin:1") > keys.index("telegram")
    assert buttons["telegram"].text() == "纸飞机"


def test_main_window_classic_source_picker_refreshes_after_builtin_overrides_saved(qtbot) -> None:
    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    window.apply_home_mode("classic")
    window._handle_builtin_tab_overrides_saved(
        '{"order":["telegram","douban"],"hidden":["douban"],"renames":{"telegram":"纸飞机"}}'
    )

    buttons = window._classic_home_page.source_popup.source_buttons
    assert "douban" not in buttons
    assert list(buttons)[0] == "telegram"
    assert buttons["telegram"].text() == "纸飞机"


def test_main_window_classic_source_picker_refreshes_when_plugins_load_later(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition

    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", None, FakeStaticController()),
    ]
    window._refresh_classic_source_entries_if_active()

    keys = list(window._classic_home_page.source_popup.source_buttons)
    assert "plugin:1" in keys


def test_main_window_classic_source_picker_lists_enabled_plugins_without_loading(qtbot) -> None:
    config = AppConfig()
    manager = FakePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
    )
    qtbot.addWidget(window)

    window.apply_home_mode("classic")

    keys = list(window._classic_home_page.source_popup.source_buttons)
    assert "plugin:1" in keys
    assert "plugin:2" in keys
    assert manager.load_plugins_calls == []


def test_main_window_classic_source_picker_loads_selected_plugin_on_demand(qtbot) -> None:
    config = AppConfig()
    manager = FakePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._classic_home_page.source_popup.source_button("plugin:2").click()

    assert manager.load_plugins_calls == [["2"]]
    assert window._classic_home_page.current_source_key() == "plugin:2"


def test_main_window_classic_global_search_loads_and_searches_all_enabled_plugins(qtbot) -> None:
    class SearchablePluginManager(FakePluginManager):
        def __init__(self) -> None:
            super().__init__()
            self.controllers: dict[str, SearchableController] = {}

        def load_plugins(self, plugin_ids, drive_detail_loader=None, offline_download_detail_loader=None):
            del drive_detail_loader, offline_download_detail_loader
            requested = {str(plugin_id) for plugin_id in plugin_ids}
            self.load_plugins_calls.append(sorted(requested))
            definitions = []
            for plugin in self.plugins:
                plugin_id = str(plugin.id)
                if not plugin.enabled or plugin_id not in requested:
                    continue
                controller = SearchableController([_vod(f"{plugin.display_name}结果")], total=1)
                self.controllers[plugin_id] = controller
                definitions.append(
                    {
                        "id": plugin_id,
                        "title": plugin.display_name,
                        "controller": controller,
                        "search_enabled": True,
                    }
                )
            return definitions

    config = AppConfig(home_mode="classic")
    manager = SearchablePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        telegram_controller=SearchableController([]),
        plugin_manager=manager,
    )
    qtbot.addWidget(window)

    window.global_search_edit.setText("庆余年")
    window.global_search_button.click()

    qtbot.waitUntil(lambda: manager.load_plugins_calls == [["1", "2", "3"]])
    qtbot.waitUntil(
        lambda: sorted(definition.key for definition in window._plugin_tab_definitions)
        == ["plugin:1", "plugin:2", "plugin:3"]
    )
    qtbot.waitUntil(
        lambda: all(
            controller.search_calls == [("庆余年", 1)]
            for controller in manager.controllers.values()
        )
    )


def test_classic_global_search_category_limits_lazy_plugin_loading(qtbot, monkeypatch) -> None:
    manager = FakePluginManager()
    manager.plugins[0].categories = "漫画"
    manager.plugins[1].categories = "网盘,短剧"
    manager.plugins[2].categories = "动漫"
    manager.plugins[2].enabled = False
    controller = SearchableController([_vod("短剧")])

    def load_plugins(plugin_ids, **kwargs):
        manager.load_plugins_calls.append(plugin_ids)
        if "2" not in plugin_ids:
            return []
        return [{"id": "2", "title": "插件2", "controller": controller, "categories": "网盘,短剧"}]

    monkeypatch.setattr(manager, "load_plugins", load_plugins)
    window = MainWindow(
        FakeStaticController(), DummyHistoryController(), FakePlayerController(),
        AppConfig(home_mode="classic"), plugin_manager=manager,
    )
    qtbot.addWidget(window)
    combo = window.plugin_category_combo
    assert window.global_search_container.isAncestorOf(combo)
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "全部分类", "漫画", "网盘", "短剧",
    ]
    assert manager.load_plugins_calls == []
    combo.setCurrentText("短剧")
    window.global_search_edit.setText("三体")
    window.global_search_button.click()
    qtbot.waitUntil(lambda: not window._global_search_in_progress)
    assert manager.load_plugins_calls == [["2"]]
    assert controller.search_calls == [("三体", 1)]
    assert combo.currentText() == "短剧"
    combo.setCurrentText("漫画")
    window.global_search_button.click()
    assert manager.load_plugins_calls == [["2"], ["1"]]
    assert window.global_search_status_label.text() == "无可搜索来源"
    assert window.nav_tabs.count() == 0
    assert controller.search_calls == [("三体", 1)]


def test_main_window_classic_clear_global_search_returns_to_classic_home(qtbot) -> None:
    config = AppConfig(home_mode="classic", last_selected_tab="douban")
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        telegram_controller=SearchableController([_vod("Telegram One")], total=1),
    )
    qtbot.addWidget(window)

    assert window._home_stack.currentWidget() is window._classic_home_page

    window.global_search_edit.setText("庆余年")
    window.global_search_button.click()

    qtbot.waitUntil(lambda: window._home_stack.currentWidget() is window.nav_tabs)
    assert not window.nav_tabs.isHidden()

    window.global_search_edit.clear()

    assert window._home_stack.currentWidget() is window._classic_home_page
    assert window.nav_tabs.isHidden()
    assert not window.global_search_container.isHidden()
    assert window.header_layout.indexOf(window._classic_home_page.source_button) == 0


def test_main_window_classic_source_picker_persists_selected_source(qtbot) -> None:
    config = AppConfig()
    manager = FakePluginManager()
    save_calls = []
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
        save_config=lambda: save_calls.append(config.last_selected_tab),
    )
    qtbot.addWidget(window)
    window.apply_home_mode("classic")

    window._classic_home_page.source_popup.source_button("plugin:2").click()

    assert config.last_selected_tab == "plugin:2"
    assert save_calls[-1] == "plugin:2"


def test_main_window_classic_source_picker_refreshes_after_plugin_added(qtbot) -> None:
    config = AppConfig(home_mode="classic")
    manager = FakePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
    )
    qtbot.addWidget(window)

    manager.plugins.append(
        SimpleNamespace(
            id=4,
            display_name="插件4",
            enabled=True,
            config_text="token=4\n",
            sort_order=3,
        )
    )

    assert window._reload_changed_plugin_tabs(["4"]) is True

    assert "plugin:4" in window._classic_home_page.source_popup.source_buttons
    assert window._classic_home_page.source_popup.source_button("plugin:4").text() == "插件4"


def test_main_window_classic_source_picker_refreshes_after_plugin_deleted(qtbot) -> None:
    config = AppConfig(home_mode="classic")
    manager = FakePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
    )
    qtbot.addWidget(window)

    manager.plugins = [plugin for plugin in manager.plugins if plugin.id != 2]

    assert window._reload_changed_plugin_tabs(["2"]) is True

    assert "plugin:2" not in window._classic_home_page.source_popup.source_buttons


def test_main_window_classic_restores_last_selected_source(qtbot) -> None:
    config = AppConfig()
    config.home_mode = "classic"
    config.last_selected_tab = "plugin:2"
    manager = FakePluginManager()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        plugin_manager=manager,
    )
    qtbot.addWidget(window)

    window.apply_home_mode("classic")

    assert window._classic_home_page.current_source_title() == "插件2"
    assert window._classic_home_page.current_source_key() == "plugin:2"


def test_main_window_classic_restores_last_selected_category_tab(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition
    from atv_player.ui.poster_grid_page import PosterGridPage

    config = AppConfig(
        home_mode="classic",
        last_selected_tab="plugin:1",
        last_selected_category_tab="plugin:1",
        last_selected_category_id="tv",
    )
    controller = ClassicCategoryController()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", PosterGridPage(controller), controller),
    ]
    config.last_selected_tab = "plugin:1"

    window.apply_home_mode("classic")

    assert window._classic_home_page.current_source_key() == "plugin:1"
    assert window._classic_home_page.current_category_id() == "tv"
    assert controller.item_calls == [("tv", 1)]


def test_main_window_classic_persists_selected_category_tab(qtbot) -> None:
    from atv_player.ui.main_window import _TabDefinition
    from atv_player.ui.poster_grid_page import PosterGridPage

    config = AppConfig(home_mode="classic", last_selected_tab="plugin:1")
    save_calls = []
    controller = ClassicCategoryController()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
        save_config=lambda: save_calls.append((config.last_selected_category_tab, config.last_selected_category_id)),
    )
    qtbot.addWidget(window)
    window._plugin_tab_definitions = [
        _TabDefinition("plugin:1", "测试源", PosterGridPage(controller), controller),
    ]
    config.last_selected_tab = "plugin:1"
    window.apply_home_mode("classic")

    window._classic_home_page.category_tab_bar.setCurrentIndex(1)

    assert config.last_selected_category_tab == "plugin:1"
    assert config.last_selected_category_id == "tv"
    assert ("plugin:1", "tv") in save_calls


def test_main_window_classic_source_picker_has_limited_width(qtbot) -> None:
    config = AppConfig()
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        config,
    )
    qtbot.addWidget(window)

    window.apply_home_mode("classic")

    assert window._classic_home_page.source_button.maximumWidth() <= 180


def test_media_home_separates_manga_before_pagination_and_resumes_first_page(qtbot) -> None:
    from dataclasses import replace

    from atv_player.controllers.history_controller import HistoryController

    original = MediaHistoryController().load_page(1, 1)[0][0]
    manga = replace(original, no_sync=True, key="book", vod_name="漫画", vod_remarks="第 2 章",
                    position=0, duration=25000)
    videos = [replace(original, key=str(i), create_time=10 + i) for i in range(14)]
    repo = SimpleNamespace(list_histories=lambda: [*videos, manga])
    history = HistoryController(playback_history_repository=repo)
    window = MainWindow(FakeStaticController(), history, FakePlayerController(), AppConfig())
    qtbot.addWidget(window)
    opened = []
    window.open_history_detail = opened.append
    window.apply_home_mode("media")
    page = window._media_home_page
    qtbot.waitUntil(lambda: len(page.reading_buttons) == 1)
    assert len(page.continue_buttons) == 12
    assert "第 2 章 · 1/25 页" in page.reading_buttons[0].toolTip()
    page.reading_buttons[0].click()
    assert opened == [manga]
    records = window.history_page
    records.reading_button.click()
    qtbot.waitUntil(lambda: records.records == [manga])
    records.continue_button.click()
    assert not records.reading_button.isChecked()
    qtbot.waitUntil(lambda: len(records.records) == 14)
    assert manga not in records.records
