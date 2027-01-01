"""进度条悬停画面预览:雪碧图声明解析、按时间定位与浮窗调度。"""

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent
from PySide6.QtWidgets import QWidget

import atv_player.ui.player_window as player_window_module
from atv_player.models import PlayItem, PreviewThumbs
from atv_player.plugins.controller import _map_spider_preview_thumbs
from atv_player.ui.player_window import ClickableSlider
from atv_player.ui.progress_preview import ProgressPreviewManager

_SINGLE_SHEET = ["https://cdn/sheet0.jpg"]
_OTHER_SHEET = ["https://cdn/sheetB.jpg"]


def _make_thumbs(
    *,
    interval: float = 2.0,
    times: list[float] | None = None,
    urls: list[str] | None = None,
    cols: int = 10,
    rows: int = 5,
    frame_width: int = 160,
    frame_height: int = 90,
    frame_count: int = 100,
) -> PreviewThumbs:
    return PreviewThumbs(
        urls=urls if urls is not None else ["https://cdn/sheet0.jpg", "https://cdn/sheet1.jpg"],
        cols=cols,
        rows=rows,
        frame_width=frame_width,
        frame_height=frame_height,
        interval=interval,
        times=times or [],
        frame_count=frame_count,
    )


# ---- 声明解析(controller) ----


def test_map_spider_preview_thumbs_normalizes_hongguo_payload() -> None:
    thumbs = _map_spider_preview_thumbs(
        {
            "urls": ["https://cdn/sheet0.jpg", "https://cdn/sheet1.jpg"],
            "cols": 10,
            "rows": 5,
            "w": 160,
            "h": 90,
            "interval": 2.0,
            "num": 100,
        }
    )
    assert thumbs is not None
    assert thumbs.urls == ["https://cdn/sheet0.jpg", "https://cdn/sheet1.jpg"]
    assert (thumbs.cols, thumbs.rows) == (10, 5)
    assert (thumbs.frame_width, thumbs.frame_height) == (160, 90)
    assert thumbs.interval == 2.0
    assert thumbs.times == []
    assert thumbs.frame_count == 100


def test_map_spider_preview_thumbs_accepts_times_variant_and_caps_count() -> None:
    # B站 videoshot 形态(每帧带起始秒);声明的帧数超出图容量时截到容量。
    thumbs = _map_spider_preview_thumbs(
        {
            "urls": ["https://cdn/vs.jpg"],
            "cols": 10,
            "rows": 3,
            "width": 160,
            "height": 90,
            "times": [0, 4, 8, 12],
            "num": 999,
        }
    )
    assert thumbs is not None
    assert thumbs.interval == 0.0
    assert thumbs.times == [0, 4, 8, 12]
    assert thumbs.frame_count == 30


def test_map_spider_preview_thumbs_rejects_incomplete_payloads() -> None:
    base = {
        "urls": ["https://cdn/sheet0.jpg"],
        "cols": 10,
        "rows": 5,
        "w": 160,
        "h": 90,
    }
    assert _map_spider_preview_thumbs(None) is None
    assert _map_spider_preview_thumbs("text") is None
    assert _map_spider_preview_thumbs({}) is None
    assert _map_spider_preview_thumbs({**base, "interval": 0, "times": []}) is None
    assert _map_spider_preview_thumbs({**base, "cols": 0, "interval": 2.0}) is None
    bad_urls = {**base, "interval": 2.0, "urls": ["not-url"]}
    assert _map_spider_preview_thumbs(bad_urls) is None
    # times 带脏值整体作废,没有 interval 可回退 → None
    assert _map_spider_preview_thumbs({**base, "times": [0, "x", 3]}) is None


# ---- 按时间定位(models) ----


def test_frame_at_positions_interval_frames_across_sheets() -> None:
    thumbs = _make_thumbs()  # 2 张图, 每张 10×5=50 帧, 每帧 2 秒
    assert thumbs.frame_at(0) == ("https://cdn/sheet0.jpg", 0, 0, 160, 90)
    assert thumbs.frame_at(5) == ("https://cdn/sheet0.jpg", 2 * 160, 0, 160, 90)
    # 第 50 帧(100 秒)落到第二张图首格
    assert thumbs.frame_at(100) == ("https://cdn/sheet1.jpg", 0, 0, 160, 90)
    # 第 51 帧: 第二张图第 2 格
    assert thumbs.frame_at(102) == ("https://cdn/sheet1.jpg", 160, 0, 160, 90)
    # 换行: 第 11 帧在第 2 行
    assert thumbs.frame_at(20) == ("https://cdn/sheet0.jpg", 0, 90, 160, 90)
    # 超出总帧数钉在最后一帧(声明 100 帧 → 末帧下标 99)
    last = ("https://cdn/sheet1.jpg", 9 * 160, 4 * 90, 160, 90)
    assert thumbs.frame_at(99999) == last


