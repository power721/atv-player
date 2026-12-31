"""新会话一律从普通播放窗口开始。

小窗/音频模式不跨会话继承, 只能在普通窗口里手动切入; 播放记录/收藏先开占位会话、
再被真实会话接替, 两次 open_session 都走这条规则。
"""

import pytest

from atv_player.controllers.player_controller import PlayerSession
from atv_player.models import PlayItem, VodItem
from atv_player.ui.player_window import PlayerWindow


@pytest.fixture(autouse=True)
def prevent_real_mpv_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "atv_player.player.mpv_widget.MpvWidget.load",
        lambda self, *args, **kwargs: None,
    )


class FakePlayerController:
    # 要有 on_item_started: 缺了它 open_session 会在发 item_started 之前
    # 就把 AttributeError 吞成"播放失败"
    def report_progress(self, *args, **kwargs) -> None:
        return None

    def resolve_play_item_detail(self, session, play_item):
        return None

    def stop_playback(self, session, current_index: int) -> None:
        return None

    def on_item_started(self, session, current_index: int) -> None:
        return None


def _video_session() -> PlayerSession:
    # .mp4 地址不走 m3u8 的异步预准备线程, open_session 同步起播
    return PlayerSession(
        vod=VodItem(vod_id="song-1", vod_name="你"),
        playlist=[PlayItem(title="雨过后的风景", url="http://m/1.mp4")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        opening_seconds=0,
        ending_seconds=0,
    )


def _placeholder_session() -> PlayerSession:
    return PlayerSession(
        vod=VodItem(vod_id="series-1@1004", vod_name="豪情在天"),
        playlist=[],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        opening_seconds=0,
        ending_seconds=0,
        initial_log_message="正在加载详情...",
        is_placeholder=True,
    )


@pytest.mark.parametrize("mode", ["mini", "audio"])
def test_player_window_new_session_leaves_mini_player_and_audio_mode(qtbot, mode: str) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.show()
    window.open_session(_video_session())
    if mode == "mini":
        window.enter_mini_player()
    else:
        window.toggle_audio_mode()
    assert window._is_mini_player is True
    assert window._is_audio_mode is (mode == "audio")

    window.open_session(_placeholder_session())

    assert window._is_mini_player is False
    assert window._is_audio_mode is False
    assert window.video_widget.isHidden() is False
    assert window.title_bar().isHidden() is False
    assert window.bottom_area.isHidden() is False
