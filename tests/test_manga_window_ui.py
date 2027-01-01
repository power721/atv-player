from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

from PySide6.QtCore import QBuffer, QEvent, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QContextMenuEvent, QImage, QKeyEvent, QKeySequence, QMouseEvent, QPainter, QShortcut, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QStyle, QStyleOptionSlider

import atv_player.ui.manga_page_loader as page_loader_module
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
from atv_player.ui.theme import current_resolved_theme, current_theme_manager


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
    lookahead_count = 12

    def __init__(self) -> None:
        super().__init__()
        self.images: dict[str, QImage] = {}
        # 磁盘缓存里的原始字节(真实加载器另有一层磁盘缓存;桩里显式放进来才会命中)
        self.raw_bytes: dict[str, bytes] = {}
        self.requests: list[str] = []
        self.prefetch_requests: list[str] = []
        self.pending: set[str] = set()
        self.shutdown_calls = 0

    def request(self, token: int, image_url: str, headers=None, *, prefetch: bool = False) -> None:
        self.requests.append(image_url)
        if prefetch:
            self.prefetch_requests.append(image_url)
        self.pending.add(image_url)

    def discard_prefetches(self) -> list[str]:
        # 桩里的请求一发出就算在途。
        return []

    def is_pending(self, image_url: str) -> bool:
        return image_url in self.pending

    def cached_image(self, image_url: str):
        return self.images.get(image_url)

    def cached_bytes(self, image_url: str):
        return self.raw_bytes.get(image_url)

    def finish(self, image_url: str, image: QImage) -> None:
        """工作线程解码完离队了,结果却还在主线程队列里没送达。"""
        self.pending.discard(image_url)
        self.images[image_url] = image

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

    def report_manga_progress(self, session, current_index, page_index, page_count, page_fraction=0.0) -> None:
        self.last_fraction = page_fraction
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
    assert window.chapter_progress_label.text() == "章节进度  1 / 1 · 100%"
    assert window.chapter_progress_bar.value() == 100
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


def _press_key(window: MangaWindow, key: Qt.Key, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    """真实路径:按键投到窗口句柄,由 Qt 送给焦点控件——控件的按键处理与窗口快捷键都走这条。"""
    QApplication.sendEvent(window.windowHandle(), QKeyEvent(QEvent.Type.KeyPress, key, modifiers))


def test_manga_window_title_can_be_selected_and_copied(qtbot) -> None:
    window, loader, _controller = open_window(
        qtbot, make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"))
    )
    for chapter in ("c1", "c2"):
        for url in pages_of(chapter):
            loader.deliver(url, make_image(800, 1200))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    title = window.title_label
    clipboard = QApplication.clipboard()
    clipboard.setText("")

    # 真实路径:在标题上按下、拖到末尾、松开
    start = QPoint(1, max(1, title.height() // 2))
    end = QPoint(max(1, title.width() - 1), start.y())
    QTest.mousePress(title, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(title, end)
    QTest.mouseRelease(title, Qt.MouseButton.LeftButton, pos=end)
    assert title.selectedText() == "测试漫画"

    _press_key(window, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert clipboard.text() == "测试漫画"  # 离屏平台的剪贴板在进程内,不碰用户真实的剪贴板

    # 点过标题后焦点落在标题上:翻页与换章快捷键照常,没有被可选中的文字抢走
    assert title.hasFocus()
    _press_key(window, Qt.Key.Key_Right)
    assert (window.current_index, window._page_index) == (0, 1)
    _press_key(window, Qt.Key.Key_PageDown)
    assert (window.current_index, window._page_index) == (1, 0)
    _press_key(window, Qt.Key.Key_PageUp)
    assert (window.current_index, window._page_index) == (0, 0)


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
    # 源站没给简介:正文收起,但「作品详情」标题行常驻(收藏图标挂在它后面)
    assert window.synopsis_panel.isVisible()
    assert window.synopsis_view.isHidden()


def _open_window_with_favorites(qtbot, favorite_ids: set[str]):
    """接上收藏逻辑的阅读窗口:宿主按会话里的作品 id 判定/切换收藏,并记下每次切换拿到的会话。"""
    toggled: list[PlayerSession] = []

    def toggle(session: PlayerSession) -> None:
        toggled.append(session)
        favorite_ids.symmetric_difference_update({session.vod.vod_id})

    window = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE),
        None,
        page_loader=FakePageLoader(),
        favorite_is_active=lambda session: session.vod.vod_id in favorite_ids,
        favorite_toggle=toggle,
    )
    qtbot.addWidget(window)
    window.show()
    return window, toggled


def test_manga_window_renders_favorite_icon_after_details_heading(qtbot) -> None:
    favorite_ids = {"m1"}
    window, toggled = _open_window_with_favorites(qtbot, favorite_ids)
    # 这部作品源站什么详情都没给:标题行与收藏图标照常显示
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))

    window.open_session(session)

    heading_index = window.synopsis_heading_row.indexOf(window.synopsis_heading)
    assert heading_index >= 0
    assert window.synopsis_heading_row.indexOf(window.favorite_button) == heading_index + 1
    assert not window.favorite_button.isHidden()
    assert window.synopsis_panel.isVisible()
    assert window.synopsis_view.isHidden()
    assert "border: none" in window.favorite_button.styleSheet()
    assert window.favorite_button.property("favorite_active") is True
    assert window.favorite_button.toolTip() == "取消收藏"
    assert window.favorite_button.property("icon_name") == "favorite-filled.svg"
    # 与底栏按钮一致不抢键盘焦点:空格恒为翻页
    assert window.favorite_button.focusPolicy() == Qt.FocusPolicy.NoFocus

    window.favorite_button.click()

    assert toggled == [session]
    assert window.favorite_button.property("favorite_active") is False
    assert window.favorite_button.toolTip() == "加入收藏"
    assert window.favorite_button.property("icon_name") == "favorite.svg"

    window.favorite_button.click()
    assert toggled == [session, session]
    assert window.favorite_button.property("favorite_active") is True


def test_manga_window_favorite_icon_waits_for_details_and_follows_host_state(qtbot) -> None:
    favorite_ids: set[str] = set()
    window, toggled = _open_window_with_favorites(qtbot, favorite_ids)
    placeholder = PlayerSession(
        vod=VodItem(vod_id="m1", vod_name="测试漫画", vod_tag="manga"),
        playlist=[],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        is_placeholder=True,
    )

    # 详情加载途中(占位会话):标题行与收藏图标都不出现,点了也不算
    window.open_session(placeholder)
    assert window.synopsis_panel.isHidden()
    assert window.favorite_button.isHidden()
    window.favorite_button.click()
    assert toggled == []

    session = make_session(resolved=("c1",))
    window.open_session(session)
    assert window.favorite_button.property("favorite_active") is False

    # 图标状态以宿主为准:宿主那边换了状态(如在主窗口取消收藏),回到阅读窗口就重新读
    window.favorite_button.click()
    assert window.favorite_button.property("favorite_active") is True
    window.hide()
    favorite_ids.clear()
    window.show()
    assert window.favorite_button.property("favorite_active") is False
    assert window.favorite_button.property("icon_name") == "favorite.svg"


def test_manga_window_hides_favorite_icon_without_a_favorite_host(qtbot) -> None:
    # 没接收藏逻辑(宿主没给回调):不留一个点了没反应的按钮;标题行照常
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))

    assert window.synopsis_panel.isVisible()
    assert window.favorite_button.isHidden()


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
    assert window.chapter_progress_label.text() == "章节进度  1 / 3 · 33%"
    assert window.chapter_progress_bar.value() == 33

    window._turn_page(1)
    assert controller.reports == [("m1", 0, 0, 2)]  # 翻页先防抖
    qtbot.waitUntil(lambda: len(controller.reports) == 2, timeout=2000)
    assert controller.reports[-1] == ("m1", 0, 1, 2)

    window._turn_chapter(1)
    assert controller.reports[-1] == ("m1", 1, 0, 2)  # 换章立即落盘
    assert window.chapter_progress_label.text() == "章节进度  2 / 3 · 67%"
    assert window.chapter_progress_bar.value() == 67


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


def test_chapter_tooltips_keep_full_titles_when_reading_status_changes(qtbot) -> None:
    title = "第2话 " + "穿过山谷的列车" * 12
    session = make_session(
        chapters=(("c1", "第1话"), ("c2", title)), resolved=("c1", "c2")
    )
    window, _, _ = open_window(qtbot, session)
    item = window.chapter_list.item(1)
    assert item.toolTip() == title
    assert item.data(Qt.ItemDataRole.AccessibleDescriptionRole) == ""

    window.next_chapter_button.click()
    assert item.toolTip() == f"{title}\n当前阅读章节"
    assert item.data(Qt.ItemDataRole.AccessibleDescriptionRole) == "当前阅读章节"
    assert title in window.title_bar().title_label.toolTip()


def test_manga_window_chapter_list_opens_the_highlighted_chapter_with_enter(qtbot) -> None:
    gated = GatedPlaybackLoader()
    window, _loader, _controller = open_window(qtbot, make_session(playback_loader=gated))
    gated.gate("c1").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    chapter_list = window.chapter_list
    chapter_list.setFocus()

    QTest.keyClick(chapter_list, Qt.Key.Key_Down)  # 方向键只移动列表高亮,不加载

    assert chapter_list.currentRow() == 1
    assert window.current_index == 0
    assert chapter_list.item(0).font().bold()
    assert not chapter_list.item(0).icon().isNull()
    assert chapter_list.item(1).icon().isNull()

    QTest.keyClick(chapter_list, Qt.Key.Key_Return)  # 回车打开高亮的章

    assert window.current_index == 1
    assert not chapter_list.item(0).font().bold()
    assert chapter_list.item(0).icon().isNull()
    assert not chapter_list.item(1).icon().isNull()
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    assert chapter_list.currentRow() == 1


def test_manga_window_locates_reading_chapter_without_reloading_or_turning_pages(qtbot) -> None:
    chapters = tuple((f"c{i}", f"第{i}话") for i in range(1, 101))
    session = make_session(chapters=chapters, resolved=("c51", "c52"), start_index=50, start_position=1)
    window, loader, controller = open_window(qtbot, session)
    chapter_list = window.chapter_list
    reading = chapter_list.item(50)
    assert reading.text() == "第51话"
    assert not reading.icon().isNull()
    chapter_list.setCurrentRow(0)
    chapter_list.scrollToTop()
    assert not chapter_list.viewport().rect().intersects(chapter_list.visualItemRect(reading))
    requests = loader.requests.copy()
    reports = controller.reports.copy()

    QTest.mouseClick(window.locate_chapter_button, Qt.MouseButton.LeftButton)

    assert chapter_list.currentRow() == 50
    assert chapter_list.viewport().rect().intersects(chapter_list.visualItemRect(reading))
    assert (window.current_index, window._page_index) == (50, 1)
    assert loader.requests == requests
    assert controller.reports == reports


def test_manga_window_double_clicking_a_chapter_requests_it_once(qtbot) -> None:
    gated = GatedPlaybackLoader()
    window, _loader, _controller = open_window(qtbot, make_session(playback_loader=gated))
    gated.gate("c1").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    item = window.chapter_list.item(1)

    # 双击 = 单击 + activated:解析还没回来时连着来两次,不能变成两次源站请求
    window.chapter_list.itemClicked.emit(item)
    window.chapter_list.itemActivated.emit(item)

    assert window.current_index == 1
    qtbot.waitUntil(lambda: gated.calls.count("c2") >= 1, timeout=3000)
    assert gated.calls.count("c2") == 1
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)


