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
from atv_player.player.mpv_widget import MpvWidget
from atv_player.ui.player_window import PlayerWindow
from tests.test_danmaku_session_switch_cancel import FakePlayerController
from tests.test_mpv_widget import _FORCE_WINDOW_DUMMY_PARAMS, _PictureStatePlayer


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


def _open_session(qtbot, monkeypatch, session: PlayerSession, *, config=None):
    loads: list[tuple[str, object]] = []
    window = PlayerWindow(FakePlayerController(), config=config, save_config=lambda: None)
    qtbot.addWidget(window)
    monkeypatch.setattr(
        window,
        "_video_load",
        lambda url, **kwargs: loads.append((url, kwargs.get("headers"))),
    )
    # 不走 m3u8 预处理(它把地址换成本地代理地址, 还在后台线程里跑):
    # 起播同步落到 _video_load, 记下的就是线路地址
    monkeypatch.setattr(window, "_start_playback_prepare", lambda **kwargs: False)
    window.open_session(session)
    _wait_loads(qtbot, loads, 1)
    return window, session, loads


def _open_tv_session(
    qtbot,
    monkeypatch,
    sources: list[PlaybackSourceGroup],
    *,
    start_index: int = 0,
    config=None,
):
    session = _tv_session(sources, start_index=start_index)
    return _open_session(qtbot, monkeypatch, session, config=config)


def _channel_lines_session(*urls: str, start_index: int = 0) -> PlayerSession:
    """单频道的直播会话(网络直播页点开的频道): 一条线路一个条目。"""
    playlist = [
        PlayItem(
            title=f"CCTV9 {index + 1}",
            url=url,
            vod_id="custom-channel:19:channel-27",
            index=index,
        )
        for index, url in enumerate(urls)
    ]
    return PlayerSession(
        vod=VodItem(
            vod_id="custom-channel:19:channel-27",
            vod_name="CCTV9",
            detail_style="live",
        ),
        playlist=playlist,
        playlists=[playlist],
        # playlist_index 是第几张播放列表(这里只有一张); 从哪条线路起播看 start_index
        playlist_index=0,
        start_index=start_index,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
        source_mode="custom",
    )


def _wait_loads(qtbot, loads: list, count: int) -> None:
    qtbot.waitUntil(lambda: len(loads) == count, timeout=3000)


def _combo_texts(combo) -> list[str]:
    return [combo.itemText(index) for index in range(combo.count())]


_CCTV1_LINES = (
    ("https://live.example/1a.m3u8", {"Referer": "https://a.example/"}),
    ("https://live.example/1b.m3u8", {"User-Agent": "UA-B"}),
    "https://live.example/1c.m3u8",
)

_CCTV1_KEY = "custom-channel:iptv:CCTV-1"


def _cctv1_source() -> PlaybackSourceGroup:
    """只有一个多线路频道 CCTV-1 的直播源。"""
    channel = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    return _tv_source("iptv", {"央视频道": [channel]})


def _open_cctv1(qtbot, monkeypatch):
    return _open_tv_session(qtbot, monkeypatch, [_cctv1_source()])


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


def test_tv_channel_line_failure_switches_line_when_vo_reports_dummy_params_before_load(
    qtbot, monkeypatch
) -> None:
    """起播时 mpv 还没加载媒体, VO 就报了非空的 video-out-params(force-window 的假图)。

    这不是出画: 这时起播失败仍要自动换线路。曾把它当成已出画, 换线路和换源一起被闸掉
    (mpv 0.41 + quality 渲染档实测: 线路挂死 20 多秒报 -13, 停在失败提示上不换)。
    """
    loads: list[str] = []

    def load_with_dummy_vo_params(self, url, **kwargs):
        loads.append(url)
        self._set_video_picture_state("loading")
        # 核心刚创建: 观察者一注册, mpv 就把假图的 video-out-params 推过来
        self._video_out_params_handler("video-out-params", _FORCE_WINDOW_DUMMY_PARAMS)

    monkeypatch.setattr(MpvWidget, "load", load_with_dummy_vo_params)
    window = PlayerWindow(FakePlayerController(), save_config=lambda: None)
    qtbot.addWidget(window)
    player = _PictureStatePlayer()
    window.video_widget._player = player
    window.video_widget._register_player_events()
    monkeypatch.setattr(window, "_start_playback_prepare", lambda **kwargs: False)
    channel = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    session = _tv_session([_tv_source("iptv", {"央视频道": [channel]})])
    window.open_session(session)
    qtbot.waitUntil(lambda: bool(loads), timeout=3000)

    assert loads == ["https://live.example/1a.m3u8"]
    # 媒体没加载成功过, 不算出画
    assert window._startup_state.stage.value != "playing"

    player.end_file_error(-13)

    qtbot.waitUntil(lambda: len(loads) == 2, timeout=3000)
    assert loads[1] == "https://live.example/1b.m3u8"
    assert "线路 1 播放失败，切换线路 2" in window.log_view.toPlainText()


