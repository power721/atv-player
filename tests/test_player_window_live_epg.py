"""直播节目单异步加载: 起播不等节目单, 后台查到再补进信息面板; 换台跟着换, 迟到的旧结果丢弃; 停在一个台时按时重查。"""

import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from atv_player.controllers.player_controller import PlayerSession
from atv_player.models import PlayItem, PlaybackSource, PlaybackSourceGroup, VodItem
from atv_player.ui.player_window import PlayerWindow

from tests.test_danmaku_session_switch_cancel import FakePlayerController


@pytest.fixture(autouse=True)
def prevent_real_mpv_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atv_player.player.mpv_widget.MpvWidget.load", lambda self, *args, **kwargs: None)


def _schedule(current: str, upcoming: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(current=current, upcoming=list(upcoming))


def _fast_epg_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    # 定时器本来排到下一个整分, 测试里让它几十毫秒后就到点
    monkeypatch.setattr(PlayerWindow, "_live_epg_refresh_delay_ms", lambda self: 20)


def _live_session(epg_loader, channels: tuple[str, ...] = ("CCTV-1", "CCTV-5")) -> PlayerSession:
    return PlayerSession(
        vod=VodItem(vod_id=channels[0], vod_name=channels[0], detail_style="live"),
        playlist=[
            PlayItem(
                title=name,
                url=f"https://live.example/{index}.m3u8",
                vod_id=name,
                live_channel_name=name,
            )
            for index, name in enumerate(channels)
        ],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        epg_loader=epg_loader,
    )


def test_open_session_loads_live_epg_in_background(qtbot) -> None:
    lookup_started = threading.Event()
    release_lookup = threading.Event()
    calls: list[str] = []

    def loader(channel_name: str):
        calls.append(channel_name)
        lookup_started.set()
        release_lookup.wait(5)
        return _schedule("09:00-10:00 朝闻天下", ("10:00-11:00 新闻30分",))

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)

    window.open_session(session)

    # 查询还卡在后台没返回, 开会话已经走完: 起播没有被节目单挡住
    assert lookup_started.wait(5)
    assert calls == ["CCTV-1"]
    assert session.vod.epg_current == ""
    release_lookup.set()
    qtbot.waitUntil(lambda: bool(session.vod.epg_current))
    assert session.vod.epg_current == "09:00-10:00 朝闻天下"
    assert session.vod.epg_schedule == "10:00-11:00 新闻30分"
    assert session.original_vod.epg_current == "09:00-10:00 朝闻天下"


def test_switching_live_channel_replaces_stale_epg(qtbot) -> None:
    schedules = {"CCTV-1": _schedule("CCTV-1 正在播"), "CCTV-5": _schedule("CCTV-5 正在播")}
    calls: list[str] = []

    def loader(channel_name: str):
        calls.append(channel_name)
        return schedules[channel_name]

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-1 正在播")

    window._play_item_at_index(1)

    # 上一频道的节目单不留在面板上, 新频道的节目单随后补上
    assert session.vod.epg_current != "CCTV-1 正在播"
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-5 正在播")
    assert calls == ["CCTV-1", "CCTV-5"]

    # 同一频道内重新起播(比如换线路)不重复查
    window._play_item_at_index(1)
    qtbot.wait(50)
    assert calls == ["CCTV-1", "CCTV-5"]


def test_late_live_epg_result_for_previous_channel_is_dropped(qtbot) -> None:
    release_first = threading.Event()
    first_finished = threading.Event()

    def loader(channel_name: str):
        if channel_name == "CCTV-1":
            try:
                release_first.wait(5)
                return _schedule("CCTV-1 迟到的节目单")
            finally:
                first_finished.set()
        return _schedule("CCTV-5 正在播")

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    window._play_item_at_index(1)
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-5 正在播")

    release_first.set()
    qtbot.waitUntil(first_finished.is_set)
    qtbot.wait(100)

    assert session.vod.epg_current == "CCTV-5 正在播"


