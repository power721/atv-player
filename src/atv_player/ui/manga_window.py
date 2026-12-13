"""漫画阅读窗口:消费漫画会话(条目 ``vod_tag: "manga"``,或章节解析出 ``pics://`` 图片页)。

章节就是播放列表里的一项,一章是一组图片页(``PlayItem.manga_pages``)。阅读进度只落
本地历史、不进多端同步(``PlayerController.report_manga_progress``)。
"""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPixmap,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from atv_player.controllers.player_controller import PlayerSession
from atv_player.episode_titles import playlist_item_display_title
from atv_player.ui.async_guard import AsyncGuardMixin
from atv_player.ui.icon_cache import load_icon
from atv_player.ui.manga_page_loader import MangaPageLoader
from atv_player.ui.theme import (
    build_combobox_popup_qss,
    build_combobox_qss,
    build_player_control_button_qss,
    build_player_list_qss,
    build_player_panel_qss,
    build_slider_qss,
    configure_flat_combobox,
    current_resolved_theme,
    current_theme_manager,
)
from atv_player.ui.window_chrome import ThemedWidgetWindowBase

logger = logging.getLogger(__name__)

READER_BACKGROUND = "#101216"
READER_TEXT = "#b0b8c7"
READER_ERROR_TEXT = "#ff8a80"
# 目标页没就绪时压在旧页底部的提示条底色。
READER_NOTICE_BACKGROUND = "rgba(16, 18, 22, 0.86)"
# 高宽比超过该值的图按"条漫"处理:适应宽度 + 纵向滚动,而不是整页塞进窗口。
_STRIP_ASPECT_RATIO = 2.2
# 缩放后的页按此高度纵向分块,避开窗口部件的高度上限(超长条漫一页可到几万像素)。
_TILE_HEIGHT = 4096
# 单页缩放后的像素总量上限(约 160MB 位图),超长条漫按此封顶缩放比例。
_MAX_SCALED_PIXELS = 40_000_000
_ZOOM_MIN = 0.25
_ZOOM_MAX = 4.0
_ZOOM_STEP = 1.25
_SCROLL_STEP_PIXELS = 120
# 条漫滚到头后继续滚动翻页:连发的小步滚动(触控板惯性、高速连滚)须在边缘停留满该时长
# 且累计滚过一格,免得惯性滑动刚到底就误翻。
_EDGE_TURN_DWELL_SECONDS = 0.4
_EDGE_TURN_NOTCH = 120
# 停顿之后单独滚来的一整格(鼠标滚轮)就是明确要翻页,立即翻,不必等上面的停留时间。
_EDGE_NOTCH_GAP_SECONDS = 0.08
# 整页可见时滚轮翻页的最小间隔(触控板一次滑动会连发很多小滚轮事件)。
_WHEEL_TURN_INTERVAL_SECONDS = 0.2
_TAP_DRAG_TOLERANCE = 6
# _pending_page 的哨兵:章节图片页还没拿到时表示"落在末页"。
_LAST_PAGE = -1
# 临近章末(还剩这么多页)就在后台解析下一章并预取它的前几页:章末再往后翻的"下一张"属于下一章。
_PREFETCH_CHAPTER_TAIL_PAGES = 2
_PREFETCH_CHAPTER_PAGES = 2
# 翻进正在预取的那一章时最多等预取这么久;超时(源站卡住)就自己再请求一次。
_PREFETCH_JOIN_TIMEOUT_SECONDS = 10.0

_MODE_AUTO = "auto"
_MODE_FIT_WINDOW = "fit_window"
_MODE_FIT_WIDTH = "fit_width"


def _reader_qss() -> str:
    return f"""
    QScrollArea, QWidget#mangaPageContent {{
        background: {READER_BACKGROUND};
        border: none;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 10px;
        margin: 4px 2px 4px 0;
    }}
    QScrollBar::handle:vertical {{
        background: rgba(255, 255, 255, 0.22);
        min-height: 32px;
        border-radius: 5px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: rgba(255, 255, 255, 0.42);
    }}
    QScrollBar::handle:vertical:disabled {{
        background: transparent;
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 10px;
        margin: 0 4px 2px 4px;
    }}
    QScrollBar::handle:horizontal {{
        background: rgba(255, 255, 255, 0.22);
        min-width: 32px;
        border-radius: 5px;
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
    }}
    QLabel {{
        background: transparent;
    }}
    """


def _notice_qss(failed: bool) -> str:
    color = READER_ERROR_TEXT if failed else READER_TEXT
    return f"color: {color}; background: {READER_NOTICE_BACKGROUND}; border-radius: 8px; padding: 4px 12px;"


