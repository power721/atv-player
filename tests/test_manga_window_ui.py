from __future__ import annotations

import os
import threading
from types import SimpleNamespace

from PySide6.QtCore import QBuffer, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QImage, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import atv_player.ui.manga_window as manga_window_module
from atv_player.controllers.player_controller import PlayerController, PlayerSession
from atv_player.models import (
    AppConfig,
    PlaybackSource,
    PlaybackSourceGroup,
    PlayItem,
    VodItem,
)
from atv_player.ui.manga_page_loader import MangaPageLoader, prune_manga_page_cache
from atv_player.ui.manga_window import _TILE_HEIGHT, MangaContinuousView, MangaPageView, MangaWindow


def make_image(width: int, height: int) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    return image


def _png_bytes(width: int, height: int) -> bytes:
    buffer = QBuffer()
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    make_image(width, height).save(buffer, "PNG")
    return bytes(buffer.data())


def pages_of(chapter_id: str, count: int = 2) -> list[str]:
    return [f"https://img.example/{chapter_id}-{index}.jpg" for index in range(1, count + 1)]


class FakePageLoader(QObject):
    """按真实加载器的契约记账:请求后即在途,送达(成功或失败)后离队;还没送达的预取可被作废。"""

    loaded = Signal(int, str, object)

    def __init__(self) -> None:
        super().__init__()
        self.images: dict[str, QImage] = {}
        self.requests: list[str] = []
        self.prefetch_requests: list[str] = []
        self.pending: set[str] = set()
        self.shutdown_calls = 0

    def request(self, token: int, image_url: str, headers=None, *, prefetch: bool = False) -> None:
        self.requests.append(image_url)
        if prefetch:
            self.prefetch_requests.append(image_url)
        self.pending.add(image_url)

    def discard_prefetches(self) -> None:
        # 桩里的请求一发出就算在途:只有真实加载器才会丢弃"还没开始"的预取,那条路径见集成用例。
        return None

    def is_pending(self, image_url: str) -> bool:
        return image_url in self.pending

    def cached_image(self, image_url: str):
        return self.images.get(image_url)

    def deliver(self, image_url: str, image: QImage | None) -> None:
        self.pending.discard(image_url)
        if image is not None:
            self.images[image_url] = image
        self.loaded.emit(0, image_url, image)

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class RecordingController:
    def __init__(self) -> None:
        self.reports: list[tuple[str, int, int, int]] = []

    def report_manga_progress(self, session, current_index, page_index, page_count) -> None:
        self.reports.append((session.vod.vod_id, current_index, page_index, page_count))

    _flatten_source_groups = PlayerController._flatten_source_groups


class GatedPlaybackLoader:
    """可控的 playback_loader:每个章节卡在各自的闸门上,由测试放行。``page_counts`` 指定各章解析出几页(默认 2)。"""

    def __init__(self, fail_ids: tuple[str, ...] = (), page_counts: dict[str, int] | None = None) -> None:
        self.fail_ids = fail_ids
        self.page_counts = page_counts or {}
        self.gates: dict[str, threading.Event] = {}
        self.lock = threading.Lock()
        self.calls: list[str] = []

    def gate(self, chapter_id: str) -> threading.Event:
        with self.lock:
            return self.gates.setdefault(chapter_id, threading.Event())

    def __call__(self, session_or_item, item=None):
        target = item if item is not None else session_or_item
        with self.lock:
            self.calls.append(target.vod_id)
        assert self.gate(target.vod_id).wait(timeout=5), f"chapter {target.vod_id} was never released"
        if target.vod_id in self.fail_ids:
            raise ValueError("上游 404")
        target.manga_pages = pages_of(target.vod_id, self.page_counts.get(target.vod_id, 2))
        return None


def make_session(
    *,
    chapters: tuple[tuple[str, str], ...] = (("c1", "第1话"), ("c2", "第2话"), ("c3", "第3话")),
    resolved: tuple[str, ...] = (),
    pages: int = 2,
    vod_tag: str = "manga",
    start_index: int = 0,
    start_position: int = 0,
    playback_loader=None,
) -> PlayerSession:
    playlist = [
        PlayItem(title=title, url="", play_id=chapter_id, vod_id=chapter_id, index=index, play_source="单行本")
        for index, (chapter_id, title) in enumerate(chapters)
    ]
    for item in playlist:
        if item.vod_id in resolved:
            item.manga_pages = pages_of(item.vod_id, pages)
    session = PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag=vod_tag),
        playlist=playlist,
        start_index=start_index,
        start_position_seconds=start_position,
        speed=1.0,
        source_kind="plugin",
        source_key="7",
    )

    def default_loader(session_or_item, item=None):
        target = item if item is not None else session_or_item
        target.manga_pages = pages_of(target.vod_id, pages)
        return None

    session.playback_loader = playback_loader if playback_loader is not None else default_loader
    return session


def open_window(qtbot, session: PlayerSession | None = None):
    controller = RecordingController()
    loader = FakePageLoader()
    window = MangaWindow(controller, AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE), None, page_loader=loader)
    qtbot.addWidget(window)
    window.show()
    if session is not None:
        window.open_session(session)
    return window, loader, controller


def status_text(window: MangaWindow) -> str:
    """当前显示的提示文字:没有页可留时是居中的状态行,旧页留在原位时是压在底部的提示条。"""
    view = window.page_view
    if not view._notice.isHidden():
        return view._notice.text()
    return view._status_label.text()


def centered_status_text(window: MangaWindow) -> str:
    return window.page_view._status_label.text()


# ── 阅读窗口 ──────────────────────────────────────────────────────────────


def test_manga_window_uses_custom_title_bar_and_shows_resolved_chapter(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))

    window, loader, controller = open_window(qtbot, session)

    assert bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert window.windowTitle().endswith("alist-tvbox 漫画")
    assert window.title_label.text() == "测试漫画"
    assert [window.chapter_list.item(index).text() for index in range(window.chapter_list.count())] == ["第1话"]
    assert window.chapter_list.currentRow() == 0
    assert window.page_label.text() == "1 / 2"
    assert window.page_slider.maximum() == 1
    # 未缓存的页先显示加载中;当前页前台请求,相邻页作为预取各请求一次
    assert status_text(window) == "加载中…"
    assert loader.requests == [pages_of("c1")[0], pages_of("c1")[1]]
    assert loader.prefetch_requests == [pages_of("c1")[1]]
    assert controller.reports == [("m1", 0, 0, 2)]


def test_manga_window_title_ends_with_source_name(qtbot) -> None:
    # 与播放窗口一致:标题最后带站点名(取会话的来源标签);换到没有来源标签的会话时不残留
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    session.source_display_name = "  拷贝漫画 "
    window, _loader, _controller = open_window(qtbot, session)

    assert window.windowTitle() == "测试漫画 · 第1话 · 1/2 · alist-tvbox 漫画 · 拷贝漫画"
    assert window.title_bar().title_label.text() == window.windowTitle()

    unlabeled = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    window.open_session(unlabeled)
    assert window.windowTitle() == "测试漫画 · 第1话 · 1/2 · alist-tvbox 漫画"