def test_live_session_without_epg_loader_keeps_given_programme(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(None)
    session.vod.epg_current = "后端下发的节目单"

    window.open_session(session)
    qtbot.wait(50)

    assert session.vod.epg_current == "后端下发的节目单"


def test_live_session_tells_video_to_skip_initial_cache_pause(qtbot, monkeypatch) -> None:
    loads: list[dict] = []
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_video_load", lambda *args, **kwargs: loads.append(kwargs))

    window.open_session(_live_session(None))
    qtbot.waitUntil(lambda: bool(loads))

    assert loads[-1].get("live") is True

    # 点播照旧: 先攒初始缓存再出画面
    vod_session = PlayerSession(
        vod=VodItem(vod_id="show", vod_name="Show"),
        playlist=[PlayItem(title="第1集", url="http://m/1.m3u8")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    window.open_session(vod_session)
    qtbot.waitUntil(lambda: len(loads) == 2)

    assert loads[-1].get("live") is False


def _tv_channel(name: str, source: str, source_id: int) -> PlayItem:
    return PlayItem(
        title=name,
        url=f"https://live.example/{source_id}/{name}.m3u8",
        vod_id=f"custom-channel:{source_id}:{name}",
        live_channel_name=name,
        play_source=source,
    )


def test_tv_session_window_title_shows_channel_source_and_live_label(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    source_a = [_tv_channel("CCTV-1", "源甲", 1), _tv_channel("CCTV-5", "源甲", 1)]
    source_b = [_tv_channel("湖南卫视", "源乙", 2)]
    session = PlayerSession(
        vod=VodItem(vod_id="CCTV-1", vod_name="CCTV-1", detail_style="live"),
        playlist=source_a,
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
        source_display_name="源甲",
        source_groups=[
            PlaybackSourceGroup(label="源甲", sources=[PlaybackSource(label="源甲", playlist=source_a)]),
            PlaybackSourceGroup(label="源乙", sources=[PlaybackSource(label="源乙", playlist=source_b)]),
        ],
    )

    window.open_session(session)

    assert window.windowTitle() == "CCTV-1 - 源甲 - 电视直播"

    # 换台后标题跟着当前频道走, 不再带着开会话时的频道名
    window._play_item_at_index(1)
    assert window.windowTitle() == "CCTV-5 - 源甲 - 电视直播"

    # 在播放器里切到另一个直播源
    window._change_playlist_group(1)
    assert window.windowTitle() == "湖南卫视 - 源乙 - 电视直播"


def test_single_channel_live_session_keeps_existing_window_title(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(None, channels=("CCTV-1",))
    session.playlist[0].title = "CCTV-1 1"
    session.source_display_name = "网络直播"

    window.open_session(session)

    # 单频道的直播会话(不是电视模式的频道表)不走"频道 - 源 - 电视直播"这个格式
    assert window.windowTitle().startswith("CCTV-1")
    assert "电视直播" not in window.windowTitle()


def test_staying_on_channel_refreshes_epg_when_programme_changes(qtbot, monkeypatch) -> None:
    now_showing = {"schedule": _schedule("09:00-10:00 朝闻天下", ("10:00-11:00 新闻30分",))}
    calls: list[str] = []

    def loader(channel_name: str):
        calls.append(channel_name)
        return now_showing["schedule"]

    _fast_epg_refresh(monkeypatch)
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "09:00-10:00 朝闻天下")
    assert window._live_epg_refresh_timer.isActive()

    # 没换台, 当前节目演完了: 定时重查把面板换成新节目, 今日节目单也跟着往前翻
    now_showing["schedule"] = _schedule("10:00-11:00 新闻30分", ("11:00-12:00 新闻直播间",))
    qtbot.waitUntil(lambda: session.vod.epg_current == "10:00-11:00 新闻30分")

    assert session.vod.epg_schedule == "11:00-12:00 新闻直播间"
    assert session.original_vod.epg_current == "10:00-11:00 新闻30分"
    assert session.original_vod.epg_schedule == "11:00-12:00 新闻直播间"
    assert set(calls) == {"CCTV-1"}


def test_epg_refresh_renders_metadata_only_when_programme_changes(qtbot, monkeypatch) -> None:
    def loader(channel_name: str):
        return _schedule("CCTV-1 正在播", ("10:00-11:00 新闻30分",))

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-1 正在播")

    renders: list[int] = []
    render = window._render_metadata
    monkeypatch.setattr(window, "_render_metadata", lambda: (renders.append(1), render()))
    delivered: list[int] = []
    window._live_epg_signals.loaded.connect(lambda *args: delivered.append(1))

    # 每分钟重查一次, 节目没换就别动面板: 重绘会把用户翻到的位置弹回顶部
    window._refresh_live_epg()
    qtbot.waitUntil(lambda: len(delivered) == 1)

    assert renders == []
    assert session.vod.epg_current == "CCTV-1 正在播"


def test_epg_refresh_clears_programme_that_no_longer_has_a_schedule_entry(qtbot) -> None:
    now_showing = {"schedule": _schedule("CCTV-1 正在播")}

    def loader(channel_name: str):
        return now_showing["schedule"]

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-1 正在播")

    # 这个时段节目单里没有节目了: 过期的"当前节目"撤下来, 不一直挂着
    now_showing["schedule"] = None
    window._refresh_live_epg()
    qtbot.waitUntil(lambda: session.vod.epg_current == "")

    assert "CCTV-1 正在播" not in window._format_metadata_html(session.vod)


def test_epg_refresh_keeps_metadata_scroll_position(qtbot) -> None:
    upcoming = tuple(f"{20 + index // 60:02d}:{index % 60:02d}-00:00 节目{index}" for index in range(120))
    now_showing = {"schedule": _schedule("09:00-10:00 朝闻天下", upcoming)}

    def loader(channel_name: str):
        return now_showing["schedule"]

    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.resize(1280, 720)
    window.show()
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "09:00-10:00 朝闻天下")
    qtbot.wait(300)

    scrollbar = window.metadata_view.verticalScrollBar()
    assert scrollbar.maximum() > 0
    scrollbar.setValue(scrollbar.maximum() // 2)
    position = scrollbar.value()

    # 用户正翻着今日节目单时节目换了: 内容更新, 但停在原来翻到的位置
    now_showing["schedule"] = _schedule("10:00-11:00 新闻30分", upcoming[1:])
    window._refresh_live_epg()
    qtbot.waitUntil(lambda: session.vod.epg_current == "10:00-11:00 新闻30分")
    qtbot.wait(100)

    assert scrollbar.value() == position


def test_returning_to_player_requeries_epg_and_vod_session_stops_refreshing(qtbot, monkeypatch) -> None:
    calls: list[str] = []

    def loader(channel_name: str):
        calls.append(channel_name)
        return _schedule(f"{channel_name} 正在播")

    _fast_epg_refresh(monkeypatch)
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _live_session(loader)
    window.open_session(session)
    qtbot.waitUntil(lambda: session.vod.epg_current == "CCTV-1 正在播")

    # 回主窗口: 窗口藏着, 不再按时查
    window._return_to_main()
    assert not window._live_epg_refresh_timer.isActive()
    count = len(calls)
    qtbot.wait(150)
    assert len(calls) == count

    # 回到播放器: 还是同一个频道、同一个会话, 节目单照样按现在重查, 定时也接着走
    window.resume_from_main()
    assert len(calls) == count + 1
    assert window._live_epg_refresh_timer.isActive()

    # 换成点播会话: 不再查
    window.open_session(
        PlayerSession(
            vod=VodItem(vod_id="show", vod_name="Show"),
            playlist=[PlayItem(title="第1集", url="http://m/1.m3u8")],
            start_index=0,
            start_position_seconds=0,
            speed=1.0,
        )
    )
    assert not window._live_epg_refresh_timer.isActive()
    count = len(calls)
    qtbot.wait(150)
    assert len(calls) == count


@pytest.mark.parametrize(
    ("now", "expected_delay_ms"),
    [
        (datetime(2026, 12, 22, 10, 0, 30, 250000), 30750),
        (datetime(2026, 12, 22, 10, 0, 59, 999000), 1001),
        (datetime(2026, 12, 22, 10, 0, 0, 0), 61000),
    ],
)
def test_live_epg_refresh_is_scheduled_just_after_the_next_whole_minute(monkeypatch, now, expected_delay_ms) -> None:
    monkeypatch.setattr("atv_player.ui.player_window.datetime", SimpleNamespace(now=lambda: now))

    # 整分后再等一秒, 留给本机和节目单两边的时钟差
    assert PlayerWindow._live_epg_refresh_delay_ms(None) == expected_delay_ms