class MangaPageView(QWidget):
    """阅读区:一页一张图,按阅读模式缩放后纵向分块显示。"""

    page_turn_requested = Signal(int)  # -1 上一页,+1 下一页
    chrome_toggle_requested = Signal()
    retry_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._image_key = 0
        self._tiles: list[QLabel] = []
        self._tiles_key: tuple[int, int] | None = None  # (image_key, 目标宽度) → 现有分块可复用
        self._mode = _MODE_AUTO
        self._zoom = 1.0
        self._failed = False
        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(80)
        self._relayout_timer.timeout.connect(self.relayout)
        self._edge_state: tuple[float, int] | None = None  # (首次抵达边缘的时刻, 累计滚轮量)
        self._last_wheel_turn_at = 0.0
        self._last_wheel_at = 0.0
        self._press_pos: QPoint | None = None

        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 竖滚动条常驻:视口宽度不随滚动条出现/消失而变,同一页不会"排好又重排"。
        # 不能滚动的页把手透明,看起来和没有滚动条一样。
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._scroll.setStyleSheet(_reader_qss())
        self._scroll.verticalScrollBar().setSingleStep(_SCROLL_STEP_PIXELS)
        self._content = QWidget()
        self._content.setObjectName("mangaPageContent")
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(0)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        self._status_label = QLabel("")
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setStyleSheet(f"color: {READER_TEXT}; font-size: 15px;")
        self._content_layout.addWidget(self._status_label)
        self._scroll.setWidget(self._content)
        self._viewport = self._scroll.viewport()
        self._viewport.installEventFilter(self)
        # 目标页还没就绪时旧页留在原位,只挂这条提示。它是视口的子控件,不随内容滚动。
        self._notice = QLabel("")
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setStyleSheet(_notice_qss(failed=False))
        self._notice.setParent(self._viewport)
        self._notice.hide()

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(self._scroll)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def zoom(self) -> float:
        return self._zoom

    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        self.relayout()

    def set_zoom(self, zoom: float) -> None:
        value = min(max(float(zoom), _ZOOM_MIN), _ZOOM_MAX)
        if math.isclose(value, self._zoom):
            return
        self._zoom = value
        self.relayout()

    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * _ZOOM_STEP)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / _ZOOM_STEP)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    def is_strip(self) -> bool:
        return self._is_strip(self._image)

    def set_image(self, image: QImage, *, bottom: bool = False) -> None:
        self._image = image
        self._image_key += 1
        self._failed = False
        self._edge_state = None
        self._notice.hide()
        self.relayout()
        # 滚动范围要等布局更新后才稳定,留到下一轮事件循环再滚;期间已经换了页的话就不滚了。
        image_key = self._image_key
        if bottom:
            # 往回翻:接在这一页的末尾,继续往上滚正好接着刚才读到的地方;横向仍从头开始。
            self._scroll.horizontalScrollBar().setValue(0)
            QTimer.singleShot(0, lambda: self._scroll_to(image_key, bottom=True))
        else:
            # 新页从头看:上一页可能停在滚动条底部,范围变化后 Qt 只做钳制不会归零。
            self._scroll_to_top()
            QTimer.singleShot(0, lambda: self._scroll_to(image_key, bottom=False))

    def clear(self) -> None:
        self._image = None
        self._tiles_key = None
        self._edge_state = None
        self._clear_tiles()
        self._notice.hide()
        self._content.setMinimumSize(0, 0)
        self._status_label.show()

    def set_status(self, text: str, *, failed: bool = False) -> None:
        """提示文字。没有可留的页时居中显示;旧页还留在原位时(目标页没就绪/加载失败)压在旧页底部,不闪白。"""
        self._failed = failed
        if self._image is None:
            self._notice.hide()
            self._status_label.setText(text)
            self._status_label.show()
            return
        self._status_label.hide()
        self._notice.setStyleSheet(_notice_qss(failed))
        self._notice.setText(text)
        self._notice.show()
        self._notice.raise_()
        self._place_notice()

    def _place_notice(self) -> None:
        if self._notice.isHidden():
            return
        self._notice.adjustSize()
        x = max(0, (self._viewport.width() - self._notice.width()) // 2)
        y = max(0, self._viewport.height() - self._notice.height() - 16)
        self._notice.move(x, y)

    def relayout(self) -> None:
        self._relayout_timer.stop()
        image = self._image
        if image is None:
            return
        viewport = self._scroll.viewport().size()
        if viewport.width() <= 0 or viewport.height() <= 0:
            return  # 窗口还没显示出来,等首次 Resize 再排
        # 竖滚动条常驻,视口宽度是稳定的,不必为"滚动条可能出现"预留。
        available_width = viewport.width()
        available_height = viewport.height()
        if self._is_strip(image):
            mode = _MODE_FIT_WIDTH if self._mode == _MODE_AUTO else self._mode
        else:
            mode = _MODE_FIT_WINDOW if self._mode == _MODE_AUTO else self._mode
        source_width = max(1, image.width())
        source_height = max(1, image.height())
        if mode == _MODE_FIT_WIDTH:
            scale = available_width / source_width
        else:
            scale = min(available_width / source_width, available_height / source_height)
        scale = min(max(scale, 0.01), 8.0) * self._zoom
        max_scale = math.sqrt(_MAX_SCALED_PIXELS / (source_width * source_height))
        scale = min(scale, max_scale)
        target_width = max(1, round(source_width * scale))
        if self._tiles_key != (self._image_key, target_width):
            self._tiles_key = (self._image_key, target_width)
            self._build_tiles(image, target_width)
        total_height = sum(tile.height() for tile in self._tiles)
        self._status_label.hide()
        self._content.setMinimumSize(target_width, total_height)

    def _is_strip(self, image: QImage | None) -> bool:
        if image is None or image.width() <= 0:
            return False
        return image.height() >= image.width() * _STRIP_ASPECT_RATIO

    def _build_tiles(self, image: QImage, target_width: int) -> None:
        self._clear_tiles()
        scale = target_width / max(1, image.width())
        source_height = image.height()
        total_height = max(1, round(source_height * scale))
        tile_count = max(1, math.ceil(total_height / _TILE_HEIGHT))
        top = 0
        for tile_index in range(tile_count):
            # 分块高度定在缩放后的坐标系里:各块严格不超过上限,合计恰为整页高度。
            tile_height = min(_TILE_HEIGHT, total_height - tile_index * _TILE_HEIGHT)
            bottom = source_height if tile_index == tile_count - 1 else min(source_height, round((tile_index + 1) * _TILE_HEIGHT / scale))
            source_rect = QRect(0, top, image.width(), bottom - top)
            # 只有一块时直接缩放原图,省掉一次整页拷贝(大页解码后有二三十 MB)。
            source = image if tile_count == 1 else image.copy(source_rect)
            scaled = source.scaled(
                target_width,
                tile_height,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            tile = QLabel()
            tile.setPixmap(QPixmap.fromImage(scaled))
            tile.setFixedSize(target_width, tile_height)
            self._content_layout.addWidget(tile)
            self._tiles.append(tile)
            top = bottom

    def _clear_tiles(self) -> None:
        for tile in self._tiles:
            self._content_layout.removeWidget(tile)
            tile.deleteLater()
        self._tiles = []

    def _scroll_to_top(self) -> None:
        self._scroll.verticalScrollBar().setValue(0)
        self._scroll.horizontalScrollBar().setValue(0)

    def _scroll_to(self, image_key: int, *, bottom: bool) -> None:
        if image_key != self._image_key:
            return
        if bottom:
            self._scroll.verticalScrollBar().setValue(self._scroll.verticalScrollBar().maximum())
        else:
            self._scroll_to_top()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt 虚函数命名
        if watched is self._viewport:
            event_type = event.type()
            if event_type == QEvent.Type.Resize:
                self._relayout_timer.start()
                self._place_notice()
            elif isinstance(event, QWheelEvent) and self._handle_edge_wheel(event):
                return True
            elif isinstance(event, QMouseEvent):
                if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                    self._press_pos = event.position().toPoint()
                elif (
                    event.type() == QEvent.Type.MouseButtonRelease
                    and event.button() == Qt.MouseButton.LeftButton
                    and self._press_pos is not None
                ):
                    pressed = self._press_pos
                    self._press_pos = None
                    released = event.position().toPoint()
                    if (released - pressed).manhattanLength() <= _TAP_DRAG_TOLERANCE:
                        self._handle_tap(released)
        return super().eventFilter(watched, event)

    def _handle_edge_wheel(self, event: QWheelEvent) -> bool:
        """滚轮翻页。返回 True 表示事件已消费。

        Qt 5.9 起滚轮事件不再向父控件传播,所以整页可见(滚动条无处可去)时也必须在这里翻页,
        不能指望父控件的 wheelEvent。
        """
        if self._image is None:
            return False
        delta = event.angleDelta().y()
        if delta == 0:
            return False
        scrollbar = self._scroll.verticalScrollBar()
        now = monotonic()
        # 停顿之后单独滚来的一整格:不是连发滚动的一部分。
        notch_arrived = now - self._last_wheel_at >= _EDGE_NOTCH_GAP_SECONDS and abs(delta) >= _EDGE_TURN_NOTCH
        self._last_wheel_at = now
        if scrollbar.maximum() <= 0:
            # 整页可见:滚轮直接翻页;触控板一次滑动连发的小事件按节流窗口合并成一次。
            if now - self._last_wheel_turn_at >= _WHEEL_TURN_INTERVAL_SECONDS:
                self._last_wheel_turn_at = now
                self.page_turn_requested.emit(1 if delta < 0 else -1)
            return True
        at_bottom = scrollbar.value() >= scrollbar.maximum()
        at_top = scrollbar.value() <= scrollbar.minimum()
        if not ((delta < 0 and at_bottom) or (delta > 0 and at_top)):
            self._edge_state = None
            return False
        if notch_arrived:
            # 鼠标滚轮到底后再滚一格就是要翻页:立即翻,不等下面的停留时间。
            self._edge_state = None
            self.page_turn_requested.emit(1 if delta < 0 else -1)
            return True
        since, accumulated = self._edge_state or (now, 0)
        accumulated += abs(delta)
        if now - since >= _EDGE_TURN_DWELL_SECONDS and accumulated >= _EDGE_TURN_NOTCH:
            self._edge_state = None
            self.page_turn_requested.emit(1 if delta < 0 else -1)
        else:
            self._edge_state = (since, accumulated)
        return True

    def _handle_tap(self, position: QPoint) -> None:
        if self._failed:
            # 目标页没加载出来(旧页还留在原位或整页是失败提示):点一下重试。
            self.retry_requested.emit()
            return
        if self._image is None:
            return
        x = position.x()
        width = max(1, self._viewport.width())
        if x < width / 3:
            self.page_turn_requested.emit(-1)
        elif x > width * 2 / 3:
            self.page_turn_requested.emit(1)
        else:
            self.chrome_toggle_requested.emit()

    def sizeHint(self) -> QSize:
        return QSize(640, 900)


class _MangaWindowSignals(QObject):
    chapter_loaded = Signal(int, int, str)  # 加载令牌, 章节下标, 错误信息(空=成功)
    chapter_prefetched = Signal(int, int, str)  # 发起时的章节令牌, 被预取的章节下标, 错误信息(空=成功)


class _ChapterPrefetch:
    """一次"预取下一章"的后台解析;翻进这一章时可等它完成再复用结果,不必重复请求源站。"""

    __slots__ = ("token", "done", "error")

    def __init__(self, token: int) -> None:
        self.token = token
        self.done = threading.Event()
        self.error = ""


class MangaWindow(ThemedWidgetWindowBase, AsyncGuardMixin):
    """漫画阅读窗口。与播放窗口同款生命周期:回主界面只是隐藏并保留会话,再次进入直接续读。"""

    closed_to_main = Signal()

    def __init__(
        self,
        controller,
        config=None,
        save_config=None,
        *,
        page_loader: MangaPageLoader | None = None,
    ) -> None:
        super().__init__(title="alist-tvbox 漫画", allow_minimize=True, allow_maximize=True, resizable=True)
        self._init_async_guard()
        self.controller = controller
        self.config = config
        self._save_config = save_config or (lambda: None)
        self._quit_requested = False
        self.session: PlayerSession | None = None
        self.current_index = 0
        self._page_index = 0
        self._page_count = 0
        self._pages: list[str] = []
        self._page_headers: dict[str, str] = {}
        self._pending_page = 0
        self._chapter_token = 0
        self._anchor_bottom = False
        # 在途/刚完成的"下一章预取",按章节下标:翻进同一章时等它,不重复请求源站。
        self._chapter_prefetches: dict[int, _ChapterPrefetch] = {}
        # 本章内预取失败过的章节:不在每次翻页时反复重试,换章后清空。
        self._prefetch_skipped: set[int] = set()
        self._chrome_visible = True
        self._updating_volume_combo = False
        # 进全屏之前是不是最大化:退出全屏时回到原样,而不是掉回默认尺寸。
        self._maximized_before_fullscreen = False
        self._signals = _MangaWindowSignals()
        self._connect_async_signal(self._signals.chapter_loaded, self._handle_chapter_loaded)
        self._connect_async_signal(self._signals.chapter_prefetched, self._handle_chapter_prefetched)
        self._page_loader = page_loader or MangaPageLoader()
        self._connect_async_signal(self._page_loader.loaded, self._handle_page_loaded)
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(600)
        self._progress_timer.setSingleShot(True)
        self._progress_timer.timeout.connect(self._report_progress)
        self._build_ui()
        self._install_shortcuts()
        self.resize(1240, 860)
        # 阅读窗口一打开就最大化:漫画页在默认尺寸下看不清。状态在显示之前就置好,
        # 首帧即最大化,不会先弹出小窗再跳大;用户手动还原后,本次阅读期间不再强制。
        self.setWindowState(Qt.WindowState.WindowMaximized)

    # ── UI 搭建 ───────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        # 右上角"返回主窗口":打开阅读时主窗口是隐藏的,这是最直接的回去入口。
        self._icons_dir = Path(__file__).resolve().parent.parent / "icons"
        self.title_bar_return_button = QPushButton("", self.title_bar())
        self.title_bar_return_button.setObjectName("customTitleBarReturnButton")
        self.title_bar_return_button.setIcon(load_icon(self._icons_dir / "home.svg"))
        self.title_bar_return_button.setIconSize(QSize(16, 16))
        self.title_bar_return_button.setToolTip("返回主窗口 (Esc)")
        self.title_bar_return_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title_bar_return_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.title_bar_return_button.clicked.connect(self._return_to_main)
        self.title_bar().set_extra_action_buttons([self.title_bar_return_button])

        self.page_view = MangaPageView()
        self.page_view.page_turn_requested.connect(self._turn_page)
        self.page_view.chrome_toggle_requested.connect(self.toggle_chrome)
        self.page_view.retry_requested.connect(self._retry_current_page)

        self.bottom_bar = QWidget()
        self.bottom_bar.setObjectName("mangaBottomBar")
        self.prev_chapter_button = QPushButton("上一章")
        self.prev_page_button = QPushButton("上一页")
        self.page_slider = QSlider(Qt.Orientation.Horizontal)
        self.page_slider.setPageStep(1)
        self.page_label = QLabel("— / —")
        self.next_page_button = QPushButton("下一页")
        self.next_chapter_button = QPushButton("下一章")
        self.mode_combo = QComboBox()
        self.mode_combo.setToolTip("阅读模式:自动(条漫适应宽度、单页适应窗口)/ 适应窗口 / 适应宽度")
        self.mode_combo.addItem("自动", _MODE_AUTO)
        self.mode_combo.addItem("适应窗口", _MODE_FIT_WINDOW)
        self.mode_combo.addItem("适应宽度", _MODE_FIT_WIDTH)
        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setToolTip("缩小 (-)")
        self.zoom_label = QLabel("100%")
        self.zoom_in_button = QPushButton("+")
        self.zoom_in_button.setToolTip("放大 (+)")
        for button in (
            self.prev_chapter_button,
            self.prev_page_button,
            self.next_page_button,
            self.next_chapter_button,
            self.zoom_out_button,
            self.zoom_in_button,
        ):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            # 快捷键归窗口(空格/方向键翻页),按钮不抢键盘焦点。
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.page_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mode_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.prev_chapter_button.clicked.connect(lambda: self._turn_chapter(-1))
        self.prev_page_button.clicked.connect(lambda: self._turn_page(-1))
        self.next_page_button.clicked.connect(lambda: self._turn_page(1))
        self.next_chapter_button.clicked.connect(lambda: self._turn_chapter(1))
        self.page_slider.valueChanged.connect(self._on_page_slider_changed)
        self.mode_combo.currentIndexChanged.connect(
            lambda _index: self.page_view.set_mode(str(self.mode_combo.currentData()))
        )
        self.zoom_out_button.clicked.connect(self._change_zoom(self.page_view.zoom_out))
        self.zoom_in_button.clicked.connect(self._change_zoom(self.page_view.zoom_in))
        bar_layout = QHBoxLayout(self.bottom_bar)
        bar_layout.setContentsMargins(12, 8, 12, 8)
        bar_layout.setSpacing(8)
        for widget in (self.prev_chapter_button, self.prev_page_button):
            bar_layout.addWidget(widget)
        bar_layout.addWidget(self.page_slider, 1)
        bar_layout.addWidget(self.page_label)
        for widget in (self.next_page_button, self.next_chapter_button, self.mode_combo):
            bar_layout.addWidget(widget)
        bar_layout.addWidget(self.zoom_out_button)
        bar_layout.addWidget(self.zoom_label)
        bar_layout.addWidget(self.zoom_in_button)

        reading_area = QWidget()
        reading_layout = QVBoxLayout(reading_area)
        reading_layout.setContentsMargins(0, 0, 0, 0)
        reading_layout.setSpacing(0)
        reading_layout.addWidget(self.page_view, 1)
        reading_layout.addWidget(self.bottom_bar)

        self.sidebar = QFrame()
        self.sidebar.setObjectName("mangaSidebar")
        self.sidebar.setMinimumWidth(220)
        self.sidebar.setMaximumWidth(440)
        self.title_label = QLabel("")
        self.title_label.setWordWrap(True)
        self.volume_combo = QComboBox()
        self.volume_combo.setVisible(False)
        self.volume_combo.currentIndexChanged.connect(self._on_volume_changed)
        self.chapter_list = QListWidget()
        self.chapter_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.chapter_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.chapter_list.setUniformItemSizes(True)
        self.chapter_list.itemClicked.connect(self._on_chapter_clicked)
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(12, 12, 12, 12)
        sidebar_layout.setSpacing(8)
        sidebar_layout.addWidget(self.title_label)
        sidebar_layout.addWidget(self.volume_combo)
        sidebar_layout.addWidget(self.chapter_list, 1)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(reading_area)
        self.splitter.addWidget(self.sidebar)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([920, 320])

        layout = self.content_layout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.splitter, 1)
        self._apply_theme()

    def _install_shortcuts(self) -> None:
        # 窗口级快捷键优先于控件:按钮/滑块已设 NoFocus,方向键与空格恒为翻页。
        bindings = (
            ("Left", lambda: self._turn_page(-1)),
            ("PageUp", lambda: self._turn_page(-1)),
            ("Backspace", lambda: self._turn_page(-1)),
            ("Right", lambda: self._turn_page(1)),
            ("PageDown", lambda: self._turn_page(1)),
            ("Space", lambda: self._turn_page(1)),
            ("Home", lambda: self._turn_page_to(0)),
            ("End", lambda: self._turn_page_to(self._page_count - 1)),
            ("Ctrl+Left", lambda: self._turn_chapter(-1)),
            ("Ctrl+Right", lambda: self._turn_chapter(1)),
            ("+", self._change_zoom(self.page_view.zoom_in)),
            ("=", self._change_zoom(self.page_view.zoom_in)),
            ("-", self._change_zoom(self.page_view.zoom_out)),
            ("_", self._change_zoom(self.page_view.zoom_out)),
            ("0", self._change_zoom(self.page_view.reset_zoom)),
            ("F11", self.toggle_fullscreen),
            ("Esc", self._handle_escape),
        )
        for sequence, handler in bindings:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(handler)

    def _apply_theme(self) -> None:
        manager = current_theme_manager()
        theme = current_resolved_theme()
        tokens = manager.tokens_for(theme)
        player_tokens = manager.player_tokens_for(theme)
        self.refresh_window_chrome()
        self.sidebar.setStyleSheet(build_player_panel_qss(tokens))
        self.chapter_list.setStyleSheet(build_player_list_qss(tokens))
        sidebar_combo_qss = build_combobox_qss(tokens)
        sidebar_popup_qss = build_combobox_popup_qss(
            background=tokens.menu_bg,
            text_color=tokens.text_primary,
            border_color=tokens.input_border,
            hover_bg=tokens.menu_hover_bg,
            selected_bg=tokens.menu_selected_bg,
        )
        self.volume_combo.setStyleSheet(sidebar_combo_qss)
        self.volume_combo.view().setStyleSheet(sidebar_popup_qss)
        configure_flat_combobox(
            self.volume_combo,
            text_color=tokens.text_primary,
            disabled_text_color=tokens.text_secondary,
            arrow_color=tokens.text_secondary,
            border_color="transparent",
            field_bg=tokens.input_bg,
            hover_field_bg=tokens.input_bg,
            hover_border_color=tokens.input_hover_border,
            focus_border_color=tokens.input_focus_ring,
            height=34,
        )
        # 底栏贴着深色阅读区,沿用播放器控制栏的沉浸配色。
        control_qss = build_player_control_button_qss(player_tokens)
        self.bottom_bar.setStyleSheet(
            f"QWidget#mangaBottomBar {{ background: {player_tokens.player_controls_bg}; }}\n"
            f"QLabel {{ color: {player_tokens.player_text_on_dark}; background: transparent; }}\n"
            f"QComboBox {{ color: {player_tokens.player_text_on_dark}; background: transparent; }}\n"
            f"{control_qss}\n"
            f"{build_slider_qss(player_tokens)}"
        )
        control_combo_qss = build_combobox_qss(
            tokens,
            border_radius=12,
            min_height=28,
            horizontal_padding=4,
            indicator_padding=18,
            drop_down_width=16,
            field_bg="transparent",
            drop_down_bg="transparent",
            text_color=player_tokens.player_text_on_dark,
            hover_field_bg=player_tokens.player_button_bg,
            hover_drop_down_bg=player_tokens.player_button_bg,
            disabled_field_bg=player_tokens.player_button_pressed_bg,
            disabled_drop_down_bg=player_tokens.player_button_pressed_bg,
            disabled_text_color=player_tokens.player_button_border,
            border_color="transparent",
            hover_border_color="transparent",
            focus_border_color=tokens.accent,
        )
        control_popup_qss = build_combobox_popup_qss(
            background=player_tokens.player_button_bg,
            text_color=player_tokens.player_text_on_dark,
            border_color=player_tokens.player_button_border,
            hover_bg=player_tokens.player_button_hover_bg,
            selected_bg=player_tokens.player_button_hover_bg,
        )
        self.mode_combo.setStyleSheet(control_combo_qss)
        self.mode_combo.view().setStyleSheet(control_popup_qss)
        configure_flat_combobox(
            self.mode_combo,
            text_color=player_tokens.player_text_on_dark,
            disabled_text_color=player_tokens.player_button_border,
            arrow_color=tokens.text_secondary,
            disabled_arrow_color=player_tokens.player_button_border,
            border_color=player_tokens.player_button_border,
            field_bg="transparent",
            hover_field_bg=player_tokens.player_button_bg,
            disabled_field_bg=player_tokens.player_button_pressed_bg,
            hover_border_color="transparent",
            focus_border_color=tokens.accent,
            disabled_border_color="transparent",
            border_radius=12,
            left_padding=4,
            indicator_padding=18,
            drop_down_width=16,
            height=28,
        )

    # ── 会话 ──────────────────────────────────────────────────────────────

    def open_session(self, session: PlayerSession) -> None:
        self._flush_progress()
        self._chapter_token += 1
        self.session = session
        self.current_index = 0
        self._pages = []
        self._page_count = 0
        self._page_index = 0
        self._pending_page = 0
        # 换了会话:旧会话的在途预取结果按令牌丢弃,这里只需清掉登记。
        self._chapter_prefetches.clear()
        self._prefetch_skipped.clear()
        self._progress_timer.stop()
        title = str(getattr(getattr(session, "vod", None), "vod_name", "") or "").strip()
        self.title_label.setText(title or str(getattr(session, "initial_vod_name", "") or ""))
        self._render_volumes()
        self._render_chapters()
        if session.is_placeholder or not session.playlist:
            self.page_view.clear()
            self.page_view.set_status(str(getattr(session, "initial_log_message", "") or "正在加载详情…"))
            self._update_controls()
            return
        start_index = min(max(0, int(session.start_index)), len(session.playlist) - 1)
        # start_position_seconds 在漫画会话里就是续读页下标(PlayerController.report_manga_progress)。
        self._load_chapter(start_index, max(0, int(session.start_position_seconds)))

    def _render_volumes(self) -> None:
        session = self.session
        playlists = list(getattr(session, "playlists", None) or []) if session is not None else []
        combo = self.volume_combo
        self._updating_volume_combo = True
        try:
            combo.clear()
            for playlist_index, playlist in enumerate(playlists):
                first = playlist[0] if playlist else None
                label = str(getattr(first, "play_source", "") or "").strip() or f"卷 {playlist_index + 1}"
                combo.addItem(label, playlist_index)
            combo.setVisible(len(playlists) > 1)
            combo.setCurrentIndex(max(0, int(getattr(session, "playlist_index", 0) or 0)))
        finally:
            self._updating_volume_combo = False

    def _render_chapters(self) -> None:
        session = self.session
        self.chapter_list.clear()
        for item in session.playlist if session is not None else []:
            self.chapter_list.addItem(QListWidgetItem(playlist_item_display_title(item, "original") or "—"))
        self._highlight_chapter()

    def _highlight_chapter(self) -> None:
        self.chapter_list.setCurrentRow(self.current_index)
        if 0 <= self.current_index < self.chapter_list.count():
            self.chapter_list.scrollToItem(self.chapter_list.item(self.current_index))

    def _on_chapter_clicked(self, item: QListWidgetItem) -> None:
        row = self.chapter_list.row(item)
        if row >= 0 and (row != self.current_index or not self._pages):
            self._load_chapter(row, 0)

    def _on_volume_changed(self, index: int) -> None:
        session = self.session
        if self._updating_volume_combo or session is None:
            return
        if not (0 <= index < len(session.playlists)):
            return
        session.playlist_index = index
        session.playlist = session.playlists[index]
        # 同步分组坐标,续读才能回到同一卷(与播放窗口切线路的坐标口径一致)。
        _, _, flat_to_pair = self.controller._flatten_source_groups(session.source_groups)
        source_group_index, source_index = flat_to_pair.get(index, (0, 0))
        session.source_group_index = source_group_index
        session.source_index = source_index
        self._render_chapters()
        self._load_chapter(0, 0)

    def _load_chapter(self, index: int, page: int = 0) -> None:
        session = self.session
        if session is None or not (0 <= index < len(session.playlist)):
            return
        self._flush_progress()
        item = session.playlist[index]
        self.current_index = index
        self._pending_page = int(page)
        # 章末预取可能正在后台解析这一章:认领它(取走登记),稍后复用结果,不重复请求源站。
        # 只认当前阅读上下文发起的预取,所以要在下面自增章节令牌之前比较。
        pending = self._chapter_prefetches.pop(index, None)
        if pending is not None and pending.token != self._chapter_token:
            pending = None  # 是更早的阅读上下文留下的,不拿来当这一章的结果
        self._chapter_token += 1
        self._pages = []
        self._page_count = 0
        self._page_index = 0
        self._prefetch_skipped.clear()
        self._highlight_chapter()
        if item.manga_pages:
            self._show_pages(item)
            return
        token = self._chapter_token
        self.page_view.clear()
        self.page_view.set_status("正在加载章节…")
        self._update_controls()

        def run() -> None:
            error = ""
            try:
                if pending is not None and pending.done.wait(_PREFETCH_JOIN_TIMEOUT_SECONDS):
                    error = pending.error
                elif session.playback_loader is not None:
                    # 没有预取,或预取卡住太久(源站无响应):自己请求。
                    session.playback_loader(item)
            except Exception as exc:  # noqa: BLE001 - 失败原因原样带回界面
                error = str(exc) or exc.__class__.__name__
            if self._can_deliver_async_result():
                self._signals.chapter_loaded.emit(token, index, error)

        threading.Thread(target=run, daemon=True, name="manga-chapter-load").start()

    def _handle_chapter_loaded(self, token: int, index: int, error: str) -> None:
        if token != self._chapter_token:
            return
        session = self.session
        if session is None or not (0 <= index < len(session.playlist)):
            return
        item = session.playlist[index]
        if error:
            logger.info("Manga chapter load failed plugin=%s vod_id=%s error=%s", session.source_key, item.vod_id, error)
            self.page_view.set_status(f"章节加载失败: {error}", failed=True)
            return
        if not item.manga_pages:
            self.page_view.set_status("该章节没有返回漫画图片", failed=True)
            return
        self._show_pages(item)

    def _show_pages(self, item) -> None:
        self._pages = list(item.manga_pages)
        self._page_headers = dict(item.headers or {})
        self._page_count = len(self._pages)
        # _LAST_PAGE = 接在末页(往回翻越过章首);续读页越界(章节更新后页数变少)也落在末页。
        page = self._page_count - 1 if self._pending_page < 0 else min(self._pending_page, self._page_count - 1)
        self._set_page(page, report=False, bottom=self._pending_page < 0)
        self._report_progress()

    # ── 翻页 ──────────────────────────────────────────────────────────────

    def _turn_page(self, direction: int) -> None:
        if not self._pages:
            return
        target = self._page_index + (1 if direction > 0 else -1)
        if 0 <= target < self._page_count:
            self._set_page(target, bottom=direction < 0)
        elif direction > 0:
            self._turn_chapter(1)
        elif self.current_index > 0:
            # 往回翻越过章首:接在上一章的末页,而不是把读者丢回上一章开头。
            self._load_chapter(self.current_index - 1, _LAST_PAGE)

    def _turn_page_to(self, index: int) -> None:
        if self._pages:
            self._set_page(index)

    def _turn_chapter(self, direction: int) -> None:
        session = self.session
        if session is None:
            return
        target = self.current_index + (1 if direction > 0 else -1)
        if 0 <= target < len(session.playlist):
            self._load_chapter(target, 0)

    def _on_page_slider_changed(self, value: int) -> None:
        if self._pages and value != self._page_index:
            self._set_page(value)

    def _set_page(self, index: int, *, report: bool = True, bottom: bool = False) -> None:
        if not self._pages:
            return
        index = min(max(0, int(index)), self._page_count - 1)
        self._page_index = index
        # 这一页显示时停在哪头(往回翻落在末尾);图还没到时记着,等图到了再按它落位。
        self._anchor_bottom = bottom
        # 先作废还没开始的旧预取:读者已经翻走了,那些页不用再下,也别让它们占着下载线程。
        self._page_loader.discard_prefetches()
        self._request_page(index)
        image = self._page_loader.cached_image(self._pages[index])
        if image is None:
            # 目标页还没解码好:旧页留在原位,只挂一条提示;图片到了原位换上,不闪白。
            self.page_view.set_status("加载中…")
        else:
            self.page_view.set_image(image, bottom=bottom)
        # 相邻页后台预取(下一页排最前),翻到时直接命中。
        for offset in (1, -1, 2, 3):
            if 0 <= index + offset < self._page_count:
                self._request_page(index + offset, prefetch=True)
        self._prefetch_next_chapter()
        self._update_controls()
        if report:
            self._schedule_progress()

    def _request_page(self, index: int, *, prefetch: bool = False) -> None:
        url = self._pages[index]
        # 已排上队/在途的等它的结果;已解码的在加载器内存里,翻到时直接命中。
        # 加载失败或被内存淘汰的页不算"请求过":再翻到时会重新请求,不会一直停在加载中。
        if self._page_loader.is_pending(url) or self._page_loader.cached_image(url) is not None:
            return
        self._page_loader.request(0, url, self._page_headers, prefetch=prefetch)

    def _handle_page_loaded(self, _token: int, url: str, image: QImage | None) -> None:
        if not self._pages or self._pages[self._page_index] != url:
            return  # 预取或已翻走的页;预取到的图已在加载器内存里,翻到时直接命中
        if image is None:
            self.page_view.set_status("图片加载失败,点击重试", failed=True)
            return
        self.page_view.set_image(image, bottom=self._anchor_bottom)

    def _retry_current_page(self) -> None:
        if self._pages:
            self._set_page(self._page_index, report=False)

    def _prefetch_next_chapter(self) -> None:
        """临近章末时提前备好"下一张图片"——它属于下一章:先在后台解析下一章的图片列表,再预取它的前几页。"""
        session = self.session
        if session is None or not self._pages:
            return
        target = self.current_index + 1
        if not (0 <= target < len(session.playlist)):
            return
        if self._page_index + _PREFETCH_CHAPTER_TAIL_PAGES < self._page_count:
            return  # 离章末还远
        item = session.playlist[target]
        if item.manga_pages:
            self._prefetch_pages(item)
            return
        if target in self._chapter_prefetches or target in self._prefetch_skipped or session.playback_loader is None:
            return
        pending = _ChapterPrefetch(self._chapter_token)
        self._chapter_prefetches[target] = pending

        def run() -> None:
            try:
                session.playback_loader(item)
            except Exception as exc:  # noqa: BLE001 - 预取失败不打扰阅读,真翻到那一章时会重新请求
                pending.error = str(exc) or exc.__class__.__name__
            pending.done.set()
            if self._can_deliver_async_result():
                self._signals.chapter_prefetched.emit(pending.token, target, pending.error)

        threading.Thread(target=run, daemon=True, name="manga-chapter-prefetch").start()

    def _handle_chapter_prefetched(self, token: int, index: int, error: str) -> None:
        pending = self._chapter_prefetches.get(index)
        if pending is None or pending.token != token:
            return  # 已被 _load_chapter 认领,或登记的已不是这一次
        del self._chapter_prefetches[index]
        session = self.session
        if error:
            logger.info(
                "Manga chapter prefetch failed plugin=%s vod_id=%s error=%s",
                getattr(session, "source_key", ""),
                session.playlist[index].vod_id if session is not None and 0 <= index < len(session.playlist) else "",
                error,
            )
            self._prefetch_skipped.add(index)  # 本章内不再反复重试;翻过去时按普通加载重新请求
            return
        if session is None or index != self.current_index + 1:
            return  # 读者已经离开章末:图片列表已解析好,页等真正翻过去再取
        self._prefetch_pages(session.playlist[index])

    def _prefetch_pages(self, item) -> None:
        headers = dict(item.headers or {})
        for url in list(item.manga_pages)[:_PREFETCH_CHAPTER_PAGES]:
            if not self._page_loader.is_pending(url) and self._page_loader.cached_image(url) is None:
                self._page_loader.request(0, url, headers, prefetch=True)

    def _update_controls(self) -> None:
        session = self.session
        chapter_count = len(session.playlist) if session is not None else 0
        has_pages = self._page_count > 0
        self.page_label.setText(f"{self._page_index + 1} / {self._page_count}" if has_pages else "— / —")
        self.page_slider.blockSignals(True)
        try:
            self.page_slider.setRange(0, max(0, self._page_count - 1))
            self.page_slider.setValue(self._page_index)
            self.page_slider.setEnabled(has_pages)
        finally:
            self.page_slider.blockSignals(False)
        self.prev_page_button.setEnabled(has_pages and (self._page_index > 0 or self.current_index > 0))
        self.next_page_button.setEnabled(
            has_pages and (self._page_index + 1 < self._page_count or self.current_index + 1 < chapter_count)
        )
        self.prev_chapter_button.setEnabled(self.current_index > 0)
        self.next_chapter_button.setEnabled(self.current_index + 1 < chapter_count)
        self.zoom_label.setText(f"{round(self.page_view.zoom * 100)}%")
        self.setWindowTitle(self._window_title())

    def _window_title(self) -> str:
        session = self.session
        if session is None:
            return "alist-tvbox 漫画"
        parts = [str(getattr(getattr(session, "vod", None), "vod_name", "") or "").strip()]
        if 0 <= self.current_index < len(session.playlist):
            parts.append(playlist_item_display_title(session.playlist[self.current_index], "original"))
        if self._page_count:
            parts.append(f"{self._page_index + 1}/{self._page_count}")
        parts.append("alist-tvbox 漫画")
        return " · ".join(part for part in parts if part)

    def _change_zoom(self, handler):
        def run() -> None:
            handler()
            self.zoom_label.setText(f"{round(self.page_view.zoom * 100)}%")

        return run

    # ── 界面显隐 ──────────────────────────────────────────────────────────

    def toggle_chrome(self) -> None:
        self._set_chrome_visible(not self._chrome_visible)

    def _set_chrome_visible(self, visible: bool) -> None:
        self._chrome_visible = visible
        self.sidebar.setVisible(visible)
        self.bottom_bar.setVisible(visible)
        self.set_title_bar_visible(visible)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._exit_fullscreen()
            return
        self._maximized_before_fullscreen = self.isMaximized()
        self.showFullScreen()
        self._set_chrome_visible(False)

    def _exit_fullscreen(self) -> None:
        # 回到进全屏之前的样子:窗口默认是最大化的,退出全屏不能掉回默认尺寸。
        if self._maximized_before_fullscreen:
            self.showMaximized()
        else:
            self.showNormal()
        self._set_chrome_visible(True)

    def _handle_escape(self) -> None:
        if self.isFullScreen():
            self._exit_fullscreen()
            return
        if not self._chrome_visible:
            self._set_chrome_visible(True)
            return
        self._return_to_main()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 虚函数命名
        super().showEvent(event)
        # 每次显示重刷主题:窗口可能是在设置里切换深浅色之后才再次进入的。
        self._apply_theme()
        QTimer.singleShot(0, self.page_view.relayout)

    # ── 进度(只落本地,不同步) ────────────────────────────────────────────

    def _schedule_progress(self) -> None:
        self._progress_timer.start()

    def _flush_progress(self) -> None:
        self._progress_timer.stop()
        self._report_progress()

    def _report_progress(self) -> None:
        self._progress_timer.stop()
        session = self.session
        if session is None or not self._pages or not (0 <= self.current_index < len(session.playlist)):
            return
        try:
            self.controller.report_manga_progress(session, self.current_index, self._page_index, self._page_count)
        except Exception:  # noqa: BLE001 - 记录续读位置失败不该影响阅读
            logger.exception("Manga progress report failed vod_id=%s", getattr(getattr(session, "vod", None), "vod_id", ""))

    def show_error(self, message: str) -> None:
        """宿主把"详情加载失败/会话打开失败"送进阅读窗口(主窗口此时是隐藏的)。"""
        self.page_view.set_status(str(message or ""), failed=True)

    # ── 关闭/返回 ─────────────────────────────────────────────────────────

    def _return_to_main(self) -> None:
        self._flush_progress()
        # 作废在途的章节请求,迟到的章节结果不再落到界面上。
        self._chapter_token += 1
        if self.config is not None:
            self.config.last_active_window = "main"
        self.hide()
        self.closed_to_main.emit()

    def _shutdown(self) -> None:
        self._chapter_token += 1
        self._progress_timer.stop()
        shutdown = getattr(self._page_loader, "shutdown", None)
        if callable(shutdown):
            shutdown()

    def close(self) -> bool:
        # 返回主界面时窗口与阅读位置都保留;只有真正关闭才通知宿主清掉引用。
        if not self._quit_requested and self.session is None:
            on_window_closed = getattr(self, "_on_window_closed", None)
            if callable(on_window_closed):
                on_window_closed()
        return super().close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt 虚函数命名
        if not self._quit_requested and self.session is not None:
            event.ignore()
            self._return_to_main()
            return
        self._deactivate_async_guard()
        self._flush_progress()
        self._shutdown()
        if self.config is not None:
            self.config.last_active_window = "main"
            self._save_config()
            self.closed_to_main.emit()
        super().closeEvent(event)
