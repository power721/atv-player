"""电视模式的多线路频道: 清晰度下拉框当线路选择器, 起播失败自动换同一频道的下一条线路。

频道表还是一个频道一项(上下换台不会被同频道的线路绊住), 其余线路挂在条目上。
"""

import pytest
from PySide6.QtCore import Qt

from atv_player.controllers.player_controller import PlayerSession
from atv_player.models import (
    AppConfig,
    LiveChannelLine,
    PlaybackSource,
    PlaybackSourceGroup,
    PlayItem,
    VodItem,
)
from atv_player.ui.player_window import PlayerWindow
from tests.test_danmaku_session_switch_cancel import FakePlayerController


@pytest.fixture(autouse=True)
def prevent_real_mpv_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atv_player.player.mpv_widget.MpvWidget.load", lambda self, *args, **kwargs: None)


def _channel(source: str, group: str, name: str, *lines: str | tuple[str, dict[str, str]]) -> PlayItem:
    """一个电视频道, lines 是它的线路(地址, 或 (地址, 请求头)), 起播落在第一条上。"""
    channel_lines = [
        LiveChannelLine(url=line, headers={}) if isinstance(line, str) else LiveChannelLine(url=line[0], headers=dict(line[1]))
        for line in lines
    ]
    return PlayItem(
        title=name,
        url=channel_lines[0].url,
        headers=dict(channel_lines[0].headers),
        vod_id=f"custom-channel:{source}:{name}",
        play_source=source,
        live_channel_name=name,
        live_group_name=group,
        live_lines=channel_lines,
    )


def _tv_source(label: str, groups: dict[str, list[PlayItem]]) -> PlaybackSourceGroup:
    playlist = [channel for channels in groups.values() for channel in channels]
    return PlaybackSourceGroup(label=label, sources=[PlaybackSource(label=label, playlist=playlist)])


def _tv_session(sources: list[PlaybackSourceGroup], *, start_index: int = 0) -> PlayerSession:
    playlists = [group.sources[0].playlist for group in sources]
    return PlayerSession(
        vod=VodItem(vod_id=playlists[0][start_index].vod_id, vod_name=playlists[0][start_index].title, detail_style="live"),
        playlist=playlists[0],
        playlists=playlists,
        playlist_index=0,
        source_groups=list(sources),
        start_index=start_index,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
        source_mode="tv",
        expected_source_group_count=len(sources),
    )


def _open_tv_session(qtbot, monkeypatch, sources: list[PlaybackSourceGroup], *, start_index: int = 0, config=None):
    loads: list[tuple[str, object]] = []
    window = PlayerWindow(FakePlayerController(), config=config, save_config=lambda: None)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_video_load", lambda url, **kwargs: loads.append((url, kwargs.get("headers"))))
    # 不走 m3u8 预处理(它把地址换成本地代理地址, 还在后台线程里跑): 起播同步落到 _video_load, 记下的就是线路地址
    monkeypatch.setattr(window, "_start_playback_prepare", lambda **kwargs: False)
    session = _tv_session(sources, start_index=start_index)
    window.open_session(session)
    qtbot.waitUntil(lambda: bool(loads), timeout=3000)
    return window, session, loads


def _combo_texts(combo) -> list[str]:
    return [combo.itemText(index) for index in range(combo.count())]


_CCTV1_LINES = (
    ("https://live.example/1a.m3u8", {"Referer": "https://a.example/"}),
    ("https://live.example/1b.m3u8", {"User-Agent": "UA-B"}),
    "https://live.example/1c.m3u8",
)