def test_manga_details_are_shown_below_chapters_and_scroll(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    session.vod.vod_director = "作者甲"
    session.vod.vod_remarks = "更新至第27话"
    session.vod.vod_time = "2026-12-13"
    session.vod.type_name = "悬疑"
    session.vod.vod_content = "漫画简介。" * 240
    window, _loader, _controller = open_window(qtbot, session)

    assert window.synopsis_panel.isVisible()
    details = window.synopsis_view.toPlainText()
    assert "作者：作者甲" in details
    assert "更新状态：更新至第27话" in details
    assert "更新时间：2026-12-13" in details
    assert "类别：悬疑" in details
    assert session.vod.vod_content in details
    assert window.synopsis_panel.y() > window.chapter_list.y()
    assert window.synopsis_view.verticalScrollBar().maximum() > 0

    window.open_session(make_session(chapters=(("c2", "第2话"),), resolved=("c2",)))
    assert window.synopsis_panel.isHidden()


def test_manga_window_displays_page_when_loader_delivers_and_turns_pages(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    window, loader, _controller = open_window(qtbot, session)
    first, second = pages_of("c1")

    loader.deliver(first, make_image(40, 60))

    assert window.page_view._image is not None
    assert window.page_view._image.size().width() == 40

    window._turn_page(1)
    assert window.page_label.text() == "2 / 2"
    assert status_text(window) == "加载中…"
    loader.deliver(second, make_image(40, 60))
    assert window.page_view._image.size().height() == 60

    # 迟到的旧页结果不覆盖当前页
    loader.deliver(first, make_image(10, 10))
    assert window.page_view._image.size().width() == 40

    window._turn_page(-1)
    assert window.page_label.text() == "1 / 2"  # 回到已缓存的页无需再请求
    assert loader.requests.count(first) == 1


def test_manga_window_page_turn_crosses_chapters_at_boundaries(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    window, _loader, _controller = open_window(qtbot, session)

    window._turn_page(-1)
    assert (window.current_index, window._page_index) == (0, 0)  # 全书第一页再往前不动

    window._turn_page(1)
    assert (window.current_index, window._page_index) == (0, 1)
    window._turn_page(1)  # 末页再往后 → 下一章
    assert (window.current_index, window._page_index) == (1, 0)
    assert window.chapter_list.currentRow() == 1

    window._turn_page(-1)  # 首页再往前 → 接在上一章的末页
    assert (window.current_index, window._page_index) == (0, 1)

    window._turn_chapter(1)  # "上一章/下一章"与页边界翻页不同:从章首开始
    assert (window.current_index, window._page_index) == (1, 0)

    window._turn_chapter(1)
    window._turn_chapter(1)
    window._turn_chapter(1)
    assert window.current_index == 2  # 最后一章再往后不动
    window._turn_page_to(window._page_count - 1)
    window._turn_page(1)
    assert (window.current_index, window._page_index) == (2, 1)


def test_manga_window_reports_local_progress_on_page_and_chapter_changes(qtbot) -> None:
    session = make_session(resolved=("c1", "c2"))
    window, _loader, controller = open_window(qtbot, session)

    window._turn_page(1)
    assert controller.reports == [("m1", 0, 0, 2)]  # 翻页先防抖
    qtbot.waitUntil(lambda: len(controller.reports) == 2, timeout=2000)
    assert controller.reports[-1] == ("m1", 0, 1, 2)

    window._turn_chapter(1)
    assert controller.reports[-1] == ("m1", 1, 0, 2)  # 换章立即落盘


def test_manga_window_ignores_stale_chapter_result_after_switching_chapter(qtbot) -> None:
    gated = GatedPlaybackLoader(fail_ids=("c1",))
    session = make_session(playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)
    assert status_text(window) == "正在加载章节…"

    window._load_chapter(1, 0)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)

    # 第 1 话的加载线程此时才失败:它属于已离开的章节,不能盖掉第 2 话
    gated.gate("c1").set()
    qtbot.wait(200)
    assert (window.current_index, window._page_count) == (1, 2)
    assert status_text(window) == "加载中…"


def test_manga_window_shows_chapter_load_failure_and_recovers_on_another_chapter(qtbot) -> None:
    gated = GatedPlaybackLoader(fail_ids=("c1",))
    session = make_session(playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)

    gated.gate("c1").set()
    qtbot.waitUntil(lambda: "章节加载失败" in status_text(window), timeout=3000)
    assert "上游 404" in status_text(window)
    assert window.page_label.text() == "— / —"
    assert window.next_page_button.isEnabled() is False

    window._on_chapter_clicked(window.chapter_list.item(1))
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    assert window.page_label.text() == "1 / 2"


def test_manga_window_retries_failed_page_on_tap(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, loader, _controller = open_window(qtbot, session)
    first = pages_of("c1")[0]

    loader.deliver(first, None)
    assert status_text(window) == "图片加载失败,点击重试"
    QTest.mouseClick(window.page_view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert loader.requests.count(first) == 2
    loader.deliver(first, make_image(40, 60))
    assert window.page_view._image is not None


def test_manga_window_keeps_current_page_on_screen_while_next_page_loads(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    first, second, third = pages_of("c1", 3)
    first_image = make_image(40, 60)
    loader.deliver(first, first_image)
    loader.deliver(third, make_image(30, 30))  # 隔着的那页先到

    window._turn_page(1)  # 第 2 页还没解码好

    # 旧页留在原位,只在底部挂一条提示,不闪白
    assert window.page_label.text() == "2 / 3"
    assert window.page_view._image is first_image
    assert window.page_view._notice.isHidden() is False
    assert window.page_view._notice.text() == "加载中…"
    assert window.page_view._status_label.isHidden() is True
    assert window.page_view._notice.y() >= window.page_view._viewport.height() // 2
    assert loader.requests.count(second) == 1  # 预取已在途,不重复请求

    loader.deliver(second, make_image(50, 70))
    assert window.page_view._image.size().width() == 50
    assert window.page_view._notice.isHidden() is True


def test_manga_window_refetches_page_whose_prefetch_failed(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    first, second, _third = pages_of("c1", 3)

    loader.deliver(second, None)  # 预取失败:不是当前页,界面不变
    assert status_text(window) == "加载中…"
    loader.deliver(first, make_image(40, 60))

    window._turn_page(1)  # 翻到预取失败的那页:重新请求,而不是永远停在加载中
    assert status_text(window) == "加载中…"
    assert loader.requests.count(second) == 2
    assert loader.prefetch_requests.count(second) == 1  # 这一次是前台请求

    loader.deliver(second, None)  # 当前页加载失败:压在旧页上提示可重试
    assert status_text(window) == "图片加载失败,点击重试"
    assert window.page_view._image is not None
    loader.deliver(second, make_image(50, 70))
    assert window.page_view._image.size().width() == 50


def test_manga_window_refetches_page_evicted_from_loader_memory(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    _first, _second, third = pages_of("c1", 3)
    for url in pages_of("c1", 3):
        loader.deliver(url, make_image(40, 60))
    loader.images.pop(third)  # 加载器内存上限淘汰了这一页(磁盘缓存里还在)

    window._turn_page_to(2)

    assert loader.requests.count(third) == 2  # 重新解码,而不是因为"请求过"就停在加载中
    assert status_text(window) == "加载中…"
    loader.deliver(third, make_image(40, 60))
    assert window.page_view._image is not None
    assert window.page_label.text() == "3 / 3"


def test_manga_window_turning_back_opens_previous_page_at_its_end(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    second = pages_of("c1")[1]
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 4000))  # 条漫:一页要滚动才能读完
    scrollbar = window.page_view._scroll.verticalScrollBar()

    window._turn_page_to(2)
    window._turn_page(-1)  # 往回翻:接在上一页末尾,继续往上滚正好连着刚才读到的地方
    assert window.page_view._image is loader.images[second]
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and scrollbar.value() == scrollbar.maximum(), timeout=3000)

    window._turn_page(-1)
    window._turn_page(1)  # 往前翻仍从页首开始
    assert window.page_view._image is loader.images[second]
    qtbot.waitUntil(lambda: scrollbar.value() == 0, timeout=3000)


# ── 向前预取 12 张(本章不够从下一章补齐) ──────────────────────────────────


def test_manga_window_prefetches_twelve_pages_ahead_within_the_chapter(qtbot) -> None:
    gated = GatedPlaybackLoader()
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1",), pages=20, playback_loader=gated)
    window, loader, _controller = open_window(qtbot, session)

    ahead = pages_of("c1", 13)
    assert loader.requests == ahead  # 当前页前台请求,之后 12 张作为预取
    assert loader.prefetch_requests == ahead[1:]
    qtbot.wait(200)
    assert gated.calls == []  # 本章还剩 19 张,用不着下一章

    window._turn_page_to(7)  # 之后正好还有 12 张:仍然只用本章的页
    assert loader.requests == pages_of("c1", 20)
    assert gated.calls == []

    window._turn_page_to(8)  # 本章只剩 11 张:差的 1 张从下一章补
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: pages_of("c2")[0] in loader.prefetch_requests, timeout=3000)
    qtbot.wait(200)
    assert loader.requests.count(pages_of("c2")[1]) == 0  # 只差 1 张,就只预取 1 张


def test_manga_window_tops_up_the_lookahead_from_the_next_chapter_only(qtbot) -> None:
    gated = GatedPlaybackLoader(page_counts={"c2": 2})
    chapters = (("c1", "第1话"), ("c2", "第2话"), ("c3", "第3话"))
    session = make_session(chapters=chapters, resolved=("c1",), pages=5, playback_loader=gated)
    window, loader, _controller = open_window(qtbot, session)

    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)  # 本章只剩 4 张:一开章就在后台解析下一章
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: set(pages_of("c2")) <= set(loader.prefetch_requests), timeout=3000)
    qtbot.wait(300)
    assert gated.calls == ["c2"]  # 下一章只有 2 张、补不满 12 张:也不去解析下下章

    window._turn_page_to(4)  # 末页:之后的 12 张只有下一章的 2 张
    qtbot.wait(300)
    assert gated.calls == ["c2"]

    for url in pages_of("c2"):
        loader.deliver(url, make_image(44, 66))
    window._turn_page(1)  # 章末再往后:下一章首页已经在内存里,直接显示
    assert (window.current_index, window._page_index) == (1, 0)
    assert window.page_view._image.size().width() == 44
    assert window.page_view._notice.isHidden() is True
    qtbot.waitUntil(lambda: gated.calls == ["c2", "c3"], timeout=3000)  # 进了这一章才解析它的下一章:每章只多解析一次
    gated.gate("c3").set()  # 放走在途的解析线程


def test_continuous_reading_tops_up_the_lookahead_from_the_next_chapter(qtbot) -> None:
    gated = GatedPlaybackLoader()
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1",), pages=20, playback_loader=gated)
    window, loader, _controller = open_window(qtbot, session)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    view = window.continuous_view
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)
    qtbot.wait(200)
    assert gated.calls == []  # 本章的页由连读阅读区自己往前预取 12 张,后面几章暂时用不上

    view.scroll_to_page(8)  # 视口顶到第 9 页:本章只剩 11 张
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: pages_of("c2")[0] in loader.prefetch_requests, timeout=3000)
    qtbot.wait(200)
    assert loader.requests.count(pages_of("c2")[1]) == 0  # 只差 1 张
    assert set(pages_of("c1", 20)) <= set(loader.requests)


