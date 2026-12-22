"""直播会话的播放控制栏: 点播才有的控件(字幕/弹幕/刮削/解析/片头片尾/倍速/清晰度)收起来, 快捷键跟着失效。"""

import pytest
from PySide6.QtWidgets import QDialog

from atv_player.controllers.player_controller import PlayerSession
from atv_player.models import PlayItem, VodItem
from atv_player.ui.player_window import PlayerWindow
from tests.test_danmaku_session_switch_cancel import FakePlayerController
from tests.test_player_window_live_channel_tree import _tv_session, _tv_source


@pytest.fixture(autouse=True)
def prevent_real_mpv_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atv_player.player.mpv_widget.MpvWidget.load", lambda self, *args, **kwargs: None)


_VOD_ONLY_CONTROLS = (
    "subtitle_combo",
    "danmaku_combo",
    "danmaku_source_button",
    "danmaku_settings_button",
    "metadata_scrape_button",
    "parse_combo",
    "opening_spin",
    "ending_spin",
    "speed_combo",
    "video_quality_combo",
)
_LIVE_CONTROLS = (
    "play_button",
    "prev_button",
    "next_button",
    "backward_button",
    "forward_button",
    "refresh_button",
    "wide_button",
    "fullscreen_button",
    "audio_combo",
    "mute_button",
    "volume_slider",
)


def _hidden_state(window: PlayerWindow, names: tuple[str, ...]) -> dict[str, bool]:
    return {name: getattr(window, name).isHidden() for name in names}


def _vod_session() -> PlayerSession:
    return PlayerSession(
        vod=VodItem(vod_id="show", vod_name="示例剧集"),
        playlist=[PlayItem(title="第1集", url="https://media.example/1.mp4", vod_id="ep1")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="browse",
    )


def test_tv_session_hides_vod_only_controls(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.resize(1400, 900)

    window.open_session(_tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"]})]))
    window.show()

    # 字幕/弹幕/刮削/解析/片头片尾/倍速/清晰度都是点播概念, 电视频道用不上
    assert _hidden_state(window, _VOD_ONLY_CONTROLS) == dict.fromkeys(_VOD_ONLY_CONTROLS, True)
    # 换台、重播、画面、音量这些照旧
    assert _hidden_state(window, _LIVE_CONTROLS) == dict.fromkeys(_LIVE_CONTROLS, False)


def test_vod_session_shows_vod_only_controls_after_a_live_session(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.resize(1400, 900)
    window.open_session(_tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"]})]))
    assert _hidden_state(window, _VOD_ONLY_CONTROLS) == dict.fromkeys(_VOD_ONLY_CONTROLS, True)

    window.open_session(_vod_session())

    # 同一个播放窗口接着放点播: 收起来的控件都放回来
    assert _hidden_state(window, _VOD_ONLY_CONTROLS) == dict.fromkeys(_VOD_ONLY_CONTROLS, False)


def test_live_room_keeps_danmaku_combo_to_toggle_live_danmaku(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.resize(1400, 900)
    # 后端直播间的实时弹幕走控制栏弹幕下拉框开关, 这个下拉框要留着; 弹幕源/弹幕设置仍是点播概念
    session = PlayerSession(
        vod=VodItem(vod_id="douyu$8888", vod_name="直播间", detail_style="live"),
        playlist=[PlayItem(title="直播间", url="https://live.example/8888.flv", vod_id="douyu$8888")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
    )

    window.open_session(session)

    assert window.danmaku_combo.isHidden() is False
    assert window.danmaku_combo.isEnabled() is True
    assert window.danmaku_combo.count() == 2
    for name in ("danmaku_source_button", "danmaku_settings_button", "subtitle_combo", "opening_spin"):
        assert getattr(window, name).isHidden() is True


def test_live_session_controls_stay_hidden_across_window_widths(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.open_session(_tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"]})]))

    # 窗口拉宽/收窄会按"禁用的下拉框收起来"重排一遍, 不能把直播会话收起的又放出来
    for width in (1800, 900, window._COMPACT_CONTROLS_WIDTH_THRESHOLD - 1):
        window.resize(width, 900)
        window._refresh_width_adaptive_control_visibility()
        assert _hidden_state(window, _VOD_ONLY_CONTROLS) == dict.fromkeys(_VOD_ONLY_CONTROLS, True)


def test_live_session_shortcuts_of_hidden_controls_do_nothing(qtbot, monkeypatch) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"]})])
    session.subtitle_search_service = object()
    session.metadata_scrape_service = object()
    window.open_session(session)
    opened: list[str] = []
    monkeypatch.setattr(window, "_ensure_danmaku_settings_dialog", lambda: opened.append("danmaku_settings"))
    monkeypatch.setattr(window, "_ensure_danmaku_source_dialog", lambda *args, **kwargs: opened.append("danmaku_source"))
    monkeypatch.setattr(window, "_ensure_subtitle_search_dialog", lambda: opened.append("subtitle_search"))
    monkeypatch.setattr(window, "_ensure_metadata_scrape_dialog", lambda: opened.append("scrape"))
    speed_index = window.speed_combo.currentIndex()

    # D / Ctrl+D / S / C / B / - + = : 控件收起来了, 快捷键也不能把窗口弹出来
    window._open_danmaku_source_dialog()
    window._open_danmaku_settings_dialog()
    window._open_metadata_scrape_dialog()
    window._open_subtitle_search_dialog()
    window._toggle_danmaku_input()
    window._step_speed(1)
    window._reset_speed()

    assert opened == []
    assert window.danmaku_input_bar.isHidden() is True
    assert window.speed_combo.currentIndex() == speed_index


def test_vod_session_shortcuts_still_work(qtbot, monkeypatch) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.open_session(_vod_session())
    settings_dialog = QDialog(window)
    monkeypatch.setattr(window, "_ensure_danmaku_settings_dialog", lambda: settings_dialog)
    monkeypatch.setattr(window, "_refresh_danmaku_settings_dialog_controls", lambda: None)
    speed_index = window.speed_combo.currentIndex()

    window._step_speed(1)
    window._open_danmaku_settings_dialog()

    assert window.speed_combo.currentIndex() == speed_index + 1
    assert settings_dialog.isVisible() is True