def test_tv_multi_line_channel_lists_lines_in_quality_combo(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [
            _tv_source(
                "iptv",
                {
                    "央视频道": [
                        _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES),
                        _channel("iptv", "央视频道", "CCTV-2", "https://live.example/2.m3u8"),
                    ],
                    "卫视频道": [_channel("iptv", "卫视频道", "湖南卫视", "https://live.example/hn.m3u8")],
                },
            )
        ],
    )
    combo = window.video_quality_combo

    # 直播会话本来收起清晰度下拉框; 多线路的频道拿它选线路, 每条线路一项
    assert combo.isHidden() is False
    assert combo.isEnabled() is True
    assert _combo_texts(combo) == ["线路 1", "线路 2", "线路 3"]
    assert [combo.itemData(index) for index in range(combo.count())] == ["live-line-0", "live-line-1", "live-line-2"]
    assert combo.itemData(1, Qt.ItemDataRole.ToolTipRole) == "https://live.example/1b.m3u8"
    assert combo.currentIndex() == 0
    assert loads == [("https://live.example/1a.m3u8", {"Referer": "https://a.example/"})]

    combo.setCurrentIndex(1)

    # 换线路 = 这个频道从头播另一条线路(带它自己的请求头), 频道不变
    qtbot.waitUntil(lambda: len(loads) == 2, timeout=3000)
    item = session.playlist[0]
    assert loads[1] == ("https://live.example/1b.m3u8", {"User-Agent": "UA-B"})
    assert (item.live_line_index, item.url, item.headers) == (1, "https://live.example/1b.m3u8", {"User-Agent": "UA-B"})
    assert window.current_index == 0
    assert combo.currentIndex() == 1

    # 正在播的线路再选一次: 不重播
    window._change_video_quality_selection(1)
    assert len(loads) == 2

    # 选回线路 1 就回到线路 1
    combo.setCurrentIndex(0)
    qtbot.waitUntil(lambda: len(loads) == 3, timeout=3000)
    assert loads[2] == ("https://live.example/1a.m3u8", {"Referer": "https://a.example/"})
    assert combo.currentIndex() == 0

    # 单线路的频道没有可选的: 换台后下拉框收起
    window.play_next()
    qtbot.waitUntil(lambda: len(loads) == 4, timeout=3000)
    assert combo.isHidden() is True
    assert _combo_texts(combo) == ["清晰度"]
    assert combo.isEnabled() is False


def test_tv_channel_line_failure_switches_to_next_line_of_same_channel(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [_tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]})],
    )

    # 没开"播放失败自动切换线路"也换: 同一频道的下一条线路不算换源
    window._handle_playback_failed("播放失败: 线路 1 连不上")

    qtbot.waitUntil(lambda: len(loads) == 2, timeout=3000)
    assert loads[1] == ("https://live.example/1b.m3u8", {"User-Agent": "UA-B"})
    assert window.current_index == 0
    assert window.playback_switch_line_button.isHidden() is True

    window._handle_playback_failed("播放失败: 线路 2 连不上")
    qtbot.waitUntil(lambda: len(loads) == 3, timeout=3000)
    assert loads[2] == ("https://live.example/1c.m3u8", {})

    # 每条线路只试一次: 都试过了不再绕回线路 1, 停在失败提示上等用户重试或手动换线路
    window._handle_playback_failed("播放失败: 线路 3 连不上")
    assert len(loads) == 3
    assert window._startup_state.stage.value == "failed"
    # 只有一个直播源也有"换线路"可点: 换的是同一频道的线路
    assert window.playback_switch_line_button.isHidden() is False
    assert "线路 1 播放失败，切换线路 2" in window.log_view.toPlainText()
    assert "线路 2 播放失败，切换线路 3" in window.log_view.toPlainText()


def test_tv_channel_line_failures_are_forgotten_once_channel_plays(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [_tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]})],
    )
    window._handle_playback_failed("播放失败: 线路 1 连不上")
    qtbot.waitUntil(lambda: len(loads) == 2, timeout=3000)
    window._handle_playback_failed("播放失败: 线路 2 连不上")
    qtbot.waitUntil(lambda: len(loads) == 3, timeout=3000)
    window._handle_playback_failed("播放失败: 线路 3 连不上")
    assert window._startup_state.stage.value == "failed"

    window._handle_video_picture_state_changed("visible")

    # 出画了: 这一轮的失败记录清掉, 下次这个频道再起播失败又从它的线路挨个试
    assert window._failed_live_lines == set()
    window._handle_playback_failed("播放失败: 已经在播之后断流")

    # 已经出画之后才失败的不自动换线路(同换源): 只报失败
    assert len(loads) == 3
    assert window._startup_state.stage.value == "failed"


def test_tv_switch_line_button_cycles_channel_lines_before_other_sources(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [
            _tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]}),
            _tv_source("APTV", {"央视IPV4": [_channel("APTV", "央视IPV4", "CCTV-1", "https://live.example/aptv-1.m3u8")]}),
        ],
    )
    # 线路挨个试到失败为止
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 连不上")
        qtbot.waitUntil(lambda expected=expected: len(loads) == expected, timeout=3000)
    window._handle_playback_failed("播放失败: 连不上")
    assert window._startup_state.stage.value == "failed"

    # 手动点"换线路": 这个频道还有别的线路就绕回去再试(线路 3 → 线路 1), 不跳去别的源
    window._switch_line_after_failure()

    qtbot.waitUntil(lambda: len(loads) == 4, timeout=3000)
    assert loads[3] == ("https://live.example/1a.m3u8", {"Referer": "https://a.example/"})
    assert session.source_group_index == 0
    assert window.current_index == 0
    assert window.video_quality_combo.currentIndex() == 0
    # 手动换线路算新一轮: 失败记录清空, 再连不上又能接着往下试
    assert window._failed_live_lines == set()
    window._handle_playback_failed("播放失败: 连不上")
    qtbot.waitUntil(lambda: len(loads) == 5, timeout=3000)
    assert loads[4][0] == "https://live.example/1b.m3u8"