def test_manga_window_does_not_resolve_chapters_beyond_the_last_one(qtbot) -> None:
    gated = GatedPlaybackLoader()
    session = make_session(resolved=("c1", "c2", "c3"), start_index=2, playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)

    window._turn_page(1)
    qtbot.wait(200)
    assert gated.calls == []


def test_manga_window_does_not_loop_on_a_chapter_that_resolves_without_pages(qtbot) -> None:
    gated = GatedPlaybackLoader(page_counts={"c2": 0})
    session = make_session(resolved=("c1",), playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: 1 in window._prefetch_skipped, timeout=3000)
    qtbot.wait(300)

    assert gated.calls == ["c2"]  # 不反复解析这一章,也不越过它去解析下下章
    assert status_text(window) == "加载中…"  # 预取的事不惊动当前章


def test_manga_window_does_not_retry_a_failed_prefetch_on_every_page_turn(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"))
    window, loader, _controller = open_window(qtbot, session)
    first, second = pages_of("c2")
    assert loader.prefetch_requests == [pages_of("c1")[1], first, second]  # 本章只剩 1 张:下一章的两页都预取
    loader.deliver(first, None)  # 预取失败(图床挂了)

    window._turn_page(1)
    assert loader.requests.count(first) == 1  # 预取失败过的页不再每次翻页都去撞一遍
    assert loader.requests.count(second) == 1  # 还在途的不重复请求

    window._turn_page(1)  # 真翻到这一页:按前台请求重新加载
    assert loader.requests.count(first) == 2
    assert loader.prefetch_requests.count(first) == 1
    assert status_text(window) == "加载中…"
    loader.deliver(first, make_image(44, 66))
    assert window.page_view._image.size().width() == 44


def test_manga_window_reuses_in_flight_chapter_prefetch_when_crossing_into_that_chapter(qtbot) -> None:
    gated = GatedPlaybackLoader()
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1",), playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)  # 本章凑不够 12 张:一开章就解析下一章(闸门未开)

    window._turn_chapter(1)  # 预取还在路上就翻进了这一章
    assert status_text(window) == "正在加载章节…"
    qtbot.wait(200)
    assert gated.calls == ["c2"]  # 等预取的结果,不重复请求源站

    gated.gate("c2").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    assert window.current_index == 1
    assert gated.calls == ["c2"]


def test_manga_window_does_not_prefetch_pages_of_a_chapter_the_reader_moved_away_from(qtbot) -> None:
    gated = GatedPlaybackLoader()
    session = make_session(resolved=("c1", "c3"), playback_loader=gated)
    window, loader, _controller = open_window(qtbot, session)
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)

    window._load_chapter(2, 0)  # 读者跳去了别的章
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: bool(session.playlist[1].manga_pages), timeout=3000)
    qtbot.wait(300)

    assert loader.prefetch_requests.count(pages_of("c2")[0]) == 0  # 只留下图片列表,页不下载