def test_tv_channel_line_failures_are_forgotten_after_stable_playback(
    qtbot, monkeypatch
) -> None:
    window, session, loads = _open_cctv1(qtbot, monkeypatch)
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 线路连不上")
        _wait_loads(qtbot, loads, expected)
    window._handle_playback_failed("播放失败: 线路连不上")
    assert window._startup_state.stage.value == "failed"

    window.show()
    window.is_playing = True
    window._handle_video_picture_state_changed("visible")

    all_failed = {(_CCTV1_KEY, index) for index in range(3)}
    # 刚出画还不算这条线路可用: 失败记录先留着,
    # 它要是马上又断, 接着往下试、不绕回刚失败的线路
    assert window._failed_live_lines == all_failed
    window._live_stable_since -= window._LIVE_STABLE_SECONDS / 2
    window._check_live_stream_health()
    assert window._failed_live_lines == all_failed

    # 稳稳播够 _LIVE_STABLE_SECONDS: 这一轮的失败记录清掉,
    # 下次这个频道再断又从它的线路挨个试
    window._live_stable_since -= window._LIVE_STABLE_SECONDS
    window._check_live_stream_health()
    assert window._failed_live_lines == set()


def test_tv_channel_failure_after_picture_switches_to_next_line(
    qtbot, monkeypatch
) -> None:
    window, session, loads = _open_cctv1(qtbot, monkeypatch)
    window._handle_video_picture_state_changed("visible")

    # 已经出画之后线路断了(报错): 直播照样换同一频道的下一条线路, 频道不变
    window._handle_playback_failed("播放失败: 播着播着断了")

    _wait_loads(qtbot, loads, 2)
    assert loads[1][0] == "https://live.example/1b.m3u8"
    assert (window.current_index, session.playlist[0].live_line_index) == (0, 1)