def test_tv_channel_line_failure_falls_back_to_other_source_after_all_lines(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [
            _tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]}),
            _tv_source("APTV", {"央视IPV4": [_channel("APTV", "央视IPV4", "CCTV-1", "https://live.example/aptv-1.m3u8")]}),
        ],
        config=AppConfig(playback_auto_switch_source_on_failure=True),
    )

    # 开了"播放失败自动切换线路": 先把这个频道的线路试完, 再换到别的源
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 连不上")
        qtbot.waitUntil(lambda expected=expected: len(loads) == expected, timeout=3000)
    window._handle_playback_failed("播放失败: 连不上")

    qtbot.waitUntil(lambda: len(loads) == 4, timeout=3000)
    assert loads[3] == ("https://live.example/aptv-1.m3u8", {})
    assert session.source_group_index == 1


def test_tv_multi_line_channel_video_menu_lists_lines(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [_tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]})],
    )

    menu = window._build_video_quality_menu(window)

    # 视频右键菜单里的"清晰度"子菜单, 对多线路的频道叫"线路"
    assert menu.title() == "线路"
    actions = menu.actions()
    assert [action.text() for action in actions] == ["线路 1", "线路 2", "线路 3"]
    assert [action.isChecked() for action in actions] == [True, False, False]

    actions[2].trigger()

    qtbot.waitUntil(lambda: len(loads) == 2, timeout=3000)
    assert loads[1] == ("https://live.example/1c.m3u8", {})
    assert window.video_quality_combo.currentIndex() == 2


def test_tv_multi_line_channel_tooltip_lists_line_addresses(qtbot, monkeypatch) -> None:
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [
            _tv_source(
                "iptv",
                {
                    "央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)],
                    "卫视频道": [_channel("iptv", "卫视频道", "湖南卫视", "https://live.example/hn.m3u8")],
                },
            )
        ],
    )
    tree = window.bilibili_playlist_tree

    # 频道树里多线路的频道还是一行, 悬停列出每条线路的地址
    assert tree.topLevelItem(0).childCount() == 1
    assert tree.topLevelItem(0).child(0).toolTip(0) == (
        "CCTV-1\n线路 1: https://live.example/1a.m3u8\n线路 2: https://live.example/1b.m3u8\n"
        "线路 3: https://live.example/1c.m3u8"
    )
    assert tree.topLevelItem(1).child(0).toolTip(0) == "湖南卫视"


def test_tv_channel_line_switch_prepares_the_new_line_not_the_previous_one(qtbot, monkeypatch) -> None:
    loads: list[str] = []
    prepared: list[tuple[str, dict[str, str]]] = []
    window = PlayerWindow(FakePlayerController(), save_config=lambda: None)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_video_load", lambda url, **kwargs: loads.append(url))
    real_prepare = window._m3u8_ad_filter.prepare

    def spy_prepare(url, headers=None, **kwargs):
        prepared.append((url, dict(headers or {})))
        return real_prepare(url, headers, **kwargs)

    monkeypatch.setattr(window._m3u8_ad_filter, "prepare", spy_prepare)
    session = _tv_session([_tv_source("iptv", {"央视频道": [_channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)]})])
    window.open_session(session)
    qtbot.waitUntil(lambda: bool(loads), timeout=3000)
    item = session.playlist[0]

    # 真实的 m3u8 起播: 预处理把地址换成本地代理地址, original_url 上记着线路 1 的地址
    assert prepared == [("https://live.example/1a.m3u8", {"Referer": "https://a.example/"})]
    assert item.original_url == "https://live.example/1a.m3u8"
    assert item.url != item.original_url

    window._select_live_channel_line(1)

    # 换到线路 2: 预处理的是线路 2 的地址、带线路 2 的请求头, 不会拿 original_url 上线路 1 的地址去播
    qtbot.waitUntil(lambda: len(prepared) == 2 and len(loads) == 2, timeout=3000)
    assert prepared[1] == ("https://live.example/1b.m3u8", {"User-Agent": "UA-B"})
    assert item.original_url == "https://live.example/1b.m3u8"
    assert (item.live_line_index, item.headers) == (1, {"User-Agent": "UA-B"})