def test_manga_window_does_not_retry_failed_chapter_prefetch_on_every_page_turn(qtbot) -> None:
    gated = GatedPlaybackLoader(fail_ids=("c2",))
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1",), playback_loader=gated)
    window, _loader, _controller = open_window(qtbot, session)
    qtbot.waitUntil(lambda: gated.calls == ["c2"], timeout=3000)
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: 1 in window._prefetch_skipped, timeout=3000)
    assert status_text(window) == "加载中…"  # 预取失败不打扰当前章的阅读

    window._turn_page(1)  # 章末来回翻:不为失败过的章节反复请求
    qtbot.wait(200)
    assert gated.calls == ["c2"]

    window._turn_page(1)  # 真翻过去:按普通加载重新请求
    qtbot.waitUntil(lambda: gated.calls == ["c2", "c2"], timeout=3000)
    qtbot.waitUntil(lambda: "章节加载失败" in status_text(window), timeout=3000)
    assert window.current_index == 1


def test_manga_window_resumes_chapter_and_page_from_history(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"), start_index=2, start_position=1)

    window, _loader, controller = open_window(qtbot, session)

    assert (window.current_index, window._page_index) == (2, 1)
    assert window.page_label.text() == "2 / 2"
    assert window.chapter_list.currentRow() == 2
    assert controller.reports == [("m1", 2, 1, 2)]

    window = open_window(qtbot, make_session(resolved=("c1",), start_position=99))[0]
    assert window.page_label.text() == "2 / 2"  # 续读页越界时钳到末页


def test_manga_window_placeholder_shows_loading_message(qtbot) -> None:
    placeholder = PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag="manga"),
        playlist=[],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        is_placeholder=True,
        initial_log_message="正在加载详情...",
    )

    window, loader, controller = open_window(qtbot, placeholder)

    assert status_text(window) == "正在加载详情..."
    assert window.page_label.text() == "— / —"
    assert window.chapter_list.count() == 0
    assert loader.requests == []
    assert controller.reports == []

    # 真实会话到达后原地接管
    window.open_session(make_session(resolved=("c1",)))
    assert window.page_label.text() == "1 / 2"


def test_manga_window_switches_volume_and_keeps_group_coordinates(qtbot) -> None:
    main = [PlayItem(title="第1话", url="", play_id="c1", vod_id="c1", play_source="单行本")]
    extra = [PlayItem(title="番外1话", url="", play_id="e1", vod_id="e1", play_source="番外")]
    groups = [
        PlaybackSourceGroup(label="单行本", sources=[PlaybackSource(label="单行本", playlist=main)]),
        PlaybackSourceGroup(label="番外", sources=[PlaybackSource(label="番外", playlist=extra)]),
    ]
    session = PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag="manga"),
        playlist=main,
        playlists=[main, extra],
        source_groups=groups,
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
    )
    session.playback_loader = lambda session_or_item, item=None: setattr(
        item or session_or_item, "manga_pages", pages_of((item or session_or_item).vod_id)
    )
    window, _loader, _controller = open_window(qtbot, session)

    assert window.volume_combo.isHidden() is False
    assert [window.volume_combo.itemText(index) for index in range(window.volume_combo.count())] == ["单行本", "番外"]

    window.volume_combo.setCurrentIndex(1)
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)

    assert window.session.playlist is extra
    assert window.session.playlist_index == 1
    assert (window.session.source_group_index, window.session.source_index) == (1, 0)
    assert [window.chapter_list.item(0).text()] == ["番外1话"]
    assert window.title_label.text() == "测试漫画"

    single = open_window(qtbot, make_session(resolved=("c1",)))[0]
    assert single.volume_combo.isHidden() is True


def test_manga_window_close_returns_to_main_and_keeps_reading_position(qtbot) -> None:
    config = AppConfig()
    controller = RecordingController()
    loader = FakePageLoader()
    window = MangaWindow(controller, config, None, page_loader=loader)
    qtbot.addWidget(window)
    window.show()
    session = make_session(resolved=("c1",))
    window.open_session(session)
    window._turn_page(1)
    returned: list[int] = []
    window.closed_to_main.connect(lambda: returned.append(1))

    window.close()

    assert returned == [1]
    assert window.isHidden()
    assert window.session is session  # 回主界面只是隐藏,再进来直接续读
    assert (window.current_index, window._page_index) == (0, 1)
    assert controller.reports[-1] == ("m1", 0, 1, 2)  # 离开前把防抖中的页码落盘
    assert config.last_active_window == "main"
    assert loader.shutdown_calls == 0


def test_continuous_progress_round_trips_after_return_to_main(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=20)
    window, loader, controller = open_window(qtbot, session)
    for url in pages_of("c1", 20):
        loader.images[url] = make_image(4000, 100)
    window.scale_combo.setCurrentIndex(window.scale_combo.findData(manga_window_module._MODE_FIT_WINDOW))
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    qtbot.waitUntil(lambda: window.continuous_view._width > 0, timeout=3000)
    assert window.continuous_view._scroll.verticalScrollBar().maximum() == 0

    for _ in range(14):
        window.next_page_button.click()
    assert window.page_label.text() == "15 / 20"

    window.close()
    assert controller.reports[-1] == ("m1", 0, 14, 20)

    resumed = make_session(
        chapters=(("c1", "第1话"),), resolved=("c1",), pages=20, start_position=controller.reports[-1][2]
    )
    window.open_session(resumed)
    assert window.page_label.text() == "15 / 20"