def test_tv_channel_stream_end_switches_to_next_line_not_next_channel(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    cctv2 = _channel("iptv", "央视频道", "CCTV-2", "https://live.example/2.m3u8")
    source = _tv_source("iptv", {"央视频道": [cctv1, cctv2]})
    window, session, loads = _open_tv_session(qtbot, monkeypatch, [source])
    window._handle_video_picture_state_changed("visible")

    # 上游挂掉时 mpv 多数报"播完了"(EOF)而不是报错: 这是线路断了, 不是该换台
    window._handle_playback_finished()

    _wait_loads(qtbot, loads, 2)
    assert loads[1][0] == "https://live.example/1b.m3u8"
    assert (window.current_index, len(session.playlist)) == (0, 2)
    assert "线路 1 断流，切换线路 2" in window.log_view.toPlainText()

    # 线路 2、3 也没出画就断了: 这个频道的线路都试过了,
    # 交回原来的收尾逻辑(不在这里绕圈)
    window._handle_playback_failed("播放失败: 连不上")
    _wait_loads(qtbot, loads, 3)
    window._handle_playback_failed("播放失败: 连不上")
    assert len(loads) == 3
    assert window._startup_state.stage.value == "failed"
    assert window.current_index == 0


def test_tv_channel_stuck_buffering_switches_to_next_line(
    qtbot, monkeypatch
) -> None:
    window, session, loads = _open_cctv1(qtbot, monkeypatch)
    window.show()
    # 看门狗随会话起播
    assert window._live_watchdog_timer.isActive() is True
    window._handle_video_picture_state_changed("visible")
    # 分片拉不到、播放列表不再更新: mpv 停在缓冲上, 不报错也不结束
    window.video_widget._observed_properties["paused-for-cache"] = True

    window._check_live_stream_health()
    # 偶尔卡一下不算断
    window._live_buffering_since -= window._LIVE_STALL_SECONDS / 2
    window._check_live_stream_health()
    assert len(loads) == 1

    # 一直卡着超过 _LIVE_STALL_SECONDS: 换线路
    window._live_buffering_since -= window._LIVE_STALL_SECONDS
    window._check_live_stream_health()

    _wait_loads(qtbot, loads, 2)
    assert loads[1][0] == "https://live.example/1b.m3u8"
    stall = int(window._LIVE_STALL_SECONDS)
    assert f"线路 1 卡住超过 {stall} 秒，切换线路 2" in window.log_view.toPlainText()


def test_live_watchdog_ignores_stall_while_user_paused(
    qtbot, monkeypatch
) -> None:
    window, session, loads = _open_cctv1(qtbot, monkeypatch)
    window.show()
    window._handle_video_picture_state_changed("visible")
    window.video_widget._observed_properties["paused-for-cache"] = True

    # 用户自己按了暂停: 卡着是正常的, 不换线路
    window.is_playing = False
    window._check_live_stream_health()
    window._live_buffering_since = 1.0  # 已经"卡"了很久
    window._check_live_stream_health()
    assert len(loads) == 1


def test_tv_channel_slow_start_switches_to_next_line(
    qtbot, monkeypatch
) -> None:
    window, session, loads = _open_cctv1(qtbot, monkeypatch)
    window.show()
    # 起播阶段: _live_load_started_at 是 _start_current_item_playback 里记的
    assert window._live_load_started_at is not None

    # 播放列表给得出、分片永远不来: mpv 不报错也不结束,
    # 等够 _LIVE_START_TIMEOUT_SECONDS 就换线路
    window._live_load_started_at -= window._LIVE_START_TIMEOUT_SECONDS / 2
    window._check_live_stream_health()
    assert len(loads) == 1
    window._live_load_started_at -= window._LIVE_START_TIMEOUT_SECONDS
    window._check_live_stream_health()

    _wait_loads(qtbot, loads, 2)
    assert loads[1][0] == "https://live.example/1b.m3u8"
    timeout = int(window._LIVE_START_TIMEOUT_SECONDS)
    assert f"起播超过 {timeout} 秒还没有画面" in window.log_view.toPlainText()


def test_single_channel_live_session_advances_to_next_line_on_failure(
    qtbot, monkeypatch
) -> None:
    urls = (
        "https://live.example/9a.m3u8",
        "https://live.example/9b.m3u8",
        "https://live.example/9c.m3u8",
    )
    window, session, loads = _open_session(
        qtbot, monkeypatch, _channel_lines_session(*urls)
    )

    # 网络直播页点开的频道: 线路就是播放列表里的条目, 失败就顺延到下一条线路
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 连不上")
        _wait_loads(qtbot, loads, expected)
    assert [url for url, _headers in loads] == list(urls)
    assert window.current_index == 2

    # 每条线路一轮只试一次: 都试过了停在失败提示上, 不绕回线路 1
    window._handle_playback_failed("播放失败: 连不上")
    assert len(loads) == 3
    assert window._startup_state.stage.value == "failed"
    assert "线路 2 播放失败，切换线路 3" in window.log_view.toPlainText()

    # 重新点播算新一轮: 失败记录作废, 再断了又能接着往下试(绕回线路 1)
    window._play_item_at_index(2)
    _wait_loads(qtbot, loads, 4)
    assert window._failed_live_lines == set()
    window._handle_playback_failed("播放失败: 连不上")
    _wait_loads(qtbot, loads, 5)
    assert loads[4][0] == urls[0]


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


def test_tv_channel_with_all_lines_down_switches_to_same_channel_of_other_source(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    hunan = _channel("iptv", "卫视频道", "湖南卫视", "https://live.example/hn.m3u8")
    baoku = _channel("APTV", "其他", "文物宝库", "https://live.example/baoku.m3u8")
    aptv_url = "https://live.example/aptv-1.m3u8"
    aptv_cctv1 = _channel("APTV", "央视IPV4", "CCTV-1", aptv_url)
    sources = [
        _tv_source("iptv", {"央视频道": [cctv1], "卫视频道": [hunan]}),
        _tv_source("APTV", {"其他": [baoku], "央视IPV4": [aptv_cctv1]}),
    ]
    config = AppConfig(playback_auto_switch_source_on_failure=True)
    window, session, loads = _open_tv_session(
        qtbot, monkeypatch, sources, config=config
    )

    # 这个频道的线路都试过了, 开着"播放失败自动切换线路": 换到别的源里的同名频道
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 连不上")
        _wait_loads(qtbot, loads, expected)
    window._handle_playback_failed("播放失败: 连不上")

    _wait_loads(qtbot, loads, 4)
    # 是 APTV 的 CCTV-1(频道表里排第 2), 不是和它同下标的"文物宝库"
    assert loads[3][0] == "https://live.example/aptv-1.m3u8"
    assert session.source_group_index == 1
    assert window.session.playlist[window.current_index].title == "CCTV-1"


def test_tv_channel_with_all_lines_down_stays_put_when_no_other_source_has_it(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    baoku = _channel("APTV", "其他", "文物宝库", "https://live.example/baoku.m3u8")
    sources = [
        _tv_source("iptv", {"央视频道": [cctv1]}),
        _tv_source("APTV", {"其他": [baoku]}),
    ]
    config = AppConfig(playback_auto_switch_source_on_failure=True)
    window, session, loads = _open_tv_session(
        qtbot, monkeypatch, sources, config=config
    )

    # 别的源里没有同名频道: 不换源, 停在失败提示上(不跳到别的台)
    for expected in (2, 3):
        window._handle_playback_failed("播放失败: 连不上")
        _wait_loads(qtbot, loads, expected)
    window._handle_playback_failed("播放失败: 连不上")

    assert len(loads) == 3
    assert session.source_group_index == 0
    assert window._startup_state.stage.value == "failed"


def _stream_dies_after_picture(window) -> None:
    """这条线路出画之后上游挂掉: mpv 报的是"播完了"(EOF), 不报错。"""
    window._handle_video_picture_state_changed("visible")
    window._handle_playback_finished()


def test_tv_channel_stream_end_after_all_lines_tried_stays_on_the_channel(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    cctv2 = _channel("iptv", "央视频道", "CCTV-2", "https://live.example/2.m3u8")
    window, session, loads = _open_tv_session(
        qtbot, monkeypatch, [_tv_source("iptv", {"央视频道": [cctv1, cctv2]})]
    )

    # 三条线路都出了画又断了: 一条条换过去
    for expected in (2, 3):
        _stream_dies_after_picture(window)
        _wait_loads(qtbot, loads, expected)

    # 线路都试过了: 停在这个频道的失败提示上(重试 / 换线路),
    # 不走点播的"播完下一集"跳到下一个台 CCTV-2
    _stream_dies_after_picture(window)

    assert len(loads) == 3
    assert window.current_index == 0
    assert window._startup_state.stage.value == "failed"
    assert window.is_playing is False
    log = window.log_view.toPlainText()
    assert "播放失败: 直播流已断开，该频道的线路都试过了" in log
    assert window.playback_switch_line_button.isHidden() is False
    # 重试算新一轮: 失败记录作废, 再断了又能接着往下试(绕回线路 1)
    window._retry_failed_startup()
    _wait_loads(qtbot, loads, 4)
    assert window._failed_live_lines == set()
    _stream_dies_after_picture(window)
    _wait_loads(qtbot, loads, 5)
    assert loads[4][0] == "https://live.example/1a.m3u8"
    assert window.current_index == 0


def test_tv_channel_failure_prompt_survives_vo_dummy_params_after_stream_end(
    qtbot, monkeypatch
) -> None:
    """线路播完后 mpv 卸掉视频: 轨道清空、VO 回到 force-window 的假图
    (video-out-params 又非空)。

    这不是出画: 不然 EOF 之后刚报出来的"直播流已断开"会被盖回"播放中",
    失败提示一闪就没(真实 mpv 实测)。
    """
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    cctv2 = _channel("iptv", "央视频道", "CCTV-2", "https://live.example/2.m3u8")
    loads: list[str] = []
    window = PlayerWindow(FakePlayerController(), save_config=lambda: None)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_start_playback_prepare", lambda **kwargs: False)

    def record_load(url, **kwargs):
        loads.append(url)
        # MpvWidget.load 在这个文件里被打桩成空操作: 补上它起播时做的两件事
        # (报 loading 等首帧、允许下一次 EOF 再发 playback_finished)
        window.video_widget._set_video_picture_state("loading")
        window.video_widget._playback_finished_emitted = False

    monkeypatch.setattr(window, "_video_load", record_load)
    player = _PictureStatePlayer()
    window.video_widget._player = player
    window.video_widget._register_player_events()
    window.open_session(_tv_session([_tv_source("iptv", {"央视频道": [cctv1, cctv2]})]))
    _wait_loads(qtbot, loads, 1)

    def start_line() -> None:
        """这条线路加载成功、出了画(真实路径: file-loaded 之后的
        video-out-params 才算画面)。"""
        player.file_loaded()
        player.video_params({"w": 1920, "h": 1080})

    def end_stream() -> None:
        """这条线路播完了: mpv 先报 EOF(这里同步处理完), 之后才卸掉视频、
        轨道清空、VO 回到 force-window 的假图。"""
        player.end_file_eof()
        player.video_params({})
        player.track_list([])
        player.video_params(_FORCE_WINDOW_DUMMY_PARAMS)

    start_line()
    for expected in (2, 3):
        end_stream()
        assert len(loads) == expected
        # 假图不是画面: 新线路还在等首帧
        assert window._startup_state.stage.value == "buffering"
        start_line()
    end_stream()

    assert len(loads) == 3
    assert window.current_index == 0
    assert window._startup_state.stage.value == "failed"
    assert window.playback_startup_widget.isHidden() is False


def test_tv_single_line_channel_stream_end_stays_on_the_channel(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", "https://live.example/1.m3u8")
    cctv2 = _channel("iptv", "央视频道", "CCTV-2", "https://live.example/2.m3u8")
    window, session, loads = _open_tv_session(
        qtbot, monkeypatch, [_tv_source("iptv", {"央视频道": [cctv1, cctv2]})]
    )

    # 只有一条线路的频道, 出画之后断了: 没有线路可换, 也是停在失败提示上不跳台
    _stream_dies_after_picture(window)

    assert len(loads) == 1
    assert window.current_index == 0
    assert window._startup_state.stage.value == "failed"
    assert "直播流已断开" in window.log_view.toPlainText()


def test_tv_channel_stream_end_after_all_lines_switches_to_same_channel_of_other_source(
    qtbot, monkeypatch
) -> None:
    cctv1 = _channel("iptv", "央视频道", "CCTV-1", *_CCTV1_LINES)
    hunan = _channel("iptv", "卫视频道", "湖南卫视", "https://live.example/hn.m3u8")
    baoku = _channel("APTV", "其他", "文物宝库", "https://live.example/baoku.m3u8")
    aptv_url = "https://live.example/aptv-1.m3u8"
    aptv_cctv1 = _channel("APTV", "央视IPV4", "CCTV-1", aptv_url)
    config = AppConfig(playback_auto_switch_source_on_failure=True)
    window, session, loads = _open_tv_session(
        qtbot,
        monkeypatch,
        [
            _tv_source("iptv", {"央视频道": [cctv1], "卫视频道": [hunan]}),
            _tv_source("APTV", {"其他": [baoku], "央视IPV4": [aptv_cctv1]}),
        ],
        config=config,
    )

    for expected in (2, 3):
        _stream_dies_after_picture(window)
        _wait_loads(qtbot, loads, expected)
    # 出画之后流断了、线路也试完了, 开着"播放失败自动切换线路"照换源:
    # 换到别的源里的同名频道, 不是同下标的"文物宝库"
    _stream_dies_after_picture(window)

    _wait_loads(qtbot, loads, 4)
    assert loads[3][0] == aptv_url
    assert session.source_group_index == 1
    assert window.session.playlist[window.current_index].title == "CCTV-1"

    # 别的源里也没有同名频道可换了: 停在失败提示上
    _stream_dies_after_picture(window)

    assert len(loads) == 4
    assert window._startup_state.stage.value == "failed"
    assert session.source_group_index == 1
    assert window.session.playlist[window.current_index].title == "CCTV-1"


def test_single_channel_live_session_stream_end_advances_lines_then_stops(
    qtbot, monkeypatch
) -> None:
    urls = (
        "https://live.example/9a.m3u8",
        "https://live.example/9b.m3u8",
        "https://live.example/9c.m3u8",
    )
    # 从第二条线路起播
    window, session, loads = _open_session(
        qtbot, monkeypatch, _channel_lines_session(*urls, start_index=1)
    )

    # 出画之后断了(EOF): 换同一频道的下一条线路, 顺序和起播失败时一样(2 → 3 → 1)
    for expected, url in ((2, urls[2]), (3, urls[0])):
        _stream_dies_after_picture(window)
        _wait_loads(qtbot, loads, expected)
        assert loads[expected - 1][0] == url

    # 都试过了: 停在失败提示上, 不顺着播放列表又播回刚断过的线路(那样会一直绕圈)
    _stream_dies_after_picture(window)

    assert len(loads) == 3
    assert window.current_index == 0
    assert window._startup_state.stage.value == "failed"
    log = window.log_view.toPlainText()
    assert "播放失败: 直播流已断开，该频道的线路都试过了" in log

    # 失败提示上的"换线路": 下一条线路是下一个条目, 手动换算新一轮
    assert window.playback_switch_line_button.isHidden() is False
    window._switch_line_after_failure()

    _wait_loads(qtbot, loads, 4)
    assert (window.current_index, loads[3][0]) == (1, urls[1])
    assert window._failed_live_lines == set()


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