def test_manga_window_retries_failed_page_on_tap(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, loader, _controller = open_window(qtbot, session)
    first = pages_of("c1")[0]

    loader.deliver(first, None)
    assert "自动重试" in status_text(window)
    QTest.mouseClick(window.page_view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert loader.requests.count(first) == 2
    loader.deliver(first, make_image(40, 60))
    assert window.page_view._image is not None


def test_manga_window_tap_retries_a_failed_chapter_load(qtbot) -> None:
    release = threading.Event()
    calls: list[str] = []

    def flaky_loader(session_or_item, item=None) -> None:
        target = item if item is not None else session_or_item
        calls.append(target.vod_id)
        if len(calls) == 1:
            raise ValueError("上游 404")
        assert release.wait(timeout=5), "retry was never released"
        target.manga_pages = pages_of(target.vod_id)

    window, _loader, _controller = open_window(qtbot, make_session(playback_loader=flaky_loader))
    qtbot.waitUntil(lambda: "章节加载失败" in status_text(window), timeout=3000)
    assert "点击重试" in status_text(window)

    QTest.mouseClick(window.page_view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))

    qtbot.waitUntil(lambda: len(calls) == 2, timeout=3000)  # 点一下就重新加载这一章
    assert status_text(window) == "正在加载章节…"
    QTest.mouseClick(window.page_view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    qtbot.wait(100)
    assert len(calls) == 2  # 加载中再点不会重复请求
    release.set()
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    assert window.page_label.text() == "1 / 2"


def test_continuous_tap_retry_reloads_a_failed_page_below_the_viewport_top(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    view = window.continuous_view
    first, second, third = pages_of("c1", 3)
    qtbot.waitUntil(lambda: set(pages_of("c1", 3)) <= set(loader.requests), timeout=3000)
    # 矮页:第 2 张的上沿露在视口底部,与第 1 张同屏;它加载失败时"当前页"仍是第 1 张
    loader.deliver(first, make_image(400, 300))
    loader.deliver(second, None)
    loader.deliver(third, make_image(400, 300))
    qtbot.waitUntil(lambda: view._notice.isHidden() is False, timeout=3000)
    assert (view.current_page, view._notice.text()) == (0, "图片加载失败,点击重试")
    top = view._scroll.verticalScrollBar().value()

    QTest.mouseClick(view._viewport, Qt.MouseButton.LeftButton, pos=QPoint(30, 30))

    assert loader.requests.count(second) == 2  # 重新排队的是失败的那张,不只是"当前页"
    assert loader.prefetch_requests.count(second) == 1  # 这一次是前台请求
    assert view._scroll.verticalScrollBar().value() == top  # 重试不挪动阅读位置
    loader.deliver(second, make_image(400, 300))
    qtbot.waitUntil(lambda: view._notice.isHidden(), timeout=3000)
    assert 1 in view._tiled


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
    assert "自动重试" in status_text(window)
    assert window.page_view._image is not None
    loader.deliver(second, make_image(50, 70))
    assert window.page_view._image.size().width() == 50


def test_manga_window_retries_current_page_twice_then_keeps_manual_retry(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(manga_window_module, "_PAGE_RETRY_DELAYS_MS", (20, 20))
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    first, second, _third = pages_of("c1", 3)
    loader.deliver(first, make_image(40, 60))
    window._turn_page(1)

    loader.deliver(second, None)
    qtbot.waitUntil(lambda: loader.requests.count(second) == 2, timeout=1000)
    loader.deliver(second, None)
    qtbot.waitUntil(lambda: loader.requests.count(second) == 3, timeout=1000)
    loader.deliver(second, None)

    qtbot.waitUntil(lambda: status_text(window) == "图片加载失败,点击重试", timeout=1000)
    qtbot.wait(80)
    assert loader.requests.count(second) == 3

    window._retry_current_page()
    assert loader.requests.count(second) == 4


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
    window._jump_page(-1)  # 往回翻(方向键):接在上一页末尾,继续往上滚正好连着刚才读到的地方
    assert window.page_view._image is loader.images[second]
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and scrollbar.value() == scrollbar.maximum(), timeout=3000)

    window._jump_page(-1)
    window._jump_page(1)  # 往前翻仍从页首开始
    assert window.page_view._image is loader.images[second]
    qtbot.waitUntil(lambda: scrollbar.value() == 0, timeout=3000)


def test_manga_window_space_scrolls_a_long_page_by_screen_while_arrow_keys_jump_it(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    first, second, _third = pages_of("c1", 3)
    for url in pages_of("c1", 3):
        loader.deliver(url, make_image(400, 4000))  # 条漫:一页有好几屏
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    scrollbar = window.page_view._scroll.verticalScrollBar()
    # 等首帧布局稳定(底栏占到位)再量视口高度:之前量到的偏大
    qtbot.waitUntil(lambda: window.bottom_bar.height() > 0 and scrollbar.maximum() > 0, timeout=3000)
    step = round(window.page_view._viewport.height() * manga_window_module._SCREEN_SCROLL_RATIO)
    qtbot.waitUntil(lambda: scrollbar.maximum() > step * 4, timeout=3000)

    QTest.keyClick(window, Qt.Key.Key_Space)  # 阅读流按键:翻一屏,不跳过这一页剩下的内容
    assert (window._page_index, scrollbar.value()) == (0, step)
    assert window.page_label.text() == "1 / 3"
    QTest.keyClick(window, Qt.Key.Key_Space)
    assert scrollbar.value() == step * 2
    QTest.keyClick(window, Qt.Key.Key_Backspace)  # 往回翻一屏
    assert scrollbar.value() == step

    QTest.keyClick(window, Qt.Key.Key_Right)  # 方向键:直接跳到下一张的页首
    assert (window._page_index, window.page_view._image) == (1, loader.images[second])
    qtbot.waitUntil(lambda: scrollbar.value() == 0, timeout=3000)
    QTest.keyClick(window, Qt.Key.Key_Space)
    assert scrollbar.value() == step
    QTest.keyClick(window, Qt.Key.Key_Backspace)
    assert scrollbar.value() == 0
    QTest.keyClick(window, Qt.Key.Key_Backspace)  # 已在第 2 张页首:再往前才是上一张的末尾
    assert (window._page_index, window.page_view._image) == (0, loader.images[first])
    qtbot.waitUntil(lambda: scrollbar.value() == scrollbar.maximum(), timeout=3000)

    QTest.keyClick(window, Qt.Key.Key_Space)  # 已经在页底:这才翻到下一张的页首
    assert (window._page_index, window.page_view._image) == (1, loader.images[second])
    qtbot.waitUntil(lambda: scrollbar.value() == 0, timeout=3000)


def test_manga_window_page_up_and_page_down_switch_chapters(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1", "c2", "c3")))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)

    QTest.keyClick(window, Qt.Key.Key_PageDown)
    assert (window.current_index, window.page_label.text()) == (1, "1 / 2")  # 换章从章首开始
    QTest.keyClick(window, Qt.Key.Key_PageDown)
    assert window.current_index == 2
    QTest.keyClick(window, Qt.Key.Key_PageDown)
    assert (window.current_index, window.position_toast.text()) == (2, "已经是最后一章")

    QTest.keyClick(window, Qt.Key.Key_PageUp)
    assert (window.current_index, window.chapter_list.currentRow()) == (1, 1)
    QTest.keyClick(window, Qt.Key.Key_PageUp)
    assert window.current_index == 0
    QTest.keyClick(window, Qt.Key.Key_PageUp)
    assert (window.current_index, window.position_toast.text()) == (0, "已经是第一章")


def test_manga_window_page_slider_applies_only_the_landing_page(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=40)
    window, loader, _controller = open_window(qtbot, session)
    pages = pages_of("c1", 40)
    assert loader.requests == pages[:13]  # 当前页前台请求,之后 12 张作为预取
    slider = window.page_slider

    slider.setSliderDown(True)  # 按住拖动:一路经过第 6、13、21、29 张
    for value in (5, 12, 20, 28, 35):
        slider.setValue(value)

    assert loader.requests == pages[:13]  # 经过的页一张都不请求
    assert window.page_label.text() == "36 / 40"  # 只预览落点的页码
    window._update_controls()  # 拖动中别的东西触发刷新,也不能把把手拉回去
    assert (slider.value(), window.page_label.text()) == (35, "36 / 40")

    slider.setSliderDown(False)
    slider.sliderReleased.emit()  # 松手立即生效

    assert window._page_index == 35
    assert loader.requests[13:] == [pages[35], pages[36], pages[34], pages[37], pages[38], pages[39]]

    slider.setValue(10)  # 不是拖动(比如滚轮落在滑块上):短暂停顿后生效
    qtbot.waitUntil(lambda: window._page_index == 10, timeout=2000)
    assert window.page_label.text() == "11 / 40"


# ── 向前预取 12 张(本章不够从下一章补齐) ──────────────────────────────────


def test_manga_window_prefetches_the_configured_fixed_count(qtbot) -> None:
    # 高级设置勾了「关闭自适应、固定预取张数」:窗口按配置的张数开预取窗口,不再用 12。
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1",), pages=20)
    controller = RecordingController()
    loader = FakePageLoader()
    loader.lookahead_count = 5  # 真实加载器收到固定张数后报出来的窗口
    window = MangaWindow(
        controller,
        AppConfig(
            manga_reading_layout=manga_window_module._LAYOUT_SINGLE,
            manga_prefetch_fixed=True,
            manga_prefetch_count=5,
        ),
        None,
        page_loader=loader,
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(session)

    assert loader.requests == pages_of("c1", 6)  # 当前页前台请求,之后 5 张作为预取
    assert loader.prefetch_requests == pages_of("c1", 6)[1:]

    window._turn_page_to(7)  # 跳着翻:窗口滑到 7 之后的 5 张,跳过的页不补,翻到的当前页走前台
    assert set(loader.requests) == set(pages_of("c1", 13))
    assert pages_of("c1", 20)[7] not in loader.prefetch_requests  # 当前页是前台请求
    assert pages_of("c1", 20)[12] in loader.prefetch_requests  # 窗口后沿(第 13 页)仍是预取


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
    assert window.locate_chapter_button.isHidden()
    assert loader.requests == []
    assert controller.reports == []

    # 真实会话到达后原地接管
    window.open_session(make_session(resolved=("c1",)))
    assert window.page_label.text() == "1 / 2"
    assert not window.locate_chapter_button.isHidden()
    assert not window.chapter_list.item(0).icon().isNull()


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
    assert not window.chapter_list.item(0).icon().isNull()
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
    window._jump_page(1)  # 默认连读布局里,_turn_page 是"翻一屏";这里要的是换一页,好验证进度落盘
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
    window._jump_page(1)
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
    # 键名写错时 QKeySequence 会静默变成"未知键",快捷键永远不触发("PageUp"/"PageDown" 曾因此失效)
    assert all(shortcut.key()[0].key() != Qt.Key.Key_unknown for shortcut in window.findChildren(QShortcut))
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

    QTest.keyClick(window, Qt.Key.Key_H)  # 隐藏界面不必点到中间分区
    assert (window.sidebar.isHidden(), window.bottom_bar.isHidden()) == (True, True)
    QTest.keyClick(window, Qt.Key.Key_H)
    assert window.sidebar.isHidden() is False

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


def test_manga_window_f1_opens_this_windows_shortcut_help(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)

    QTest.keyClick(window, Qt.Key.Key_F1)

    dialog = window.help_dialog
    assert dialog is not None and dialog.isVisible()
    table = dialog.shortcuts_table
    rows = {
        (table.item(row, 0).text(), table.item(row, 1).text())
        for row in range(table.rowCount())
    }
    # 是漫画阅读窗口自己的按键表,不是播放窗口的那张
    assert ("PgUp", "上一章") in rows
    assert ("H", "隐藏或显示界面") in rows
    assert ("Space", "播放/暂停") not in rows
    assert any(description == "退出应用" for _key, description in rows)

    # 再按一次(或直接再触发)只激活已有的对话框,不会叠出第二个
    window._show_shortcut_help()
    assert window.help_dialog is dialog


def test_manga_window_help_dialog_closes_with_the_reading_window(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    window._show_shortcut_help()
    dialog = window.help_dialog
    assert dialog is not None and dialog.isVisible()

    window._return_to_main()  # 回主窗口:帮助对话框不能独自留在屏幕上

    assert window.help_dialog is None
    assert dialog.isVisible() is False


def test_manga_window_ctrl_q_quits_application(qtbot, monkeypatch) -> None:
    quit_calls = {"count": 0}
    config = AppConfig(last_active_window="main")
    window = MangaWindow(
        RecordingController(), config, lambda: None, page_loader=FakePageLoader()
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(make_session(resolved=("c1",)))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)

    def record_quit(*_args, **_kwargs) -> None:
        quit_calls["count"] += 1

    monkeypatch.setattr(QApplication, "quit", record_quit)

    # 退出键是平台标准键(与主窗口、播放窗口同一个绑定):桌面主题下是 Ctrl+Q,离屏平台会解析成 Exit,
    # 所以按快捷键对象实际绑定的键来发。
    assert window.quit_shortcut.key() == QKeySequence(QKeySequence.StandardKey.Quit)
    bound = window.quit_shortcut.key()[0]
    QTest.keyClick(window, bound.key(), bound.keyboardModifiers())

    # 与标题栏关闭按钮同义:退出应用,并记住停在阅读窗口
    assert quit_calls["count"] == 1
    assert config.last_active_window == "manga"
    assert window.isHidden() is False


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


def _find_action(menu: QMenu, text: str):
    for action in menu.actions():
        if action.text() == text:
            return action
        if action.menu() is not None:
            found = _find_action(action.menu(), text)
            if found is not None:
                return found
    return None


def test_manga_window_context_menu_mirrors_the_controls_and_toggles_chrome(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    returned: list[int] = []
    window.closed_to_main.connect(lambda: returned.append(1))
    menu = window._build_context_menu()
    qtbot.addWidget(menu)

    # 布局与缩放镜像到下拉框:选中走下拉框自己的信号,切换与持久化不另写一套
    assert [action.text() for action in menu.actions() if action.menu() is not None] == [
        "阅读布局",
        "图片缩放",
        "最大阅读宽度",
        "阅读背景",
        "亮度",
        "自动阅读方式",
        "自动阅读速度",
    ]
    _find_action(menu, "连读").trigger()
    assert (window.layout_combo.currentData(), window.view_stack.currentWidget()) == (
        manga_window_module._MODE_CONTINUOUS,
        window.continuous_view,
    )
    _find_action(menu, "适应宽度").trigger()
    assert window.scale_combo.currentData() == manga_window_module._MODE_FIT_WIDTH
    zoom = window.page_view.zoom
    _find_action(menu, "放大 (+)").trigger()
    assert window.page_view.zoom > zoom
    _find_action(menu, "恢复缩放 (0)").trigger()
    assert window.page_view.zoom == zoom

    hide_action = _find_action(menu, "隐藏界面 (H)")
    assert (hide_action.isCheckable(), hide_action.isChecked()) == (True, False)
    hide_action.trigger()
    assert (window.sidebar.isHidden(), window.bottom_bar.isHidden()) == (True, True)
    menu.deleteLater()

    menu = window._build_context_menu()  # 界面隐藏后:菜单仍可用,勾选状态跟着变
    qtbot.addWidget(menu)
    assert _find_action(menu, "隐藏界面 (H)").isChecked() is True
    _find_action(menu, "隐藏界面 (H)").trigger()
    assert window.sidebar.isHidden() is False
    fullscreen_action = _find_action(menu, "全屏 (F11)")
    assert (fullscreen_action.isCheckable(), fullscreen_action.isChecked()) == (True, False)
    fullscreen_action.trigger()
    assert window.isFullScreen() is True
    menu.deleteLater()

    menu = window._build_context_menu()
    qtbot.addWidget(menu)
    assert _find_action(menu, "全屏 (F11)").isChecked() is True
    _find_action(menu, "返回主窗口 (Esc)").trigger()
    assert (window.isHidden(), returned) == (True, [1])


def test_manga_window_escape_leaves_an_open_context_menu_to_the_menu_itself(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    returned: list[int] = []
    window.closed_to_main.connect(lambda: returned.append(1))
    menu = QMenu(window)
    qtbot.addWidget(menu)
    window._context_menu = menu

    window._handle_escape()

    assert (window.isHidden(), returned) == (False, [])  # 菜单开着时 Esc 只关菜单,不退到主窗口
    window._context_menu = None
    window._handle_escape()
    assert returned == [1]


def test_manga_window_position_toast_appears_only_while_chrome_is_hidden(qtbot) -> None:
    window, loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(40, 60))

    window._turn_page(1)
    assert window.position_toast.isHidden()  # 界面可见时标题栏和底栏本来就有页码

    window.toggle_chrome()
    assert window.position_toast.text() == "已隐藏界面:右键或按 H 恢复"
    window._turn_page(-1)
    assert window.position_toast.text() == "第 1 / 3 章 · 第1话 · 1 / 2"
    # 顶部居中;对鼠标透明,不挡下面的点击分区
    assert window.position_toast.y() < window.view_stack.height() // 2
    assert abs(window.position_toast.x() - (window.view_stack.width() - window.position_toast.width()) // 2) <= 1
    assert window.position_toast.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert window.position_toast.isHidden() is False
    qtbot.waitUntil(lambda: window.position_toast.isHidden(), timeout=3000)  # 短暂停留后自动消失
    assert window.page_label.text() == "1 / 2"

    window.toggle_chrome()
    assert window.position_toast.isHidden()
    window._turn_page(1)
    assert (window.position_toast.isHidden(), window.position_toast.text()) == (
        True,
        "第 1 / 3 章 · 第1话 · 1 / 2",
    )  # 没再改文字


def test_manga_window_announces_the_ends_of_the_book(qtbot) -> None:
    window, loader, _controller = open_window(
        qtbot, make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    )
    for url in pages_of("c1"):
        loader.deliver(url, make_image(40, 60))
    assert window.position_toast.isHidden()

    window._jump_page(-1)
    assert (window.position_toast.text(), window._page_index) == ("已经是第一页", 0)
    window._turn_page_to(1)
    window._turn_page(1)
    assert (window.position_toast.text(), window._page_index) == ("已经是最后一页", 1)
    window._step_chapter(1)
    assert window.position_toast.text() == "已经是最后一章"
    window._step_chapter(-1)
    assert window.position_toast.text() == "已经是第一章"


def test_manga_window_position_toast_lets_the_page_show_through(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=2)
    window, loader, _controller = open_window(qtbot, session)
    for url in pages_of("c1"):
        loader.images[url] = make_image(400, 600)  # 纯白页:浮层底下透出什么一目了然
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    view = window.continuous_view
    qtbot.waitUntil(lambda: view._width > 0 and bool(view._tiled), timeout=3000)
    window.toggle_chrome()  # 隐藏界面,顺带弹出浮层
    # 等隐藏界面后的重排(80ms 防抖)和窗口几何落定再取样:早了那块还没画出页面
    qtbot.wait(300)
    assert window.position_toast.isHidden() is False

    toast = window.position_toast
    background = QColor(re.search(r"background-color: (#[0-9A-Fa-f]{8})", toast.styleSheet()).group(1))
    assert background.alpha() == round(manga_window_module._TOAST_BACKGROUND_OPACITY * 255)

    # 浮层压在纯白的第 1 张上:取左侧留白处的一个像素,应是"底色 × 不透明度 + 白 × 剩余",而不是纯底色
    top_left = toast.mapTo(window, QPoint(0, 0))
    pixel = window.grab().toImage().pixelColor(top_left.x() + 7, top_left.y() + toast.height() // 2)
    for channel in ("red", "green", "blue"):
        blended = getattr(background, channel)() * background.alphaF() + 255 * (1 - background.alphaF())
        assert abs(getattr(pixel, channel)() - blended) <= 3
    assert pixel.lightness() > background.lightness() + 40  # 白底确实透出来了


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

    assert [window.layout_combo.itemText(i) for i in range(window.layout_combo.count())] == ["单页", "连读", "跨章连读"]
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


def test_continuous_reading_flow_scrolls_by_screen_and_arrow_keys_jump_whole_pages(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"), pages=3)
    window, loader, _controller = open_window(qtbot, session)
    for url in pages_of("c1", 3) + pages_of("c2", 3):
        loader.images[url] = make_image(400, 2400)  # 每张都比视口高
    window.layout_combo.setCurrentIndex(window.layout_combo.findData(manga_window_module._MODE_CONTINUOUS))
    view = window.continuous_view
    scrollbar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: view._width > 0 and scrollbar.maximum() > 0, timeout=3000)
    qtbot.waitUntil(lambda: window.bottom_bar.height() > 0, timeout=3000)  # 首帧布局稳定后再量视口
    step = round(view._viewport.height() * manga_window_module._SCREEN_SCROLL_RATIO)

    window._turn_page(1)  # 空格 / 点击分区 / 翻页按钮:整列里翻一屏
    assert (window._page_index, scrollbar.value()) == (0, step)
    window._jump_page(1)  # 方向键:下一张的开头
    assert (window._page_index, scrollbar.value()) == (1, view._top(1))
    window._turn_page(-1)
    assert scrollbar.value() == view._top(1) - step

    scrollbar.setValue(scrollbar.maximum())  # 滚到章底
    qtbot.waitUntil(lambda: window._page_index == 2, timeout=3000)
    window._turn_page(1)  # 章底再往后:下一章
    assert (window.current_index, window._page_index) == (1, 0)
    assert window.page_label.text() == "1 / 3"
    window._turn_page(-1)  # 下一章的章首再往前:接回上一章的末尾
    assert (window.current_index, window._page_index) == (0, 2)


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

    qtbot.waitUntil(lambda: chrome == [1])
    assert turns == [1, -1]


def _mouse_event(view: MangaPageView | MangaContinuousView, kind: QEvent.Type, pos: QPoint) -> None:
    """直接给视口投递鼠标事件(与 _wheel 同一做法),位置相对视口。按住的始终是左键。"""
    moved = kind == QEvent.Type.MouseMove
    released = kind == QEvent.Type.MouseButtonRelease
    event = QMouseEvent(
        kind,
        QPointF(pos),
        view._viewport.mapToGlobal(pos),
        Qt.MouseButton.NoButton if moved else Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton if released else Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view._viewport, event)


def test_page_view_drag_scrolls_the_page_and_is_not_a_tap(qtbot) -> None:
    view = show_page_view(qtbot, make_image(400, 4000))
    turns: list[int] = []
    chrome: list[int] = []
    view.page_turn_requested.connect(turns.append)
    view.chrome_toggle_requested.connect(lambda: chrome.append(1))
    viewport = view._viewport
    scrollbar = view._scroll.verticalScrollBar()
    scrollbar.setValue(2000)
    start = QPoint(500, 400)

    _mouse_event(view, QEvent.Type.MouseButtonPress, start)
    _mouse_event(view, QEvent.Type.MouseMove, start + QPoint(2, -3))  # 容差以内:还没开始拖
    assert viewport.testAttribute(Qt.WidgetAttribute.WA_SetCursor) is False
    for offset in (10, 30, 60, 100):
        _mouse_event(view, QEvent.Type.MouseMove, start + QPoint(0, offset))
    assert viewport.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    _mouse_event(view, QEvent.Type.MouseButtonRelease, start + QPoint(0, 100))

    assert scrollbar.value() == 1900  # 画面跟着鼠标往下走了 100px
    assert viewport.testAttribute(Qt.WidgetAttribute.WA_SetCursor) is False
    assert (turns, chrome) == ([], [])


def _window_mouse_event(view: MangaPageView | MangaWindow, kind: QEvent.Type, pos: QPoint) -> None:
    """从窗口层投递鼠标事件,走真实的命中测试:事件先落在该坐标处的子控件上,再冒泡到视口。

    这个版本的 QTest.mousePress(widget) 把事件直接投给目标控件本身、不做命中测试,模拟不了这条路径。
    ``pos`` 相对 view。
    """
    moved = kind == QEvent.Type.MouseMove
    released = kind == QEvent.Type.MouseButtonRelease
    event = QMouseEvent(
        kind,
        QPointF(pos),
        QPointF(view.mapToGlobal(pos)),
        Qt.MouseButton.NoButton if moved else Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton if released else Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view.windowHandle(), event)


def test_page_view_drag_and_tap_reach_the_viewport_through_hit_testing(qtbot) -> None:
    view = show_page_view(qtbot, make_image(400, 4000))
    turns: list[int] = []
    view.page_turn_requested.connect(turns.append)
    scrollbar = view._scroll.verticalScrollBar()
    start = view._scroll.viewport().mapTo(view, QPoint(500, 400))
    # 刚排好的分块要等布局激活后才各就各位
    qtbot.waitUntil(lambda: isinstance(view.childAt(start), QLabel), timeout=3000)
    scrollbar.setValue(2000)  # 仍在第 1 块内:按下落在图片上,而不是视口本身

    for kind, pos in (
        (QEvent.Type.MouseButtonPress, start),
        (QEvent.Type.MouseMove, start + QPoint(0, 10)),
        (QEvent.Type.MouseMove, start + QPoint(0, 60)),
        (QEvent.Type.MouseMove, start + QPoint(0, 120)),
        (QEvent.Type.MouseButtonRelease, start + QPoint(0, 120)),
    ):
        _window_mouse_event(view, kind, pos)

    assert (scrollbar.value(), turns) == (1880, [])
    tap = view._scroll.viewport().mapTo(view, QPoint(950, 400))
    for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
        _window_mouse_event(view, kind, tap)
    qtbot.waitUntil(lambda: turns == [1])


def test_page_view_drag_pans_horizontally_when_zoomed_in(qtbot) -> None:
    view = show_page_view(qtbot, make_image(800, 800))
    view.set_zoom(2.0)
    horizontal = view._scroll.horizontalScrollBar()
    qtbot.waitUntil(lambda: horizontal.maximum() > 0, timeout=3000)
    start = QPoint(500, 400)

    _mouse_event(view, QEvent.Type.MouseButtonPress, start)
    _mouse_event(view, QEvent.Type.MouseMove, start + QPoint(-40, 0))
    _mouse_event(view, QEvent.Type.MouseMove, start + QPoint(-80, 0))
    _mouse_event(view, QEvent.Type.MouseButtonRelease, start + QPoint(-80, 0))

    assert horizontal.value() == 80


def test_page_view_tap_survives_small_jitter_and_a_drag_on_a_static_page_does_nothing(qtbot) -> None:
    view = show_page_view(qtbot, make_image(100, 100))  # 整页可见,拖不动
    turns: list[int] = []
    chrome: list[int] = []
    view.page_turn_requested.connect(turns.append)
    view.chrome_toggle_requested.connect(lambda: chrome.append(1))
    start = QPoint(950, 400)

    _mouse_event(view, QEvent.Type.MouseButtonPress, start)
    _mouse_event(view, QEvent.Type.MouseMove, start + QPoint(2, -3))  # 手抖 5px:仍是点击
    _mouse_event(view, QEvent.Type.MouseButtonRelease, start + QPoint(2, -3))
    qtbot.waitUntil(lambda: (turns, chrome) == ([1], []))

    _mouse_event(view, QEvent.Type.MouseButtonPress, QPoint(500, 400))
    _mouse_event(view, QEvent.Type.MouseMove, QPoint(300, 200))  # 在中间分区里拖动:不算点击
    _mouse_event(view, QEvent.Type.MouseButtonRelease, QPoint(300, 200))
    assert (turns, chrome) == ([1], [])


def test_continuous_view_drag_scrolls_the_column(qtbot) -> None:
    loader = FakePageLoader()
    urls = pages_of("c1", 5)
    loader.images.update({url: make_image(400, 600) for url in urls})
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    view.set_pages(urls)
    qtbot.waitUntil(lambda: view._width > 0, timeout=3000)
    scrollbar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 500, timeout=3000)

    _mouse_event(view, QEvent.Type.MouseButtonPress, QPoint(500, 600))
    for offset in (400, 800, 1200, 1600):
        _mouse_event(view, QEvent.Type.MouseMove, QPoint(500, 600 - offset))
    _mouse_event(view, QEvent.Type.MouseButtonRelease, QPoint(500, -1000))

    assert scrollbar.value() == 1600
    assert view.current_page == 1


def test_page_view_right_click_requests_a_context_menu_at_the_global_position(qtbot) -> None:
    view = show_page_view(qtbot, make_image(100, 100))
    positions: list[QPoint] = []
    view.context_menu_requested.connect(positions.append)
    local = QPoint(300, 200)

    QApplication.sendEvent(
        view._viewport,
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, view._viewport.mapToGlobal(local)),
    )

    assert positions == [view._viewport.mapToGlobal(local)]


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
    qtbot.waitUntil(lambda: turns == [1])  # 恢复正常后点击翻页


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


def test_cached_chapter_never_downloads_missing_or_corrupt_pages(qtbot, tmp_path) -> None:
    url = "https://img.example/1.jpg?token=expires"
    get = FakeGet({url: _png_bytes(40, 60)})
    loader = MangaPageLoader(cache_dir=tmp_path, get=get)
    key = page_loader_module.page_cache_key(url)
    assert not loader.has_cached_page(key)
    assert loader.load(key) is None
    loader._cache_path(url).write_bytes(b"broken")
    assert loader.load(key) is None
    assert get.calls == []
    assert loader.load(url).width() == 40
    assert len(get.calls) == 1
    assert loader.cached_image(key) is loader.cached_image(url)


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


# ── 连读:预取窗口装不进加载器内存 ──────────────────────────────────────────


class CountingPageLoader(MangaPageLoader):
    """真实加载器,只多记一笔一共解码了几次(每次请求对应一次,内存或磁盘命中也算)。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.loads = 0

    def load(self, image_url, headers=None):
        self.loads += 1
        return super().load(image_url, headers)


def open_continuous_window(qtbot, loader, session: PlayerSession):
    window = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._MODE_CONTINUOUS),
        None,
        page_loader=loader,
    )
    qtbot.addWidget(window)
    window.show()
    window.open_session(session)
    qtbot.waitUntil(lambda: window.continuous_view._width > 0, timeout=3000)
    return window, window.continuous_view


def test_page_loader_limits_prefetch_by_network_time_and_decoded_size(qtbot, tmp_path, monkeypatch) -> None:
    first, second = pages_of("c1")
    get = FakeGet({first: _png_bytes(40, 60), second: _png_bytes(400, 600)})
    loader = MangaPageLoader(cache_dir=tmp_path, get=get, memory_limit_bytes=8 * 1024 * 1024)
    times = iter([0, 1.5, 2, 3.5])
    monkeypatch.setattr(page_loader_module, "monotonic", lambda: next(times))

    assert loader.lookahead_count == 12
    loader.load(first)
    assert loader.lookahead_count == 6
    loader.load(second)
    assert loader.lookahead_count == 4
    loader.load(first)
    assert loader.lookahead_count == 4


def test_page_loader_fixed_lookahead_count_ignores_network_and_size(qtbot, tmp_path, monkeypatch) -> None:
    first, second = pages_of("c1")
    get = FakeGet({first: _png_bytes(40, 60), second: _png_bytes(400, 600)})
    loader = MangaPageLoader(
        cache_dir=tmp_path,
        get=get,
        memory_limit_bytes=8 * 1024 * 1024,
        fixed_lookahead_count=5,
    )
    times = iter([0, 1.5, 2, 3.5])
    monkeypatch.setattr(page_loader_module, "monotonic", lambda: next(times))

    assert loader.lookahead_count == 5
    loader.load(first)  # 同样的慢下载+大页:自适应模式下窗口会缩到 6/4
    assert loader.lookahead_count == 5
    loader.load(second)
    assert loader.lookahead_count == 5


def test_manga_window_passes_configured_fixed_prefetch_count_to_page_loader(qtbot, monkeypatch) -> None:
    created: list[int | None] = []

    class SpyLoader(FakePageLoader):
        def __init__(self, *, fixed_lookahead_count=None) -> None:
            super().__init__()
            created.append(fixed_lookahead_count)
            # 真实语义:固定模式报固定张数,自适应模式起步报 12。
            self.lookahead_count = fixed_lookahead_count if fixed_lookahead_count is not None else 12

    monkeypatch.setattr(manga_window_module, "MangaPageLoader", SpyLoader)
    fixed = MangaWindow(
        RecordingController(),
        AppConfig(
            manga_reading_layout=manga_window_module._LAYOUT_SINGLE,
            manga_prefetch_fixed=True,
            manga_prefetch_count=5,
        ),
        None,
    )
    qtbot.addWidget(fixed)
    adaptive = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE),
        None,
    )
    qtbot.addWidget(adaptive)

    assert created == [5, None]  # 勾了开关传固定张数;默认不传,加载器自适应


def test_single_page_reading_limits_next_chapter_lookahead_after_slow_download(qtbot) -> None:
    session = make_session(resolved=("c1", "c2"), pages=20)
    window, loader, _controller = open_window(qtbot, session)
    loader.lookahead_count = 3
    loader.deliver(pages_of("c1", 20)[0], make_image(40, 58))
    window._turn_page_to(18)
    next_chapter = pages_of("c2", 20)
    assert [url for url in loader.prefetch_requests if url in next_chapter] == next_chapter[:2]


def test_continuous_reading_reschedules_dropped_pages_when_scrolling(qtbot) -> None:
    class QueuedLoader(FakePageLoader):
        def discard_prefetches(self) -> list[str]:
            dropped = self.pending.intersection(self.prefetch_requests)
            self.pending.difference_update(dropped)
            return list(dropped)

    loader = QueuedLoader()
    urls = pages_of("c1", 20)
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=20)
    window, view = open_continuous_window(qtbot, loader, session)
    assert urls[10] in loader.pending
    loader.lookahead_count = 2
    loader.deliver(urls[0], make_image(40, 58))
    assert urls[10] not in loader.pending
    assert urls[1] in loader.pending

    window._turn_page_to(10)
    assert urls[10] in loader.pending
    loader.lookahead_count = 12
    loader.deliver(urls[10], make_image(40, 58))
    assert urls[19] in loader.pending
    assert 10 in view._tiled


def test_continuous_reading_does_not_request_a_page_again_while_its_result_awaits_delivery(qtbot) -> None:
    loader = FakePageLoader()
    pages = pages_of("c1", 8)
    _window, view = open_continuous_window(qtbot, loader, make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=8))

    loader.finish(pages[1], make_image(40, 58))  # 已解码离队,结果还没送达
    loader.deliver(pages[2], make_image(40, 58))  # 另一页先到:这一轮不能因为第 2 页"不在途"就再要一遍

    assert loader.requests == pages
    loader.deliver(pages[1], make_image(40, 58))
    assert view._states[1] == "ready"


class PageRelay(QObject):
    """与阅读窗口同口径的接线:3 个参数的 QObject 槽,工作线程发出的结果排队送到主线程。"""

    def __init__(self, view: MangaContinuousView) -> None:
        super().__init__()
        self._view = view

    def loaded(self, _token: int, url: str, image: QImage | None) -> None:
        self._view.page_loaded(url, image)


def show_continuous_view(qtbot, loader, urls: list[str]) -> MangaContinuousView:
    """单独的连读阅读区:视口宽度在排页之前就定下来,之后不再重排,解码次数才数得准。"""
    view = MangaContinuousView(page_loader=loader)
    qtbot.addWidget(view)
    view.resize(1000, 800)
    view.show()
    qtbot.waitUntil(lambda: view._scroll.viewport().width() > 0, timeout=3000)
    view.page_relay = PageRelay(view)
    loader.loaded.connect(view.page_relay.loaded)
    view.set_pages(urls)
    return view


def pump_until(done, *, timeout_ms: int = 5000) -> None:
    """一段一段地送主线程事件队列,直到 done() 为真。

    不用 qtbot.waitUntil:它靠 Qt 定时器判超时,而被测的缺陷恰恰是把事件队列刷爆、让定时器饿死,
    那样一旦回归,用例只会跟着挂死而不是失败。
    """
    deadline = monotonic() + timeout_ms / 1000
    while not done():
        QApplication.sendPostedEvents()  # 只送此刻已排队的,处理中新排进来的留到下一轮
        assert monotonic() < deadline, "页状态迟迟没有稳定下来"
        sleep(0.002)


def test_continuous_reading_settles_when_the_lookahead_outgrows_loader_memory(qtbot, tmp_path) -> None:
    """向前 12 页的预取窗口解码后超过加载器内存上限(原图 2000×2857 的页一章就这样):页会互相挤掉,
    不能因此无休止地重新解码——那会把阅读窗口卡死。"""
    pages = pages_of("c1", 20)
    get = FakeGet({url: _png_bytes(60, 87) for url in pages})  # 高宽比同未解码页的占位高度:页到了也不重排
    loader = CountingPageLoader(
        cache_dir=tmp_path / "manga",
        get=get,
        proxy_decider=None,
        max_workers=2,
        memory_limit_bytes=4 * make_image(60, 87).sizeInBytes(),  # 只留得下 4 页
    )
    view = show_continuous_view(qtbot, loader, pages)

    lookahead = pages[:13]  # 当前页之后 12 张

    def settled() -> bool:
        assert loader.loads <= len(lookahead), f"页在被反复重新解码:已 {loader.loads} 次"  # 原实现在这里失败
        return all(view._states[index] == "ready" for index in range(len(lookahead)))

    pump_until(settled)
    qtbot.wait(400)
    assert loader.loads == len(lookahead)  # 每页解码一次,然后安静下来
    assert sorted(url for url, _kwargs in get.calls) == sorted(lookahead)
    assert 0 in view._tiled and view._notice.isHidden()


def test_continuous_reading_shows_a_page_too_big_for_loader_memory_without_decoding_it_again(qtbot, tmp_path) -> None:
    """单页就超过加载器内存上限(超长条漫):加载器留不住它,但送到的这一次必须画出来,且不再重新解码。"""
    pages = pages_of("c1", 4)
    get = FakeGet({url: _png_bytes(60, 87) for url in pages})
    loader = CountingPageLoader(cache_dir=tmp_path / "manga", get=get, proxy_decider=None, max_workers=1, memory_limit_bytes=1024)
    view = show_continuous_view(qtbot, loader, pages)

    def settled() -> bool:
        assert loader.loads <= len(pages), f"页在被反复重新解码:已 {loader.loads} 次"  # 原实现在这里失败
        return all(state == "ready" for state in view._states)

    pump_until(settled)
    qtbot.wait(400)
    assert loader.loads == len(pages)
    assert 0 in view._tiled and view._notice.isHidden()
    assert loader.cached_image(pages[0]) is None  # 加载器确实没留下它


def test_continuous_reading_places_every_page_that_shares_an_image(qtbot) -> None:
    loader = FakePageLoader()
    first, _second, _third = pages_of("c1", 3)
    shared = "https://img.example/c1-shared.jpg"
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    session.playlist[0].manga_pages = [first, shared, shared]
    _window, view = open_continuous_window(qtbot, loader, session)

    loader.deliver(shared, make_image(40, 58))
    assert view._states[1:] == ["ready", "ready"]
    assert [view._sizes[index] for index in (1, 2)] == [(40, 58), (40, 58)]

    loader.deliver(first, make_image(40, 58))
    assert loader.requests.count(shared) == 1  # 第 3 页不因为"没等到自己的结果"再要一遍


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


# ── 阅读体验优化:↑/↓ 翻一屏、指针自动隐藏、背景色、亮度、自动滚动、复制/保存图片 ──


def open_single_window(qtbot, config: AppConfig):
    loader = FakePageLoader()
    window = MangaWindow(RecordingController(), config, lambda: None, page_loader=loader)
    qtbot.addWidget(window)
    window.show()
    return window, loader


def _reader_submenu(menu: QMenu, title: str) -> QMenu:
    for action in menu.actions():
        if action.text() == title and action.menu() is not None:
            return action.menu()
    raise AssertionError(f"右键菜单里没有子菜单: {title}")


def _move_mouse(view: MangaPageView | MangaContinuousView, pos: QPoint) -> None:
    """鼠标移到视口的 pos 处(位置相对视口),不按键。"""
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(pos),
        view._viewport.mapToGlobal(pos),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view._viewport, event)


def test_manga_window_up_down_keys_scroll_by_screen_like_space_and_backspace(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"), pages=2)
    window, loader, _controller = open_window(qtbot, session)  # 单页布局
    for url in pages_of("c2"):
        loader.images[url] = make_image(400, 2400)  # 之后才翻到的章:放进加载器内存,翻到时直接命中
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))  # 每张都比视口高;第 1 张上屏,第 2 张留在内存里
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    view = window.page_view
    scrollbar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and window.bottom_bar.height() > 0, timeout=3000)
    step = round(view._viewport.height() * manga_window_module._SCREEN_SCROLL_RATIO)
    assert window.chapter_list.hasFocus() is False

    # 刚打开、没点过阅读区也能用:以前 ↑/↓ 没反应,要滚动容器拿到焦点才一次滚 120px
    QTest.keyClick(window, Qt.Key.Key_Down)
    assert scrollbar.value() == step
    QTest.keyClick(window, Qt.Key.Key_Down)
    assert scrollbar.value() == step * 2
    QTest.keyClick(window, Qt.Key.Key_Up)
    assert scrollbar.value() == step
    QTest.keyClick(window, Qt.Key.Key_Space)  # 与空格/Backspace 同一组:翻一屏
    assert scrollbar.value() == step * 2
    QTest.keyClick(window, Qt.Key.Key_Backspace)
    assert scrollbar.value() == step

    scrollbar.setValue(scrollbar.maximum())  # 页底再按 ↓:翻到下一张(同空格)
    QTest.keyClick(window, Qt.Key.Key_Down)
    assert (window.current_index, window._page_index) == (0, 1)
    qtbot.waitUntil(lambda: scrollbar.value() == 0 and scrollbar.maximum() > 0, timeout=3000)  # 新页从页首开始
    QTest.keyClick(window, Qt.Key.Key_Up)  # 下一张的页首再按 ↑:接回上一张的末尾(同 Backspace)
    assert (window.current_index, window._page_index) == (0, 0)
    qtbot.waitUntil(lambda: scrollbar.value() == scrollbar.maximum() and scrollbar.maximum() > 0, timeout=3000)

    window._turn_chapter(1)  # 第 2 章的章首再往前:接上一章的末尾
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and scrollbar.value() == 0, timeout=3000)
    QTest.keyClick(window, Qt.Key.Key_Up)
    assert (window.current_index, window._page_index) == (0, 1)


def test_reader_hides_the_cursor_after_idling_only_while_immersive(qtbot) -> None:
    window, _loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    view = window.page_view
    view._cursor_timer.setInterval(20)
    arrow = Qt.CursorShape.ArrowCursor

    assert view._cursor_autohide is False  # 界面可见时不藏指针
    qtbot.wait(80)
    assert (view._cursor_hidden, view._scroll.cursor().shape()) == (False, arrow)

    window.toggle_chrome()  # 隐藏界面:沉浸阅读
    assert (view._cursor_autohide, window.continuous_view._cursor_autohide) == (True, True)
    qtbot.waitUntil(lambda: view._cursor_hidden, timeout=2000)
    assert view._scroll.cursor().shape() == Qt.CursorShape.BlankCursor

    _move_mouse(view, QPoint(40, 40))  # 鼠标一动就恢复
    assert (view._cursor_hidden, view._scroll.cursor().shape()) == (False, arrow)
    qtbot.waitUntil(lambda: view._cursor_hidden, timeout=2000)
    _move_mouse(view, QPoint(40, 40))  # 内容在静止的指针下滚动时 Qt 补发的 MouseMove:位置没变,不算动
    qtbot.wait(60)
    assert (view._cursor_hidden, view._scroll.cursor().shape()) == (True, Qt.CursorShape.BlankCursor)
    _move_mouse(view, QPoint(41, 40))
    assert (view._cursor_hidden, view._scroll.cursor().shape()) == (False, arrow)

    window.toggle_chrome()  # 界面回来:不再藏,指针立即恢复
    assert view._cursor_autohide is False
    qtbot.wait(80)
    assert (view._cursor_hidden, view._scroll.cursor().shape()) == (False, arrow)


def test_reader_background_choice_is_applied_and_persisted(qtbot) -> None:
    config = AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE)
    window, _loader = open_single_window(qtbot, config)
    default_palette = window.page_view._palette
    menu = window._build_context_menu()
    qtbot.addWidget(menu)
    background_menu = _reader_submenu(menu, "阅读背景")
    assert [action.text() for action in background_menu.actions()] == ["深色", "黑色", "白色", "灰色"]
    assert [action.text() for action in background_menu.actions() if action.isChecked()] == ["深色"]

    _find_action(menu, "白色").trigger()

    white = window.page_view._palette
    assert (white.background, white.text, white.notice_background) == ("#ffffff", "#4a5160", "rgba(255, 255, 255, 0.86)")
    assert white != default_palette
    assert window.continuous_view._palette == white
    assert "#ffffff" in window.page_view._scroll.styleSheet()
    assert (config.manga_background, config.manga_brightness, config.manga_auto_scroll_speed) == (
        "white",
        100,
        "medium",
    )

    # 下次打开按存下来的值恢复
    reopened = MangaWindow(RecordingController(), config, lambda: None, page_loader=FakePageLoader())
    qtbot.addWidget(reopened)
    reopened.show()
    assert reopened.page_view._palette == white
    # 存了不认识的值回到深色
    stray = MangaWindow(
        RecordingController(),
        AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE, manga_background="neon"),
        lambda: None,
        page_loader=FakePageLoader(),
    )
    qtbot.addWidget(stray)
    stray.show()
    assert stray.page_view._palette == default_palette


def test_reader_brightness_overlays_the_page_and_persists(qtbot) -> None:
    config = AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE)
    window, loader = open_single_window(qtbot, config)
    window.open_session(make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    view = window.page_view
    overlay = view._dim_overlay
    qtbot.waitUntil(lambda: view._image is not None and view._scroll.verticalScrollBar().maximum() > 0, timeout=3000)
    assert overlay.isHidden() is True  # 100%:不遮

    menu = window._build_context_menu()
    qtbot.addWidget(menu)
    brightness_menu = _reader_submenu(menu, "亮度")
    assert [action.text() for action in brightness_menu.actions()] == ["100%", "80%", "60%", "40%", "20%"]
    assert [action.text() for action in brightness_menu.actions() if action.isChecked()] == ["100%"]

    _find_action(menu, "60%").trigger()

    assert overlay.isHidden() is False
    assert "rgba(0, 0, 0, 0.40)" in overlay.styleSheet()
    assert overlay.geometry() == view._viewport.rect()
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
    assert window.continuous_view._dim_overlay.isHidden() is False
    assert config.manga_brightness == 60
    view.set_status("加载中…")
    assert view._viewport.children()[-1] is view._notice  # 加载/失败提示条压在遮罩上面

    _find_action(menu, "100%").trigger()

    assert overlay.isHidden() is True
    assert config.manga_brightness == 100


def test_auto_read_mode_is_selected_and_restored_from_the_menu(qtbot) -> None:
    config = AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE)
    window, _ = open_single_window(qtbot, config)
    menu = window._build_context_menu()
    qtbot.addWidget(menu)
    choices = _reader_submenu(menu, "自动阅读方式")
    assert _find_action(choices, "定时翻屏").isChecked()
    _find_action(choices, "匀速滚动").trigger()
    assert config.manga_auto_read_mode == "scroll"

    reopened, _ = open_single_window(qtbot, config)
    menu = reopened._build_context_menu()
    qtbot.addWidget(menu)
    assert _find_action(menu, "匀速滚动").isChecked()
    _find_action(menu, "定时翻屏").trigger()
    assert config.manga_auto_read_mode == "screen"


def test_auto_read_holds_each_screen_and_the_partial_last_screen(qtbot, monkeypatch) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    view = window.page_view
    bar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 2 * view.viewport_height())
    now = 1000.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    window.toggle_auto_scroll()
    assert "定时翻屏" in window.position_toast.text()
    window._auto_scroll_tick()
    now += 6.6
    window._auto_scroll_tick()
    assert bar.value() == 0
    now += 0.1
    window._auto_scroll_tick()
    assert bar.value() == round(view.viewport_height() * 0.9)

    while bar.value() < bar.maximum():
        before = bar.value()
        now += 7
        window._auto_scroll_tick()
        assert bar.value() == min(before + round(view.viewport_height() * 0.9), bar.maximum())
    now += 6
    window._auto_scroll_tick()
    assert window._page_index == 0
    now += 1
    window._auto_scroll_tick()
    assert window._page_index == 1
    assert window._auto_scroll_timer.isActive()


def test_auto_read_continuous_waits_for_images_and_restarts_on_speed_change(qtbot, monkeypatch) -> None:
    loader = FakePageLoader()
    session = make_session(resolved=("c1",), pages=2)
    window, view = open_continuous_window(qtbot, loader, session)
    first, second = pages_of("c1")
    loader.deliver(first, make_image(400, 2400))
    qtbot.waitUntil(lambda: view._sizes[0] is not None)
    bar = view._scroll.verticalScrollBar()
    bar.setValue(view._top(1) - 100)
    now = 1000.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    now += 60
    window._auto_scroll_tick()
    assert bar.value() == view._top(1) - 100
    loader.deliver(second, make_image(400, 2400))
    qtbot.waitUntil(lambda: view._states[1] == "ready")
    before = bar.value()
    window._auto_scroll_tick()
    now += 6
    window._step_auto_scroll_speed(1)
    window._auto_scroll_tick()
    now += 3.9
    window._auto_scroll_tick()
    assert bar.value() == before
    now += 0.2
    window._auto_scroll_tick()
    assert bar.value() == before + round(view.viewport_height() * 0.9)
    assert window._page_index == 1
    window.toggle_auto_scroll()
    assert not window._auto_scroll_timer.isActive()


def test_auto_scroll_pushes_the_page_and_stops_on_any_input(qtbot) -> None:
    window, loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    window._set_auto_read_mode("scroll")
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    scrollbar = window.page_view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0, timeout=3000)
    timer = window._auto_scroll_timer

    QTest.keyClick(window, Qt.Key.Key_A)  # 开
    assert timer.isActive() is True
    assert "匀速滚动" in window.position_toast.text()
    qtbot.waitUntil(lambda: scrollbar.value() >= 100, timeout=5000)  # 中档 80 像素/秒

    QTest.keyClick(window, Qt.Key.Key_Space)  # 读者一操作就停
    assert timer.isActive() is False
    stopped_at = scrollbar.value()
    qtbot.wait(200)
    assert scrollbar.value() == stopped_at

    QTest.keyClick(window, Qt.Key.Key_A)  # 再开
    assert timer.isActive() is True
    QTest.keyClick(window, Qt.Key.Key_A)  # 再按一次是关,不能被"先停再开"抵消成继续滚
    assert timer.isActive() is False

    QTest.keyClick(window, Qt.Key.Key_A)
    _mouse_event(window.page_view, QEvent.Type.MouseButtonPress, QPoint(30, 30))  # 点一下阅读区
    assert timer.isActive() is False

    QTest.keyClick(window, Qt.Key.Key_A)
    QTest.keyClick(window, Qt.Key.Key_X)  # 没绑定功能的键也算操作
    assert timer.isActive() is False

    QTest.keyClick(window, Qt.Key.Key_A)
    window._return_to_main()  # 回主窗口:停
    assert timer.isActive() is False


def test_auto_scroll_detaches_the_app_wide_interrupt_filter_once_stopped(qtbot) -> None:
    window, loader, _controller = open_window(qtbot, make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    interrupts: list[int] = []
    real_interrupt = window._auto_scroll_filter._on_interrupt
    window._auto_scroll_filter._on_interrupt = lambda: (interrupts.append(1), real_interrupt())

    window.toggle_auto_scroll()
    QTest.mouseClick(window.title_label, Qt.MouseButton.LeftButton)  # 点在阅读区之外(侧栏)也算操作

    assert window._auto_scroll_timer.isActive() is False
    assert interrupts == [1]
    qtbot.wait(50)  # 摘除推迟到下一轮事件循环
    QTest.mouseClick(window.title_label, Qt.MouseButton.LeftButton)
    assert interrupts == [1]  # 过滤器已经摘掉:之后的点击不再经过它(不给整个应用留一个常驻过滤器)


def test_auto_scroll_turns_pages_crosses_chapters_and_stops_at_the_end(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"))
    window, loader, _controller = open_window(qtbot, session)
    window._set_auto_read_mode("scroll")
    for url in pages_of("c2"):
        loader.images[url] = make_image(400, 2400)
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    scrollbar = window.page_view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0, timeout=3000)
    window.toggle_auto_scroll()
    assert window._auto_scroll_timer.isActive() is True

    scrollbar.setValue(scrollbar.maximum())  # 页底
    window._auto_scroll_tick()
    assert (window.current_index, window._page_index) == (0, 1)  # 接下一张
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and scrollbar.value() == 0, timeout=3000)  # 新页从页首开始
    scrollbar.setValue(scrollbar.maximum())
    window._auto_scroll_tick()
    assert (window.current_index, window._page_index) == (1, 0)  # 末页再往后:接下一章
    qtbot.waitUntil(lambda: window._page_count == 2 and scrollbar.maximum() > 0, timeout=3000)
    assert window._auto_scroll_timer.isActive() is True  # 跨章加载期间只是暂停,不丢

    window._set_page(1)  # 末章末页
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0 and scrollbar.value() == 0, timeout=3000)
    scrollbar.setValue(scrollbar.maximum())
    window._auto_scroll_tick()

    assert (window.current_index, window._page_index) == (1, 1)  # 位置不再变化
    assert window._auto_scroll_timer.isActive() is False  # 于是停下


def test_auto_scroll_scrolls_the_continuous_column_and_crosses_the_chapter(qtbot) -> None:
    loader = FakePageLoader()
    session = make_session(chapters=(("c1", "第1话"), ("c2", "第2话")), resolved=("c1", "c2"), pages=2)
    window, view = open_continuous_window(qtbot, loader, session)  # 连读是默认布局
    window._set_auto_read_mode("scroll")
    for url in pages_of("c1", 2):
        loader.deliver(url, make_image(400, 2400))
    for url in pages_of("c2", 2):
        loader.images[url] = make_image(400, 2400)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    scrollbar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: all(size is not None for size in view._sizes) and scrollbar.maximum() > 0, timeout=3000)

    QTest.keyClick(window, Qt.Key.Key_A)

    qtbot.waitUntil(lambda: scrollbar.value() >= 100, timeout=5000)  # 连读下同样在滚
    assert window._auto_scroll_timer.isActive() is True
    scrollbar.setValue(scrollbar.maximum())  # 章底
    window._auto_scroll_tick()
    assert window.current_index == 1  # 接下一章
    qtbot.waitUntil(lambda: window._page_count == 2, timeout=3000)
    assert window._auto_scroll_timer.isActive() is True

    QTest.keyClick(window, Qt.Key.Key_H)  # 任何键都能停

    assert window._auto_scroll_timer.isActive() is False


def test_auto_scroll_dwells_a_screen_time_on_pages_that_fit_the_viewport(qtbot, monkeypatch) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=2)
    window, loader, _controller = open_window(qtbot, session)
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 300))  # 矮页:适应窗口后整页可见,没有滚动范围
    view = window.page_view
    scrollbar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: view._image is not None and view._content.minimumHeight() > 0, timeout=3000)
    qtbot.waitUntil(lambda: scrollbar.maximum() == 0, timeout=3000)
    window.toggle_auto_scroll()
    clock = {"now": 1000.0}
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: clock["now"])

    window._auto_scroll_tick()  # 刚到这一页:开始计时
    clock["now"] += 5.0  # 中档每秒滚过视口高度的 15%(一屏约 6.7 秒):还没停满"滚过一屏"的时间
    window._auto_scroll_tick()
    assert window._page_index == 0
    clock["now"] += 60.0
    window._auto_scroll_tick()
    assert window._page_index == 1  # 停满了才翻
    window._auto_scroll_tick()  # 新的一页重新计时,不会连着跳页
    assert window._page_index == 1


def test_auto_scroll_speed_choice_is_persisted(qtbot) -> None:
    config = AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE)
    window, _loader = open_single_window(qtbot, config)
    menu = window._build_context_menu()
    qtbot.addWidget(menu)
    speed_menu = _reader_submenu(menu, "自动阅读速度")
    assert [action.text() for action in speed_menu.actions()] == [
        "慢(约 12.5 秒一屏)",
        "中(约 6.7 秒一屏)",
        "快(约 4 秒一屏)",
        "很快(约 2.9 秒一屏)",
        "极快(约 2.2 秒一屏)",
    ]
    assert [action.text() for action in speed_menu.actions() if action.isChecked()] == ["中(约 6.7 秒一屏)"]
    viewport_height = window.page_view.viewport_height()
    # 速度按"每秒滚过视口高度的百分之几"算,不按像素:窗口大小不同,同一档节奏一样
    assert window._auto_scroll_speed() == round(viewport_height * 15 / 100)

    _find_action(menu, "快(约 4 秒一屏)").trigger()

    assert window._auto_scroll_speed() == round(viewport_height * 25 / 100)
    assert config.manga_auto_scroll_speed == "fast"


def test_auto_scroll_speed_keys_adjust_speed_without_stopping(qtbot) -> None:
    config = AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE)
    window, loader = open_single_window(qtbot, config)
    window.open_session(make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=2))
    for url in pages_of("c1", 2):
        loader.deliver(url, make_image(400, 2400))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    qtbot.waitUntil(lambda: window.page_view._scroll.verticalScrollBar().maximum() > 0, timeout=3000)
    viewport_height = window.page_view.viewport_height()
    assert window._auto_scroll_speed() == round(viewport_height * 15 / 100)  # 默认"中"

    QTest.keyClick(window, Qt.Key.Key_BracketRight)  # ] 加一档

    assert window._auto_scroll_speed() == round(viewport_height * 25 / 100)
    assert "自动阅读速度 快" in window.position_toast.text()

    QTest.keyClick(window, Qt.Key.Key_A)
    assert window._auto_scroll_timer.isActive() is True
    QTest.keyClick(window, Qt.Key.Key_BracketRight)  # 滚动中调速不算"读者的操作",不停
    assert (window._auto_scroll_timer.isActive(), window._auto_scroll_speed()) == (
        True,
        round(viewport_height * 35 / 100),
    )
    QTest.keyClick(window, Qt.Key.Key_BracketLeft)
    QTest.keyClick(window, Qt.Key.Key_BracketLeft)
    assert (window._auto_scroll_timer.isActive(), window._auto_scroll_speed()) == (
        True,
        round(viewport_height * 15 / 100),
    )
    assert config.manga_auto_scroll_speed == "medium"  # 选择会记住

    for _ in range(10):  # 到头就停在最低一档
        QTest.keyClick(window, Qt.Key.Key_BracketLeft)
    assert config.manga_auto_scroll_speed == "slow"
    for _ in range(10):  # 到头就停在最高一档
        QTest.keyClick(window, Qt.Key.Key_BracketRight)
    assert (config.manga_auto_scroll_speed, window._auto_scroll_timer.isActive()) == ("turbo", True)
    assert window._auto_scroll_speed() == round(viewport_height * 45 / 100)


def test_reader_context_menu_copies_the_right_clicked_page(qtbot) -> None:
    loader = FakePageLoader()
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, view = open_continuous_window(qtbot, loader, session)
    for url in pages_of("c1", 3):
        loader.deliver(url, make_image(400, 800))
    qtbot.waitUntil(lambda: all(size is not None for size in view._sizes) and view._top(1) > 0, timeout=3000)
    scrollbar = view._scroll.verticalScrollBar()
    scrollbar.setValue(view._top(1))  # 第 2 张的开头滚到视口顶
    qtbot.waitUntil(lambda: window._page_index == 1, timeout=3000)

    on_second_page = view._viewport.mapToGlobal(QPoint(10, 10))
    assert window._page_at_global(on_second_page) == 1
    assert window._page_at_global(window.sidebar.mapToGlobal(QPoint(5, 5))) == 1  # 点在阅读区之外:当前页

    clipboard = QApplication.clipboard()
    clipboard.clear()
    window._copy_page_image(window._page_at_global(on_second_page))
    assert (clipboard.image().width(), clipboard.image().height()) == (400, 800)
    assert "已复制图片" in window.position_toast.text()
    menu = window._build_context_menu(page_index=1)
    qtbot.addWidget(menu)
    assert _find_action(menu, "复制图片").isEnabled() is True


def test_reader_copy_page_falls_back_to_the_disk_cache_and_reports_missing_pages(qtbot) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=2)
    window, loader, _controller = open_window(qtbot, session)
    first, second = pages_of("c1", 2)
    loader.raw_bytes[first] = _png_bytes(300, 500)  # 内存里没有(被挤出去了),只剩磁盘缓存的原始字节
    clipboard = QApplication.clipboard()
    clipboard.clear()

    window._copy_page_image(0)

    assert (clipboard.image().width(), clipboard.image().height()) == (300, 500)
    clipboard.clear()
    window._copy_page_image(1)
    assert clipboard.image().isNull() is True
    assert "还没加载好" in window.position_toast.text()
    # 没有可保存的页时菜单项是灰的
    empty, _empty_loader = open_single_window(qtbot, AppConfig(manga_reading_layout=manga_window_module._LAYOUT_SINGLE))
    menu = empty._build_context_menu()
    qtbot.addWidget(menu)
    assert (_find_action(menu, "复制图片").isEnabled(), _find_action(menu, "保存图片…").isEnabled()) == (False, False)


def test_reader_saves_the_page_as_an_image_file(qtbot, monkeypatch, tmp_path) -> None:
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",))
    window, loader, _controller = open_window(qtbot, session)
    for url in pages_of("c1"):
        loader.images[url] = make_image(320, 480)
    prompts: list[str] = []
    answer = {"path": str(tmp_path / "saved.png"), "filter": "PNG 图片 (*.png)"}

    def fake_prompt(_parent, default_path: str) -> tuple[str, str]:
        prompts.append(default_path)
        return answer["path"], answer["filter"]

    monkeypatch.setattr(manga_window_module, "_prompt_save_path", fake_prompt)

    window._save_page_image(0)

    saved = QImage(str(tmp_path / "saved.png"))
    assert (saved.width(), saved.height()) == (320, 480)
    assert Path(prompts[0]).name == "测试漫画 - 第1话 - P001.png"
    assert window.position_toast.text() == "已保存:saved.png"

    answer.update(path=str(tmp_path / "没有扩展名"), filter="JPEG 图片 (*.jpg *.jpeg)")  # 没写扩展名:按选中的格式补
    window._save_page_image(1)
    assert (tmp_path / "没有扩展名.jpg").exists() is True

    answer.update(path="", filter="")  # 取消
    window._save_page_image(0)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["saved.png", "没有扩展名.jpg"]


def test_reader_export_file_names_drop_unsafe_characters() -> None:
    assert manga_window_module._safe_file_stem('a<b:c/d\\e|f?g*h') == "a_b_c_d_e_f_g_h"
    assert manga_window_module._safe_file_stem("...") == "漫画"
    assert manga_window_module._ensure_image_suffix("/x/page", "WebP 图片 (*.webp)") == "/x/page.webp"
    assert manga_window_module._ensure_image_suffix("/x/page", "") == "/x/page.png"
    assert manga_window_module._ensure_image_suffix("/x/page.jpg", "PNG 图片 (*.png)") == "/x/page.jpg"


def test_manga_resume_fraction_survives_delayed_image_in_both_layouts(qtbot) -> None:
    for layout in (manga_window_module._LAYOUT_SINGLE, manga_window_module._MODE_CONTINUOUS):
        session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), start_position=1)
        session.manga_page_fraction = 0.4
        loader = FakePageLoader()
        controller = RecordingController()
        window = MangaWindow(controller, AppConfig(manga_reading_layout=layout), page_loader=loader)
        qtbot.addWidget(window)
        window.show()
        window.open_session(session)
        assert window.layout_combo.currentData() == layout
        assert controller.last_fraction == 0.4
        view = window._active_view()
        qtbot.wait(80)
        loader.deliver(pages_of("c1")[1], make_image(400, 4000))
        qtbot.waitUntil(lambda: abs(view.page_fraction() - 0.4) < 0.003)
        view._scroll.verticalScrollBar().setValue(view._scroll.verticalScrollBar().value() + 150)
        window._flush_progress()
        assert controller.last_fraction > 0.4
        assert controller.reports[-1][2] == 1
        window.close()


def test_manual_next_chapter_marks_read_even_when_skipping_trailing_ads(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"), pages=10)
    window, loader, _ = open_window(qtbot, session)
    window._turn_page_to(7)
    loader.deliver(pages_of("c1", 10)[7], make_image(400, 2400))
    window.next_chapter_button.click()
    assert window.chapter_list.item(0).toolTip() == "第1话\n已读"
    assert window.chapter_list.item(1).toolTip() == "第2话\n当前阅读章节"

    reopened, _, _ = open_window(qtbot, make_session(resolved=("c2",), start_index=1))
    assert reopened.chapter_list.item(0).toolTip() == "第1话\n已读"


def test_next_chapter_from_reversed_list_marks_read_without_scrolling_to_bottom(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    loader = FakePageLoader()
    window, view = open_continuous_window(qtbot, loader, session)
    loader.deliver(pages_of("c1")[0], make_image(400, 2400))
    qtbot.waitUntil(lambda: 0 in view._tiled)
    window.reverse_chapters.click()
    window._on_chapter_clicked(window.chapter_list.item(1))
    assert window.current_index == 1
    assert window.chapter_list.item(2).toolTip() == "第1话\n已读"


def test_read_marker_ignores_unrelated_jumps_and_undo(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    window, loader, _ = open_window(qtbot, session)
    loader.deliver(pages_of("c1")[0], make_image(400, 2400))
    window._on_chapter_clicked(window.chapter_list.item(2))
    assert window.chapter_list.item(0).toolTip() == "第1话"
    loader.deliver(pages_of("c3")[0], make_image(400, 2400))
    window.prev_chapter_button.click()
    assert window.chapter_list.item(2).toolTip() == "第3话"
    loader.deliver(pages_of("c2")[0], make_image(400, 2400))
    window._undo_jump()
    assert window.chapter_list.item(1).toolTip() == "第2话"


def test_read_chapter_marker_ignores_prefetch_and_survives_reopening(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    window, loader, _ = open_window(qtbot, session)
    loader.deliver(pages_of("c1")[1], make_image(400, 2400))
    window._turn_chapter(1)
    assert window.chapter_list.item(0).toolTip() == "第1话"
    window._jump_page(1)
    loader.deliver(pages_of("c2")[1], make_image(400, 2400))
    scrollbar = window.page_view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0)
    scrollbar.setValue(scrollbar.maximum())
    window._turn_chapter(1)
    assert window.chapter_list.item(1).toolTip() == "第2话\n已读"
    reopened, _, _ = open_window(qtbot, make_session(resolved=("c1", "c2")))
    assert reopened.chapter_list.item(1).toolTip() == "第2话\n已读"
    assert reopened.chapter_list.item(2).toolTip() == "第3话"


def test_chapter_search_and_sort_keep_the_original_reading_order(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    window, loader, _ = open_window(qtbot, session)
    window.reverse_chapters.click()
    assert window.chapter_list.item(0).text() == "第3话"
    assert window.chapter_list.currentRow() == 2
    window.chapter_search.setText("不存在")
    assert window.chapter_list.currentRow() == -1
    window.chapter_search.setText("2")
    assert window.chapter_list.isRowHidden(0)
    window.chapter_search.returnPressed.emit()
    assert window.current_index == 1
    assert not window.chapter_search.text()
    window._turn_chapter(1)
    assert window.current_index == 2
    assert window.chapter_list.currentRow() == 0
    assert not window.chapter_list.item(0).icon().isNull()


def test_mini_progress_follows_hidden_reader_and_can_be_disabled(qtbot) -> None:
    window, _, _ = open_window(qtbot, make_session(resolved=("c1",), pages=5))
    bar = window.mini_progress
    assert bar.isHidden()
    window.toggle_chrome()
    assert not bar.isHidden()
    assert (bar.value(), bar.maximum(), bar.height()) == (1, 5, 4)
    assert bar.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert bar.focusPolicy() == Qt.FocusPolicy.NoFocus
    window._turn_page_to(3)
    assert bar.value() == 4
    _find_action(window._build_context_menu(), "隐藏界面时显示进度条").trigger()
    assert bar.isHidden()
    window.toggle_chrome()
    assert bar.isHidden()


def test_slider_applies_the_landing_page_after_pausing_during_drag(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",), pages=40))
    slider = window.page_slider
    slider.setSliderDown(True)
    slider.setValue(19)
    assert window.page_label.text() == "20 / 40"
    assert window._page_index == 0
    qtbot.waitUntil(lambda: window._page_index == 19, timeout=2000)
    url = pages_of("c1", 40)[19]
    assert url not in loader.prefetch_requests
    slider.setSliderDown(False)
    assert loader.requests.count(url) == 1


def test_slider_matches_video_track_and_handle_in_each_state(qtbot) -> None:
    from atv_player.ui.player_window import ClickableSlider

    loader = FakePageLoader()
    manga = manga_window_module.MangaPageSlider(loader)
    video = ClickableSlider(Qt.Orientation.Horizontal)
    tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
    for slider in (manga, video):
        qtbot.addWidget(slider)
        slider.apply_theme(tokens)
        slider.setFixedWidth(300)
        slider.setRange(0, 4)
        slider.setValue(1)
    manga.pages = pages_of("c1", 5)
    for url in manga.pages[:4]:
        loader.finish(url, make_image(30, 40))
    video.set_buffer_value(3)

    assert manga.height() == video.height() == 24
    assert manga.cursor().shape() == video.cursor().shape() == Qt.CursorShape.PointingHandCursor
    for hovered, pressed, color in (
        (False, False, tokens.player_text_on_dark),
        (True, False, tokens.accent),
        (True, True, tokens.accent_hover),
    ):
        for slider in (manga, video):
            slider.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, hovered)
            slider.setSliderDown(pressed)
        pixels = manga.grab().toImage()
        assert pixels == video.grab().toImage()
        x = round((6 + (manga.width() - 12) / 4) * pixels.devicePixelRatio())
        assert pixels.pixelColor(x, pixels.height() // 2) == QColor(color)


def test_slider_keeps_status_inside_video_sized_groove(qtbot) -> None:
    window, _, _ = open_window(qtbot, make_session(resolved=("c1",), pages=4))
    slider = window.page_slider
    option = QStyleOptionSlider()
    slider.initStyleOption(option)
    groove = slider.style().subControlRect(
        QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, slider
    )
    assert groove.height() == 4
    pixels = slider.grab().toImage()
    ratio = pixels.devicePixelRatio()
    x = int((groove.left() + groove.width() * 0.625) * ratio)
    blue = [y for y in range(pixels.height()) if pixels.pixelColor(x, y).name() == "#56a6ff"]
    assert blue
    assert min(blue) >= int(groove.top() * ratio)
    assert max(blue) < round((groove.bottom() + 1) * ratio)


def _track_color(bar, fraction: float) -> QColor:
    image = bar.grab().toImage()
    return image.pixelColor(int(image.width() * fraction), (image.height() - 1) // 2)


def test_slider_shows_cached_pages_ahead_without_filling_gaps(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1", "c2"), pages=5))
    slider = window.page_slider
    tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
    cached = QColor(tokens.player_buffer)
    track = QColor(tokens.player_button_border)
    first, second, third, fourth, _ = pages_of("c1", 5)
    loader.deliver(first, make_image(30, 40))
    assert _track_color(slider, 0.125) == track
    loader.deliver(fourth, make_image(30, 40))
    loader.deliver(third, None)
    loader.deliver(second, make_image(30, 40))
    assert [_track_color(slider, x) for x in (0.125, 0.375, 0.625, 0.875)] == [
        cached,
        track,
        cached,
        track,
    ]
    window._turn_page_to(1)
    assert _track_color(slider, 0.125) == QColor(tokens.accent)
    assert _track_color(slider, 0.625) == cached
    window._load_chapter(1)
    assert _track_color(slider, 0.625) == track


def test_slider_keeps_first_page_failure_visible_beside_cached_pages(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
    first, second = pages_of("c1")
    loader.deliver(first, None)
    loader.deliver(second, make_image(30, 40))
    image = window.page_slider.grab().toImage()
    assert any(
        image.pixelColor(image.width() // 4, y) == QColor("#ff6767")
        for y in range(image.height())
    )
    tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
    assert _track_color(window.page_slider, 0.75) == QColor(tokens.player_buffer)


def test_mini_progress_shows_cached_pages_in_continuous_layout(qtbot) -> None:
    loader = FakePageLoader()
    session = make_session(resolved=("c1",), pages=4)
    window, _ = open_continuous_window(qtbot, loader, session)
    window.toggle_chrome()
    bar = window.mini_progress
    tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
    cached = QColor(tokens.player_buffer)
    first, second, _, last = pages_of("c1", 4)
    loader.deliver(first, make_image(500, 2000))
    loader.deliver(second, make_image(500, 2000))
    loader.deliver(last, make_image(500, 2000))
    assert _track_color(bar, 0.125) == QColor(tokens.accent)
    assert _track_color(bar, 0.375) == cached
    assert _track_color(bar, 0.625) == QColor(tokens.player_button_border)
    assert _track_color(bar, 0.875) == cached
    loader.images.pop(second)
    assert _track_color(bar, 0.375) != cached


def test_slider_load_status_tracks_requests_failure_and_retry(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",), pages=40))
    first, second, *rest = pages_of("c1", 40)
    status = window.page_slider.page_status
    assert status(first) == "loading"
    assert status(rest[-1]) == ""
    loader.deliver(second, make_image(30, 40))
    assert status(second) == "cached"
    loader.deliver(first, None)
    assert status(first) == "failed"
    window._retry_current_page()
    assert status(first) == "loading"
    loader.deliver(first, make_image(30, 40))
    assert status(first) == "cached"
    assert first not in window._failed_pages


def test_manga_preferences_follow_work_and_source_without_overwriting_defaults(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, _, _ = open_window(qtbot, session)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("continuous"))
    window.scale_combo.setCurrentIndex(2)
    window.zoom_in_button.click()
    zoom = window.page_view.zoom
    window._set_mini_progress(False)
    assert window.config.manga_reading_layout == manga_window_module._LAYOUT_SINGLE
    assert zoom > 1
    other = make_session(resolved=("c1",))
    other.source_key = "another"
    window.open_session(other)
    assert window.view_stack.currentWidget() is window.page_view
    assert window.page_view.zoom == 1
    assert window._mini_progress_enabled
    reopened, _, _ = open_window(qtbot, session)
    assert reopened.view_stack.currentWidget() is reopened.continuous_view
    assert reopened.scale_combo.currentIndex() == 2
    assert reopened.page_view.zoom == zoom
    assert not reopened._mini_progress_enabled


def test_seamless_scroll_reuses_tiles_and_advances_chapter_local_progress(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"))
    window, loader, controller = open_window(qtbot, session)
    for chapter in ("c1", "c2", "c3"):
        for url in pages_of(chapter):
            loader.images[url] = make_image(400, 1400)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("seamless"))
    view = window.continuous_view
    bar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > view._top(2))
    # 等窗口管理器完成最大化,再等缩放定时器落位。宽度变化本身会使旧位图失效。
    qtbot.wait(200)
    qtbot.waitUntil(lambda: view._width == view._viewport.width() and not view._relayout_timer.isActive())
    assert view._urls == pages_of("c1") + pages_of("c2")
    divider = view._slot_layouts[2].itemAt(0).widget()
    assert divider.text() == "第2话"
    assert divider.toolTip() == "第2话"
    bar.setValue(view._top(2) - 80)
    qtbot.waitUntil(lambda: 2 in view._tiled)
    first_tile = view._tiled[2][0]
    assert window.current_index == 0
    bar.setValue(view._top(2) + manga_window_module._CHAPTER_SEPARATOR_HEIGHT + 120)
    qtbot.waitUntil(lambda: window.current_index == 1)
    qtbot.wait(100)
    assert view._tiled[0][0] is first_tile
    assert bar.value() == 120
    assert view._urls == pages_of("c2") + pages_of("c3")
    assert window.chapter_list.item(0).toolTip() == "第1话\n已读"
    assert window.page_label.text() == "1 / 2"
    assert controller.reports[-1] == ("m1", 1, 0, 2)
    bar.setValue(view._top(2) + 100)
    qtbot.waitUntil(lambda: window.current_index == 2)
    assert view._urls == pages_of("c3")
    assert window.chapter_list.currentRow() == 2


def test_seamless_prefetch_async_uses_next_chapter_headers_and_stops_on_switch(qtbot) -> None:
    class HeaderLoader(FakePageLoader):
        def request(self, token, image_url, headers=None, **kwargs):
            if image_url in pages_of("c2"):
                assert headers == {"Referer": "chapter2"}
            super().request(token, image_url, headers, **kwargs)

    gated = GatedPlaybackLoader()
    session = make_session(resolved=("c1",), playback_loader=gated)
    session.playlist[1].headers = {"Referer": "chapter2"}
    loader = HeaderLoader()
    window, view = open_continuous_window(qtbot, loader, session)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("seamless"))
    gated.gate("c2").set()
    qtbot.waitUntil(lambda: len(view._urls) == 4)
    assert loader.requests.count(pages_of("c2")[0]) == 1
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("continuous"))
    assert view._urls == pages_of("c1")
    assert window.current_index == 0


def test_auto_scroll_waits_for_replacement_instead_of_skipping_a_slow_page(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",), pages=3))
    window._set_auto_read_mode("scroll")
    first, second, _ = pages_of("c1", 3)
    loader.deliver(first, make_image(400, 2400))
    bar = window.page_view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 0)
    bar.setValue(bar.maximum())
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    assert window._page_index == 1
    window._auto_scroll_tick()
    assert window._page_index == 1
    loader.deliver(second, None)
    window._auto_scroll_tick()
    assert window._page_index == 1
    loader.deliver(second, make_image(400, 2400))
    qtbot.waitUntil(lambda: 0 < bar.value() < bar.maximum())
    assert window._auto_scroll_timer.isActive()


def test_auto_scroll_waits_for_visible_continuous_pages_only(qtbot) -> None:
    loader = FakePageLoader()
    session = make_session(chapters=(("c1", "第1话"),), resolved=("c1",), pages=3)
    window, view = open_continuous_window(qtbot, loader, session)
    window._set_auto_read_mode("scroll")
    first, second, _ = pages_of("c1", 3)
    loader.deliver(first, make_image(400, 2400))
    qtbot.wait(150)
    bar = view._scroll.verticalScrollBar()
    bar.setValue(view._top(1) - 100)
    before = bar.value()
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    assert bar.value() == before
    loader.deliver(second, make_image(400, 2400))
    qtbot.waitUntil(lambda: bar.value() > before)
    assert window._page_index == 0


def test_seamless_backward_wheel_keeps_the_current_image_and_allows_return(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"), start_index=1)
    window, loader, controller = open_window(qtbot, session)
    for chapter in ("c1", "c2", "c3"):
        for url in pages_of(chapter):
            loader.images[url] = make_image(400, 1400)
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("seamless"))
    view = window.continuous_view
    qtbot.wait(200)
    original = view._tiled[0][0]
    bar = view._scroll.verticalScrollBar()
    _wheel(view, 80, 80, 120)
    qtbot.waitUntil(lambda: window.current_index == 0)
    assert view._urls == pages_of("c1") + pages_of("c2")
    assert view._tiled[2][0] is original
    assert 0 < view._top(2) - bar.value() < view.viewport_height()
    divider = view._slot_layouts[2].itemAt(0).widget()
    assert divider.text() == "第2话"
    assert divider.toolTip() == "第2话"
    assert controller.reports[-1] == ("m1", 0, 1, 2)
    bar.setValue(view._top(2) + 90)
    qtbot.waitUntil(lambda: window.current_index == 1)
    assert view._tiled[0][0] is original
    assert view._urls == pages_of("c2") + pages_of("c3")
    assert (window._page_index, bar.value()) == (0, 50)


def test_double_click_magnifies_at_pointer_without_turning_or_changing_saved_zoom(qtbot) -> None:
    for layout in ("single_page", "continuous"):
        window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
        window.layout_combo.setCurrentIndex(window.layout_combo.findData(layout))
        loader.deliver(pages_of("c1")[0], make_image(500, 3200))
        view = window._active_view()
        qtbot.wait(180)
        bar = view._scroll.verticalScrollBar()
        bar.setValue(300)
        point = QPoint(view._viewport.width() * 3 // 4, 200)
        width = view._page_rect(0).width()
        QTest.mouseClick(view._viewport, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseDClick(view._viewport, Qt.MouseButton.LeftButton, pos=point)
        qtbot.wait(QApplication.doubleClickInterval() + 50)
        assert window._page_index == 0
        assert view._page_rect(0).width() == 2 * width
        assert abs(bar.value() - 800) <= 2
        assert abs(view._scroll.horizontalScrollBar().value() - point.x()) <= 2
        assert view.zoom == 1
        QTest.mouseDClick(view._viewport, Qt.MouseButton.LeftButton, pos=point)
        qtbot.wait(100)
        assert view._page_rect(0).width() == width
        assert abs(bar.value() - 300) <= 2
        window.close()


def test_max_reading_width_applies_to_both_layouts_and_is_saved(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, loader, _ = open_window(qtbot, session)
    window.showNormal()
    window.resize(1480, 860)
    loader.deliver(pages_of("c1")[0], make_image(500, 3000))
    qtbot.waitUntil(lambda: window.page_view._viewport.width() > 800)
    _find_action(window._build_context_menu(), "600 像素").trigger()
    assert window.page_view._page_rect(0).width() == 600
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("continuous"))
    assert window.continuous_view._width == 600
    assert window.continuous_view._page_rect(0).left() > 0
    reopened, _, _ = open_window(qtbot, session)
    assert reopened.continuous_view.max_reading_width == 600
    window._set_max_reading_width(0)
    assert window.continuous_view._width == window.continuous_view._viewport.width()


def test_undo_slider_jump_restores_drag_start_after_multiple_pauses(qtbot) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",), pages=30))
    loader.deliver(pages_of("c1", 30)[0], make_image(400, 2400))
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    qtbot.wait(150)
    view = window.page_view
    view._scroll.verticalScrollBar().setValue(250)
    slider = window.page_slider
    slider.setSliderDown(True)
    slider.setValue(8)
    qtbot.waitUntil(lambda: window._page_index == 8)
    slider.setValue(20)
    slider.setSliderDown(False)
    assert window._page_index == 20
    QTest.keyClick(window, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window._page_index == 0)
    qtbot.waitUntil(lambda: view._scroll.verticalScrollBar().value() == 250)
    assert window._undo_position is None


def test_undo_chapter_jump_ignores_normal_reading_and_resets_for_new_work(qtbot) -> None:
    session = make_session(resolved=("c1", "c2", "c3"), start_position=1)
    window, _, _ = open_window(qtbot, session)
    window._on_chapter_clicked(window.chapter_list.item(2))
    window._jump_page(1)
    _find_action(window._build_context_menu(), "撤销跳转 (Ctrl+Z)").trigger()
    assert (window.current_index, window._page_index) == (0, 1)
    window._jump_page(1)
    assert window.current_index == 1
    assert window._undo_position is None
    window.next_chapter_button.click()
    assert window._undo_position is not None
    window.open_session(make_session(resolved=("c1",)))
    assert window._undo_position is None


def test_white_border_detection_preserves_blank_pages_and_limits_aggressive_cuts() -> None:
    image = make_image(200, 400)
    assert manga_window_module._white_border_rect(image) == image.rect()
    image.setPixelColor(100, 200, QColor("black"))
    rect = manga_window_module._white_border_rect(image)
    assert (rect.width(), rect.height()) == (140, 280)
    image.fill(Qt.GlobalColor.black)
    assert manga_window_module._white_border_rect(image) == image.rect()


def test_crop_white_borders_is_optional_persisted_and_preserves_original_for_export(qtbot) -> None:
    session = make_session(resolved=("c1",))
    window, loader, _ = open_window(qtbot, session)
    image = make_image(200, 400)
    painter = QPainter(image)
    painter.fillRect(20, 20, 160, 360, QColor("black"))
    painter.end()
    loader.deliver(pages_of("c1")[0], image)
    assert window.page_view._image_region(image) == image.rect()
    _find_action(window._build_context_menu(), "自动裁剪白边").trigger()
    rect = window.page_view._image_region(image)
    assert (rect.x(), rect.y(), rect.width(), rect.height()) == (18, 18, 164, 364)
    assert window._page_image_for_export(0).rect() == image.rect()
    window.layout_combo.setCurrentIndex(window.layout_combo.findData("continuous"))
    assert window.continuous_view._sizes[0] == (164, 364)
    reopened, _, _ = open_window(qtbot, session)
    assert reopened.continuous_view.crop_borders
    window._set_crop_borders(False)
    assert window.continuous_view._sizes[0] == (200, 400)
    assert loader.requests.count(pages_of("c1")[0]) == 1


def test_auto_read_holds_on_long_press_and_deactivation(qtbot, monkeypatch) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
    loader.deliver(pages_of("c1")[0], make_image(400, 2400))
    view = window.page_view
    now = 10.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    now += 1
    _mouse_event(view, QEvent.Type.MouseButtonPress, QPoint(30, 30))
    assert not window._auto_scroll_timer.isActive()
    now += 4
    _mouse_event(view, QEvent.Type.MouseButtonRelease, QPoint(30, 30))
    assert window._auto_scroll_timer.isActive()
    assert not view._tap_timer.isActive()
    assert window._auto_scroll_dwell_since == 14
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowDeactivate))
    assert not window._auto_scroll_timer.isActive()
    now += 30
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowActivate))
    assert window._auto_scroll_timer.isActive()
    assert window._auto_scroll_dwell_since == 44
    _mouse_event(view, QEvent.Type.MouseButtonPress, QPoint(30, 30))
    _mouse_event(view, QEvent.Type.MouseButtonRelease, QPoint(30, 30))
    assert not window._auto_scroll_timer.isActive()
    assert view._tap_timer.isActive()


def _assert_no_yellow_overlay(window: MangaWindow) -> None:
    # 在整个阅读区找水平黄线。文字抗锯齿会产生零散的彩色像素。
    from PIL import ImageChops
    from PIL.ImageQt import fromqimage

    frame = fromqimage(window.view_stack.grab().toImage()).convert("RGB")
    red, green, blue = frame.split()
    yellow = ImageChops.darker(
        red.point(lambda x: 255 if x > 170 else 0),
        green.point(lambda x: 255 if x > 115 else 0),
    )
    mask = ImageChops.darker(yellow, blue.point(lambda x: 255 if x < 110 else 0))
    assert bytes([255]) * 8 not in mask.tobytes()


def test_turn_countdown_and_partial_screen_boundary(qtbot, monkeypatch) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
    loader.deliver(pages_of("c1")[0], make_image(400, 2400))
    view = window.page_view
    bar = view._scroll.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 200)
    bar.setValue(bar.maximum() - 100)
    now = 100.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    assert window.turn_countdown.text() == "7 秒"
    assert window.turn_countdown.width() < 100
    assert window.turn_countdown.geometry().center().x() > window.view_stack.width() // 2
    _assert_no_yellow_overlay(window)
    now += window._screen_seconds(window._auto_scroll_speed_choice) / 2
    window._auto_scroll_tick()
    assert window.turn_countdown.text() == "4 秒"
    now += 5
    window._auto_scroll_tick()
    assert not view.screen_boundary.isHidden()
    _assert_no_yellow_overlay(window)
    assert view.screen_boundary.width() <= 24
    assert view.screen_boundary.geometry().center().y() == view.viewport_height() - 100
    now += 0.1
    window._auto_scroll_tick()
    assert window.turn_countdown.isHidden()
    qtbot.waitUntil(view.screen_boundary.isHidden, timeout=2000)
    now += 0.9
    window._auto_scroll_tick()
    assert not window.turn_countdown.isHidden()
    assert window.turn_countdown.text() == "6 秒"
    _assert_no_yellow_overlay(window)
    window.toggle_auto_scroll()
    assert window.turn_countdown.isHidden()
    bar.setValue(bar.maximum())
    assert view.scroll_by_screen(-1)
    assert view.screen_boundary.geometry().center().y() == round(view.viewport_height() * 0.9)
    _assert_no_yellow_overlay(window)
    qtbot.waitUntil(view.screen_boundary.isHidden, timeout=2000)


def test_auto_read_holds_on_image_tile_without_triggering_tap(qtbot, monkeypatch) -> None:
    window, loader, _ = open_window(qtbot, make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    view = window.page_view
    qtbot.waitUntil(lambda: view._scroll.verticalScrollBar().maximum() > 0)
    pos = view._viewport.mapTo(window, view._viewport.rect().center())
    qtbot.waitUntil(lambda: isinstance(window.childAt(pos), QLabel))
    now = 10.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    for mode in ("screen", "scroll"):
        window._set_auto_read_mode(mode)
        window.toggle_auto_scroll()
        window._auto_scroll_tick()
        _window_mouse_event(window, QEvent.Type.MouseButtonPress, pos)
        assert not window._auto_scroll_timer.isActive()
        now += 2
        _window_mouse_event(window, QEvent.Type.MouseButtonRelease, pos)
        assert window._auto_scroll_timer.isActive()
        assert not view._tap_timer.isActive()
        assert view._press_pos is None
        window.toggle_auto_scroll()


def test_continuous_turns_show_only_a_small_side_marker(qtbot, monkeypatch) -> None:
    loader = FakePageLoader()
    window, view = open_continuous_window(qtbot, loader, make_session(resolved=("c1",)))
    for url in pages_of("c1"):
        loader.deliver(url, make_image(400, 2400))
    qtbot.waitUntil(lambda: view._states[0] == "ready" and view._states[1] == "ready")
    QApplication.processEvents()
    now = 100.0
    monkeypatch.setattr(manga_window_module, "monotonic", lambda: now)
    window.toggle_auto_scroll()
    window._auto_scroll_tick()
    _assert_no_yellow_overlay(window)
    for _ in range(3):
        now += 7
        window._auto_scroll_tick()
        _assert_no_yellow_overlay(window)
        assert view.screen_boundary.isVisible()
        assert view.screen_boundary.geometry().right() < 24
    qtbot.waitUntil(view.screen_boundary.isHidden, timeout=2000)
    window._auto_scroll_tick()
    _assert_no_yellow_overlay(window)
    assert window.turn_countdown.isVisible()