def test_manga_window_real_close_flushes_progress_and_shuts_loader_down(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, loader, controller = open_window(qtbot, session)
    window._turn_page(1)

    window._quit_requested = True
    window.close()

    assert controller.reports[-1] == ("m1", 0, 1, 2)
    assert loader.shutdown_calls == 1


def test_manga_window_close_button_quits_application(qtbot, monkeypatch) -> None:
    quit_calls = {"count": 0}
    saves = {"count": 0}
    returned: list[int] = []
    config = AppConfig(last_active_window="manga")
    controller = RecordingController()
    loader = FakePageLoader()

    def save_config() -> None:
        saves["count"] += 1

    def record_quit(*_args, **_kwargs) -> None:
        quit_calls["count"] += 1

    window = MangaWindow(controller, config, save_config, page_loader=loader)
    qtbot.addWidget(window)
    window.show()
    window.open_session(make_session(resolved=("c1",)))
    window._turn_page(1)
    window.closed_to_main.connect(lambda: returned.append(1))
    monkeypatch.setattr(QApplication, "quit", record_quit)

    window.title_bar().close_button.click()

    assert quit_calls["count"] == 1
    # 阅读位置先落盘,并记住停在阅读窗口:下次启动直接续读
    assert controller.reports[-1] == ("m1", 0, 1, 2)
    assert config.last_active_window == "manga"
    assert saves["count"] >= 1
    assert loader.shutdown_calls == 1
    # 是退出应用,不是返回主窗口:窗口没隐藏,也没通知宿主回去
    assert window.isHidden() is False
    assert returned == []

    # 退出途中窗口再被关,不改写成回主窗口的状态
    window.close()
    assert config.last_active_window == "manga"
    assert returned == []


def test_manga_window_close_during_app_quit_preserves_manga_restore_state(qtbot) -> None:
    returned: list[int] = []
    config = AppConfig(last_active_window="manga")
    window = MangaWindow(
        RecordingController(), config, lambda: None, page_loader=FakePageLoader()
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(make_session(resolved=("c1",)))
    window.closed_to_main.connect(lambda: returned.append(1))

    QApplication.instance().aboutToQuit.emit()
    window.close()

    assert config.last_active_window == "manga"
    assert returned == []


def test_manga_window_shortcuts_zoom_and_chrome_toggle(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    # 窗口级快捷键只对激活窗口生效
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)

    QTest.keyClick(window, Qt.Key.Key_Plus)
    assert window.page_view.zoom > 1.0
    assert window.zoom_label.text() != "100%"
    QTest.keyClick(window, Qt.Key.Key_0)
    assert window.page_view.zoom == 1.0

    QTest.keyClick(window, Qt.Key.Key_Right)  # 方向键/空格恒为翻页,不被按钮抢走
    assert window.page_label.text() == "2 / 2"
    QTest.keyClick(window, Qt.Key.Key_Space)
    assert (window.current_index, window._page_index) == (1, 0)  # 末页再往后 → 下一章
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)  # 第 2 话在后台线程解析
    QTest.keyClick(window, Qt.Key.Key_Backspace)
    assert (window.current_index, window._page_index) == (0, 1)  # 越过章首 → 接在上一章末页

    window.toggle_chrome()
    assert window.sidebar.isHidden() is True
    assert window.bottom_bar.isHidden() is True
    assert window.title_bar().isHidden() is True

    QTest.keyClick(window, Qt.Key.Key_Escape)
    assert window.isHidden() is False  # 沉浸隐藏时 Esc 先收回界面
    assert window.sidebar.isHidden() is False
    assert window.title_bar().isHidden() is False

    returned: list[int] = []
    window.closed_to_main.connect(lambda: returned.append(1))
    QTest.keyClick(window, Qt.Key.Key_Escape)
    assert returned == [1]
    assert window.isHidden()


def test_manga_window_opens_maximized_with_return_button_in_title_bar(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, _loader, _controller = open_window(qtbot, session)
    title_bar = window.title_bar()

    assert window.isMaximized() is True  # 一打开就是最大化,不必再点一次
    actions = title_bar.action_buttons()
    # 返回按钮在右上角,排在最小化/最大化/关闭前面(与播放窗口同一位置)
    assert actions[0] is window.title_bar_return_button
    assert actions[1:] == [title_bar.minimize_button, title_bar.maximize_button, title_bar.close_button]
    assert window.title_bar_return_button.isHidden() is False
    assert window.title_bar_return_button.icon().isNull() is False

    window._turn_page(1)
    window.title_bar_return_button.click()

    assert window.isHidden()  # 只是回到主窗口:会话与阅读位置都留着
    assert window.session is session
    assert (window.current_index, window._page_index) == (0, 1)
    assert window.config.last_active_window == "main"


def test_manga_window_leaving_fullscreen_restores_the_state_it_had_before(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))

    window.toggle_fullscreen()
    assert window.isFullScreen() is True
    assert window.title_bar().isHidden() is True
    window.toggle_fullscreen()
    assert window.isFullScreen() is False
    assert window.isMaximized() is True  # 回到进全屏之前的最大化,而不是掉回默认尺寸
    assert window.title_bar().isHidden() is False

    # 用户手动还原成普通窗口后再进出全屏:出来仍是普通窗口
    window.showNormal()
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    window.toggle_fullscreen()
    assert window.isFullScreen() is True
    QTest.keyClick(window, Qt.Key.Key_Escape)
    assert window.isFullScreen() is False
    assert window.isMaximized() is False


# ── 阅读区 ────────────────────────────────────────────────────────────────


def show_page_view(qtbot, image: QImage | None = None) -> MangaPageView:
    view = MangaPageView()
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    if image is not None:
        view.set_image(image)
        qtbot.waitUntil(lambda: bool(view._tiles), timeout=3000)
    return view


def test_page_view_fits_normal_page_and_centers_it(qtbot) -> None:
    view = show_page_view(qtbot, make_image(800, 1200))

    assert view.is_strip() is False
    assert len(view._tiles) == 1
    assert view._tiles[0].height() <= round(view._viewport.height() * 0.95)
    assert view._scroll.verticalScrollBar().maximum() == 0  # 整页可见,不滚动


def test_page_view_splits_tall_strip_into_tiles_and_fits_width(qtbot) -> None:
    view = show_page_view(qtbot, make_image(400, 4000))

    assert view.is_strip() is True
    heights = [tile.height() for tile in view._tiles]
    assert len(view._tiles) == 3
    assert all(height <= _TILE_HEIGHT for height in heights)
    width = view._scroll.viewport().width()
    assert {tile.width() for tile in view._tiles} == {width}  # 竖滚动条常驻,视口宽度不再随页变化
    assert sum(heights) == 4000 * width // 400
    assert view._scroll.verticalScrollBar().maximum() > 0
    assert view._scroll.verticalScrollBar().value() == 0  # 新页从顶部开始

    # 关闭"自动"后强制整页塞进窗口
    view.set_mode("fit_window")
    qtbot.waitUntil(lambda: len(view._tiles) == 1, timeout=3000)
    assert (view._tiles[0].width(), view._tiles[0].height()) == (76, 760)


def test_page_view_lays_out_each_page_once_across_strip_and_normal_pages(qtbot, monkeypatch) -> None:
    builds: list[tuple[int, int]] = []
    original = MangaPageView._build_tiles

    def counting_build(self, image, target_width) -> None:
        builds.append((image.width(), target_width))
        original(self, image, target_width)

    monkeypatch.setattr(MangaPageView, "_build_tiles", counting_build)
    view = show_page_view(qtbot, make_image(800, 1200))  # 普通页:整页可见,不用滚动
    qtbot.wait(200)

    view.set_image(make_image(400, 4000))  # 条漫:要滚动
    qtbot.wait(300)
    view.set_image(make_image(800, 1200))  # 又回到普通页
    qtbot.wait(300)

    # 条漫↔普通页切换时滚动条状态在变,但视口宽度不变:每页只排一次,不会"排好又重排"
    width = view._scroll.viewport().width()
    fit_width = round(view._viewport.height() * 0.95 * 800 / 1200)
    assert builds == [(800, fit_width), (400, width), (800, fit_width)]


def test_page_view_zoom_rescales_tiles(qtbot) -> None:
    view = show_page_view(qtbot, make_image(800, 800))

    assert (view._tiles[0].width(), view._tiles[0].height()) == (760, 760)
    view.set_zoom(0.5)
    assert (view._tiles[0].width(), view._tiles[0].height()) == (380, 380)
    view.set_zoom(0.0)
    assert view.zoom == 0.25
    view.set_zoom(99)
    assert view.zoom == 4.0


def test_continuous_view_renders_when_reopening_previous_chapter_at_end(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 3)
    for url in urls:
        loader.images[url] = make_image(400, 600)
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()

    view.set_pages(urls, start=2, at_end=True)
    qtbot.waitUntil(lambda: view._width > 0 and bool(view._tiled), timeout=3000)
    view.scroll_to_page(2, bottom=True)
    qtbot.waitUntil(lambda: 2 in view._tiled, timeout=3000)
    assert view._scroll.verticalScrollBar().value() > 0
    assert view._notice.isHidden()

    # 清空后重建同一阅读区,如从下一章退回上一章末尾。
    view.set_pages(urls, start=2, at_end=True)
    qtbot.waitUntil(lambda: view._width > 0 and bool(view._tiled), timeout=3000)
    view.scroll_to_page(2, bottom=True)
    qtbot.waitUntil(lambda: 2 in view._tiled, timeout=3000)
    assert view._notice.isHidden()


def test_reading_layout_and_image_scale_are_independent(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))

    assert [window.layout_combo.itemText(i) for i in range(window.layout_combo.count())] == ["单页", "连读"]
    assert [window.scale_combo.itemText(i) for i in range(window.scale_combo.count())] == [
        "自动缩放",
        "适应窗口",
        "适应宽度",
    ]
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    assert window.view_stack.currentWidget() is window.continuous_view
    assert window.continuous_view._mode == manga_window_module._MODE_AUTO

    window.scale_combo.setCurrentIndex(window.scale_combo.findData(manga_window_module._MODE_FIT_WINDOW))
    assert window.continuous_view._mode == manga_window_module._MODE_FIT_WINDOW
    assert window.page_view._mode == manga_window_module._MODE_FIT_WINDOW