def test_frame_at_positions_times_frames() -> None:
    thumbs = _make_thumbs(times=[0, 4, 8, 12, 20], interval=0, frame_count=5, urls=["https://cdn/vs.jpg"])
    assert thumbs.frame_at(3) == ("https://cdn/vs.jpg", 0, 0, 160, 90)
    assert thumbs.frame_at(5) == ("https://cdn/vs.jpg", 160, 0, 160, 90)
    # times 有空洞(12→20):13~19 秒都落在 12 秒那帧
    assert thumbs.frame_at(13) == ("https://cdn/vs.jpg", 3 * 160, 0, 160, 90)
    assert thumbs.frame_at(19) == ("https://cdn/vs.jpg", 3 * 160, 0, 160, 90)
    # 超尾钉最后一帧;负时间钉首帧
    assert thumbs.frame_at(999) == ("https://cdn/vs.jpg", 4 * 160, 0, 160, 90)
    assert thumbs.frame_at(-5) == ("https://cdn/vs.jpg", 0, 0, 160, 90)


def test_frame_at_rejects_incomplete_thumbs() -> None:
    for broken in (
        _make_thumbs(urls=[]),
        _make_thumbs(cols=0),
        _make_thumbs(frame_width=0),
        _make_thumbs(interval=0, times=[]),
    ):
        assert broken.frame_at(10) is None


def test_play_item_holds_preview_thumbs() -> None:
    item = PlayItem(title="第1集", url="https://cdn/v.mp4")
    assert item.preview_thumbs is None
    item.preview_thumbs = _make_thumbs()
    assert item.preview_thumbs.frame_at(0) is not None


# ---- 浮窗调度(ProgressPreviewManager) ----


def _solid_image() -> QImage:
    image = QImage(20, 10, QImage.Format.Format_RGB32)
    image.fill(0xFF00FF00)
    return image


class FetchSpy:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def __call__(self, url: str):
        self.calls.append(url)
        return None if self.fail else _solid_image()


def _make_manager(qtbot, fetch, caption_formatter=None) -> ProgressPreviewManager:
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.show()
    return ProgressPreviewManager(
        parent, caption_formatter=caption_formatter, fetch=fetch
    )


def test_hover_without_thumbs_returns_false(qtbot) -> None:
    manager = _make_manager(qtbot, FetchSpy())
    assert manager.hover(30, QPointF(100, 100).toPoint()) is False
    assert not manager._popup.isVisible()
    assert manager._fetch.calls == []


def test_hover_shows_popup_and_fills_frame_after_fetch(qtbot) -> None:
    fetch = FetchSpy()
    manager = _make_manager(qtbot, fetch)
    manager.attach(_make_thumbs(interval=2.0, urls=_SINGLE_SHEET, frame_count=50))
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    # 立即出浮窗(空框占位), 取图在后台线程
    assert manager._popup.isVisible()
    placeholder = manager._popup.frame_label.pixmap()
    assert placeholder is None or placeholder.isNull()
    qtbot.waitUntil(lambda: "https://cdn/sheet0.jpg" in manager._sheets, timeout=5000)
    # 同一位置再悬停: 缓存命中, 不再取图, 帧已显示
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    pixmap = manager._popup.frame_label.pixmap()
    assert pixmap is not None and not pixmap.isNull()
    assert pixmap.width() > 0
    assert len(fetch.calls) == 1


def test_hover_caption_uses_formatter(qtbot) -> None:
    def caption(seconds: int) -> str:
        return f"{seconds}s"
    manager = _make_manager(qtbot, FetchSpy(), caption_formatter=caption)
    manager.attach(_make_thumbs())
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    assert manager._popup.caption_label.text() == "30s"
    # 等取图结果回到 GUI 线程后再销毁浮窗。
    qtbot.waitUntil(lambda: bool(manager._sheets))
    assert manager._popup.caption_label.text() == "30s"


def test_leave_hides_popup(qtbot) -> None:
    manager = _make_manager(qtbot, FetchSpy())
    manager.attach(_make_thumbs())
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    assert manager._popup.isVisible()
    manager.leave()
    assert not manager._popup.isVisible()
    qtbot.waitUntil(lambda: bool(manager._sheets))
    assert not manager._popup.isVisible()


