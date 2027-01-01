"""漫画阅读窗口:消费漫画会话(条目 ``vod_tag: "manga"``,或章节解析出 ``pics://`` 图片页)。

章节就是播放列表里的一项,一章是一组图片页(``PlayItem.manga_pages``)。阅读进度只落
本地历史、不进多端同步(``PlayerController.report_manga_progress``)。
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from PIL import Image
from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QRect,
    QSize,
    QStandardPaths,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QActionGroup,
    QCloseEvent,
    QColor,
    QContextMenuEvent,
    QIcon,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPixmap,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from atv_player.controllers.player_controller import PlayerSession
from atv_player.episode_titles import playlist_item_display_title
from atv_player.manga_library import (
    cached_chapter,
    chapter_digest,
    chapter_key,
    read_chapters,
    reading_preferences,
    remember_chapter,
    work_key,
)
from atv_player.models import HistoryRecord
from atv_player.ui.async_guard import AsyncGuardMixin
from atv_player.ui.help_dialog import ShortcutHelpDialog, show_shortcut_help_dialog
from atv_player.ui.icon_cache import load_icon, tint_icon
from atv_player.ui.manga_page_loader import (
    MAX_LOOKAHEAD_PAGES,
    MangaPageLoader,
    is_cache_reference,
    page_cache_key,
)
from atv_player.ui.poster_loader import _decode_image_from_bytes
from atv_player.ui.progress_slider import ProgressSlider
from atv_player.ui.theme import (
    build_combobox_popup_qss,
    build_combobox_qss,
    build_player_control_button_qss,
    build_player_list_qss,
    build_player_panel_qss,
    build_player_text_panel_qss,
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


@dataclass(frozen=True)
class _ReaderPalette:
    """阅读区一套配色:背景色换了,压在上面的状态文字、提示条、滚动条把手要跟着换,否则读不清。"""

    background: str
    text: str
    error: str
    notice_background: str
    scrollbar_handle: str
    scrollbar_handle_hover: str


_DARK_PALETTE = _ReaderPalette(
    background=READER_BACKGROUND,
    text=READER_TEXT,
    error=READER_ERROR_TEXT,
    notice_background=READER_NOTICE_BACKGROUND,
    scrollbar_handle="rgba(255, 255, 255, 0.22)",
    scrollbar_handle_hover="rgba(255, 255, 255, 0.42)",
)
# 阅读区背景色。深色是应用一贯的阅读底色;黑色看黑边页最沉浸;白色/灰色给白底的扫描页,四周不至于对比过强。
_READER_PALETTES = {
    "dark": _DARK_PALETTE,
    "black": _ReaderPalette(
        background="#000000",
        text=READER_TEXT,
        error=READER_ERROR_TEXT,
        notice_background="rgba(0, 0, 0, 0.86)",
        scrollbar_handle="rgba(255, 255, 255, 0.22)",
        scrollbar_handle_hover="rgba(255, 255, 255, 0.42)",
    ),
    "white": _ReaderPalette(
        background="#ffffff",
        text="#4a5160",
        error="#c62828",
        notice_background="rgba(255, 255, 255, 0.86)",
        scrollbar_handle="rgba(0, 0, 0, 0.22)",
        scrollbar_handle_hover="rgba(0, 0, 0, 0.42)",
    ),
    "gray": _ReaderPalette(
        background="#7f7f7f",
        text="#1c2028",
        error="#8b1a1a",
        notice_background="rgba(255, 255, 255, 0.86)",
        scrollbar_handle="rgba(0, 0, 0, 0.22)",
        scrollbar_handle_hover="rgba(0, 0, 0, 0.42)",
    ),
}
_READER_BACKGROUND_LABELS = (("深色", "dark"), ("黑色", "black"), ("白色", "white"), ("灰色", "gray"))
_READER_DEFAULT_BACKGROUND = "dark"
# 亮度档(百分比):在画面上压一层黑色遮罩,只压画面,不动系统亮度。
_READER_BRIGHTNESS_LEVELS = (100, 80, 60, 40, 20)
# "保存图片…":另存对话框的格式与写盘参数(质量 -1 = 该格式默认)。没列出的扩展名交给 QImage 按扩展名自己认。
_IMAGE_SAVE_FILTER = "PNG 图片 (*.png);;JPEG 图片 (*.jpg *.jpeg);;WebP 图片 (*.webp)"
_IMAGE_SAVE_FORMATS = {".png": ("PNG", -1), ".jpg": ("JPEG", 95), ".jpeg": ("JPEG", 95), ".webp": ("WEBP", 90)}
_IMAGE_SAVE_SUFFIX_OF_FILTER = (("JPEG", ".jpg"), ("WebP", ".webp"), ("PNG", ".png"))
# Windows 文件名里不能出现的字符(其它平台也都不能有斜杠),统一换成下划线。
_UNSAFE_FILE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _prompt_save_path(parent: QWidget, default_path: str) -> tuple[str, str]:
    """另存为对话框。单独成函数是为了测试能替换:直接给 PySide6 类的类属性赋值不生效。"""
    return QFileDialog.getSaveFileName(parent, "保存图片", default_path, _IMAGE_SAVE_FILTER)


def _safe_file_stem(text: str) -> str:
    cleaned = _UNSAFE_FILE_NAME_CHARS.sub("_", text).strip().rstrip(".")
    return cleaned[:120] or "漫画"


def _ensure_image_suffix(path: str, selected_filter: str) -> str:
    """没写扩展名就按对话框里选中的格式补上;写了的保持原样。"""
    if Path(path).suffix:
        return path
    for keyword, suffix in _IMAGE_SAVE_SUFFIX_OF_FILTER:
        if keyword in selected_filter:
            return f"{path}{suffix}"
    return f"{path}.png"


# 高宽比超过该值的图按"条漫"处理:适应宽度 + 纵向滚动,而不是整页塞进窗口。
_STRIP_ASPECT_RATIO = 2.2
# 缩放后的页按此高度纵向分块,避开窗口部件的高度上限(超长条漫一页可到几万像素)。
_TILE_HEIGHT = 4096
# 单页缩放后的像素总量上限(约 160MB 位图),超长条漫按此封顶缩放比例。
_MAX_SCALED_PIXELS = 40_000_000
_ZOOM_MIN = 0.25
_ZOOM_MAX = 4.0
_READING_WIDTHS = (0, 600, 800, 1000, 1200, 1600)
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
# 当前阅读页发生瞬时错误时最多自动重试两次,预取页仍只在真正翻到时重试。
_PAGE_RETRY_DELAYS_MS = (800, 2000)
# 翻进正在预取的那一章时最多等预取这么久;超时(源站卡住)就自己再请求一次。
_PREFETCH_JOIN_TIMEOUT_SECONDS = 10.0
# 章节列表里同一章接连被点(双击的第二下、回车连发)时,这么久以内不重复请求源站;
# 解析卡住时过一会儿再点仍会重新请求。
_CHAPTER_REQUEST_DEBOUNCE_SECONDS = 1.0
# 沉浸阅读(界面隐藏/全屏)时鼠标停住这么久就隐藏指针,一动即恢复;与播放窗口一致。
_CURSOR_HIDE_DELAY_MS = 2000
# 定时翻屏时只需定期检查可见图片是否就绪,不必每帧唤醒。
_AUTO_READ_MODES = {"screen": "定时翻屏", "scroll": "匀速滚动"}
_AUTO_READ_POLL_MS = 100
# 匀速滚动:每 16ms 滚一帧,每帧位移 = 速度 × 间隔(小数累加,攒够 1 像素才滚)。
# 速度按"每秒滚过视口高度的百分之几"定,不按像素:窗口大小、分辨率不同,同一档读起来节奏一样。
# 最慢一档是 2026-12-27 之前的默认速度在 1080p 下的等效值(用户嫌慢,整体提了速)。
_AUTO_SCROLL_INTERVAL_MS = 16
_AUTO_SCROLL_SPEEDS = {"slow": 8, "medium": 15, "fast": 25, "faster": 35, "turbo": 45}
_AUTO_SCROLL_SPEED_LABELS = (("慢", "slow"), ("中", "medium"), ("快", "fast"), ("很快", "faster"), ("极快", "turbo"))
_AUTO_SCROLL_DEFAULT_SPEED = "medium"
_AUTO_SCROLL_TOGGLE_KEY = "A"
# 这三个键管自动滚动本身,不算"读者的操作",不会把正在进行的滚动停掉。
_AUTO_SCROLL_CONTROL_KEYS = frozenset({Qt.Key.Key_A, Qt.Key.Key_BracketLeft, Qt.Key.Key_BracketRight})

_MODE_AUTO = "auto"
_MODE_FIT_WINDOW = "fit_window"
_MODE_FIT_WIDTH = "fit_width"
_LAYOUT_SINGLE = "single_page"
_MODE_CONTINUOUS = "continuous"
_MODE_SEAMLESS = "seamless"
_CHAPTER_SEPARATOR_HEIGHT = 40
# 连读:视口上下各一屏以内提前渲染位图,远于两屏的释放位图、只留高度。
_CONTINUOUS_RENDER_MARGIN = 1.0
_CONTINUOUS_RELEASE_MARGIN = 2.0
# 连读时最多向后保留 6 页供回翻。
_CONTINUOUS_LOAD_BEHIND = 6
_CONTINUOUS_SCROLL_SETTLE_SECONDS = 0.6
# 连读:图片解码前按这个高宽比预留高度(常见漫画页约 1.4),解码后换成真实高度。
_UNKNOWN_PAGE_ASPECT = 1.45
_FIT_WINDOW_MARGIN = 0.95
# 翻一屏(空格/Backspace/点击分区/翻页按钮)滚过视口高度的这么多:留一点重叠,
# 免得对白框正好切在两屏之间。方向键不翻屏,直接跳整张。
_SCREEN_SCROLL_RATIO = 0.9
# 拖动页码滑块时,停顿这么久才真正翻页(松手立即生效)。
_SLIDER_APPLY_DELAY_MS = 120
# 顶部浮层(页码、提示)的停留时长;隐藏界面后的"怎么恢复"提示多留一会儿。
_POSITION_TOAST_SECONDS = 1.5
_CHROME_HIDDEN_HINT_SECONDS = 3.0
# 顶部浮层底色的不透明度:它压在漫画内容上,半透明少遮一点;再低的话白底页上的字就读不清了。
_TOAST_BACKGROUND_OPACITY = 0.75
# 已收藏时实心红心的颜色,与播放窗口的收藏图标一致。
_FAVORITE_ACTIVE_ICON_COLOR = "#e53935"


def _reader_qss(palette: _ReaderPalette = _DARK_PALETTE) -> str:
    return f"""
    QScrollArea, QWidget#mangaPageContent {{
        background: {palette.background};
        border: none;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 10px;
        margin: 4px 2px 4px 0;
    }}
    QScrollBar::handle:vertical {{
        background: {palette.scrollbar_handle};
        min-height: 32px;
        border-radius: 5px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {palette.scrollbar_handle_hover};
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
        background: {palette.scrollbar_handle};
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


def _notice_qss(failed: bool, palette: _ReaderPalette = _DARK_PALETTE) -> str:
    color = palette.error if failed else palette.text
    return f"color: {color}; background: {palette.notice_background}; border-radius: 8px; padding: 4px 12px;"


def _capped_width(image_width: int, image_height: int, target_width: int) -> int:
    """缩放后的页宽;超长条漫按像素总量封顶缩放比例(约 160MB 位图),封顶后比目标窄一些。"""
    max_scale = math.sqrt(_MAX_SCALED_PIXELS / (max(1, image_width) * max(1, image_height)))
    scale = min(target_width / max(1, image_width), max_scale)
    return max(1, round(image_width * scale))


def _white_border_rect(image: QImage) -> QRect:
    """用小图估计四边的近白色留白,每侧最多裁去 15%,保留两像素采样余量。"""
    width, height = image.width(), image.height()
    if min(width, height) < 32:
        return image.rect()
    sw, sh = min(512, width), min(512, height)
    sample = image.scaled(sw, sh, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    sample = sample.convertToFormat(QImage.Format.Format_RGBA8888)
    pixels = Image.frombytes("RGBA", (sw, sh), bytes(sample.constBits()))
    bounds = pixels.convert("L").point(lambda level: 255 if level < 246 else 0).getbbox()
    if bounds is None:
        return image.rect()
    left, top, right, bottom = bounds

    def margin(blank: int, length: int, samples: int) -> int:
        return min(length * 15 // 100, max(0, blank - 2) * length // samples)

    return image.rect().adjusted(
        margin(left, width, sw), margin(top, height, sh),
        -margin(sw - right, width, sw), -margin(sh - bottom, height, sh),
    )


def _scaled_tiles(image: QImage, target_width: int, region: QRect | None = None) -> list[QImage]:
    """把一页缩放到目标宽度,再按高度切块(各块不超过 _TILE_HEIGHT,避开窗口部件的高度上限)。"""
    region = region if region is not None else image.rect()
    scale = target_width / max(1, region.width())
    source_height = region.height()
    total_height = max(1, round(source_height * scale))
    tile_count = max(1, math.ceil(total_height / _TILE_HEIGHT))
    tiles: list[QImage] = []
    top = 0
    for tile_index in range(tile_count):
        # 分块高度定在缩放后的坐标系里:各块严格不超过上限,合计恰为整页高度。
        tile_height = min(_TILE_HEIGHT, total_height - tile_index * _TILE_HEIGHT)
        bottom = source_height if tile_index == tile_count - 1 else min(source_height, round((tile_index + 1) * _TILE_HEIGHT / scale))
        if tile_count == 1 and region == image.rect():
            # 只有一块时直接缩放原图,省掉一次整页拷贝(大页解码后有二三十 MB)。
            source = image
        else:
            source = image.copy(QRect(region.x(), region.y() + top, region.width(), bottom - top))
        tiles.append(
            source.scaled(target_width, tile_height, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        top = bottom
    return tiles


def _tile_label(image: QImage) -> QLabel:
    tile = QLabel()
    tile.setPixmap(QPixmap.fromImage(image))
    tile.setFixedSize(image.width(), image.height())
    return tile


class _ReaderSurface(QWidget):
    """阅读区的公共外壳:滚动容器、居中的状态行、压在内容底部的提示条、点击分区、拖动滚动、滚到头翻页、缩放。

    内容怎么排由子类决定:单页阅读(MangaPageView)或连读(MangaContinuousView)。
    """

    page_turn_requested = Signal(int)  # -1 上一页,+1 下一页
    chrome_toggle_requested = Signal()
    retry_requested = Signal()
    context_menu_requested = Signal(QPoint)  # 全局坐标

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._zoom = 1.0
        self.max_reading_width = 0
        self.crop_borders = False
        self._crop_rects: dict[int, QRect] = {}
        self._magnified = False
        self._tap_timer = QTimer(self)
        self._tap_timer.setSingleShot(True)
        self._tap_timer.timeout.connect(lambda: self._handle_tap(self._tap_point))
        self._tap_point = QPoint()
        self._failed = False
        self._palette = _DARK_PALETTE
        # 沉浸阅读时的指针自动隐藏:鼠标停住满 _CURSOR_HIDE_DELAY_MS 就把指针藏起来,一动即恢复。
        self._cursor_autohide = False
        self._cursor_hidden = False
        self._last_cursor_pos: QPoint | None = None
        self._cursor_timer = QTimer(self)
        self._cursor_timer.setSingleShot(True)
        self._cursor_timer.setInterval(_CURSOR_HIDE_DELAY_MS)
        self._cursor_timer.timeout.connect(self._hide_cursor)
        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(80)
        self._relayout_timer.timeout.connect(self.relayout)
        self._edge_state: tuple[float, int] | None = None  # (首次抵达边缘的时刻, 累计滚轮量)
        self._last_wheel_turn_at = 0.0
        self._last_wheel_at = 0.0
        self._press_pos: QPoint | None = None
        self._drag_last_pos: QPoint | None = None  # 拖动中的上一帧位置;None = 还没开始拖动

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
        self._status_label.setStyleSheet(f"color: {self._palette.text}; font-size: 15px;")
        self._content_layout.addWidget(self._status_label)
        self._scroll.setWidget(self._content)
        self._viewport = self._scroll.viewport()
        # 放在滚动区域外，滚动视口时不会把旧边界一起拷贝到新位置。
        self.screen_boundary = QLabel("▶", self)
        self.screen_boundary.setAccessibleName("上一屏阅读位置")
        self.screen_boundary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.screen_boundary.setFixedSize(17, 19)
        self.screen_boundary.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.screen_boundary.setStyleSheet(
            "color: white; background: rgba(32, 32, 32, 170); border: none;"
            "border-top-right-radius: 5px; border-bottom-right-radius: 5px;"
            "padding: 0; font-size: 11px;"
        )
        self.screen_boundary.hide()
        self._boundary_timer = QTimer(self, singleShot=True)
        self._boundary_timer.timeout.connect(self.screen_boundary.hide)
        self._scroll.verticalScrollBar().valueChanged.connect(self.screen_boundary.hide)
        self._viewport.installEventFilter(self)
        # 亮度遮罩:压在内容上的半透明黑,对鼠标透明,不随内容滚动。不透明度为 0 时隐藏。
        self._dim_overlay = QWidget(self._viewport)
        self._dim_overlay.setObjectName("mangaDimOverlay")
        self._dim_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._dim_overlay.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._dim_overlay.hide()
        # 目标页还没就绪时旧页留在原位,只挂这条提示。它是视口的子控件,不随内容滚动。
        self._notice = QLabel("")
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setStyleSheet(_notice_qss(failed=False, palette=self._palette))
        self._notice.setParent(self._viewport)
        self._notice.hide()

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(self._scroll)

    def _has_content(self) -> bool:
        """是否已有排好的内容。没有时提示居中显示(整页是状态),有则压在内容底部(旧内容不闪掉)。"""
        raise NotImplementedError

    @property
    def zoom(self) -> float:
        return self._zoom

    def _image_region(self, image: QImage) -> QRect:
        if not self.crop_borders:
            return image.rect()
        key = image.cacheKey()
        if key not in self._crop_rects:
            if len(self._crop_rects) >= 128:
                self._crop_rects.clear()
            self._crop_rects[key] = _white_border_rect(image)
        return self._crop_rects[key]

    def _reading_width(self) -> int:
        width = self._viewport.width()
        return min(width, self.max_reading_width) if self.max_reading_width else width

    def _display_zoom(self) -> float:
        return self._zoom * (2 if self._magnified else 1)

    def _page_rect(self, index: int) -> QRect:
        raise NotImplementedError

    def _toggle_magnification(self, point: QPoint) -> None:
        # 按页内比例锚定鼠标下的原图位置,避免长图放大后跳回页首。
        horizontal = self._scroll.horizontalScrollBar()
        vertical = self._scroll.verticalScrollBar()
        y = point.y() + vertical.value()
        index = self.page_at(y) if isinstance(self, MangaContinuousView) else 0
        rect = self._page_rect(index)
        if rect.isEmpty():
            return
        fx = (point.x() + horizontal.value() - rect.left()) / rect.width()
        fy = (y - rect.top()) / rect.height()
        self._magnified = not self._magnified
        self.relayout()
        target = self._page_rect(index)
        if target.isEmpty():
            return
        x = target.left() + round(target.width() * fx) - point.x()
        y = target.top() + round(target.height() * fy) - point.y()
        horizontal.setValue(x)
        vertical.setValue(y)

    def set_zoom(self, zoom: float) -> None:
        value = min(max(float(zoom), _ZOOM_MIN), _ZOOM_MAX)
        if math.isclose(value, self._zoom) and not self._magnified:
            return
        self._magnified = False
        self._zoom = value
        self.relayout()

    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * _ZOOM_STEP)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / _ZOOM_STEP)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    def set_status(self, text: str, *, failed: bool = False) -> None:
        """提示文字。没有可留的内容时居中显示;旧内容还留在原位时(目标页没就绪/加载失败)压在底部,不闪白。"""
        self._failed = failed
        if not self._has_content():
            self._notice.hide()
            self._status_label.setText(text)
            self._status_label.show()
            return
        self._status_label.hide()
        self._notice.setStyleSheet(_notice_qss(failed, self._palette))
        self._notice.setText(text)
        self._notice.show()
        self._notice.raise_()
        self._place_notice()

    # ── 外观:背景色、亮度、指针自动隐藏 ────────────────────────────────────

    def set_palette(self, palette: _ReaderPalette) -> None:
        """阅读区背景色,以及压在上面的状态文字、提示条、滚动条把手的配套颜色。"""
        self._palette = palette
        self._scroll.setStyleSheet(_reader_qss(palette))
        self._status_label.setStyleSheet(f"color: {palette.text}; font-size: 15px;")
        if not self._notice.isHidden():
            self._notice.setStyleSheet(_notice_qss(self._failed, palette))

    def set_dim(self, percent: int) -> None:
        """亮度:遮罩的不透明度 = 100% − 亮度。100%(不遮)时收起遮罩。"""
        alpha = (100 - min(100, max(0, int(percent)))) / 100
        if alpha <= 0:
            self._dim_overlay.hide()
            return
        self._dim_overlay.setStyleSheet(f"background-color: rgba(0, 0, 0, {alpha:.2f});")
        self._dim_overlay.setGeometry(self._viewport.rect())
        self._dim_overlay.show()
        self._dim_overlay.raise_()
        if not self._notice.isHidden():
            self._notice.raise_()  # 加载/失败提示条要压在遮罩上面,保持可读

    def set_cursor_autohide(self, enabled: bool) -> None:
        """沉浸阅读(界面隐藏/全屏)时鼠标停住就隐藏指针;关掉时立即恢复。"""
        self._cursor_autohide = enabled
        self._cursor_timer.stop()
        if enabled:
            self._cursor_timer.start()
        else:
            self._show_cursor()

    def _wake_cursor(self, event: QMouseEvent | None = None) -> None:
        """鼠标动了或按下了:恢复指针并重新计时。

        内容在静止的指针下滚动时 Qt 会补发位置不变的 MouseMove,那不算动(自动滚动时指针该继续藏着)。
        """
        if not self._cursor_autohide:
            return
        if event is not None:
            position = event.globalPosition().toPoint()
            if position == self._last_cursor_pos:
                return
            self._last_cursor_pos = position
        self._show_cursor()
        self._cursor_timer.start()

    def _hide_cursor(self) -> None:
        self._cursor_hidden = True
        # 设在滚动容器上:视口、滚动条、图片分块都没有自己的指针,会一路继承下来。
        self._scroll.setCursor(Qt.CursorShape.BlankCursor)

    def _show_cursor(self) -> None:
        self._cursor_hidden = False
        self._scroll.unsetCursor()

    def _place_notice(self) -> None:
        if self._notice.isHidden():
            return
        self._notice.adjustSize()
        x = max(0, (self._viewport.width() - self._notice.width()) // 2)
        y = max(0, self._viewport.height() - self._notice.height() - 16)
        self._notice.move(x, y)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt 虚函数命名
        if watched is self._viewport:
            event_type = event.type()
            if event_type == QEvent.Type.Resize:
                self.screen_boundary.hide()
                self._relayout_timer.start()
                self._place_notice()
                self._dim_overlay.setGeometry(self._viewport.rect())
            elif isinstance(event, QContextMenuEvent):
                self.context_menu_requested.emit(event.globalPos())
                return True
            elif isinstance(event, QWheelEvent) and self._handle_edge_wheel(event):
                return True
            elif isinstance(event, QMouseEvent):
                if event_type == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                    self._tap_timer.stop()
                    self._press_pos = None
                    if self._has_content() and not self._failed:
                        self._toggle_magnification(event.position().toPoint())
                    return True
                if event_type == QEvent.Type.MouseButtonPress:
                    self._wake_cursor()
                    if event.button() == Qt.MouseButton.LeftButton:
                        self._press_pos = event.position().toPoint()
                        self._drag_last_pos = None
                elif event_type == QEvent.Type.MouseMove:
                    self._wake_cursor(event)
                    self._handle_drag(event)
                elif (
                    event_type == QEvent.Type.MouseButtonRelease
                    and event.button() == Qt.MouseButton.LeftButton
                    and self._press_pos is not None
                ):
                    pressed = self._press_pos
                    self._press_pos = None
                    dragging = self._drag_last_pos is not None
                    self._drag_last_pos = None
                    if dragging:
                        self._viewport.unsetCursor()
                    released = event.position().toPoint()
                    # 拖动过就不算点击;容差以内的抖动仍按点击分区处理。
                    if not dragging and (released - pressed).manhattanLength() <= _TAP_DRAG_TOLERANCE:
                        if self._failed:
                            self._handle_tap(released)
                        elif self._has_content():
                            if self._tap_timer.isActive():
                                self._handle_tap(self._tap_point)
                            self._tap_point = released
                            self._tap_timer.start(QApplication.doubleClickInterval())
        return super().eventFilter(watched, event)

    def _handle_drag(self, event: QMouseEvent) -> None:
        """按住左键拖动:画面跟着鼠标走。移出点击容差才算拖动(放大后平移、连读里拖着读)。"""
        if self._press_pos is None or not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        position = event.position().toPoint()
        if self._drag_last_pos is None:
            if (position - self._press_pos).manhattanLength() <= _TAP_DRAG_TOLERANCE:
                return  # 还在点击容差以内
            if self._scroll.verticalScrollBar().maximum() <= 0 and self._scroll.horizontalScrollBar().maximum() <= 0:
                return  # 整页可见,拖不动
            self._drag_last_pos = self._press_pos
            self._edge_state = None
            self._viewport.setCursor(Qt.CursorShape.ClosedHandCursor)
        delta = position - self._drag_last_pos
        self._drag_last_pos = position
        # 鼠标往右下移,内容就跟着往右下移:滚动条往回退。
        horizontal = self._scroll.horizontalScrollBar()
        if horizontal.maximum() > 0:
            horizontal.setValue(max(0, horizontal.value() - delta.x()))
        vertical = self._scroll.verticalScrollBar()
        if vertical.maximum() > 0:
            vertical.setValue(max(0, vertical.value() - delta.y()))

    def _show_screen_boundary(self, delta: int) -> None:
        # 向下翻时标记上一屏的底边，向上翻时标记顶边。末屏可能只滚动很短距离。
        y = self.viewport_height() - delta if delta > 0 else -delta
        height = self.screen_boundary.height()
        top = max(0, min(y - height // 2, self.viewport_height() - height))
        self.screen_boundary.move(self._viewport.mapTo(self, QPoint(0, top)))
        self.screen_boundary.show()
        self.screen_boundary.raise_()
        self._boundary_timer.start(850)

    def screen_scroll_target(self, direction: int) -> int | None:
        """在这一页/这一列里再滚一屏要到的位置。整页可见、或已经到了这一头时返回 None,由宿主翻页。"""
        scrollbar = self._scroll.verticalScrollBar()
        if scrollbar.maximum() <= 0:
            return None
        step = max(1, round(self._viewport.height() * _SCREEN_SCROLL_RATIO))
        value = scrollbar.value()
        target = min(value + step, scrollbar.maximum()) if direction > 0 else max(0, value - step)
        return None if target == value else target

    def scroll_by(self, pixels: int) -> bool:
        """自动滚动:往下滚这么多像素。返回 True 表示这一帧还在滚;到头了返回 False。"""
        scrollbar = self._scroll.verticalScrollBar()
        if scrollbar.maximum() <= 0 or scrollbar.value() >= scrollbar.maximum():
            return False
        scrollbar.setValue(min(scrollbar.maximum(), scrollbar.value() + pixels))
        return True

    def whole_content_in_view(self) -> bool:
        """内容整个落在视口里(没有滚动范围)。"""
        return self._scroll.verticalScrollBar().maximum() <= 0

    def viewport_height(self) -> int:
        return max(1, self._viewport.height())

    def _handle_edge_wheel(self, event: QWheelEvent) -> bool:
        """滚轮翻页。返回 True 表示事件已消费。

        Qt 5.9 起滚轮事件不再向父控件传播,所以整页可见(滚动条无处可去)时也必须在这里翻页,
        不能指望父控件的 wheelEvent。
        """
        if not self._has_content():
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
        if not self._has_content():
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


class MangaPageView(_ReaderSurface):
    """单页阅读:一次一张图,按阅读模式缩放后纵向分块显示。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._image_key = 0
        self._tiles: list[QLabel] = []
        self._tiles_key: tuple[int, int] | None = None  # (image_key, 目标宽度) → 现有分块可复用
        self._mode = _MODE_AUTO

    def _has_content(self) -> bool:
        return self._image is not None

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        self.relayout()

    def page_fraction(self) -> float:
        if self._image is None or not self._notice.isHidden():
            return 0.0
        return self._scroll.verticalScrollBar().value() / max(1, self._content.minimumHeight())

    def restore_fraction(self, fraction: float) -> None:
        self._scroll.verticalScrollBar().setValue(round(self._content.minimumHeight() * fraction))

    def _page_rect(self, index: int) -> QRect:
        size = self._content.minimumSize()
        left = max(0, (self._viewport.width() - size.width()) // 2)
        top = max(0, (self._viewport.height() - size.height()) // 2)
        return QRect(QPoint(left, top), size)

    def is_strip(self) -> bool:
        return self._is_strip(self._image)

    def set_image(self, image: QImage, *, bottom: bool = False) -> None:
        self._tap_timer.stop()
        self._magnified = False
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
        self._tap_timer.stop()
        self._magnified = False
        self._image = None
        self._tiles_key = None
        self._edge_state = None
        self._clear_tiles()
        self._notice.hide()
        self._content.setMinimumSize(0, 0)
        self._status_label.show()

    def scroll_by_screen(self, direction: int) -> bool:
        """长页里再滚一屏。返回 True 表示滚了;整页可见、或已经滚到这一头时返回 False,由宿主翻页。"""
        if not self._notice.isHidden():
            # 目标页还没到(或加载失败),屏幕上留着的是上一页:不滚它,交给宿主继续翻页。
            return False
        target = self.screen_scroll_target(direction)
        if target is None:
            return False
        self._edge_state = None
        bar = self._scroll.verticalScrollBar()
        delta = target - bar.value()
        bar.setValue(target)
        self._show_screen_boundary(delta)
        return True

    def relayout(self) -> None:
        self._relayout_timer.stop()
        image = self._image
        if image is None:
            return
        viewport = self._scroll.viewport().size()
        if viewport.width() <= 0 or viewport.height() <= 0:
            return  # 窗口还没显示出来,等首次 Resize 再排
        # 竖滚动条常驻,视口宽度是稳定的,不必为"滚动条可能出现"预留。
        available_width = self._reading_width()
        available_height = viewport.height()
        if self._is_strip(image):
            mode = _MODE_FIT_WIDTH if self._mode == _MODE_AUTO else self._mode
        else:
            mode = _MODE_FIT_WINDOW if self._mode == _MODE_AUTO else self._mode
        region = self._image_region(image)
        source_width = max(1, region.width())
        source_height = max(1, region.height())
        if mode == _MODE_FIT_WIDTH:
            scale = available_width / source_width
        else:
            scale = min(available_width / source_width, available_height / source_height) * _FIT_WINDOW_MARGIN
        scale = min(max(scale, 0.01), 8.0) * self._display_zoom()
        target_width = _capped_width(source_width, source_height, max(1, round(source_width * scale)))
        if self._tiles_key != (self._image_key, target_width):
            self._tiles_key = (self._image_key, target_width)
            self._build_tiles(image, target_width)
        total_height = sum(tile.height() for tile in self._tiles)
        self._status_label.hide()
        self._content.setMinimumSize(target_width, total_height)

    def _is_strip(self, image: QImage | None) -> bool:
        if image is None or image.width() <= 0:
            return False
        region = self._image_region(image)
        return region.height() >= region.width() * _STRIP_ASPECT_RATIO

    def _build_tiles(self, image: QImage, target_width: int) -> None:
        self._clear_tiles()
        for scaled in _scaled_tiles(image, target_width, self._image_region(image)):
            tile = _tile_label(scaled)
            self._content_layout.addWidget(tile)
            self._tiles.append(tile)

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


class MangaContinuousView(_ReaderSurface):
    """连读:本章所有页首尾相接排成一列,靠滚动连续阅读。

    图片被切成多张时(两张连起来才是完整的内容)不会被翻页打断。整章只保留每页的高度,
    位图只渲染视口上下各一屏以内的页,长章节不会把整章位图都放在内存里。
    """

    current_page_changed = Signal(int)
    scroll_before_start = Signal(int)

    def __init__(self, parent: QWidget | None = None, *, page_loader=None) -> None:
        super().__init__(parent)
        # 基类默认将单页内容垂直居中;整章连读必须从内容坐标 y=0 开始向下排,
        # 否则 Qt 会把短于滚动区 minimumSize 的整列整体居中,顶部产生大块黑屏。
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self._loader = page_loader
        self.can_scroll_back = False
        self._next_start: int | None = None
        self._next_headers: dict[str, str] = {}
        self._urls: list[str] = []
        self._headers: dict[str, str] = {}
        # 图片地址 → 这一列里用它的页(一章里同一张图可能出现多次,送达时要一起落位)。
        self._indices_of: dict[str, list[int]] = {}
        # 每页原图的像素尺寸;None = 还没解码,高度按常见页的高宽比预留。
        self._sizes: list[tuple[int, int] | None] = []
        self._states: list[str] = []  # idle 未请求 / loading 在途 / ready 已解码 / failed 失败
        self._heights: list[int] = []
        self._slots: list[QWidget] = []
        self._slot_layouts: list[QVBoxLayout] = []
        self._tiled: dict[int, list[QLabel]] = {}  # 已渲染位图的页
        self._width = 0  # 列宽(视口宽 × 缩放)
        self._mode = _MODE_AUTO
        self._current = 0
        self._lookahead_count = MAX_LOOKAHEAD_PAGES
        # 排好版之后要落在哪一页的哪一头:阅读区还没显示出来时视口宽为 0,要等首次排版再落位。
        self._landing: tuple[int, bool] = (0, False)
        self._pending_shift = 0  # 视口上方内容的高度变了,布局更新后要补的滚动量
        self._pin: int | None = None  # 布局更新后要落到的滚动位置(超出范围则落到末尾)
        self._programmatic_scroll = False
        self._relayouting = False
        self._last_user_scroll_at = 0.0
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(0)
        self._render_timer.timeout.connect(self._render_pass)
        scrollbar = self._scroll.verticalScrollBar()
        scrollbar.valueChanged.connect(self._on_scrolled)
        scrollbar.rangeChanged.connect(self._flush_scroll_adjustment)

    def _has_content(self) -> bool:
        return bool(self._urls)

    @property
    def current_page(self) -> int:
        return self._current

    def set_lookahead_count(self, count: int, dropped: list[str]) -> None:
        self._lookahead_count = count
        # 只重置确实从队列撤下的页。已解码的结果还可能在主线程的事件队列里。
        for url in dropped:
            for index in self._indices_of.get(url, ()):
                if self._states[index] == "loading":
                    self._states[index] = "idle"
        self._ensure_loaded()

    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        # 适应窗口可能逐页改变目标宽度,旧位图不能只靠更新槽位高度继续复用。
        for index in list(self._tiled):
            self._release(index)
        self.relayout()

    # ── 整章内容 ──────────────────────────────────────────────────────────

    def set_pages(
        self, urls, headers=None, *, start: int = 0, at_end: bool = False, lookahead_count: int = MAX_LOOKAHEAD_PAGES
    ) -> None:
        """排一章。``start`` 是落点页;``at_end`` 落在该页末尾(往回跨章时接着上一章结尾读)。"""
        self.clear()
        self._lookahead_count = lookahead_count
        self._headers = dict(headers or {})
        self._append_slots(urls)
        self._current = max(0, min(int(start), max(0, len(self._urls) - 1)))
        self._landing = (self._current, at_end)
        self.relayout()
        self.scroll_to_page(self._current, bottom=at_end)

    def _append_slots(self, urls) -> None:
        for url in urls:
            self._indices_of.setdefault(url, []).append(len(self._urls))
            self._urls.append(url)
            self._sizes.append(None)
            self._states.append("idle")
            self._heights.append(0)
            slot = QWidget()
            slot.setObjectName("mangaContinuousSlot")
            layout = QVBoxLayout(slot)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            self._content_layout.addWidget(slot)
            self._slots.append(slot)
            self._slot_layouts.append(layout)

    def append_chapter(self, urls, headers, title: str) -> None:
        """只拼接下一章。跨章后释放前一章,不让槽位随阅读时长增长。"""
        if self._next_start is not None or not self._urls or not urls:
            return
        self._next_start = len(self._urls)
        self._next_headers = dict(headers or {})
        self._append_slots(urls)
        self._add_divider(title)
        self._layout_appended_chapter()

    def _add_divider(self, title: str) -> None:
        divider = QLabel(title)
        divider.setTextFormat(Qt.TextFormat.PlainText)
        divider.setToolTip(title)
        divider.setFixedHeight(_CHAPTER_SEPARATOR_HEIGHT)
        divider.setAlignment(Qt.AlignmentFlag.AlignCenter)
        divider.setStyleSheet(f"color: {self._palette.text}; font-weight: bold")
        self._slot_layouts[self._next_start].insertWidget(0, divider)

    def _layout_appended_chapter(self) -> None:
        # 只排新增的页,避免全列重排把读者拉回上一个落点。
        if self._width <= 0:
            return
        self._relayouting = True
        try:
            self._absorb_cached()
            for index in range(self._next_start, len(self._urls)):
                self._set_slot_height(index, self._height_for(index))
        finally:
            self._relayouting = False
        self._render_pass()

    def _handle_edge_wheel(self, event: QWheelEvent) -> bool:
        if self.can_scroll_back and self._urls and self._scroll.verticalScrollBar().value() == 0:
            delta = event.angleDelta().y()
            if delta > 0 or event.pixelDelta().y() > 0:
                pixels = event.pixelDelta().y() or round(delta * _SCROLL_STEP_PIXELS / 120)
                self.scroll_before_start.emit(max(1, pixels))
                return True
        return super()._handle_edge_wheel(event)

    def enter_previous_chapter(self, urls, headers, title: str, distance: int) -> None:
        """向上跨章时保留当前章的槽位和位图,把前一章插入列首。"""
        start = self._next_start or len(self._urls)
        count = len(urls)
        self._relayouting = True
        try:
            for slot in self._slots[start:]:
                self._content_layout.removeWidget(slot)
                slot.hide()
                slot.deleteLater()
            columns = (self._slots, self._slot_layouts, self._urls, self._sizes, self._heights, self._states)
            for items in columns:
                del items[start:]
            self._append_slots(urls)
            for items in columns:
                items[:] = items[start:] + items[:start]
            for i, slot in enumerate(self._slots[:count]):
                self._content_layout.insertWidget(i + 1, slot)  # 第 0 项是状态文字
            self._indices_of.clear()
            for i, url in enumerate(self._urls):
                self._indices_of.setdefault(url, []).append(i)
            self._tiled = {i + count: tiles for i, tiles in self._tiled.items() if i < start}
            self._next_start = count
            self._next_headers, self._headers = self._headers, dict(headers or {})
            self._add_divider(title)
            self._absorb_cached()
            for i in range(count + 1):
                self._set_slot_height(i, self._height_for(i))
            self._pin = None
            self._pending_shift = 0
            self._edge_state = None
            y = max(0, self._top(count) - distance)
            self._current = self._page_at(y)
            self._landing = (self._current, False)
            self._set_scroll_value(y)
        finally:
            self._relayouting = False
        self._render_pass()
        self._sync_notice()

    def enter_next_chapter(self) -> bool:
        """保留已排好的下一章和视口相对位置,只移除上章和分隔标题。"""
        start = self._next_start
        if start is None or self._current < start:
            return False
        offset = max(0, self._scroll.verticalScrollBar().value() - self._top(start) - _CHAPTER_SEPARATOR_HEIGHT)
        self._relayouting = True
        try:
            for slot in self._slots[:start]:
                self._content_layout.removeWidget(slot)
                slot.hide()
                slot.deleteLater()
            for items in (self._slots, self._slot_layouts, self._sizes, self._states, self._heights, self._urls):
                del items[:start]
            divider = self._slot_layouts[0].takeAt(0).widget()
            divider.hide()
            divider.deleteLater()
            self._heights[0] -= _CHAPTER_SEPARATOR_HEIGHT
            self._slots[0].setFixedHeight(self._heights[0])
            self._headers, self._next_headers = self._next_headers, {}
            self._next_start = None
            self._indices_of.clear()
            for index, url in enumerate(self._urls):
                self._indices_of.setdefault(url, []).append(index)
            self._tiled = {i - start: tiles for i, tiles in self._tiled.items() if i >= start}
            self._current -= start
            self._landing = (self._current, False)
            self._pending_shift = 0
            self._pin = None
            self._content.setMinimumSize(self._width, sum(self._heights))
            self._set_scroll_value(offset)
        finally:
            self._relayouting = False
        self._render_pass()
        self._sync_notice()
        return True

    def clear(self) -> None:
        self._tap_timer.stop()
        self._magnified = False
        self._next_start = None
        self._next_headers = {}
        self._render_timer.stop()
        for index in list(self._tiled):
            self._release(index)
        for slot in self._slots:
            self._content_layout.removeWidget(slot)
            slot.deleteLater()
        self._slots = []
        self._slot_layouts = []
        self._urls = []
        self._headers = {}
        self._indices_of = {}
        self._sizes = []
        self._states = []
        self._heights = []
        self._width = 0
        self._current = 0
        self._landing = (0, False)
        self._pending_shift = 0
        self._pin = None
        self._programmatic_scroll = False
        self._relayouting = False
        self._edge_state = None
        self._notice.hide()
        self._content.setMinimumSize(0, 0)
        self._status_label.show()

    def page_loaded(self, url: str, image: QImage | None) -> None:
        """加载器送回一页(不一定是当前页):换成真实高度,视口附近的顺手渲染出来。

        送到的图只在这一刻拿得到:它可能单页就超过加载器的内存上限而没被留下,也可能随后就被预取挤掉。
        视口附近还没画出的页直接用这张图画,不回头去加载器内存里取。
        """
        indices = self._indices_of.get(url)
        if not indices:
            return
        if image is None or image.isNull():
            for index in indices:
                self._states[index] = "failed"
        else:
            for index in indices:
                self._mark_ready(index, image)
                if self._width > 0:
                    self._set_slot_height(index, self._height_for(index))
            if self._width > 0:
                top = self._scroll.verticalScrollBar().value()
                height = max(1, self._viewport.height())
                for index in indices:
                    if index not in self._tiled and self._near_viewport(index, top, height, _CONTINUOUS_RENDER_MARGIN):
                        self._render(index, image)
        self._render_pass()
        self._sync_notice()

    def retry_failed(self) -> None:
        """点击重试:失败过的页全部重新排队。失败的那张不一定在视口顶,不能只重置"当前页"。"""
        for index, state in enumerate(self._states):
            if state == "failed":
                self._states[index] = "idle"
        self._render_pass()
        self._sync_notice()

    def retry_page(self, url: str) -> None:
        """自动重试当前页时只重排这一张,不打断视口里其他已失败页的手动重试状态。"""
        for index in self._indices_of.get(url, ()):
            if self._states[index] == "failed":
                self._states[index] = "idle"
        self._render_pass()
        self._sync_notice()

    # ── 翻页与定位 ────────────────────────────────────────────────────────

    def scroll_to_page(self, index: int, *, bottom: bool = False) -> None:
        if not self._urls:
            return
        index = max(0, min(int(index), len(self._urls) - 1))
        previous = self._current
        self._current = index
        if index != previous:
            # 若整章比视口短,滚动条没有位置变化事件;显式翻页仍须同步进度和页码。
            self.current_page_changed.emit(index)
        self._landing = (index, bottom)
        self._pin = None
        self._pending_shift = 0
        scrollbar = self._scroll.verticalScrollBar()
        target = self._landing_target()
        self._set_scroll_value(target)
        if target > scrollbar.maximum():
            # 列还没排完(滚动范围没跟上):等布局更新后再落位。
            self._pin = target
            QTimer.singleShot(0, self._flush_scroll_adjustment)
        self._render_pass()
        self._sync_notice()

    def _landing_target(self) -> int:
        """落点的滚动位置:落在页首,或落在页尾(比视口高的页露出最后一屏,矮的页整页露出)。"""
        index, bottom = self._landing
        top = self._top(index)
        if index == self._next_start:
            top += _CHAPTER_SEPARATOR_HEIGHT
        if bottom:
            return max(top, self._top(index) + self._heights[index] - self._viewport.height())
        return top

    def page_fraction(self) -> float:
        if not self._urls or self._sizes[self._current] is None:
            return 0.0
        offset = self._scroll.verticalScrollBar().value() - self._top(self._current)
        return max(0, offset) / max(1, self._heights[self._current])

    def restore_fraction(self, fraction: float) -> None:
        self._pin = self._top(self._current) + round(self._heights[self._current] * fraction)
        self._flush_scroll_adjustment()

    def step_page(self, direction: int) -> bool:
        """翻到本章上一页的末尾 / 下一页的开头。已在章首或章末返回 False,由宿主跨章。"""
        if not self._urls:
            return False
        if direction > 0:
            if self._current + 1 >= len(self._urls):
                return False
            self.scroll_to_page(self._current + 1)
        else:
            if self._current <= 0:
                return False
            self.scroll_to_page(self._current - 1, bottom=True)
        return True

    def scroll_by_screen(self, direction: int) -> bool:
        """整列里再滚一屏(空格/Backspace/点击分区/翻页按钮)。已到章首或章末返回 False,由宿主跨章。"""
        target = self.screen_scroll_target(direction)
        if target is None:
            return False
        # 明确的翻屏:之前为异步图片尺寸变化排队的补偿和强制落点都不再适用,之后的排版变化以这里为基准。
        self._edge_state = None
        self._landing = (self._current, False)
        self._pin = None
        self._pending_shift = 0
        delta = target - self._scroll.verticalScrollBar().value()
        self._set_scroll_value(target)
        self._render_pass()
        self._sync_notice()
        self._show_screen_boundary(delta)
        return True

    # ── 排版 ──────────────────────────────────────────────────────────────

    def relayout(self) -> None:
        self._relayout_timer.stop()
        if not self._urls:
            return
        viewport = self._scroll.viewport().size()
        if viewport.width() <= 0 or viewport.height() <= 0:
            return  # 窗口还没显示出来,等首次 Resize 再排
        scrollbar = self._scroll.verticalScrollBar()
        # 连读列宽跟随视口与缩放倍率,具体图片宽度由 _page_width 按所选缩放模式决定。
        width = max(1, round(self._reading_width() * self._display_zoom()))
        ratio = width / self._width if self._width else None
        anchor_index = self._page_at(scrollbar.value()) if self._heights else 0
        old_page_top = self._top(anchor_index) if self._heights else 0
        old_page_height = self._heights[anchor_index] if self._heights else 1
        anchor_fraction = min(1.0, max(0.0, (scrollbar.value() - old_page_top) / max(1, old_page_height)))
        self._relayouting = True
        try:
            self._width = width
            self._absorb_cached()
            for index in range(len(self._urls)):
                self._set_slot_height(index, self._height_for(index))
            # 适应窗口还受视口高度影响;窗口仅改变高度时列宽不变,也必须重画宽度已过期的页。
            for index, tiles in list(self._tiled.items()):
                size = self._sizes[index]
                expected_width = _capped_width(size[0], size[1], self._page_width(index)) if size else self._width
                if tiles and tiles[0].width() != expected_width:
                    self._release(index)
            self._status_label.hide()
            self._content.setMinimumSize(width, sum(self._heights))
            # 分页高度可能整体收缩或扩张,把中间的 range/valueChanged 事件屏蔽后,
            # 在新范围上按原页内位置恢复,不让临时滚动范围把当前页误写成首张/末张。
            self._pending_shift = 0
            if ratio is None:
                self._pin = self._landing_target()
            elif self._landing[1]:
                self._pin = self._landing_target()
            else:
                self._pin = self._top(anchor_index) + round(self._heights[anchor_index] * anchor_fraction)
            if not math.isclose(ratio or 1.0, 1.0):
                for index in list(self._tiled):
                    self._release(index)
        finally:
            self._relayouting = False
        QTimer.singleShot(0, self._flush_scroll_adjustment)
        self._render_pass()

    def _page_rect(self, index: int) -> QRect:
        size = self._sizes[index]
        if size is None:
            return QRect()
        width = _capped_width(*size, self._page_width(index))
        left = (max(self._width, self._viewport.width()) - width) // 2
        divider = _CHAPTER_SEPARATOR_HEIGHT if index == self._next_start else 0
        return QRect(left, self._top(index) + divider, width, self._heights[index] - divider)

    def _top(self, index: int) -> int:
        return sum(self._heights[:index])

    def _height_for(self, index: int) -> int:
        size = self._sizes[index]
        if size is None:
            return max(1, round(self._width * _UNKNOWN_PAGE_ASPECT))
        page_width = _capped_width(size[0], size[1], self._page_width(index))
        return max(1, round(size[1] * page_width / max(1, size[0])))

    def _page_width(self, index: int) -> int:
        target = self._width
        size = self._sizes[index]
        if self._mode == _MODE_FIT_WINDOW and size is not None:
            # 连读页首尾相接,按窗口高度缩放时不留单页模式用的 5% 余白。
            fit_height_width = round(self._viewport.height() * self._display_zoom() * size[0] / max(1, size[1]))
            target = min(target, max(1, fit_height_width))
        return target

    def _set_slot_height(self, index: int, height: int) -> None:
        if index == self._next_start:
            height += _CHAPTER_SEPARATOR_HEIGHT
        old = self._heights[index]
        if old == height:
            return
        scrollbar = self._scroll.verticalScrollBar()
        at_bottom = scrollbar.maximum() > 0 and scrollbar.value() >= scrollbar.maximum()
        self._heights[index] = height
        self._slots[index].setFixedHeight(height)
        # 异步图片解码可能让占位高度大幅缩小;滚动区的内容下界必须同步更新,
        # 否则 Qt 仍保留旧的超长滚动范围,用户会滚进图片列以外的黑色空白。
        self._content.setMinimumSize(self._width, sum(self._heights))
        if at_bottom and self._landing[1] and self._next_start is None:
            # 正停在章末:内容再变也贴着末尾(往回跨章时落在上一章结尾,后面的页陆续解码)。
            self._pin = self._heights[-1] + self._top(len(self._heights) - 1)
        elif self._top(index) < scrollbar.value() and scrollbar.maximum() > 0:
            # 用户正在连续滚动时,迟到图片收缩上方页不能反向抵消滚轮位移。
            # 停下来后再补偿,让当前内容稳定在原处。
            if monotonic() - self._last_user_scroll_at >= _CONTINUOUS_SCROLL_SETTLE_SECONDS:
                self._pending_shift += height - old

    def _flush_scroll_adjustment(self, *_args) -> None:
        """滚动范围更新后落实补偿:先看是否要落到指定位置,再补视口上方的高度变化。"""
        if self._relayouting:
            return
        scrollbar = self._scroll.verticalScrollBar()
        if self._pin is not None:
            pin, self._pin, self._pending_shift = self._pin, None, 0
            self._set_scroll_value(pin)
        elif self._pending_shift:
            shift, self._pending_shift = self._pending_shift, 0
            self._set_scroll_value(scrollbar.value() + shift)
        self._sync_current()

    def _set_scroll_value(self, value: int) -> None:
        scrollbar = self._scroll.verticalScrollBar()
        self._programmatic_scroll = True
        try:
            scrollbar.setValue(value)
        finally:
            self._programmatic_scroll = False

    # ── 加载与渲染 ────────────────────────────────────────────────────────

    def _mark_ready(self, index: int, image: QImage) -> None:
        region = self._image_region(image)
        self._sizes[index] = (max(1, region.width()), max(1, region.height()))
        self._states[index] = "ready"

    def _absorb_cached(self) -> None:
        """加载器内存里已经有的页(比如单页模式读过的)直接采用,少一次高度修正。"""
        if self._loader is None:
            return
        for index, url in enumerate(self._urls):
            if self._sizes[index] is None and self._states[index] != "failed":
                image = self._loader.cached_image(url)
                if image is not None and not image.isNull():
                    self._mark_ready(index, image)

    def _ensure_loaded(self) -> None:
        """预取范围随加载器调整,视口内的页始终按前台请求。

        每页同时只挂一个请求:loading 的页结果迟早送得到(还在排队、在途,或已解码等主线程送达),再要一遍只是
        多解码一次。已解码的页也不在这里重取——加载器内存装不下整个窗口时(大页、长条漫),页会互相挤掉,
        在这里重取就是无休止地重新解码;滚到视口附近、真要画它时由 _render 放回 idle 再取。
        """
        if self._loader is None or not self._urls or self._width <= 0:
            return
        top = self._scroll.verticalScrollBar().value()
        bottom = top + max(1, self._viewport.height())
        behind = min(_CONTINUOUS_LOAD_BEHIND, self._lookahead_count)
        visible = range(self._page_at(top), self._page_at(bottom - 1) + 1)
        nearby = range(max(0, self._current - behind), min(len(self._urls), self._current + self._lookahead_count + 1))
        # 跳页落位前视口可能还在远处,只取两段的并集,可见页优先。
        for index in dict.fromkeys((*visible, *nearby)):
            url = self._urls[index]
            # 同一张图排在好几页上:别的页已经在要(或已经要到)就不再要
            if any(self._states[other] != "idle" for other in self._indices_of[url]):
                continue
            self._states[index] = "loading"
            if self._loader.is_pending(url):
                continue  # 单页阅读区已经为这张图排了请求(刚切到连读):结果送达时一起落位
            following = self._next_start is not None and index >= self._next_start
            headers = self._next_headers if following else self._headers
            self._loader.request(0, url, headers, prefetch=index not in visible)

    def _on_scrolled(self) -> None:
        if self._relayouting:
            return
        if not self._programmatic_scroll:
            # 用户已经主动滚动,取消之前为异步图片尺寸变化排队的补偿和强制落点。
            self._last_user_scroll_at = monotonic()
            self._pin = None
            self._pending_shift = 0
            if self._landing[1]:
                self._landing = (self._current, False)
        self._render_timer.start(0)
        self._sync_current()

    def _near_viewport(self, index: int, top: int, height: int, margin: float) -> bool:
        """这一页是否落在视口上下各 margin 屏以内。"""
        page_top = self._top(index)
        return page_top + self._heights[index] >= top - height * margin and page_top <= top + height * (1 + margin)

    def _render_pass(self) -> None:
        """视口上下各一屏以内的页渲染出位图;远于两屏的释放位图,只留高度。"""
        self._render_timer.stop()
        if not self._urls or self._width <= 0:
            return
        top = self._scroll.verticalScrollBar().value()
        height = max(1, self._viewport.height())
        for index in range(len(self._urls)):
            if index in self._tiled:
                if not self._near_viewport(index, top, height, _CONTINUOUS_RELEASE_MARGIN):
                    self._release(index)
                continue
            if self._near_viewport(index, top, height, _CONTINUOUS_RENDER_MARGIN):
                self._render(index)
        self._ensure_loaded()
        # 连续变更槽位高度后要求滚动视口完整重绘,避免 Qt 滚动区域复用旧的黑色 backing-store 区域。
        self._content.update()
        self._viewport.update()

    def _render(self, index: int, image: QImage | None = None) -> None:
        if self._loader is None:
            return
        if image is None:
            image = self._loader.cached_image(self._urls[index])
            if image is None or image.isNull():
                if self._states[index] == "ready":
                    self._states[index] = "idle"  # 被内存上限淘汰了,交给加载窗口重新取
                return
        size = self._sizes[index]
        page_width = _capped_width(size[0], size[1], self._page_width(index)) if size else self._width
        tiles = [_tile_label(scaled) for scaled in _scaled_tiles(image, page_width, self._image_region(image))]
        for tile in tiles:
            self._slot_layouts[index].addWidget(tile)
        self._tiled[index] = tiles
        self._set_slot_height(index, sum(tile.height() for tile in tiles))

    def _release(self, index: int) -> None:
        for tile in self._tiled.pop(index, []):
            self._slot_layouts[index].removeWidget(tile)
            tile.deleteLater()

    def _sync_notice(self) -> None:
        """视口里有页没出来就挂提示:有失败的提示重试,否则提示加载中。"""
        if not self._urls:
            return
        top = self._scroll.verticalScrollBar().value()
        bottom = top + self._viewport.height()
        failed = loading = False
        for index in range(len(self._urls)):
            page_top = self._top(index)
            if page_top >= bottom:
                break
            if page_top + self._heights[index] <= top:
                continue
            if self._states[index] == "failed":
                failed = True
            if index not in self._tiled:
                loading = True
        if failed:
            self.set_status("图片加载失败,点击重试", failed=True)
        elif loading:
            self.set_status("加载中…")
        else:
            self._failed = False
            self._notice.hide()

    def _sync_current(self) -> None:
        """当前页 = 视口顶那一页;滚到章末时是最后一页。"""
        if not self._urls:
            return
        scrollbar = self._scroll.verticalScrollBar()
        if scrollbar.maximum() <= 0:
            # 整章内容完整落在视口内时没有可推导页码的滚动位置,保留显式翻页指定的页。
            current = self._current
        elif scrollbar.value() >= scrollbar.maximum():
            current = len(self._urls) - 1
        else:
            current = self._page_at(scrollbar.value())
            if current == self._next_start and scrollbar.value() < self._top(current) + _CHAPTER_SEPARATOR_HEIGHT:
                current -= 1
        if current != self._current:
            self._current = current
            self.current_page_changed.emit(current)

    def _page_at(self, y: int) -> int:
        top = 0
        for index, height in enumerate(self._heights):
            top += height
            if y < top:
                return index
        return len(self._heights) - 1

    def page_at(self, y: int) -> int:
        """内容纵坐标 ``y`` 落在第几页(右键复制/保存图片用)。"""
        return self._page_at(max(0, int(y))) if self._urls else 0


class _AutoScrollInterruptFilter(QObject):
    """只在自动阅读期间监听。长按和切出窗口暂停，其他手动操作结束自动阅读。"""

    def __init__(self, reader: MangaWindow) -> None:
        super().__init__(reader)
        self.reader = reader
        self._on_interrupt = reader._stop_auto_scroll
        self.press: QPoint | None = None
        self.paused_at: float | None = None
        self.inactive = False

    def reset(self) -> None:
        self.press = None
        self.paused_at = None
        self.inactive = False

    def _pause(self) -> None:
        if self.paused_at is None:
            self.paused_at = monotonic()
            self.reader._auto_scroll_timer.stop()

    def _resume(self) -> None:
        if self.paused_at is None or self.inactive or self.press is not None:
            return
        if self.reader._auto_scroll_dwell_since is not None:
            self.reader._auto_scroll_dwell_since += monotonic() - self.paused_at
        self.paused_at = None
        self.reader._auto_scroll_timer.start()

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if not self.reader._auto_scroll_timer.isActive() and self.paused_at is None:
            return False
        if watched is self.reader and kind == QEvent.Type.WindowDeactivate:
            if self.press is not None:
                self.reader._active_view()._press_pos = None
                self.press = None
            self.inactive = True
            self._pause()
        elif watched is self.reader and kind == QEvent.Type.WindowActivate:
            self.inactive = False
            self._resume()
        elif self.inactive:
            return False
        elif kind == QEvent.Type.MouseButtonPress:
            if not isinstance(watched, QWidget) or self.press is not None:
                return False  # 原生窗口的按下还会传给控件
            view = self.reader._active_view()
            # 图片分块、内容容器先收到同一次按下。让它冒泡到视口，
            # 与普通点击、拖动共用视口坐标，避免提前把按下当成中断。
            if watched is not view._viewport and view._viewport.isAncestorOf(watched):
                return False
            if watched is view._viewport and event.button() == Qt.MouseButton.LeftButton:
                self.press = event.position().toPoint()
                self._pause()
            else:
                self._on_interrupt()
        elif self.press is not None and kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            if watched is self.reader._active_view()._viewport:
                moved = (event.position().toPoint() - self.press).manhattanLength()
                if moved > _TAP_DRAG_TOLERANCE:
                    self._on_interrupt()
                elif kind == QEvent.Type.MouseButtonRelease:
                    if self.paused_at is not None and monotonic() - self.paused_at >= 0.4:
                        self.reader._active_view()._press_pos = None
                        self.press = None
                        self._resume()
                        return True
                    self._on_interrupt()
        elif kind in (QEvent.Type.Wheel, QEvent.Type.TouchBegin, QEvent.Type.MouseButtonDblClick):
            self._on_interrupt()
        elif kind == QEvent.Type.KeyPress and event.key() not in _AUTO_SCROLL_CONTROL_KEYS:
            self._on_interrupt()
        return False


class _MangaWindowSignals(QObject):
    chapter_loaded = Signal(int, int, str)  # 加载令牌, 章节下标, 错误信息(空=成功)
    chapter_prefetched = Signal(int, int, str)  # 发起时的章节令牌, 被预取的章节下标, 错误信息(空=成功)


class _ChapterPrefetch:
    """后台解析下一章的图片列表(为了提前预取它开头的页);翻进这一章时可等它完成再复用结果。"""

    __slots__ = ("token", "done", "error")

    def __init__(self, token: int) -> None:
        self.token = token
        self.done = threading.Event()
        self.error = ""


class MangaPageSlider(ProgressSlider):
    """底栏按页下标定位,沉浸模式的只读细条按已读页数计进度。"""

    def __init__(
        self, loader: MangaPageLoader, parent: QWidget | None = None, *, mini: bool = False
    ) -> None:
        super().__init__(
            Qt.Orientation.Horizontal,
            parent,
            handle_diameter=0 if mini else self.HANDLE_DIAMETER,
        )
        self._mini = mini
        self._loader = loader
        self.pages: list[str] = []
        self.failures: set[str] = set()
        if not mini:
            self.setToolTip("拖动定位到本章页面 · 浅灰色已缓存 · 蓝色加载中 · 红色加载失败")

    def page_status(self, url: str) -> str:
        if self._loader.cached_image(url) is not None:
            return "cached"
        if self._loader.is_pending(url):
            return "loading"
        return "failed" if url in self.failures else ""

    def _track_spans(self) -> Iterator[tuple[float, float, str]]:
        if not self.pages:
            return
        current = self.value()
        if self._mini:
            for index in range(current, len(self.pages)):
                if self._loader.cached_image(self.pages[index]) is not None:
                    yield index, index + 1, "cached"
            return

        # 把手左侧包含当前页。首页没有左侧空间,加载或失败时在右侧留出首段。
        split = current + 1
        if current == 0 and self.page_status(self.pages[0]) in ("loading", "failed"):
            split = 0
        for start, stop, left, right in (
            (0, split, 0, current),
            (split, len(self.pages), current, self.maximum()),
        ):
            if start >= stop:
                continue
            step = (right - left) / (stop - start)
            for index in range(start, stop):
                status = self.page_status(self.pages[index])
                if not status or (status == "cached" and index <= current):
                    continue
                position = left + (index - start) * step
                yield position, position + step, status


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
        favorite_is_active: Callable[[PlayerSession], bool] | None = None,
        favorite_toggle: Callable[[PlayerSession], None] | None = None,
    ) -> None:
        super().__init__(title="alist-tvbox 漫画", allow_minimize=True, allow_maximize=True, resizable=True)
        self._init_async_guard()
        self.controller = controller
        self.config = config
        self._save_config = save_config or (lambda: None)
        # 收藏的是作品(整个会话),不是某一章:宿主按会话给出收藏状态与切换。没接宿主(或详情还在
        # 加载的占位会话)时图标不显示,不留一个点了没反应的按钮。
        self._favorite_is_active = favorite_is_active
        self._favorite_toggle = favorite_toggle
        self._quit_requested = False
        self._app_quit_requested = False
        self.session: PlayerSession | None = None
        self.current_index = 0
        self._page_index = 0
        self._page_count = 0
        self._pages: list[str] = []
        self._cached_chapter: str | None = None
        self._page_headers: dict[str, str] = {}
        self._pending_page = 0
        self._chapter_token = 0
        self._anchor_bottom = False
        self._resume_fraction = 0.0
        self._undo_position: tuple[int, int, float] | None = None
        self._slider_jump_started = False
        self._read_chapters: set[str] = set()
        # 阅读区外观与自动阅读设置(右键菜单里选);真实值在 _restore_reading_preferences 里从配置读出来。
        self._reader_background = _READER_DEFAULT_BACKGROUND
        self._reader_brightness_level = 100
        self._auto_read_mode = "screen"
        self._auto_scroll_speed_choice = _AUTO_SCROLL_DEFAULT_SPEED
        # 在途/刚完成的"下一章预取",按章节下标:翻进同一章时等它,不重复请求源站。
        self._chapter_prefetches: dict[int, _ChapterPrefetch] = {}
        # 刚发起解析、还没回来的章节与发起时刻(章节列表的连点/回车连发不重复请求源站)。
        self._chapter_requested: tuple[int, float] | None = None
        # 本章内解析失败过(或解析出来没有图片)的章节:不在每次翻页时反复重试,换章后清空。
        self._prefetch_skipped: set[int] = set()
        # 本章内加载失败过的图片:不再作为预取自动重试,换章后清空。
        self._failed_pages: set[str] = set()
        self._page_retry_attempts: dict[str, int] = {}
        self._page_retry_url: str | None = None
        self._chrome_visible = True
        self._context_menu: QMenu | None = None  # 打开中的右键菜单(Esc 留给它自己关)
        self.help_dialog: ShortcutHelpDialog | None = None
        self._updating_volume_combo = False
        # 进全屏之前是不是最大化:退出全屏时回到原样,而不是掉回默认尺寸。
        self._maximized_before_fullscreen = False
        self._signals = _MangaWindowSignals()
        self._connect_async_signal(self._signals.chapter_loaded, self._handle_chapter_loaded)
        self._connect_async_signal(self._signals.chapter_prefetched, self._handle_chapter_prefetched)
        self._page_loader = page_loader or MangaPageLoader(
            fixed_lookahead_count=self._fixed_prefetch_count()
        )
        self._active_lookahead_count = self._page_loader.lookahead_count
        self._connect_async_signal(self._page_loader.loaded, self._handle_page_loaded)
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(600)
        self._progress_timer.setSingleShot(True)
        self._progress_timer.timeout.connect(self._report_progress)
        self._page_retry_timer = QTimer(self)
        self._page_retry_timer.setSingleShot(True)
        self._page_retry_timer.timeout.connect(self._retry_active_page)
        self._build_ui()
        self._restore_reading_preferences()
        # 自动阅读期间由应用事件过滤器处理暂停与手动中断。
        self._auto_scroll_timer = QTimer(self)
        self._auto_scroll_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._auto_scroll_timer.timeout.connect(self._auto_scroll_tick)
        self._auto_scroll_carry = 0.0
        # 当前屏内容就绪后开始计时,加载时间不计入阅读时间。
        self._auto_scroll_dwell_since: float | None = None
        self._auto_scroll_filter = _AutoScrollInterruptFilter(self)
        self._install_shortcuts()
        self.resize(1240, 860)
        # 阅读窗口一打开就最大化:漫画页在默认尺寸下看不清。状态在显示之前就置好,
        # 首帧即最大化,不会先弹出小窗再跳大;用户手动还原后,本次阅读期间不再强制。
        self.setWindowState(Qt.WindowState.WindowMaximized)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._mark_app_quit_requested)

    def _mark_app_quit_requested(self) -> None:
        self._app_quit_requested = True

    # ── UI 搭建 ───────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.windowTitleChanged.connect(self.title_bar().title_label.setToolTip)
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
        # 关闭按钮与播放窗口一致:退出应用;回主界面走"返回主窗口"或 Esc。
        self.title_bar().close_requested.disconnect()
        self.title_bar().close_requested.connect(self._quit_application)

        # 两种阅读区叠在一起:单页阅读与连读,由"阅读模式"决定显示哪一个。
        self.page_view = MangaPageView()
        self.continuous_view = MangaContinuousView(page_loader=self._page_loader)
        for view in (self.page_view, self.continuous_view):
            view._scroll.verticalScrollBar().valueChanged.connect(self._schedule_progress)
            view.page_turn_requested.connect(self._turn_page)
            view.chrome_toggle_requested.connect(self.toggle_chrome)
            view.retry_requested.connect(self._retry_current_page)
            view.context_menu_requested.connect(self._show_context_menu)
        self.continuous_view.current_page_changed.connect(self._handle_continuous_page_changed)
        self.continuous_view.scroll_before_start.connect(self._enter_previous_chapter)
        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.page_view)
        self.view_stack.addWidget(self.continuous_view)
        # 顶部浮层:界面隐藏/全屏时翻页报一下「章节 · 页码」,也用于书首书末等提示。
        # 对鼠标透明,不挡下面的点击分区。
        self._mini_progress_enabled = True
        self.mini_progress = MangaPageSlider(self._page_loader, self.view_stack, mini=True)
        self.mini_progress.setAccessibleName("本章阅读进度")
        self.mini_progress.hide()
        self.turn_countdown = QLabel(self.view_stack)
        self.turn_countdown.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.turn_countdown.setAccessibleName("距下次翻屏剩余时间")
        self.turn_countdown.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.turn_countdown.setStyleSheet(
            "color: white; background: rgba(0, 0, 0, 155);"
            "border: none; border-radius: 10px; padding: 3px 8px; font-size: 12px;"
        )
        self.turn_countdown.hide()
        self.position_toast = QLabel("", self.view_stack)
        self.position_toast.setObjectName("mangaPositionToast")
        self.position_toast.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.position_toast.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.position_toast.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self.position_toast.hide)

        self.bottom_bar = QWidget()
        self.bottom_bar.setObjectName("mangaBottomBar")
        self.prev_chapter_button = QPushButton("上一章")
        self.prev_page_button = QPushButton("上一页")
        self.prev_chapter_button.setToolTip("上一章 (Ctrl+← / PageUp)")
        self.prev_page_button.setToolTip("上一页 (Backspace / ↑):长页或连读时先翻一屏,到头才翻页;← 直接跳上一张")
        self.page_slider = MangaPageSlider(self._page_loader)
        self.page_slider.setPageStep(1)
        self.page_slider.failures = self._failed_pages
        self.page_label = QLabel("— / —")
        self.next_page_button = QPushButton("下一页")
        self.next_chapter_button = QPushButton("下一章")
        self.next_page_button.setToolTip("下一页 (Space / ↓):长页或连读时先翻一屏,到头才翻页;→ 直接跳下一张")
        self.next_chapter_button.setToolTip("下一章 (Ctrl+→ / PageDown)")
        self.layout_combo = QComboBox()
        self.layout_combo.setToolTip("阅读布局:单页翻页、整章连读或跨章连读")
        self.layout_combo.setMaximumWidth(108)
        self.layout_combo.addItem("单页", _LAYOUT_SINGLE)
        self.layout_combo.addItem("连读", _MODE_CONTINUOUS)
        self.layout_combo.addItem("跨章连读", _MODE_SEAMLESS)
        self.layout_label = QLabel("布局")
        self.layout_label.setToolTip("选择单页翻页、整章连读或跨章连读")
        self.scale_combo = QComboBox()
        self.scale_combo.setToolTip("图片缩放:自动、适应窗口或适应宽度")
        self.scale_combo.setMaximumWidth(116)
        self.scale_combo.addItem("自动缩放", _MODE_AUTO)
        self.scale_combo.addItem("适应窗口", _MODE_FIT_WINDOW)
        self.scale_combo.addItem("适应宽度", _MODE_FIT_WIDTH)
        self.scale_label = QLabel("缩放")
        self.scale_label.setToolTip("选择图片如何适应阅读区")
        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setToolTip("缩小 (-)")
        self.zoom_label = QLabel("100%")
        self.zoom_label.setToolTip("缩放倍率 = 适应模式基准 × 此倍率；适应宽度下 100% 铺满阅读区，按 0 恢复")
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
        self.layout_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scale_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.prev_chapter_button.clicked.connect(lambda: self._turn_chapter(-1))
        self.prev_page_button.clicked.connect(lambda: self._turn_page(-1))
        self.next_page_button.clicked.connect(lambda: self._turn_page(1))
        self.next_chapter_button.clicked.connect(lambda: self._turn_chapter(1))
        self.page_slider.valueChanged.connect(self._on_page_slider_changed)
        self.page_slider.sliderReleased.connect(self._apply_slider_page)
        # 拖动滑块时经过的页不逐页翻:松手(或停顿这么久)后才真正跳到落点。
        self._slider_apply_timer = QTimer(self)
        self._slider_apply_timer.setSingleShot(True)
        self._slider_apply_timer.setInterval(_SLIDER_APPLY_DELAY_MS)
        self._slider_apply_timer.timeout.connect(self._apply_slider_page)
        self.layout_combo.currentIndexChanged.connect(lambda _index: self._apply_reading_layout())
        self.scale_combo.currentIndexChanged.connect(lambda _index: self._apply_scale_mode())
        self.zoom_out_button.clicked.connect(self._change_zoom(self.page_view.zoom_out))
        self.zoom_in_button.clicked.connect(self._change_zoom(self.page_view.zoom_in))
        bar_layout = QHBoxLayout(self.bottom_bar)
        bar_layout.setContentsMargins(12, 8, 12, 8)
        bar_layout.setSpacing(8)
        for widget in (self.prev_chapter_button, self.prev_page_button):
            bar_layout.addWidget(widget)
        bar_layout.addWidget(self.page_slider, 1)
        bar_layout.addWidget(self.page_label)
        for widget in (self.next_page_button, self.next_chapter_button):
            bar_layout.addWidget(widget)
        for label, combo in ((self.layout_label, self.layout_combo), (self.scale_label, self.scale_combo)):
            bar_layout.addWidget(label)
            bar_layout.addWidget(combo)
        bar_layout.addWidget(self.zoom_out_button)
        bar_layout.addWidget(self.zoom_label)
        bar_layout.addWidget(self.zoom_in_button)

        reading_area = QWidget()
        reading_layout = QVBoxLayout(reading_area)
        reading_layout.setContentsMargins(0, 0, 0, 0)
        reading_layout.setSpacing(0)
        reading_layout.addWidget(self.view_stack, 1)
        reading_layout.addWidget(self.bottom_bar)

        self.sidebar = QFrame()
        self.sidebar.setObjectName("mangaSidebar")
        self.sidebar.setMinimumWidth(220)
        self.sidebar.setMaximumWidth(440)
        self.title_label = QLabel("")
        self.title_label.setWordWrap(True)
        # 标题可选中复制(与媒体详情页的标题一致):拖选后 Ctrl+C。点过标题焦点会落在它身上,
        # 实测方向键/空格/换章快捷键照常触发,不会被可选中的文字抢走。
        self.title_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.volume_combo = QComboBox()
        self.volume_combo.setVisible(False)
        self.volume_combo.currentIndexChanged.connect(self._on_volume_changed)
        self.chapter_search = QLineEdit()
        self.chapter_search.setPlaceholderText("搜索章节或序号")
        self.chapter_search.setClearButtonEnabled(True)
        self.chapter_search.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.chapter_search.textChanged.connect(self._filter_chapters)
        self.chapter_search.returnPressed.connect(self._open_search_result)
        self.chapter_search.installEventFilter(self)
        self.reverse_chapters = QPushButton("倒序")
        self.reverse_chapters.setToolTip("切换章节列表顺序")
        self.reverse_chapters.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.reverse_chapters.setCheckable(True)
        self.reverse_chapters.toggled.connect(self._reverse_chapter_order)
        self._chapter_items: dict[int, QListWidgetItem] = {}
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        search_row.addWidget(self.chapter_search, 1)
        search_row.addWidget(self.reverse_chapters)
        self.chapter_list = QListWidget()
        self.chapter_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.chapter_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.chapter_list.setUniformItemSizes(True)
        # 鼠标单击、键盘回车、双击三个入口都打开章节:只接 itemClicked 时,方向键移过高亮后按回车没反应。
        self.chapter_list.itemClicked.connect(self._on_chapter_clicked)
        self.chapter_list.itemActivated.connect(self._on_chapter_clicked)
        self.chapter_progress_label = QLabel("章节进度 —")
        self.chapter_progress_label.setObjectName("mangaChapterProgressLabel")
        self.chapter_progress_label.setWordWrap(True)
        self.locate_chapter_button = QPushButton()
        self.locate_chapter_button.setToolTip("定位当前章")
        self.locate_chapter_button.setAccessibleName("定位当前章")
        self.locate_chapter_button.setIconSize(QSize(16, 16))
        self.locate_chapter_button.setFixedSize(24, 24)
        self.locate_chapter_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.locate_chapter_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.locate_chapter_button.clicked.connect(self._locate_current_chapter)
        chapter_progress_row = QHBoxLayout()
        chapter_progress_row.setSpacing(4)
        chapter_progress_row.addWidget(self.chapter_progress_label, 1)
        chapter_progress_row.addWidget(self.locate_chapter_button)
        self.chapter_progress_bar = QProgressBar()
        self.chapter_progress_bar.setObjectName("mangaChapterProgressBar")
        self.chapter_progress_bar.setRange(0, 100)
        self.chapter_progress_bar.setValue(0)
        self.chapter_progress_bar.setTextVisible(False)
        self.chapter_progress_bar.setFixedHeight(6)
        self.synopsis_panel = QWidget()
        synopsis_layout = QVBoxLayout(self.synopsis_panel)
        synopsis_layout.setContentsMargins(0, 0, 0, 0)
        synopsis_layout.setSpacing(6)
        self.synopsis_heading = QLabel("作品详情")
        self.synopsis_heading.setObjectName("mangaDetailsHeading")
        # 标题后面紧跟收藏图标,与播放窗口「影片详情」标题行同款。
        self.favorite_button = QPushButton("")
        self.favorite_button.setObjectName("mangaFavoriteButton")
        self.favorite_button.setIconSize(QSize(16, 16))
        self.favorite_button.setFixedSize(24, 24)
        self.favorite_button.setCursor(Qt.CursorShape.PointingHandCursor)
        # 与底栏按钮一致不抢键盘焦点:空格/方向键恒为翻页。
        self.favorite_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.favorite_button.clicked.connect(self._toggle_current_favorite)
        self.synopsis_view = QTextBrowser()
        self.synopsis_view.setObjectName("mangaDetailsView")
        self.synopsis_view.setOpenLinks(False)
        self.synopsis_view.setOpenExternalLinks(False)
        self.synopsis_view.setMaximumHeight(220)
        self.synopsis_view.setMinimumHeight(72)
        self.synopsis_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.synopsis_heading_row = QHBoxLayout()
        self.synopsis_heading_row.setContentsMargins(0, 0, 0, 0)
        self.synopsis_heading_row.setSpacing(6)
        self.synopsis_heading_row.addWidget(self.synopsis_heading)
        self.synopsis_heading_row.addWidget(self.favorite_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.synopsis_heading_row.addStretch(1)
        synopsis_layout.addLayout(self.synopsis_heading_row)
        synopsis_layout.addWidget(self.synopsis_view)
        self.synopsis_panel.hide()
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(12, 12, 12, 12)
        sidebar_layout.setSpacing(8)
        sidebar_layout.addWidget(self.title_label)
        sidebar_layout.addWidget(self.volume_combo)
        sidebar_layout.addLayout(chapter_progress_row)
        sidebar_layout.addWidget(self.chapter_progress_bar)
        sidebar_layout.addLayout(search_row)
        sidebar_layout.addWidget(self.chapter_list, 1)
        sidebar_layout.addWidget(self.synopsis_panel)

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

    def _fixed_prefetch_count(self) -> int | None:
        """勾了「固定预取张数」时返回张数;None=按网速/内存自适应。"""
        config = self.config
        if config is None or not getattr(config, "manga_prefetch_fixed", False):
            return None
        try:
            return int(getattr(config, "manga_prefetch_count", 12))
        except (TypeError, ValueError):
            return 12

    def _restore_reading_preferences(self) -> None:
        prefs = reading_preferences(self.session)
        self._mini_progress_enabled = bool(prefs.get("mini_progress", True))
        width = prefs.get("max_width", 0)
        for view in (self.page_view, self.continuous_view):
            view.max_reading_width = width if width in _READING_WIDTHS else 0
            view.crop_borders = prefs.get("crop_borders") is True
        layout = str(prefs.get("layout", getattr(self.config, "manga_reading_layout", _MODE_CONTINUOUS)))
        if layout not in {_LAYOUT_SINGLE, _MODE_CONTINUOUS, _MODE_SEAMLESS}:
            layout = _MODE_CONTINUOUS
        scale_mode = str(prefs.get("scale", getattr(self.config, "manga_scale_mode", _MODE_AUTO)))
        if scale_mode not in {_MODE_AUTO, _MODE_FIT_WINDOW, _MODE_FIT_WIDTH}:
            scale_mode = _MODE_AUTO
        try:
            zoom = float(prefs.get("zoom", getattr(self.config, "manga_zoom", 1.0)))
        except (TypeError, ValueError):
            zoom = 1.0
        if not math.isfinite(zoom):
            zoom = 1.0
        zoom = min(_ZOOM_MAX, max(_ZOOM_MIN, zoom))

        layout_signals = self.layout_combo.blockSignals(True)
        scale_signals = self.scale_combo.blockSignals(True)
        self.layout_combo.setCurrentIndex(self.layout_combo.findData(layout))
        self.scale_combo.setCurrentIndex(self.scale_combo.findData(scale_mode))
        self.layout_combo.blockSignals(layout_signals)
        self.scale_combo.blockSignals(scale_signals)
        self.page_view.set_mode(scale_mode)
        self.continuous_view.set_mode(scale_mode)
        self.page_view.set_zoom(zoom)
        self.continuous_view.set_zoom(zoom)
        self.zoom_label.setText(f"{round(zoom * 100)}%")
        self.view_stack.setCurrentWidget(self.continuous_view if self._continuous() else self.page_view)
        # 背景色、亮度、自动阅读设置没有常驻控件,右键菜单里选;这里读出来备着。
        background = str(getattr(self.config, "manga_background", _READER_DEFAULT_BACKGROUND) or "")
        self._reader_background = background if background in _READER_PALETTES else _READER_DEFAULT_BACKGROUND
        try:
            brightness = int(getattr(self.config, "manga_brightness", 100))
        except (TypeError, ValueError):
            brightness = 100
        self._reader_brightness_level = brightness if brightness in _READER_BRIGHTNESS_LEVELS else 100
        mode = getattr(self.config, "manga_auto_read_mode", "screen")
        self._auto_read_mode = mode if mode in _AUTO_READ_MODES else "screen"
        speed = str(getattr(self.config, "manga_auto_scroll_speed", _AUTO_SCROLL_DEFAULT_SPEED) or "")
        self._auto_scroll_speed_choice = speed if speed in _AUTO_SCROLL_SPEEDS else _AUTO_SCROLL_DEFAULT_SPEED
        self._apply_reader_appearance()

    def _install_shortcuts(self) -> None:
        # 窗口级快捷键优先于控件:按钮/滑块已设 NoFocus,方向键与空格恒为翻页。
        # 方向键左右直接跳到上/下一张;空格、Backspace、上下方向键是阅读流按键,长页或连读时先翻一屏;
        # PageUp/Down 换章。
        # 键名写 "PgUp"/"PgDown":"PageUp"/"PageDown" 不是合法键名,会被静默解析成未知键,快捷键永远不触发。
        bindings = (
            ("Ctrl+F", self._focus_chapter_search),
            ("Ctrl+Z", self._undo_jump),
            ("Left", lambda: self._jump_page(-1)),
            ("PgUp", lambda: self._step_chapter(-1)),
            ("Backspace", lambda: self._turn_page(-1)),
            ("Up", lambda: self._scroll_key(-1)),
            ("Right", lambda: self._jump_page(1)),
            ("PgDown", lambda: self._step_chapter(1)),
            ("Space", lambda: self._turn_page(1)),
            ("Down", lambda: self._scroll_key(1)),
            ("A", self.toggle_auto_scroll),
            ("[", lambda: self._step_auto_scroll_speed(-1)),
            ("]", lambda: self._step_auto_scroll_speed(1)),
            ("Home", lambda: self._turn_page_to(0)),
            ("End", lambda: self._turn_page_to(self._page_count - 1)),
            ("Ctrl+Left", lambda: self._step_chapter(-1)),
            ("Ctrl+Right", lambda: self._step_chapter(1)),
            ("+", self._change_zoom(self.page_view.zoom_in)),
            ("=", self._change_zoom(self.page_view.zoom_in)),
            ("-", self._change_zoom(self.page_view.zoom_out)),
            ("_", self._change_zoom(self.page_view.zoom_out)),
            ("0", self._change_zoom(self.page_view.reset_zoom)),
            ("H", self.toggle_chrome),
            ("F11", self.toggle_fullscreen),
            ("Esc", self._handle_escape),
        )
        for sequence, handler in bindings:
            if QKeySequence(sequence)[0].key() not in _AUTO_SCROLL_CONTROL_KEYS:
                handler = self._user_action(handler)
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(handler)
        # 与播放窗口同款:F1 打开本窗口的快捷键帮助;
        # Ctrl+Q 是标题栏关闭按钮(退出应用)的键盘等价物。
        self.help_shortcut = QShortcut(QKeySequence(Qt.Key.Key_F1), self)
        self.help_shortcut.activated.connect(self._show_shortcut_help)
        self.quit_shortcut = QShortcut(QKeySequence.StandardKey.Quit, self)
        self.quit_shortcut.activated.connect(self._quit_application)

    def _show_shortcut_help(self) -> None:
        dialog = show_shortcut_help_dialog(
            self,
            context="manga_window",
            existing_dialog=self.help_dialog,
            quit_sequence=self.quit_shortcut.key(),
        )
        if dialog is self.help_dialog:
            return
        self.help_dialog = dialog
        dialog.destroyed.connect(self._clear_help_dialog_reference)

    def _clear_help_dialog_reference(self, *_args) -> None:
        self.help_dialog = None

    def _close_help_dialog(self) -> None:
        dialog = self.help_dialog
        if dialog is None:
            return
        self.help_dialog = None
        dialog.close()

    def _apply_theme(self) -> None:
        manager = current_theme_manager()
        theme = current_resolved_theme()
        tokens = manager.tokens_for(theme)
        player_tokens = manager.player_tokens_for(theme)
        self.refresh_window_chrome()
        # 帮助对话框开着时跟着换肤。
        if self.help_dialog is not None:
            self.help_dialog.refresh_window_chrome()
        self.sidebar.setStyleSheet(build_player_panel_qss(tokens))
        self.chapter_list.setStyleSheet(build_player_list_qss(tokens))
        self.chapter_progress_label.setStyleSheet(
            f"color: {tokens.text_secondary}; background: transparent;"
        )
        self.chapter_progress_bar.setStyleSheet(
            "QProgressBar { border: none; border-radius: 3px; background-color: "
            f"{tokens.panel_alt_bg}; }} QProgressBar::chunk {{ border-radius: 3px; "
            f"background-color: {tokens.accent}; }}"
        )
        self.page_slider.apply_theme(player_tokens)
        self.mini_progress.apply_theme(player_tokens)
        self.synopsis_heading.setStyleSheet(f"color: {tokens.text_secondary}; font-weight: 600; background: transparent;")
        self.synopsis_view.setStyleSheet(build_player_text_panel_qss(tokens, padding="8px 10px"))
        # 侧栏小图标透明底、悬浮才出底色。
        icon_button_qss = (
            "QPushButton { background: transparent; border: none; border-radius: 8px; padding: 0; }"
            f"QPushButton:hover {{ background-color: {tokens.panel_alt_bg}; }}"
            f"QPushButton:pressed {{ background-color: {tokens.input_bg}; }}"
        )
        self.favorite_button.setStyleSheet(icon_button_qss)
        self.locate_chapter_button.setStyleSheet(icon_button_qss)
        self.locate_chapter_button.setIcon(
            tint_icon(
                load_icon(self._icons_dir / "pin-filled.svg"), tokens.accent, size=self.locate_chapter_button.iconSize()
            )
        )
        self._refresh_chapter_marks()
        self._refresh_favorite_button()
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
            f"QWidget#mangaBottomBar {{ background: {player_tokens.player_overlay_bg}; }}\n"
            f"QLabel {{ color: {player_tokens.player_text_on_dark}; background: transparent; }}\n"
            f"QComboBox {{ color: {player_tokens.player_text_on_dark}; background: transparent; }}\n"
            f"{control_qss}"
        )
        # 顶部浮层沿用播放窗口跳过横幅的配色,但底色半透明(阅读区是普通控件,不像 mpv 原生窗口
        # 那样画不了半透明子控件):浮层压在漫画内容上,能少遮一点是一点,文字仍不透明。
        toast_background = QColor(player_tokens.player_overlay_bg)
        toast_background.setAlphaF(_TOAST_BACKGROUND_OPACITY)
        self.position_toast.setStyleSheet(
            f"QLabel#mangaPositionToast {{ background-color: {toast_background.name(QColor.NameFormat.HexArgb)};"
            f" border: 1px solid {player_tokens.player_button_border}; border-radius: 16px;"
            f" color: {player_tokens.player_text_on_dark}; font-size: 14px; padding: 6px 16px; }}"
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
        for combo in (self.layout_combo, self.scale_combo):
            combo.setStyleSheet(control_combo_qss)
            combo.view().setStyleSheet(control_popup_qss)
            configure_flat_combobox(
                combo,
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

    def resume_cached_chapter(self, record: HistoryRecord) -> None:
        """详情尚在加载时,按本地历史位置打开上一章的磁盘缓存。"""
        session = self.session
        if not session or not session.is_placeholder or not record.no_sync or session.vod.vod_id != record.key:
            return
        cached = cached_chapter(session, record)
        if not cached:
            return
        chapter, pages = cached
        page, offset = divmod(record.position, 1000)
        if not 0 <= page < len(pages) or not all(map(is_cache_reference, pages)):
            return
        if not self._page_loader.has_cached_page(pages[page]):
            return
        self._cached_chapter = chapter
        self._pending_page = page
        self._resume_fraction = offset / 1000
        self._display_pages(pages, {})

    def open_session(self, session: PlayerSession) -> None:
        self._stop_auto_scroll()
        self._flush_progress()
        start_index = min(max(0, int(session.start_index)), len(session.playlist) - 1)
        keep_cached = (
            self._cached_chapter is not None
            and self.session is not None and self.session.is_placeholder
            and not session.is_placeholder and start_index >= 0
            and work_key(self.session) == work_key(session)
            and self._cached_chapter == chapter_digest(session, start_index)
        )
        self._chapter_token += 1
        self.session = session
        self._undo_position = None
        self._read_chapters = read_chapters(session)
        self.current_index = 0
        if not keep_cached:
            self._cached_chapter = None
            self._pages = []
            self._page_count = 0
            self._page_index = 0
            self._pending_page = 0
            self._resume_fraction = 0.0
            self.page_view.clear()
            self.continuous_view.clear()
            self._restore_reading_preferences()
        self._slider_apply_timer.stop()
        # 换了会话:旧会话的在途预取结果按令牌丢弃,这里只需清掉登记。
        self._chapter_prefetches.clear()
        self._prefetch_skipped.clear()
        self._failed_pages.clear()
        self._progress_timer.stop()
        title = str(getattr(getattr(session, "vod", None), "vod_name", "") or "").strip()
        self.title_label.setText(title or str(getattr(session, "initial_vod_name", "") or ""))
        self._set_details(getattr(session, "vod", None))
        self._render_volumes()
        self._render_chapters()
        if session.is_placeholder or not session.playlist:
            self._show_chapter_status(str(getattr(session, "initial_log_message", "") or "正在加载详情…"))
            self._update_controls()
            return
        # start_position_seconds 在漫画会话里就是续读页下标(PlayerController.report_manga_progress)。
        self._load_chapter(
            start_index, max(0, int(session.start_position_seconds)), session.manga_page_fraction, keep_cached=keep_cached
        )

    def _set_details(self, vod) -> None:
        rows = (
            ("作者", getattr(vod, "vod_director", "")),
            ("更新状态", getattr(vod, "vod_remarks", "")),
            ("更新时间", getattr(vod, "vod_time", "")),
            ("类别", getattr(vod, "type_name", "")),
            ("年份", getattr(vod, "vod_year", "")),
            ("地区", getattr(vod, "vod_area", "")),
        )
        lines = [f"{label}：{text}" for label, value in rows if (text := str(value or "").strip())]
        synopsis = str(getattr(vod, "vod_content", "") or "").strip()
        if synopsis:
            if lines:
                lines.append("")
            lines.extend(("简介", synopsis))
        self.synopsis_view.setPlainText("\n".join(lines))
        # 详情加载完成后标题行常驻(收藏入口不能因为源站没给简介而消失),正文没有内容才收起。
        loaded = self._details_loaded()
        self.synopsis_panel.setVisible(loaded)
        self.synopsis_view.setVisible(loaded and bool(lines))
        self._refresh_favorite_button()

    def _details_loaded(self) -> bool:
        """真实会话已到(不是还在加载详情的占位会话)。"""
        session = self.session
        return session is not None and not bool(getattr(session, "is_placeholder", False))

    # ── 收藏 ──────────────────────────────────────────────────────────────

    def _refresh_favorite_button(self) -> None:
        """与播放窗口同款:空心/实心红心按收藏状态切换;没接宿主或详情还在加载时不显示。"""
        loaded = self._details_loaded()
        wired = self._favorite_is_active is not None and self._favorite_toggle is not None
        active = loaded and wired and bool(self._favorite_is_active(self.session))
        self.favorite_button.setVisible(loaded and wired)
        tooltip = "取消收藏" if active else "加入收藏"
        self.favorite_button.setToolTip(tooltip)
        self.favorite_button.setAccessibleName(tooltip)
        self.favorite_button.setProperty("favorite_active", active)
        self._set_favorite_button_icon(active)

    def _set_favorite_button_icon(self, active: bool) -> None:
        tokens = current_theme_manager().tokens_for(current_resolved_theme())
        icon_name = "favorite-filled.svg" if active else "favorite.svg"
        color = _FAVORITE_ACTIVE_ICON_COLOR if active else tokens.text_secondary
        self.favorite_button.setProperty("icon_name", icon_name)
        self.favorite_button.setIcon(
            tint_icon(load_icon(self._icons_dir / icon_name), color, size=self.favorite_button.iconSize())
        )

    def _toggle_current_favorite(self) -> None:
        if not self._details_loaded() or self._favorite_toggle is None:
            return
        self._favorite_toggle(self.session)
        self._refresh_favorite_button()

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
        self._chapter_items.clear()
        self.chapter_list.clear()
        self.chapter_search.clear()
        chapters = session.playlist if session is not None else []
        self.chapter_search.setVisible(bool(chapters))
        self.reverse_chapters.setVisible(bool(chapters))
        order = range(len(chapters))
        for index in reversed(order) if self.reverse_chapters.isChecked() else order:
            title = playlist_item_display_title(chapters[index], "original") or "—"
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.chapter_list.addItem(item)
            self._chapter_items[index] = item

        self._refresh_chapter_marks()

    def _refresh_chapter_marks(self) -> None:
        for index in range(self.chapter_list.count()):
            self._mark_chapter(index, index == self.current_index)

    def _remember_finished_chapter(self) -> None:
        session = self.session
        if not session or not self._pages or self._page_index != self._page_count - 1:
            return
        view = self._active_view()
        scrollbar = view._scroll.verticalScrollBar()
        if self._resume_fraction:
            return
        if self._continuous():
            if len(view._states) < self._page_count or view._states[self._page_count - 1] != "ready":
                return
            if scrollbar.value() + view.viewport_height() < view._top(self._page_count):
                return
        elif scrollbar.value() < scrollbar.maximum() or view._image is None or not view._notice.isHidden():
            return
        self._record_chapter_read()

    def _record_chapter_read(self) -> None:
        session = self.session
        if not session or not self._pages:
            return
        key = chapter_key(session, self.current_index)
        if key not in self._read_chapters:
            self._read_chapters.update(read_chapters(session, finished=key))

    def _mark_chapter(self, index: int, reading: bool) -> None:
        # 方向键只移动列表选中行,阅读标记跟着实际打开的章节走。
        item = self._chapter_items.get(index)
        if item is None:
            return
        font = item.font()
        font.setBold(reading)
        item.setFont(font)
        item.setIcon(self.locate_chapter_button.icon() if reading else QIcon())
        finished = chapter_key(self.session, index) in self._read_chapters
        tokens = current_theme_manager().tokens_for(current_resolved_theme())
        item.setForeground(QColor(tokens.text_secondary if finished and not reading else tokens.text_primary))
        status = "当前阅读章节" if reading else "已读" if finished else ""
        item.setToolTip(f"{item.text()}\n{status}" if status else item.text())
        item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, status)

    def _locate_current_chapter(self) -> None:
        self.chapter_search.clear()
        item = self._chapter_items.get(self.current_index)
        if item is not None:
            self.chapter_list.setCurrentItem(item)
            self.chapter_list.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)

    def _focus_chapter_search(self) -> None:
        if not self._chrome_visible:
            self._set_chrome_visible(True)
        self.chapter_search.setFocus()
        self.chapter_search.selectAll()

    def _filter_chapters(self) -> None:
        query = self.chapter_search.text().strip().casefold()
        for index, item in self._chapter_items.items():
            item.setHidden(query not in item.text().casefold() and query != str(index + 1))
        if query:
            match = next((item for i, item in self._chapter_items.items() if str(i + 1) == query), None)
            match = match or next((item for item in self._chapter_items.values() if not item.isHidden()), None)
            self.chapter_list.setCurrentItem(match)

    def _open_search_result(self) -> None:
        item = self.chapter_list.currentItem()
        if item is not None and not item.isHidden():
            self.chapter_list.setFocus()
            self._on_chapter_clicked(item)

    def _reverse_chapter_order(self, reverse: bool) -> None:
        self.reverse_chapters.setText("正序" if reverse else "倒序")
        query = self.chapter_search.text()
        self._render_chapters()
        self._locate_current_chapter()
        self.chapter_search.setText(query)

    def _on_chapter_clicked(self, item: QListWidgetItem) -> None:
        row = item.data(Qt.ItemDataRole.UserRole)
        if row is None or row < 0:
            return
        # 双击的第二下、回车连发:这一章刚请求过、还在解析,不重复请求源站。
        requested = self._chapter_requested
        if (
            row == self.current_index
            and requested is not None
            and requested[0] == row
            and monotonic() - requested[1] < _CHAPTER_REQUEST_DEBOUNCE_SECONDS
        ):
            return
        if row != self.current_index or not self._pages:
            self._jump_to_chapter(row)

    def _on_volume_changed(self, index: int) -> None:
        session = self.session
        if self._updating_volume_combo or session is None:
            return
        if not (0 <= index < len(session.playlists)):
            return
        self._flush_progress()
        self._pages = []
        self._undo_position = None
        session.playlist_index = index
        session.playlist = session.playlists[index]
        # 同步分组坐标,续读才能回到同一卷(与播放窗口切线路的坐标口径一致)。
        _, _, flat_to_pair = self.controller._flatten_source_groups(session.source_groups)
        source_group_index, source_index = flat_to_pair.get(index, (0, 0))
        session.source_group_index = source_group_index
        session.source_index = source_index
        self._render_chapters()
        self._load_chapter(0, 0)

    def _load_chapter(self, index: int, page: int = 0, fraction: float = 0.0, *, keep_cached: bool = False) -> None:
        session = self.session
        if session is None or not (0 <= index < len(session.playlist)):
            return
        self._slider_apply_timer.stop()
        self._slider_jump_started = False
        self._active_view()._tap_timer.stop()
        self._cancel_page_retry()
        self._page_retry_attempts.clear()
        if not keep_cached:
            self._flush_progress()
        item = session.playlist[index]
        self._mark_chapter(self.current_index, False)
        self.current_index = index
        if not keep_cached:
            self._cached_chapter = None
            self._pending_page = int(page)
            self._resume_fraction = fraction
            self._pages = []
            self._page_count = 0
            self._page_index = 0
        # 章末预取可能正在后台解析这一章:认领它(取走登记),稍后复用结果,不重复请求源站。
        # 只认当前阅读上下文发起的预取,所以要在下面自增章节令牌之前比较。
        pending = self._chapter_prefetches.pop(index, None)
        if pending is not None and pending.token != self._chapter_token:
            pending = None  # 是更早的阅读上下文留下的,不拿来当这一章的结果
        self._chapter_token += 1
        self._prefetch_skipped.clear()
        self._failed_pages.clear()
        self._mark_chapter(index, True)
        self._locate_current_chapter()
        if item.manga_pages:
            self._show_pages(item)
            return
        token = self._chapter_token
        if not keep_cached:
            self._show_chapter_status("正在加载章节…")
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

        self._chapter_requested = (index, monotonic())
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
            self._active_view().set_status(f"章节加载失败: {error}(点击重试)", failed=True)
            return
        if not item.manga_pages:
            self._active_view().set_status("该章节没有返回漫画图片(点击重试)", failed=True)
            return
        self._show_pages(item)

    def _show_pages(self, item) -> None:
        if self._cached_chapter is not None:
            # 后台刷新期间可能已翻页,按此刻的位置接上新地址。
            self._pending_page = self._page_index
            self._resume_fraction = self._resume_fraction or self._active_view().page_fraction()
            self._cached_chapter = None
        remember_chapter(self.session, self.current_index, list(map(page_cache_key, item.manga_pages)))
        self._display_pages(list(item.manga_pages), dict(item.headers or {}))

    def _display_pages(self, pages: list[str], headers: dict[str, str]) -> None:
        self._pages = pages
        self._page_headers = headers
        self._page_count = len(self._pages)
        # _LAST_PAGE = 接在末页(往回翻越过章首);续读页越界(章节更新后页数变少)也落在末页。
        page = self._page_count - 1 if self._pending_page < 0 else min(self._pending_page, self._page_count - 1)
        if page != self._pending_page:
            self._resume_fraction = 0.0
        self._page_index = page
        at_end = self._pending_page < 0
        if self._continuous():
            self.continuous_view.set_pages(
                self._pages, self._page_headers, start=page, at_end=at_end, lookahead_count=self._active_lookahead_count
            )
        self._set_page(page, report=False, bottom=at_end)
        if self._page_loader.cached_image(self._pages[page]) is not None:
            self._queue_resume()
        self._report_progress()
        self._announce_position()

    # ── 翻页 ──────────────────────────────────────────────────────────────

    def _turn_page(self, direction: int) -> None:
        """阅读流(空格/Backspace/↑/↓/点击分区/翻页按钮):先翻一屏,到页底或章底才跳到上/下一张。"""
        if not self._pages:
            return
        if self._active_view().scroll_by_screen(direction):
            self._announce_position()
            return  # 这一页/这一列里还有没看到的一屏,不跳过内容
        self._jump_page(direction)

    def _scroll_key(self, direction: int) -> None:
        """↑/↓:阅读流按键,与空格/Backspace 同义(先翻一屏,到头才翻页/跨章)。

        章节列表有焦点时这两个键归列表:移动高亮,回车再打开。
        """
        if self.chapter_list.hasFocus():
            self._move_chapter_highlight(direction)
            return
        self._turn_page(direction)

    def _move_chapter_highlight(self, direction: int) -> None:
        count = self.chapter_list.count()
        if count <= 0:
            return
        row = self.chapter_list.currentRow() + direction
        while 0 <= row < count:
            if not self.chapter_list.isRowHidden(row):
                self.chapter_list.setCurrentRow(row)
                self.chapter_list.scrollToItem(self.chapter_list.item(row))
                return
            row += direction

    # ── 自动阅读 ──────────────────────────────────────────────────────────

    def _auto_scroll_speed(self) -> int:
        """当前档位换算成每秒像素:视口高度 × 档位百分比。"""
        percent = _AUTO_SCROLL_SPEEDS[self._auto_scroll_speed_choice]
        return max(1, round(self._active_view().viewport_height() * percent / 100))

    @staticmethod
    def _screen_seconds(key: str) -> float:
        return 100 / _AUTO_SCROLL_SPEEDS[key]

    def _auto_scroll_speed_text(self, key: str) -> str:
        """档位的菜单项 / 提示文字,带上"几秒滚完一屏",比百分比直观。"""
        label = dict((speed_key, text) for text, speed_key in _AUTO_SCROLL_SPEED_LABELS).get(key, "中")
        seconds = self._screen_seconds(key)
        pace = f"{seconds:.1f}".rstrip("0").rstrip(".")  # 12.5 → 12.5;6.7 → 6.7;5.0 → 5
        return f"{label}(约 {pace} 秒一屏)"

    def _step_auto_scroll_speed(self, direction: int) -> None:
        """[ / ]:自动阅读减一档 / 加一档。阅读时调速即时生效;到头了就停在最高或最低档。"""
        keys = list(_AUTO_SCROLL_SPEEDS)
        index = keys.index(self._auto_scroll_speed_choice)
        target = min(len(keys) - 1, max(0, index + direction))
        self._set_auto_scroll_speed(keys[target])
        self._show_position_toast(f"自动阅读速度 {self._auto_scroll_speed_text(self._auto_scroll_speed_choice)}")

    def toggle_auto_scroll(self) -> None:
        """按选定方式开始或停止自动阅读。"""
        if self._auto_scroll_timer.isActive() or self._auto_scroll_filter.paused_at is not None:
            self._stop_auto_scroll()
            return
        if not self._pages:
            return
        self._auto_scroll_carry = 0.0
        self._auto_scroll_dwell_since = None
        interval = _AUTO_READ_POLL_MS if self._auto_read_mode == "screen" else _AUTO_SCROLL_INTERVAL_MS
        self._auto_scroll_timer.start(interval)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self._auto_scroll_filter)
        mode = _AUTO_READ_MODES[self._auto_read_mode]
        pace = self._auto_scroll_speed_text(self._auto_scroll_speed_choice)
        self._show_position_toast(f"{mode} · {pace} · 长按暂停 · [ ] 调速 · A 停止")

    def _stop_auto_scroll(self) -> None:
        """停下自动滚动(没在滚时什么都不做)。读者自己的操作、换章、回主窗口都走这里。"""
        if not self._auto_scroll_timer.isActive() and self._auto_scroll_filter.paused_at is None:
            return
        self.turn_countdown.hide()
        self._auto_scroll_filter.reset()
        self._auto_scroll_timer.stop()
        # 过滤器可能正是在自己的回调里把滚动停下的:摘除推迟到下一轮事件循环,不在 Qt 遍历过滤器时改它的列表。
        QTimer.singleShot(0, self._detach_auto_scroll_filter)

    def _detach_auto_scroll_filter(self) -> None:
        if self._auto_scroll_timer.isActive() or self._auto_scroll_filter.paused_at is not None:
            return  # 停下之后这一轮里又开了:过滤器接着用
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self._auto_scroll_filter)

    def _waiting_for_visible_pages(self) -> bool:
        if not self._continuous():
            return self.page_view._image is None or not self.page_view._notice.isHidden()
        view = self.continuous_view
        if not view._width or not view._urls:
            return True
        top = view._scroll.verticalScrollBar().value()
        last = view.page_at(top + view.viewport_height() - 1)
        return any(view._states[i] != "ready" for i in range(view.page_at(top), last + 1))

    def _position_turn_countdown(self) -> None:
        badge = self.turn_countdown
        size = badge.sizeHint()
        badge.setGeometry(
            max(0, self.view_stack.width() - size.width() - 24),
            max(0, self.view_stack.height() - size.height() - 14),
            size.width(),
            size.height(),
        )

    def _auto_scroll_tick(self) -> None:
        if not self._pages or self._waiting_for_visible_pages():
            self.turn_countdown.hide()
            self._auto_scroll_dwell_since = None
            self._auto_scroll_carry = 0.0
            return
        view = self._active_view()
        if self._auto_read_mode == "screen" or view.whole_content_in_view():
            now = monotonic()
            if self._auto_scroll_dwell_since is None:
                self._auto_scroll_dwell_since = now
            duration = self._screen_seconds(self._auto_scroll_speed_choice)
            elapsed = now - self._auto_scroll_dwell_since
            if elapsed < duration:
                # 阅读边界消失后再显示剩余时间，计时仍从翻屏时开始。
                if not view.screen_boundary.isHidden():
                    self.turn_countdown.hide()
                    return
                label = f"{math.ceil(duration - elapsed)} 秒"
                if self.turn_countdown.isHidden() or self.turn_countdown.text() != label:
                    self.turn_countdown.setText(label)
                    self._position_turn_countdown()
                    self.turn_countdown.show()
                    self.turn_countdown.raise_()
                return
            self.turn_countdown.hide()
            # 与空格翻屏相同,保留一成重叠。页底最后一屏也要读完才换页。
            if view.scroll_by_screen(1):
                self._auto_scroll_dwell_since = now
                return
        else:
            self.turn_countdown.hide()
            self._auto_scroll_carry += self._auto_scroll_speed() * _AUTO_SCROLL_INTERVAL_MS / 1000
            step = math.floor(self._auto_scroll_carry)
            self._auto_scroll_carry -= step
            if step <= 0 or view.scroll_by(step):
                return
        self._auto_scroll_dwell_since = None
        before = (self.current_index, self._page_index)
        self._jump_page(1)
        if (self.current_index, self._page_index) == before and self._pages:
            self._stop_auto_scroll()  # 已经是末章末页(位置没变,上面只提示了一下)

    def _user_action(self, handler):
        """包一层:读者自己翻了页/换了章,自动滚动就停(开关自动滚动的键除外)。"""

        def run() -> None:
            self._stop_auto_scroll()
            handler()

        return run

    def _jump_page(self, direction: int) -> None:
        """直接跳到上/下一张(方向键、滚轮在页边缘继续滚)。已在全书首尾时提示一下。"""
        if not self._pages:
            return
        if self._continuous() and self.continuous_view.step_page(direction):
            return  # 连读:本章内滚到上一页的末尾 / 下一页的开头
        target = self._page_index + (1 if direction > 0 else -1)
        if 0 <= target < self._page_count:
            self._set_page(target, bottom=direction < 0)
        elif direction > 0:
            if not self._turn_chapter(1, manual=False):
                self._show_position_toast("已经是最后一页")
        elif self.current_index > 0 and self.layout_combo.currentData() == _MODE_SEAMLESS:
            self._enter_previous_chapter(self.continuous_view.viewport_height())
        elif self.current_index > 0:
            # 往回翻越过章首:接在上一章的末页,而不是把读者丢回上一章开头。
            self._load_chapter(self.current_index - 1, _LAST_PAGE)
        else:
            self._show_position_toast("已经是第一页")

    def _remember_jump(self) -> None:
        if self._pages:
            fraction = self._resume_fraction or self._active_view().page_fraction()
            self._undo_position = (self.current_index, self._page_index, fraction)

    def _undo_jump(self) -> None:
        if self._undo_position is None:
            return
        self._stop_auto_scroll()
        chapter, page, fraction = self._undo_position
        self._undo_position = None
        self._load_chapter(chapter, page, fraction)
        self._show_position_toast("已返回跳转前的位置")

    def _turn_page_to(self, index: int) -> None:
        if self._pages:
            if index != self._page_index:
                self._remember_jump()
            self._set_page(index)

    def _jump_to_chapter(self, target: int) -> None:
        self._remember_jump()
        # 正文后可能还有广告或预告。主动进入相邻下一章时允许跳过尾页，
        # 但仅预取到图片、首页尚未显示就切走时不算读过。
        if target == self.current_index + 1 and self._pages:
            if self._continuous():
                first_shown = 0 in self.continuous_view._tiled
            else:
                first_shown = self.page_view._image is not None and self.page_view._notice.isHidden()
            if self._page_index > 0 or first_shown:
                self._record_chapter_read()
        self._load_chapter(target, 0)

    def _turn_chapter(self, direction: int, *, manual: bool = True) -> bool:
        """上一章/下一章。已在首章或末章(或还没有会话)时返回 False。"""
        session = self.session
        if session is None:
            return False
        target = self.current_index + (1 if direction > 0 else -1)
        if not 0 <= target < len(session.playlist):
            return False
        if manual:
            self._jump_to_chapter(target)
        else:
            self._load_chapter(target, 0)
        return True

    def _step_chapter(self, direction: int) -> None:
        """快捷键入口:翻页按钮在首尾本来是禁用的,按快捷键到了头要提示一下。"""
        if self.session is not None and not self._turn_chapter(direction):
            self._show_position_toast("已经是最后一章" if direction > 0 else "已经是第一章")

    def _on_page_slider_changed(self, value: int) -> None:
        if not self._pages:
            return
        # 拖动过程中只更新页码文字;松手或停顿后才真正翻页(_apply_slider_page)。
        # 否则经过的每一页都会请求一遍,落点那一页要排在它们后面才轮得到。
        self.page_label.setText(f"{value + 1} / {self._page_count}")
        self._slider_apply_timer.start()

    def _apply_slider_page(self) -> None:
        self._slider_apply_timer.stop()
        value = self.page_slider.value()
        if self._pages and value != self._page_index:
            if not self._slider_jump_started:
                self._remember_jump()
            self._slider_jump_started = self.page_slider.isSliderDown()
            self._set_page(value)
        if not self.page_slider.isSliderDown():
            self._slider_jump_started = False

    def _set_page(self, index: int, *, report: bool = True, bottom: bool = False) -> None:
        if not self._pages:
            return
        index = min(max(0, int(index)), self._page_count - 1)
        moved = index != self._page_index
        if moved:
            self._resume_fraction = 0.0
            self._cancel_page_retry()
        self._page_index = index
        # 这一页显示时停在哪头(往回翻落在末尾);图还没到时记着,等图到了再按它落位。
        self._anchor_bottom = bottom
        if self._continuous():
            # 连读:整章是一列,翻页只是滚到这一页,图片由连读阅读区按视口位置自己加载。
            self.continuous_view.scroll_to_page(index, bottom=bottom)
        else:
            # 先作废还没开始的旧预取:读者已经翻走了,那些页不用再下,也别让它们占着下载线程。
            self._page_loader.discard_prefetches()
            self._request_page(index)
            image = self._page_loader.cached_image(self._pages[index])
            if image is None:
                # 目标页还没解码好:旧页留在原位,只挂一条提示;图片到了原位换上,不闪白。
                self.page_view.set_status("加载中…")
            else:
                self.page_view.set_image(image, bottom=bottom)
            self._prefetch_single_pages()
        self._prefetch_ahead()
        self._update_controls()
        if moved:
            self._announce_position()
        if report:
            self._schedule_progress()

    def _request_page(self, index: int, *, prefetch: bool = False) -> None:
        self._request_image(self._pages[index], self._page_headers, prefetch=prefetch)

    def _request_image(self, url: str, headers, *, prefetch: bool = False) -> None:
        # 已排上队/在途的等它的结果;已解码的在加载器内存里,翻到时直接命中。
        # 加载失败或被内存淘汰的页不算"请求过":再翻到时会重新请求,不会一直停在加载中。
        # 唯独预取失败过的页不再自动重试(图床挂了时免得每次翻页都去撞一遍),真正翻到它时按前台请求重新加载。
        if self._page_loader.is_pending(url) or self._page_loader.cached_image(url) is not None:
            return
        if prefetch and url in self._failed_pages:
            return
        self._page_loader.request(0, url, headers, prefetch=prefetch)
        self.page_slider.update()

    def _handle_page_loaded(self, _token: int, url: str, image: QImage | None) -> None:
        if is_cache_reference(url) and (self._cached_chapter is None or image is None):
            return
        if image is None:
            self._failed_pages.add(url)
        else:
            self._failed_pages.discard(url)
            self._page_retry_attempts.pop(url, None)
            if self._page_retry_url == url:
                self._cancel_page_retry()
        if image is not None and self._current_page_url() == url:
            self._schedule_progress()
        self.page_slider.update()
        self.mini_progress.update()
        self._refresh_prefetch_window()
        if self._continuous():
            self.continuous_view.page_loaded(url, image)
            if image is not None and self._current_page_url() == url:
                self._queue_resume()
            if image is None and self._current_page_url() == url:
                self._schedule_page_retry(url)
            return
        if not self._pages or self._pages[self._page_index] != url:
            return  # 预取或已翻走的页;预取到的图已在加载器内存里,翻到时直接命中
        if image is None:
            self._schedule_page_retry(url)
            return
        self.page_view.set_image(image, bottom=self._anchor_bottom)
        self._queue_resume()

    def _queue_resume(self) -> None:
        if not self._resume_fraction:
            return
        token = self._chapter_token

        def restore() -> None:
            if token == self._chapter_token and self._resume_fraction and self._pages:
                self._active_view().restore_fraction(self._resume_fraction)
                self._resume_fraction = 0.0

        # 等图片和滚动区域都已排版,单页模式的页首定位也已执行。
        QTimer.singleShot(0, self, restore)

    def _current_page_url(self) -> str | None:
        if not self._pages:
            return None
        index = self.continuous_view.current_page if self._continuous() else self._page_index
        if 0 <= index < len(self._pages):
            return self._pages[index]
        return None

    def _schedule_page_retry(self, url: str) -> None:
        attempts = self._page_retry_attempts.get(url, 0)
        if attempts >= len(_PAGE_RETRY_DELAYS_MS):
            self._active_view().set_status("图片加载失败,点击重试", failed=True)
            return
        self._page_retry_attempts[url] = attempts + 1
        self._page_retry_url = url
        delay_ms = _PAGE_RETRY_DELAYS_MS[attempts]
        delay_seconds = max(1, round(delay_ms / 1000))
        self._active_view().set_status(
            f"图片加载失败,{delay_seconds} 秒后自动重试 ({attempts + 1}/{len(_PAGE_RETRY_DELAYS_MS)})",
            failed=True,
        )
        self._page_retry_timer.start(delay_ms)

    def _retry_active_page(self) -> None:
        url = self._page_retry_url
        self._page_retry_url = None
        if url is None or self._current_page_url() != url:
            return
        self._active_view().set_status("正在重试图片…")
        if self._continuous():
            self.continuous_view.retry_page(url)
        else:
            self._request_image(url, self._page_headers)

    def _cancel_page_retry(self) -> None:
        self._page_retry_timer.stop()
        if self._page_retry_url is not None:
            self._page_retry_attempts.pop(self._page_retry_url, None)
        self._page_retry_url = None

    def _retry_current_page(self) -> None:
        self._cancel_page_retry()
        if self._cached_chapter is not None:
            # 仍在读缓存说明失败的是章节解析,重试时保留已显示的页。
            if self.session is not None and not self.session.is_placeholder:
                self._active_view().set_status("正在重新加载章节…")
                self._load_chapter(self.current_index, keep_cached=True)
            return
        current_url = self._current_page_url()
        if current_url is not None:
            self._page_retry_attempts.pop(current_url, None)
        if not self._pages:
            # 章节本身没加载出来(解析失败/没有图片):点一下重新加载这一章,仍落到原来要读的页。
            if self.session is not None and 0 <= self.current_index < len(self.session.playlist):
                self._load_chapter(self.current_index, self._pending_page, self._resume_fraction)
            return
        if self._continuous():
            self.continuous_view.retry_failed()
        else:
            self._set_page(self._page_index, report=False)

    def _continuous(self) -> bool:
        return self.layout_combo.currentData() in {_MODE_CONTINUOUS, _MODE_SEAMLESS}

    def _active_view(self):
        """当前显示的阅读区:章节状态、错误提示都写到它上面。"""
        return self.continuous_view if self._continuous() else self.page_view

    def _show_chapter_status(self, text: str, *, failed: bool = False) -> None:
        """整页显示一条状态(章节加载中/失败):两个阅读区都清空,切模式时不会露出上一章的旧内容。"""
        for view in (self.page_view, self.continuous_view):
            view.clear()
        self._active_view().set_status(text, failed=failed)

    def _apply_reading_layout(self) -> None:
        if self._continuous():
            self.view_stack.setCurrentWidget(self.continuous_view)
            if self._pages:
                self.continuous_view.set_pages(
                    self._pages, self._page_headers, start=self._page_index, lookahead_count=self._active_lookahead_count
                )
                self._prefetch_ahead()
        else:
            self.view_stack.setCurrentWidget(self.page_view)
            if self._pages:
                self._set_page(self._page_index, report=False)
        self._save_reading_preferences()

    def _set_crop_borders(self, enabled: bool) -> None:
        fraction = self._active_view().page_fraction()
        self.page_view.crop_borders = enabled
        self.continuous_view.crop_borders = enabled
        self.page_view._tiles_key = None
        if self._continuous() and self._pages:
            view = self.continuous_view
            for index in list(view._tiled):
                view._release(index)
            view._sizes = [None] * len(view._urls)
            view.relayout()
        else:
            self.page_view.relayout()
        if fraction:
            self._active_view().restore_fraction(fraction)
        self._save_reading_preferences()

    def _set_max_reading_width(self, width: int) -> None:
        # 限制适应宽度时的基准尺寸,手动缩放仍可放大查看细节。
        fraction = self.page_view.page_fraction()
        for view in (self.page_view, self.continuous_view):
            view.max_reading_width = width
            view.relayout()
        if not self._continuous():
            self.page_view.restore_fraction(fraction)
        self._save_reading_preferences()

    def _apply_scale_mode(self) -> None:
        mode = str(self.scale_combo.currentData())
        self.page_view.set_mode(mode)
        self.continuous_view.set_mode(mode)
        self._save_reading_preferences()

    def _save_reading_preferences(self) -> None:
        layout = self.layout_combo.currentData() or _MODE_CONTINUOUS
        scale = self.scale_combo.currentData() or _MODE_AUTO
        if self._details_loaded():
            reading_preferences(self.session, save={
                "layout": layout,
                "scale": scale,
                "zoom": self.page_view.zoom,
                "mini_progress": self._mini_progress_enabled,
                "max_width": self.page_view.max_reading_width,
                "crop_borders": self.page_view.crop_borders,
            })
        elif self.config is not None:
            self.config.manga_reading_layout = layout
            self.config.manga_scale_mode = scale
            self.config.manga_zoom = self.page_view.zoom
        if self.config is None:
            return
        self.config.manga_background = self._reader_background
        self.config.manga_brightness = self._reader_brightness_level
        self.config.manga_auto_read_mode = self._auto_read_mode
        self.config.manga_auto_scroll_speed = self._auto_scroll_speed_choice
        self._save_config()

    # ── 阅读区外观与自动阅读设置(右键菜单里选,持久化) ──────────────────────

    def _apply_reader_appearance(self) -> None:
        palette = _READER_PALETTES[self._reader_background]
        for view in (self.page_view, self.continuous_view):
            view.set_palette(palette)
            view.set_dim(self._reader_brightness_level)

    def _set_reader_background(self, key: str) -> None:
        self._reader_background = key if key in _READER_PALETTES else _READER_DEFAULT_BACKGROUND
        self._apply_reader_appearance()
        self._save_reading_preferences()

    def _set_reader_brightness(self, level: int) -> None:
        self._reader_brightness_level = level if level in _READER_BRIGHTNESS_LEVELS else 100
        self._apply_reader_appearance()
        self._save_reading_preferences()

    def _set_auto_read_mode(self, mode: str) -> None:
        self._stop_auto_scroll()
        self._auto_read_mode = mode
        self._save_reading_preferences()

    def _set_auto_scroll_speed(self, key: str) -> None:
        if key != self._auto_scroll_speed_choice:
            self._auto_scroll_dwell_since = None
        self._auto_scroll_speed_choice = key if key in _AUTO_SCROLL_SPEEDS else _AUTO_SCROLL_DEFAULT_SPEED
        self._auto_scroll_carry = 0.0
        self._save_reading_preferences()

    def _enter_previous_chapter(self, distance: int) -> None:
        if not self.session or self.current_index <= 0 or self.layout_combo.currentData() != _MODE_SEAMLESS:
            return
        target = self.current_index - 1
        item = self.session.playlist[target]
        if not item.manga_pages:
            self._load_chapter(target, _LAST_PAGE)
            return
        title = self._chapter_items[self.current_index].text()
        self.continuous_view.enter_previous_chapter(item.manga_pages, item.headers, title, distance)
        self._activate_joined_chapter(target)

    def _enter_next_chapter(self) -> None:
        session = self.session
        view = self.continuous_view
        target = self.current_index + 1
        if not session or self.layout_combo.currentData() != _MODE_SEAMLESS or target >= len(session.playlist):
            return
        if view.current_page < self._page_count or not self._pages or view._next_start != self._page_count:
            return
        self._page_index = self._page_count - 1
        self._remember_finished_chapter()
        if view.enter_next_chapter():
            self._activate_joined_chapter(target)

    def _activate_joined_chapter(self, target: int) -> None:
        session = self.session
        view = self.continuous_view
        self._cancel_page_retry()
        self._page_retry_attempts.clear()
        self._resume_fraction = 0.0
        self._chapter_token += 1
        self._prefetch_skipped.clear()
        self._mark_chapter(self.current_index, False)
        self.current_index = target
        item = session.playlist[target]
        remember_chapter(session, target, list(map(page_cache_key, item.manga_pages)))
        self._pages = list(item.manga_pages)
        self._page_headers = dict(item.headers or {})
        self._page_count = len(self._pages)
        self._page_index = view.current_page
        self._failed_pages.intersection_update(self._pages)
        self._mark_chapter(target, True)
        self._locate_current_chapter()
        self._update_controls()
        self._report_progress()
        self._announce_position()
        if view._states[self._page_index] == "failed":
            self._schedule_page_retry(self._pages[self._page_index])
        self._prefetch_ahead()

    def _handle_continuous_page_changed(self, index: int) -> None:
        if not self._continuous() or not self._pages:
            return
        if index >= self._page_count:
            # 等本次滚动完成再移除旧槽位,避免在滚动条回调中重排内容。
            QTimer.singleShot(0, self, self._enter_next_chapter)
            return
        # 连读靠滚动阅读:视口顶到了哪一页,那一页就是当前页(进度、滑块、跨章预取都跟着它走)。
        if index != self._page_index:
            self._resume_fraction = 0.0
            self._cancel_page_retry()
        self._page_index = index
        self._prefetch_ahead()
        self._update_controls()
        self._schedule_progress()

    def _prefetch_ahead(self) -> None:
        """按预取范围备好后续图,本章不够时从下一章开头补齐。

        本章之内的那部分由阅读区自己预取(单页: _set_page;连读: MangaContinuousView)。
        跨章连读在章首另备上一章末页。向前只看下一章,不去解析更后面的章——短章节的源每章都补不满,
        链下去每读一章要多打好几次解析请求。下一章还没解析过就先在后台解析,解析完由 _handle_chapter_prefetched 接着补。
        """
        session = self.session
        if session is None or not self._pages or self._cached_chapter is not None:
            return
        seamless = self.layout_combo.currentData() == _MODE_SEAMLESS
        self.continuous_view.can_scroll_back = seamless and self.current_index > 0
        if seamless and self.current_index > 0 and self._page_index == 0:
            previous = session.playlist[self.current_index - 1]
            if previous.manga_pages:
                self._request_image(previous.manga_pages[-1], previous.headers, prefetch=True)
            else:
                self._prefetch_chapter(self.current_index - 1)
        wanted = self._active_lookahead_count - (self._page_count - 1 - self._page_index)
        if wanted <= 0:
            return
        target = self.current_index + 1
        if target >= len(session.playlist):
            return  # 已经是最后一章
        item = session.playlist[target]
        if not item.manga_pages:
            # 图片列表到了再补;下一章解析不了(失败过、没有加载器)也就到此为止。
            self._prefetch_chapter(target)
            return
        if self.layout_combo.currentData() == _MODE_SEAMLESS:
            title = playlist_item_display_title(item, "original") or f"第 {target + 1} 章"
            self.continuous_view.append_chapter(item.manga_pages, item.headers, title)
            return
        for url in item.manga_pages[:wanted]:
            self._request_image(url, item.headers, prefetch=True)

    def _prefetch_single_pages(self) -> None:
        # 下一页优先,同时备好上一页供回翻。
        for offset in (1, -1, *range(2, self._active_lookahead_count + 1)):
            target = self._page_index + offset
            if 0 <= target < self._page_count:
                self._request_page(target, prefetch=True)

    def _refresh_prefetch_window(self) -> None:
        count = self._page_loader.lookahead_count
        if count == self._active_lookahead_count or not self._pages:
            return
        dropped = self._page_loader.discard_prefetches() if count < self._active_lookahead_count else []
        self._active_lookahead_count = count
        if self._continuous():
            self.continuous_view.set_lookahead_count(count, dropped)
        else:
            self._prefetch_single_pages()
        self._prefetch_ahead()

    def _prefetch_chapter(self, index: int) -> None:
        """后台解析相邻章的图片列表,预取它开头的页要用。已在途、本章内解析失败过、或没有加载器时不动。"""
        session = self.session
        if session is None or not (0 <= index < len(session.playlist)):
            return
        if (
            index in self._chapter_prefetches
            or index in self._prefetch_skipped
            or session.playback_loader is None
        ):
            return
        item = session.playlist[index]
        pending = _ChapterPrefetch(self._chapter_token)
        self._chapter_prefetches[index] = pending

        def run() -> None:
            try:
                session.playback_loader(item)
            except Exception as exc:  # noqa: BLE001 - 预取失败不打扰阅读,真翻到那一章时会重新请求
                pending.error = str(exc) or exc.__class__.__name__
            pending.done.set()
            if self._can_deliver_async_result():
                self._signals.chapter_prefetched.emit(pending.token, index, pending.error)

        threading.Thread(target=run, daemon=True, name="manga-chapter-prefetch").start()

    def _handle_chapter_prefetched(self, token: int, index: int, error: str) -> None:
        pending = self._chapter_prefetches.get(index)
        if pending is None or pending.token != token:
            return  # 已被 _load_chapter 认领,或登记的已不是这一次
        del self._chapter_prefetches[index]
        session = self.session
        item = None
        if session is not None and 0 <= index < len(session.playlist):
            item = session.playlist[index]
        if error or item is None or not item.manga_pages:
            if error:
                logger.info(
                    "Manga chapter prefetch failed plugin=%s vod_id=%s error=%s",
                    getattr(session, "source_key", ""),
                    getattr(item, "vod_id", ""),
                    error,
                )
            # 本章内不再重试这一章(解析失败,或解析出来没有图片);翻过去时按普通加载重新请求
            self._prefetch_skipped.add(index)
            return
        # 图片列表到了:按最新阅读位置和预取范围补齐。
        self._prefetch_ahead()

    def _update_controls(self) -> None:
        session = self.session
        chapter_count = len(session.playlist) if session is not None else 0
        self.locate_chapter_button.setVisible(chapter_count > 0)
        if chapter_count > 0:
            current_chapter = min(chapter_count, max(1, self.current_index + 1))
            chapter_percent = round(current_chapter * 100 / chapter_count)
            self.chapter_progress_label.setText(
                f"章节进度  {current_chapter} / {chapter_count} · {chapter_percent}%"
            )
            self.chapter_progress_bar.setValue(chapter_percent)
            self.chapter_progress_label.setVisible(True)
            self.chapter_progress_bar.setVisible(True)
        else:
            self.chapter_progress_label.setText("章节进度 —")
            self.chapter_progress_bar.setValue(0)
            self.chapter_progress_label.setVisible(False)
            self.chapter_progress_bar.setVisible(False)
        has_pages = self._page_count > 0
        # 滑块正被拖着时不去动它(也不改页码文字):免得把手被拉回、拖动中预览的页码被盖掉。
        slider_held = self.page_slider.isSliderDown()
        shown_page = self.page_slider.value() if slider_held else self._page_index
        self.page_label.setText(f"{shown_page + 1} / {self._page_count}" if has_pages else "— / —")
        self.page_slider.pages = self._pages
        self.page_slider.update()
        self.page_slider.blockSignals(True)
        try:
            self.page_slider.setRange(0, max(0, self._page_count - 1))
            if not slider_held:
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
        self._update_mini_progress()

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
        # 站点名放最后,与播放窗口标题一致;来源标签由 MainWindow._prepare_request_for_open
        # 解析(跟随标签页/插件重命名),没有就保持原标题。
        parts.append(str(getattr(session, "source_display_name", "") or "").strip())
        return " · ".join(part for part in parts if part)

    def _change_zoom(self, handler):
        def run() -> None:
            handler()
            self.continuous_view.set_zoom(self.page_view.zoom)  # 两个阅读区的缩放保持一致
            self.zoom_label.setText(f"{round(self.page_view.zoom * 100)}%")
            self._save_reading_preferences()

        return run

    # ── 右键菜单 ──────────────────────────────────────────────────────────

    def _show_context_menu(self, global_pos: QPoint) -> None:
        # exec 是嵌套事件循环:期间窗口快捷键仍然生效,Esc 要留给菜单自己(_handle_escape 认 _context_menu)。
        menu = self._build_context_menu(self._page_at_global(global_pos))
        self._context_menu = menu
        menu.exec(global_pos)
        if self._context_menu is menu:
            self._context_menu = None
        menu.deleteLater()

    def _build_context_menu(self, page_index: int | None = None) -> QMenu:
        """阅读区右键菜单,写法与播放窗口一致。

        布局与缩放镜像到现有控件;没有常驻控件的选项(阅读背景、亮度、自动阅读)在这里选,选中即生效并持久化。
        ``page_index`` 是右键所在的那一页,"复制图片 / 保存图片"用它;没给就是当前页。
        """
        menu = QMenu(self)
        menu.addMenu(self._build_choice_menu("阅读布局", menu, self.layout_combo))
        menu.addMenu(self._build_choice_menu("图片缩放", menu, self.scale_combo))
        menu.addMenu(
            self._build_radio_menu(
                "最大阅读宽度",
                menu,
                ((f"{width} 像素" if width else "不限制", width) for width in _READING_WIDTHS),
                self.page_view.max_reading_width,
                self._set_max_reading_width,
            )
        )
        menu.addMenu(
            self._build_radio_menu(
                "阅读背景", menu, _READER_BACKGROUND_LABELS, self._reader_background, self._set_reader_background
            )
        )
        menu.addMenu(
            self._build_radio_menu(
                "亮度",
                menu,
                ((f"{level}%", level) for level in _READER_BRIGHTNESS_LEVELS),
                self._reader_brightness_level,
                self._set_reader_brightness,
            )
        )
        menu.addSeparator()
        crop = menu.addAction("自动裁剪白边")
        crop.setCheckable(True)
        crop.setChecked(self.page_view.crop_borders)
        crop.toggled.connect(self._set_crop_borders)
        undo = menu.addAction("撤销跳转 (Ctrl+Z)", self._undo_jump)
        undo.setEnabled(self._undo_position is not None)
        menu.addAction("放大 (+)", self.zoom_in_button.click)
        menu.addAction("缩小 (-)", self.zoom_out_button.click)
        menu.addAction("恢复缩放 (0)", self._change_zoom(self.page_view.reset_zoom))
        menu.addSeparator()
        auto_scroll_action = menu.addAction(f"自动阅读 ({_AUTO_SCROLL_TOGGLE_KEY})")
        auto_scroll_action.setCheckable(True)
        auto_scroll_action.setChecked(self._auto_scroll_timer.isActive())
        auto_scroll_action.setEnabled(bool(self._pages))
        auto_scroll_action.triggered.connect(self.toggle_auto_scroll)
        menu.addMenu(
            self._build_radio_menu(
                "自动阅读方式",
                menu,
                ((label, key) for key, label in _AUTO_READ_MODES.items()),
                self._auto_read_mode,
                self._set_auto_read_mode,
            )
        )
        menu.addMenu(
            self._build_radio_menu(
                "自动阅读速度",
                menu,
                ((self._auto_scroll_speed_text(key), key) for _label, key in _AUTO_SCROLL_SPEED_LABELS),
                self._auto_scroll_speed_choice,
                self._set_auto_scroll_speed,
            )
        )
        menu.addSeparator()
        has_pages = bool(self._pages)
        menu.addAction("复制图片", lambda: self._copy_page_image(page_index)).setEnabled(has_pages)
        menu.addAction("保存图片…", lambda: self._save_page_image(page_index)).setEnabled(has_pages)
        menu.addSeparator()
        mini_action = menu.addAction("隐藏界面时显示进度条")
        mini_action.setCheckable(True)
        mini_action.setChecked(self._mini_progress_enabled)
        mini_action.toggled.connect(self._set_mini_progress)
        hide_action = menu.addAction("隐藏界面 (H)")
        hide_action.setCheckable(True)
        hide_action.setChecked(not self._chrome_visible)
        hide_action.triggered.connect(self.toggle_chrome)
        fullscreen_action = menu.addAction("全屏 (F11)")
        fullscreen_action.setCheckable(True)
        fullscreen_action.setChecked(self.isFullScreen())
        fullscreen_action.triggered.connect(self.toggle_fullscreen)
        menu.addSeparator()
        menu.addAction("返回主窗口 (Esc)", self._return_to_main)
        return menu

    def _build_choice_menu(self, title: str, parent: QMenu, combo: QComboBox) -> QMenu:
        """把一个下拉框镜像成独占的子菜单:选中项走下拉框自己的信号。"""
        submenu = QMenu(title, parent)
        group = QActionGroup(submenu)
        group.setExclusive(True)
        for index in range(combo.count()):
            action = submenu.addAction(combo.itemText(index))
            action.setCheckable(True)
            action.setChecked(index == combo.currentIndex())
            action.triggered.connect(lambda _checked=False, index=index: combo.setCurrentIndex(index))
            group.addAction(action)
        return submenu

    def _build_radio_menu(self, title: str, parent: QMenu, options, current, on_pick) -> QMenu:
        """一组互斥的选项子菜单(阅读背景、亮度、自动阅读速度):没有对应的下拉框,选中即生效并持久化。"""
        submenu = QMenu(title, parent)
        group = QActionGroup(submenu)
        group.setExclusive(True)
        for label, value in options:
            action = submenu.addAction(label)
            action.setCheckable(True)
            action.setChecked(value == current)
            action.triggered.connect(lambda _checked=False, value=value: on_pick(value))
            group.addAction(action)
        return submenu

    # ── 复制 / 保存当前页 ──────────────────────────────────────────────────

    def _page_at_global(self, global_pos: QPoint) -> int:
        """右键落在哪一页上:连读里按纵向位置找;点不在阅读区时就是当前页。"""
        view = self._active_view()
        local = view._viewport.mapFromGlobal(global_pos)
        if self._continuous() and self._pages and view._viewport.rect().contains(local):
            return view.page_at(view._scroll.verticalScrollBar().value() + local.y())
        return self._page_index

    def _export_page_index(self, index: int | None) -> int:
        if not self._pages:
            return 0
        wanted = self._page_index if index is None else index
        count = len(self.continuous_view._urls) if self._continuous() else self._page_count
        return min(max(0, int(wanted)), max(0, count - 1))

    def _page_image_for_export(self, index: int) -> QImage | None:
        """要复制/保存的那一页的原图位图。

        加载器内存里被挤出去了(或单页就超过内存上限的超长条漫)就按磁盘缓存的原始字节重新解码;
        拿不到就提示,不走网络。
        """
        if not self._pages:
            return None
        url = self.continuous_view._urls[index] if self._continuous() else self._pages[index]
        image = self._page_loader.cached_image(url)
        if image is None or image.isNull():
            read_cached_bytes = getattr(self._page_loader, "cached_bytes", None)
            data = read_cached_bytes(url) if callable(read_cached_bytes) else None
            image = _decode_image_from_bytes(data) if data else None
        if image is None or image.isNull():
            self._show_position_toast(f"第 {index + 1} 页还没加载好,稍后再试")
            return None
        return image

    def _page_file_stem(self, page: int) -> str:
        session = self.session
        title = str(getattr(getattr(session, "vod", None), "vod_name", "") or "").strip() or "漫画"
        chapter = ""
        index = self.current_index
        if self._continuous() and page >= self._page_count:
            index += 1
            page -= self._page_count
        if session is not None and 0 <= index < len(session.playlist):
            chapter = playlist_item_display_title(session.playlist[index], "original") or ""
        return _safe_file_stem(" - ".join(part for part in (title, chapter, f"P{page + 1:03d}") if part))

    def _copy_page_image(self, index: int | None = None) -> None:
        if not self._pages:
            return
        image = self._page_image_for_export(self._export_page_index(index))
        if image is None:
            return
        QApplication.clipboard().setImage(image)
        self._show_position_toast("已复制图片")

    def _save_page_image(self, index: int | None = None) -> None:
        if not self._pages:
            return
        page = self._export_page_index(index)
        image = self._page_image_for_export(page)
        if image is None:
            return
        # 用解码后的位图另存(不用缓存的原始字节):有的图床会伪装文件头,原样存出去扩展名对不上内容。
        pictures = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        stem = self._page_file_stem(page)
        path, selected_filter = _prompt_save_path(self, str(Path(pictures) / f"{stem}.png") if pictures else f"{stem}.png")
        if not path:
            return
        path = _ensure_image_suffix(path, selected_filter)
        image_format, quality = _IMAGE_SAVE_FORMATS.get(Path(path).suffix.lower(), ("", -1))
        try:
            saved = image.save(path, image_format, quality) if image_format else image.save(path)
        except (OSError, ValueError) as exc:
            saved = False
            logger.info("Manga page save failed path=%s error=%s", path, exc)
        self._show_position_toast(f"已保存:{Path(path).name}" if saved else "保存失败,换个位置再试")

    # ── 界面显隐 ──────────────────────────────────────────────────────────

    def _set_mini_progress(self, enabled: bool) -> None:
        self._mini_progress_enabled = enabled
        self._update_mini_progress()
        self._save_reading_preferences()

    def _update_mini_progress(self) -> None:
        visible = self._mini_progress_enabled and not self._chrome_visible and self._page_count > 0
        self.mini_progress.setVisible(visible)
        if visible:
            self.mini_progress.pages = self._pages
            self.mini_progress.update()
            height = self.mini_progress.height()
            self.mini_progress.setGeometry(0, self.view_stack.height() - height, self.view_stack.width(), height)
            self.mini_progress.setRange(0, self._page_count)
            self.mini_progress.setValue(self._page_index + 1)
            self.mini_progress.raise_()

    def toggle_chrome(self) -> None:
        self._set_chrome_visible(not self._chrome_visible)

    def _set_chrome_visible(self, visible: bool) -> None:
        self._chrome_visible = visible
        self.sidebar.setVisible(visible)
        self._update_mini_progress()
        self.bottom_bar.setVisible(visible)
        self.set_title_bar_visible(visible)
        if visible:
            self._toast_timer.stop()
            self.position_toast.hide()
        else:
            # 隐藏后界面上没有可见的回去入口:提示一次怎么恢复。
            self._show_position_toast("已隐藏界面:右键或按 H 恢复", seconds=_CHROME_HIDDEN_HINT_SECONDS)
        self._sync_cursor_autohide()

    def _sync_cursor_autohide(self) -> None:
        # 界面隐藏或全屏时整个窗口都是阅读区:鼠标停住就把指针藏起来(与播放窗口一致)。
        immersive = not self._chrome_visible or self.isFullScreen()
        for view in (self.page_view, self.continuous_view):
            view.set_cursor_autohide(immersive)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt 虚函数命名
        # 隐藏界面、进出全屏时窗口尺寸不变,但阅读区变高变矮:浮层要跟着重新定位。
        # 基类一创建窗口就开始给子控件装这个过滤器,那时阅读区可能还没建出来。
        if watched is getattr(self, "chapter_search", None) and event.type() == QEvent.Type.ShortcutOverride:
            if event.key() == Qt.Key.Key_Escape:
                self.chapter_search.clear()
                self.chapter_list.setFocus()
            event.accept()
            return True
        if watched is getattr(self, "view_stack", None) and event.type() == QEvent.Type.Resize:
            self._position_toast()
            self._position_turn_countdown()
            self._update_mini_progress()
        return super().eventFilter(watched, event)

    # ── 顶部浮层 ──────────────────────────────────────────────────────────

    def _show_position_toast(self, text: str, *, seconds: float = _POSITION_TOAST_SECONDS) -> None:
        self.position_toast.setText(text)
        self._position_toast()
        self.position_toast.show()
        self.position_toast.raise_()
        self._toast_timer.start(round(seconds * 1000))

    def _position_toast(self) -> None:
        """阅读区顶部居中(与播放窗口的互动视频提示条同一位置),避开底部常驻的加载/失败提示条。"""
        area = self.view_stack.rect()
        if area.width() <= 0 or area.height() <= 0:
            return
        size = self.position_toast.sizeHint()
        self.position_toast.setGeometry(
            max(0, (area.width() - size.width()) // 2),
            max(12, area.height() // 15),
            size.width(),
            size.height(),
        )

    def _announce_position(self) -> None:
        """界面隐藏/全屏时显示全书章序与本章页码;界面可见时标题栏和底栏本来就有。"""
        session = self.session
        if self._chrome_visible or not self._pages or session is None:
            return
        if not 0 <= self.current_index < len(session.playlist):
            return
        chapter = playlist_item_display_title(session.playlist[self.current_index], "original")
        self._show_position_toast(
            f"第 {self.current_index + 1} / {len(session.playlist)} 章 · {chapter} · "
            f"{self._page_index + 1} / {self._page_count}"
        )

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
        if self._context_menu is not None:
            return  # 右键菜单开着:Esc 留给菜单自己关,不能一路退到主窗口
        if self.help_dialog is not None and self.help_dialog.isVisible():
            self._close_help_dialog()
            return
        if self.isFullScreen():
            self._exit_fullscreen()
            return
        if not self._chrome_visible:
            self._set_chrome_visible(True)
            return
        self._return_to_main()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 虚函数命名
        # 没被快捷键接走的按键也算读者的操作:自动滚动停下,其余照旧交给基类(Tab 换焦点等)。
        self._stop_auto_scroll()
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 虚函数命名
        super().showEvent(event)
        # 每次显示重刷主题:窗口可能是在设置里切换深浅色之后才再次进入的。
        self._apply_theme()
        self._sync_cursor_autohide()
        QTimer.singleShot(0, self.page_view.relayout)
        QTimer.singleShot(0, self.continuous_view.relayout)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 虚函数命名
        # 回主界面只是隐藏:自动滚动停下,指针计时器不必空转(再显示时按界面状态重新算)。
        self._stop_auto_scroll()
        for view in (self.page_view, self.continuous_view):
            view.set_cursor_autohide(False)
        super().hideEvent(event)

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
            self._remember_finished_chapter()
            fraction = self._resume_fraction or self._active_view().page_fraction()
            self.controller.report_manga_progress(session, self.current_index, self._page_index, self._page_count, fraction)
        except Exception:  # noqa: BLE001 - 记录续读位置失败不该影响阅读
            logger.exception("Manga progress report failed vod_id=%s", getattr(getattr(session, "vod", None), "vod_id", ""))

    def show_error(self, message: str) -> None:
        """宿主把"详情加载失败/会话打开失败"送进阅读窗口(主窗口此时是隐藏的)。"""
        self._active_view().set_status(str(message or ""), failed=True)

    # ── 关闭/返回 ─────────────────────────────────────────────────────────

    def _return_to_main(self) -> None:
        self._stop_auto_scroll()
        self._close_help_dialog()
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
        self._stop_auto_scroll()
        self._detach_auto_scroll_filter()
        shutdown = getattr(self._page_loader, "shutdown", None)
        if callable(shutdown):
            shutdown()

    def _quit_application(self) -> None:
        # 标题栏关闭按钮,与播放窗口同款:退出应用。阅读位置先落盘,并记住停在阅读窗口,
        # 下次启动直接续读。
        self._quit_requested = True
        self._flush_progress()
        self._shutdown()
        if self.config is not None:
            self.config.last_active_window = "manga"
            self._save_config()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def close(self) -> bool:
        # 返回主界面时窗口与阅读位置都保留;只有真正关闭才通知宿主清掉引用。
        if (
            not self._quit_requested
            and not self._app_quit_requested
            and self.session is None
        ):
            on_window_closed = getattr(self, "_on_window_closed", None)
            if callable(on_window_closed):
                on_window_closed()
        return super().close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt 虚函数命名
        if (
            not self._quit_requested
            and not self._app_quit_requested
            and self.session is not None
        ):
            event.ignore()
            self._return_to_main()
            return
        self._deactivate_async_guard()
        self._close_help_dialog()
        self._flush_progress()
        self._shutdown()
        # 应用退出过程中被关(点了关闭按钮/会话结束):保留"下次启动续读"的状态,
        # 也不在退出途中把主窗口拉回前台。
        if (
            self.config is not None
            and not self._quit_requested
            and not self._app_quit_requested
        ):
            self.config.last_active_window = "main"
            self._save_config()
            self.closed_to_main.emit()
        super().closeEvent(event)