def test_continuous_page_turn_updates_index_when_all_pages_fit_viewport(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, controller = open_window(qtbot, session)
    for url in pages_of("c1", 3):
        loader.images[url] = make_image(4000, 400)
    window.scale_combo.setCurrentIndex(window.scale_combo.findData(manga_window_module._MODE_FIT_WINDOW))
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    view = window.continuous_view
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)
    assert view._scroll.verticalScrollBar().maximum() == 0

    window._turn_page(1)

    assert view.current_page == 1
    assert window._page_index == 1
    assert window.page_label.text() == "2 / 3"
    qtbot.waitUntil(lambda: controller.reports[-1][2] == 1, timeout=2000)

    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._LAYOUT_SINGLE))
    assert window.view_stack.currentWidget() is window.page_view
    assert window.page_view._mode == manga_window_module._MODE_FIT_WINDOW


def test_manga_reader_preferences_restore_and_persist(qtbot) -> None:
    config = AppConfig(
        manga_reading_layout=manga_window_module._MODE_CONTINUOUS,
        manga_scale_mode=manga_window_module._MODE_FIT_WINDOW,
        manga_zoom=1.5,
    )
    saves: list[bool] = []
    window = MangaWindow(RecordingController(), config, lambda: saves.append(True), page_loader=FakePageLoader())
    qtbot.addWidget(window)
    window.show()

    assert window.layout_combo.currentData() == manga_window_module._MODE_CONTINUOUS
    assert window.scale_combo.currentData() == manga_window_module._MODE_FIT_WINDOW
    assert window.page_view.zoom == 1.5
    assert window.zoom_label.text() == "150%"
    assert window.view_stack.currentWidget() is window.continuous_view
    assert saves == []  # 初始化恢复不应立刻写回配置

    window.scale_combo.setCurrentIndex(window.scale_combo.findData(manga_window_module._MODE_FIT_WIDTH))
    window.zoom_in_button.click()

    assert config.manga_reading_layout == manga_window_module._MODE_CONTINUOUS
    assert config.manga_scale_mode == manga_window_module._MODE_FIT_WIDTH
    assert config.manga_zoom == window.page_view.zoom
    assert len(saves) == 2

def test_continuous_view_rebuilds_tiles_when_scale_mode_changes(qtbot) -> None:
    loader = FakePageLoader()
    url = pages_of("c1", 1)[0]
    loader.images[url] = make_image(400, 2400)
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages([url])
    qtbot.waitUntil(lambda: bool(view._tiled), timeout=3000)
    width_before = view._tiled[0][0].width()

    view.set_mode(manga_window_module._MODE_FIT_WINDOW)

    expected_width = view._page_width(0)
    assert width_before > expected_width
    qtbot.waitUntil(lambda: view._tiled[0][0].width() == expected_width, timeout=3000)

    view.resize(view.width(), 600)  # 宽度不变时,适应窗口也要响应高度变化
    qtbot.waitUntil(lambda: view._viewport.height() < 700, timeout=3000)
    resized_width = view._page_width(0)
    qtbot.waitUntil(lambda: view._tiled[0][0].width() == resized_width, timeout=3000)


def test_manual_scroll_cancels_pending_height_compensation(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 5)
    loader.images.update({url: make_image(400, 600) for url in urls})
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages(urls)
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)
    view.scroll_to_page(3)
    qtbot.waitUntil(lambda: view._scroll.verticalScrollBar().value() > 0, timeout=3000)
    scrollbar = view._scroll.verticalScrollBar()

    view._set_slot_height(0, view._heights[0] + 200)
    assert view._pending_shift == 200
    moved_to = scrollbar.value() + 120
    scrollbar.setValue(moved_to)
    view._flush_scroll_adjustment()

    assert scrollbar.value() == moved_to


def test_late_fit_window_image_does_not_undo_active_wheel_scroll(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 10)
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages(urls)
    view.set_mode(manga_window_module._MODE_FIT_WINDOW)
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)
    view.scroll_to_page(5)
    qtbot.waitUntil(lambda: view._scroll.verticalScrollBar().value() > 0, timeout=3000)
    scrollbar = view._scroll.verticalScrollBar()

    _wheel(view, view._viewport.width() // 2, view._viewport.height() // 2, -120)
    QApplication.processEvents()
    after_wheel = scrollbar.value()
    old_height = view._heights[0]
    view._sizes[0] = (400, 800)
    view._set_slot_height(0, max(1, old_height - 400))
    view._flush_scroll_adjustment()

    assert scrollbar.value() == after_wheel


def test_continuous_fit_window_survives_repeated_wheels_while_images_arrive(qtbot) -> None:
    count = 8
    urls = pages_of("c1", count)
    window, loader, _controller = open_window(
        qtbot,
        make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=count),
    )
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    window.scale_combo.setCurrentIndex(window.scale_combo.findData(manga_window_module._MODE_FIT_WINDOW))
    view = window.continuous_view
    qtbot.waitUntil(lambda: set(urls).issubset(loader.requests), timeout=3000)

    for index, url in enumerate(urls):
        dimensions = ((400, 2400), (800, 1100), (500, 1600), (600, 900))[index % 4]
        loader.deliver(url, make_image(*dimensions))
        QApplication.processEvents()
        for _ in range(6):
            _wheel(view, view._viewport.width() // 2, view._viewport.height() // 2, -120)
            QApplication.processEvents()
            qtbot.wait(5)

    assert view.current_page > 0
    assert view._tiled, (
        f"tiles cleared current={view.current_page} value={view._scroll.verticalScrollBar().value()} "
        f"range=({view._scroll.verticalScrollBar().minimum()},{view._scroll.verticalScrollBar().maximum()}) "
        f"viewport={view._viewport.size()} content={view._content.size()} "
        f"layout={view._content_layout.geometry()} hint={view._content_layout.sizeHint()} "
        f"slots={[(slot.y(), slot.height(), slot.minimumHeight(), slot.sizeHint().height()) for slot in view._slots]} "
        f"heights={view._heights} states={view._states}"
    )
    assert view._content_layout.alignment() & Qt.AlignmentFlag.AlignTop
    top = view._scroll.verticalScrollBar().value()
    bottom = top + view._viewport.height()
    visible = [
        index
        for index, height in enumerate(view._heights)
        if view._top(index) < bottom and view._top(index) + height > top
    ]
    assert visible
    assert all(index in view._tiled for index in visible)
    expected_maximum = max(0, sum(view._heights) - view._viewport.height())
    assert abs(view._scroll.verticalScrollBar().maximum() - expected_maximum) <= 2
    view.scroll_to_page(0)
    qtbot.waitUntil(lambda: view._scroll.verticalScrollBar().value() == 0, timeout=3000)
    for _ in range(20):
        _wheel(view, view._viewport.width() // 2, view._viewport.height() // 2, -120)
        QApplication.processEvents()
        qtbot.wait(5)
        frame = view._viewport.grab().toImage()
        white_pixels = sum(
            1
            for y in range(0, frame.height(), 8)
            for x in range(0, frame.width(), 8)
            if frame.pixelColor(x, y).red() > 220
            and frame.pixelColor(x, y).green() > 220
            and frame.pixelColor(x, y).blue() > 220
        )
        assert white_pixels > 100


def test_continuous_fit_window_joins_tall_pages_without_black_gaps(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 3)
    loader.images.update({url: make_image(400, 1600) for url in urls})
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages(urls)
    view.set_mode(manga_window_module._MODE_FIT_WINDOW)
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)

    expected = view._viewport.height()
    assert all(abs(height - expected) <= 1 for height in view._heights)


def test_continuous_scale_change_keeps_current_page(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 8)
    loader.images.update({url: make_image(400, 2400) for url in urls})
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages(urls)
    qtbot.waitUntil(lambda: bool(view._tiled), timeout=3000)
    view.scroll_to_page(4)
    qtbot.waitUntil(lambda: view.current_page == 4, timeout=3000)

    view.set_mode(manga_window_module._MODE_FIT_WINDOW)
    qtbot.waitUntil(
        lambda: view._pin is None
        and abs(view._scroll.verticalScrollBar().value() - view._top(4)) <= view._viewport.height(),
        timeout=3000,
    )
    assert view.current_page == 4

    page_top = view._top(4)
    assert abs(view._scroll.verticalScrollBar().value() - page_top) <= view._viewport.height()

def test_page_view_tap_zones_turn_pages_or_toggle_chrome(qtbot) -> None:
    view = show_page_view(qtbot, make_image(100, 100))
    turns: list[int] = []
    chrome: list[int] = []
    view.page_turn_requested.connect(turns.append)
    view.chrome_toggle_requested.connect(lambda: chrome.append(1))
    viewport = view._viewport

    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(950, 400))
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(50, 400))
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=QPoint(500, 400))

    assert turns == [1, -1]
    assert chrome == [1]