def test_failed_sheet_is_not_refetched(qtbot) -> None:
    fetch = FetchSpy(fail=True)
    manager = _make_manager(qtbot, fetch)
    manager.attach(_make_thumbs(interval=2.0, urls=_SINGLE_SHEET, frame_count=50))
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    qtbot.waitUntil(lambda: "https://cdn/sheet0.jpg" in manager._failed, timeout=5000)
    # 失败熔断: 悬停到同一张图不再发请求
    assert manager.hover(32, QPointF(100, 100).toPoint()) is True
    assert len(fetch.calls) == 1
    # 换媒体清失败记录
    manager.attach(_make_thumbs(interval=2.0, urls=_SINGLE_SHEET, frame_count=50))
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    qtbot.waitUntil(lambda: "https://cdn/sheet0.jpg" in manager._failed)
    assert len(fetch.calls) == 2


def test_attach_resets_sheet_cache_between_media(qtbot) -> None:
    fetch = FetchSpy()
    manager = _make_manager(qtbot, fetch)
    manager.attach(_make_thumbs(interval=2.0, urls=_SINGLE_SHEET, frame_count=50))
    assert manager.hover(30, QPointF(100, 100).toPoint()) is True
    qtbot.waitUntil(lambda: len(manager._sheets) > 0, timeout=5000)
    assert manager._sheets
    manager.attach(_make_thumbs(interval=2.0, urls=_OTHER_SHEET, frame_count=50))
    assert manager._sheets == {}
    assert not manager._popup.isVisible()


def test_sheet_ready_after_media_switch_is_dropped(qtbot) -> None:
    # 取图线程完成前换了媒体: 旧图不能混进新媒体的缓存
    manager = _make_manager(qtbot, FetchSpy())
    manager.attach(_make_thumbs(interval=2.0, urls=_SINGLE_SHEET, frame_count=50))
    with qtbot.waitSignal(manager._bridge.sheet_ready):
        manager.hover(30, QPointF(100, 100).toPoint())
        manager.attach(_make_thumbs(interval=2.0, urls=_OTHER_SHEET, frame_count=50))
    assert "https://cdn/sheet0.jpg" not in manager._sheets


# ---- 滑块集成 ----


class _HandlerSpy:
    def __init__(self) -> None:
        self.hovered: list[int] = []
        self.left = 0

    def hover(self, seconds: int, global_pos) -> bool:
        self.hovered.append(seconds)
        return True

    def leave(self) -> None:
        self.left += 1


class _DecliningHandler(_HandlerSpy):
    def hover(self, seconds: int, global_pos) -> bool:
        super().hover(seconds, global_pos)
        return False


def _mouse_move_event(local_x: float) -> QMouseEvent:
    return QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(local_x, 12),
        QPointF(local_x, 12),
        QPointF(local_x + 100, 12),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )


def test_slider_hover_defers_to_preview_handler(qtbot, monkeypatch) -> None:
    slider = ClickableSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.resize(200, 24)
    qtbot.addWidget(slider)
    slider.set_hover_tooltip_formatter(lambda value: f"{value}s")
    slider.set_hover_preview_handler(_HandlerSpy())  # type: ignore[arg-type]

    shown: list[object] = []
    hidden: list[int] = []
    monkeypatch.setattr(
        player_window_module.QToolTip,
        "showText",
        staticmethod(lambda *a, **k: shown.append(a)),
    )
    monkeypatch.setattr(
        player_window_module.QToolTip,
        "hideText",
        staticmethod(lambda *a, **k: hidden.append(1)),
    )

    slider._show_hover_tooltip(_mouse_move_event(100))
    assert slider._hover_preview_handler.hovered  # type: ignore[union-attr]
    # 预览接管后不再出文字 tooltip
    assert shown == []
    assert hidden

    # 预览返回 False(无声明)时回退文字提示
    slider.set_hover_preview_handler(_DecliningHandler())  # type: ignore[arg-type]
    shown.clear()
    slider._show_hover_tooltip(_mouse_move_event(100))
    assert shown  # 文字提示照常


def test_slider_leave_notifies_preview_handler(qtbot) -> None:
    slider = ClickableSlider(Qt.Orientation.Horizontal)
    qtbot.addWidget(slider)
    handler = _HandlerSpy()
    slider.set_hover_preview_handler(handler)  # type: ignore[arg-type]
    slider.leaveEvent(QEvent(QEvent.Type.Leave))
    assert handler.left == 1
