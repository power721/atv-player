"""播放窗口起播条目时发 item_started(会话, 当前下标)。

电视模式靠它把正在看的频道落盘。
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


def _tv_session() -> PlayerSession:
    return PlayerSession(
        vod=VodItem(
            vod_id="custom-channel:2:CCTV1",
            vod_name="CCTV1",
            detail_style="live",
        ),
        playlist=[
            PlayItem(
                title=name,
                url=f"https://live.example/{index}.m3u8",
                vod_id=f"custom-channel:2:{name}",
                live_channel_name=name,
            )
            for index, name in enumerate(("CCTV1", "CCTV5"))
        ],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )


def test_open_session_reports_started_item(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    started: list[tuple[object, int]] = []
    window.item_started.connect(lambda session, index: started.append((session, index)))

    session = _tv_session()
    window.open_session(session)
    # m3u8 要先过异步预准备, 起播(发信号)在 open_session 返回之后
    assert started == []
    qtbot.waitUntil(lambda: bool(started))

    assert started == [(session, 0)]


def test_switching_item_reports_new_index(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    started: list[tuple[object, int]] = []
    window.item_started.connect(lambda session, index: started.append((session, index)))
    session = _tv_session()
    window.open_session(session)
    qtbot.waitUntil(lambda: len(started) == 1)

    window._play_item_at_index(1)

    # 换台每起播一次报一次, 带的是换到之后的下标
    qtbot.waitUntil(lambda: len(started) == 2)
    assert started == [(session, 0), (session, 1)]