def _wheel(view: MangaPageView, x: int, y: int, delta: int) -> None:
    position = QPointF(x, y)
    event = QWheelEvent(
        position,
        view._viewport.mapToGlobal(QPoint(x, y)),
        QPoint(),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(view._viewport, event)


def test_page_view_wheel_turns_page_when_whole_page_is_visible(qtbot) -> None:
    view = show_page_view(qtbot, make_image(100, 100))
    turns: list[int] = []
    view.page_turn_requested.connect(turns.append)

    _wheel(view, 500, 400, -120)
    _wheel(view, 500, 400, -60)  # 触控板连发的小事件在节流窗口内不重复翻页

    assert turns == [1]


def test_page_view_edge_wheel_ignores_inertial_burst_at_page_end(qtbot, monkeypatch) -> None:
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: clock.now)
    view = show_page_view(qtbot, make_image(400, 4000))
    turns: list[int] = []
    view.page_turn_requested.connect(turns.append)
    scrollbar = view._scroll.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())

    for _ in range(6):  # 触控板惯性:刚到底就连发的小步滚动,累计早已超过一格
        _wheel(view, 500, 400, -30)
        clock.now += 0.01
    assert turns == []

    clock.now += 0.5  # 在页面末尾停留满 0.4 秒后还在滚:才翻
    _wheel(view, 500, 400, -30)
    assert turns == [1]


def test_page_view_edge_wheel_turns_at_once_on_a_deliberate_wheel_notch(qtbot, monkeypatch) -> None:
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: clock.now)
    view = show_page_view(qtbot, make_image(400, 4000))
    turns: list[int] = []
    view.page_turn_requested.connect(turns.append)
    scrollbar = view._scroll.verticalScrollBar()

    _wheel(view, 500, 400, -120)  # 还在页面中间:正常滚动
    scrollbar.setValue(scrollbar.maximum())
    clock.now += 0.04
    _wheel(view, 500, 400, -120)  # 高速连滚刚带到页尾的那一格:不算数,免得连滚冲过页
    assert turns == []
    clock.now += 0.2
    _wheel(view, 500, 400, -120)  # 停顿之后单独滚来的一格:不到 0.4 秒也立即翻页
    assert turns == [1]

    scrollbar.setValue(0)
    clock.now += 0.2
    _wheel(view, 500, 400, 120)  # 页首同理,往上翻
    assert turns == [1, -1]


def test_page_view_status_overlays_the_kept_page_instead_of_clearing_it(qtbot) -> None:
    view = show_page_view(qtbot, make_image(100, 100))
    turns: list[int] = []
    retried: list[int] = []
    view.page_turn_requested.connect(turns.append)
    view.retry_requested.connect(lambda: retried.append(1))

    view.set_status("加载中…")

    assert view._image is not None  # 旧页还在
    assert view._notice.isHidden() is False
    assert view._notice.text() == "加载中…"
    assert view._status_label.isHidden() is True
    assert view._notice.y() >= view._viewport.height() - view._notice.height() - 16  # 贴在底部

    view.set_status("图片加载失败,点击重试", failed=True)
    QTest.mouseClick(view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(950, 400))  # 平时这里是"下一页"
    assert retried == [1]
    assert turns == []

    view.set_image(make_image(100, 100))
    assert view._notice.isHidden() is True
    QTest.mouseClick(view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(950, 400))
    assert turns == [1]  # 恢复正常后点击翻页


def test_page_view_status_and_clear(qtbot) -> None:
    view = show_page_view(qtbot)

    view.set_status("加载中…")
    assert view._status_label.text() == "加载中…"
    assert view._status_label.isHidden() is False
    view.set_image(make_image(100, 100))
    qtbot.waitUntil(lambda: bool(view._tiles), timeout=3000)
    assert view._status_label.isHidden() is True
    view.clear()
    assert view._tiles == []
    assert view._status_label.isHidden() is False


# ── 图片加载器 ────────────────────────────────────────────────────────────


class FakeGet:
    def __init__(self, responses: dict[str, bytes | Exception]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, dict(kwargs)))
        body = self.responses[url]
        if isinstance(body, Exception):
            raise body
        return SimpleNamespace(content=body, raise_for_status=lambda: None)


def test_page_loader_downloads_with_headers_then_hits_memory_and_disk(qtbot, tmp_path) -> None:
    url = "https://img.example/1.jpg"
    get = FakeGet({url: _png_bytes(40, 60)})
    cache_dir = tmp_path / "manga"
    loader = MangaPageLoader(cache_dir=cache_dir, get=get, proxy_decider=None, max_workers=1)

    image = loader.load(url, {"Referer": "https://manga.example/", "Cookie": "  ", "X-Empty": None})

    assert (image.width(), image.height()) == (40, 60)
    request_headers = get.calls[0][1]["headers"]
    assert request_headers["Referer"] == "https://manga.example/"
    assert request_headers["User-Agent"]
    assert "Cookie" not in request_headers and "X-Empty" not in request_headers  # 空值不下发(h11 会拒)
    assert len(list(cache_dir.iterdir())) == 1

    assert loader.load(url).size() == image.size()
    assert len(get.calls) == 1  # 内存命中

    fresh = MangaPageLoader(cache_dir=cache_dir, get=get, proxy_decider=None, max_workers=1)
    assert fresh.load(url).size() == image.size()
    assert len(get.calls) == 1  # 新实例内存为空,命中磁盘


def test_page_loader_emits_failure_and_never_caches_it(qtbot, tmp_path) -> None:
    url = "https://img.example/missing.jpg"
    get = FakeGet({url: RuntimeError("boom"), "https://img.example/broken.jpg": b"not an image"})
    cache_dir = tmp_path / "manga"
    loader = MangaPageLoader(cache_dir=cache_dir, get=get, proxy_decider=None, max_workers=1)
    results: list[tuple[int, str, object]] = []
    loader.loaded.connect(lambda token, image_url, image: results.append((token, image_url, image)))

    loader.request(7, url)
    loader.request(8, "https://img.example/broken.jpg")
    qtbot.waitUntil(lambda: len(results) == 2, timeout=3000)

    assert sorted((token, image) for token, _url, image in results) == [(7, None), (8, None)]
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


def test_page_loader_shutdown_drops_queued_jobs(qtbot, tmp_path) -> None:
    get = FakeGet({f"https://img.example/{index}.jpg": _png_bytes(40, 60) for index in range(6)})
    loader = MangaPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=1)
    results: list[str] = []
    loader.loaded.connect(lambda _token, url, _image: results.append(url))

    loader.request(0, "https://img.example/0.jpg")
    loader.shutdown()
    for index in range(1, 6):
        loader.request(0, f"https://img.example/{index}.jpg")

    assert len(get.calls) <= 1
    qtbot.wait(300)
    assert all(worker.daemon for worker in loader._workers)


class BlockingGet:
    """可卡住的下载:``hold`` 那张图占住工作线程,直到测试放行。"""

    def __init__(self, hold: str, release: threading.Event) -> None:
        self.hold = hold
        self.release = release
        self.calls: list[str] = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        if url == self.hold:
            assert self.release.wait(timeout=5), "held download was never released"
        return SimpleNamespace(content=_png_bytes(40, 60), raise_for_status=lambda: None)


def test_page_loader_runs_foreground_ahead_of_prefetch_and_drops_stale_prefetches(qtbot, tmp_path) -> None:
    release = threading.Event()
    get = BlockingGet("https://img.example/hold.jpg", release)
    loader = MangaPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=1)
    results: list[str] = []
    loader.loaded.connect(lambda _token, url, _image: results.append(url))

    loader.request(0, "https://img.example/hold.jpg")  # 占住唯一的工作线程
    loader.request(0, "https://img.example/stale-1.jpg", prefetch=True)
    loader.request(0, "https://img.example/stale-2.jpg", prefetch=True)
    loader.discard_prefetches()  # 读者翻走了:还没开始的预取作废
    assert loader.is_pending("https://img.example/stale-1.jpg") is False
    loader.request(0, "https://img.example/next-1.jpg", prefetch=True)
    loader.request(0, "https://img.example/current.jpg")  # 正在看的页排到预取前面
    release.set()

    qtbot.waitUntil(lambda: len(results) == 3, timeout=3000)
    qtbot.wait(200)
    assert get.calls == [
        "https://img.example/hold.jpg",
        "https://img.example/current.jpg",
        "https://img.example/next-1.jpg",
    ]


def test_page_loader_downloads_a_page_only_once_while_it_is_pending(qtbot, tmp_path) -> None:
    release = threading.Event()
    url = "https://img.example/slow.jpg"
    get = BlockingGet(url, release)
    loader = MangaPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=2)
    results: list[str] = []
    loader.loaded.connect(lambda _token, image_url, _image: results.append(image_url))

    loader.request(0, url)
    loader.request(0, url)  # 预取已在途时当前页再要同一张:不重复下载
    assert loader.is_pending(url) is True
    release.set()

    qtbot.waitUntil(lambda: len(results) == 1 and not loader.is_pending(url), timeout=3000)
    qtbot.wait(200)
    assert get.calls == [url]
    assert loader.cached_image(url) is not None


def test_manga_window_recovers_when_the_loader_dropped_a_queued_prefetch(qtbot, tmp_path) -> None:
    """阅读窗口 + 真实加载器:被作废的预取在真正翻到那一页时必须重新请求,不能停在加载中。"""
    release = threading.Event()
    first, _second, _third, fourth = pages_of("c1", 4)
    get = BlockingGet(first, release)
    loader = MangaPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=1)
    window = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE),
        None,
        page_loader=loader,
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=4))
    qtbot.waitUntil(lambda: get.calls == [first], timeout=3000)  # 第 1 页占住线程,第 2~4 页的预取在排队

    window._turn_page_to(3)  # 还没翻到就跳到第 4 页:排队的预取被作废,第 4 页改成前台请求
    assert loader.is_pending(_second) is False
    assert loader.is_pending(fourth) is True
    release.set()

    qtbot.waitUntil(lambda: window.page_view._image is not None, timeout=3000)
    assert window.page_view._image is loader.cached_image(fourth)
    assert get.calls[:2] == [first, fourth]  # 中间排队的预取没有插到当前页前面


def test_manga_window_lookahead_crosses_chapters_without_duplicate_downloads(qtbot, tmp_path) -> None:
    """阅读窗口 + 真实加载器:翻页时"作废排队中的预取再重排"与跨章补齐叠加,每张图仍只下载一次。"""
    release = threading.Event()
    first, second, third = pages_of("c1", 3)
    get = BlockingGet(first, release)
    loader = MangaPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=1)
    window = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE),
        None,
        page_loader=loader,
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"), pages=3))
    following = pages_of("c2", 3)
    # 第 1 页占住线程;本章第 2、3 页与下一章的 3 页(补齐 12 张,下一章不够也只有这些)在排队
    assert loader.is_pending(second) and loader.is_pending(third)
    assert loader.is_pending(following[0])

    window._turn_page(1)  # 排队中的预取被作废后按新位置重排:第 2 页改前台,其余各请求一次
    release.set()

    qtbot.waitUntil(lambda: get.calls == [first, second, third, *following], timeout=3000)
    qtbot.wait(200)
    assert get.calls == [first, second, third, *following]
    qtbot.waitUntil(lambda: window.page_view._image is loader.cached_image(second), timeout=3000)


def test_prune_manga_page_cache_removes_least_recently_used_first(tmp_path) -> None:
    cache_dir = tmp_path / "manga"
    cache_dir.mkdir()
    for name, size, mtime in (("old.img", 6, 10), ("mid.img", 3, 20), ("new.img", 1, 30)):
        path = cache_dir / name
        path.write_bytes(b"x" * size)
        os.utime(path, (mtime, mtime))

    assert prune_manga_page_cache(8, cache_dir=cache_dir) == 6
    assert sorted(path.name for path in cache_dir.iterdir()) == ["mid.img", "new.img"]
    assert prune_manga_page_cache(8, cache_dir=cache_dir) == 0
