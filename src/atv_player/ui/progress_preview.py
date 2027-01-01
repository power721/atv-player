"""进度条悬停的画面预览浮层。

数据来自爬虫在 playerContent 里透传的平台雪碧图声明(红果 big_thumbs 等,
见 `atv_player.models.PreviewThumbs`):悬停按时间定位到某张雪碧图的子矩形,
异步取图(与封面共用域名请求头与磁盘缓存)裁剪显示;没有声明时 hover 返回
False,滑块回退纯文字提示。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable

from PySide6.QtCore import QObject, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from atv_player.models import PreviewThumbs
from atv_player.ui.poster_loader import load_remote_sprite_sheet
from atv_player.ui.theme import current_resolved_theme, current_theme_manager

# 单媒体常驻内存的雪碧图上限(按最近使用淘汰):红果一张 10×10×136×240
# 解码后约 13 MB, 4 张封顶;换媒体即清。
_SHEET_CACHE_LIMIT = 4


def _remove_portrait_padding(frame: QPixmap, display_size: QSize) -> QPixmap:
    """B站横格可能已给竖屏画面补边，也可能整格都是真实画面。"""
    width, height = frame.width(), frame.height()
    if width <= height or display_size.width() >= display_size.height():
        return frame
    content_width = max(1, round(height * display_size.width() / display_size.height()))
    margin = (width - content_width) // 2
    if margin < 4:
        return frame

    # 沿高度取各列平均亮度。只在两侧都有与预期宽度匹配的近黑色平坦区域时裁剪。
    gray = frame.toImage().convertToFormat(QImage.Format.Format_Grayscale8)
    row = gray.scaled(
        width, 1, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    levels = bytes(row.constBits()[:width])
    edge_width = margin - 2
    edges = levels[:edge_width] + levels[-edge_width:]
    if max(edges) > 24 or max(edges) - min(edges) > 6:
        return frame

    # 视频编码的偶数对齐可能让左右补边相差两像素，例如 54 + 50 + 56。
    for offset in range(edge_width, margin + 2):
        if abs(levels[offset] - levels[0]) > 3:
            return frame.copy(offset, 0, content_width, height)
        if abs(levels[-1 - offset] - levels[-1]) > 3:
            return frame.copy(width - offset - content_width, 0, content_width, height)
    return frame.copy(margin - margin % 2, 0, content_width, height)


class _SignalBridge(QObject):
    sheet_ready = Signal(str, object)


class _ProgressPreviewPopup(QWidget):
    """悬停预览浮窗:预览帧 + 时间/章节说明行。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowFlag(Qt.WindowType.ToolTip, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setObjectName("progressPreviewPopup")
        self.frame_label = QLabel(self)
        self.frame_label.setObjectName("progressPreviewFrame")
        self.frame_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.caption_label = QLabel(self)
        self.caption_label.setObjectName("progressPreviewCaption")
        self.caption_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)
        layout.addWidget(self.frame_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.caption_label)
        self._apply_theme()

    def _apply_theme(self) -> None:
        tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
        # 底色必须不透明(同 skipConfirmBanner, 5214b540 教训)。
        self.setStyleSheet(
            f"""
            QWidget#progressPreviewPopup {{
                background-color: {tokens.player_overlay_bg};
                border: 1px solid {tokens.player_button_border};
                border-radius: 10px;
            }}
            QLabel#progressPreviewFrame, QLabel#progressPreviewCaption {{
                background-color: transparent;
                color: {tokens.player_text_on_dark};
                font-size: 12px;
            }}
            """
        )

    def set_display_size(self, width: int, height: int) -> None:
        self.frame_label.setFixedSize(width, height)

    def set_frame(self, pixmap: QPixmap | None) -> None:
        self.frame_label.setPixmap(pixmap if pixmap is not None else QPixmap())

    def set_caption(self, text: str) -> None:
        self.caption_label.setText(text)


class ProgressPreviewManager:
    """悬停预览的取图与浮窗调度:单飞请求 + 失败熔断 + 内存 LRU。

    滑块悬停时调用 `hover()`(返回 True 表示已接管提示,滑块不再出文字
    tooltip);离开滑块调用 `leave()`。换媒体时调用 `attach()` 换声明并清
    缓存。非 QObject,取图线程经内部信号桥回 GUI 线程。
    """

    # 预览帧显示长边(像素):横屏帧(160×90 等)定宽 256;红果竖屏帧
    # (136×240)按高 256 适配, 避免浮窗高过半个播放窗口。
    DISPLAY_LONG_SIDE = 256

    def __init__(
        self,
        parent: QWidget,
        *,
        caption_formatter: Callable[[int], str] | None = None,
        display_size_provider: Callable[[], tuple[int, int] | None] | None = None,
        fetch=load_remote_sprite_sheet,
    ) -> None:
        self._parent = parent
        self._caption_formatter = caption_formatter
        self._display_size_provider = display_size_provider
        self._fetch = fetch
        self._thumbs: PreviewThumbs | None = None
        self._popup = _ProgressPreviewPopup(parent)
        self._popup.hide()
        self._sheets: OrderedDict[str, QPixmap] = OrderedDict()
        self._failed: set[str] = set()
        self._in_flight: set[str] = set()
        self._lock = threading.Lock()
        # 当前悬停帧 (url, x, y, w, h):取图完成时用它补帧。
        self._current_frame: tuple[str, int, int, int, int] | None = None
        self._last_shown_key: tuple[str, int, int, QSize] | None = None
        self._bridge = _SignalBridge()
        self._bridge.sheet_ready.connect(self._on_sheet_ready)

    # ---- 数据挂载 ----

    def attach(self, thumbs: PreviewThumbs | None) -> None:
        """换媒体:替换声明并清掉上一部的图缓存与失败记录。"""
        if thumbs is self._thumbs:
            return
        self._thumbs = thumbs
        self.leave()
        self._sheets.clear()
        self._failed.clear()
        self._current_frame = None
        self._last_shown_key = None
        with self._lock:
            self._in_flight.clear()

    # ---- 滑块回调 ----

    def hover(self, seconds: int, global_pos: QPoint) -> bool:
        """悬停到某个时间点:显示浮窗并按需取图;无声明/无法定位返回 False。"""
        thumbs = self._thumbs
        frame = thumbs.frame_at(seconds) if thumbs is not None else None
        if frame is None:
            return False
        self._current_frame = frame
        url, x, y, width, height = frame
        # 只修正显示比例，裁剪仍按雪碧图中每格的原始坐标和尺寸。
        size = self._display_size_provider() if self._display_size_provider else None
        display_width, display_height = size or (width, height)
        scale = self.DISPLAY_LONG_SIDE / max(display_width, display_height)
        self._popup.set_display_size(
            max(1, round(display_width * scale)), max(1, round(display_height * scale))
        )
        if self._caption_formatter is not None:
            self._popup.set_caption(self._caption_formatter(seconds))
        self._move_popup(global_pos)
        self._popup.show()
        self._raise_if_visible()
        pixmap = self._sheets.get(url)
        if pixmap is None:
            # 图未取到:先占位(说明行照常),取回后补帧;失败过的 URL 不再重试。
            self._popup.set_frame(None)
            if url not in self._failed:
                self._request_sheet(url)
            return True
        self._sheets.move_to_end(url)
        self._show_frame(pixmap, url, x, y, width, height)
        return True

    def leave(self) -> None:
        self._popup.hide()

    # ---- 内部 ----

    def _move_popup(self, global_pos: QPoint) -> None:
        self._popup.adjustSize()
        popup_size = self._popup.size()
        x = global_pos.x() - popup_size.width() // 2
        y = global_pos.y() - popup_size.height() - 16
        screen = self._parent.screen()
        if screen is not None:
            available = screen.availableGeometry()
            x = max(available.left(), min(x, available.right() - popup_size.width()))
            # 进度条贴着屏幕顶沿时翻到光标下方。
            if y < available.top():
                y = global_pos.y() + 20
            y = min(y, available.bottom() - popup_size.height())
        self._popup.move(x, y)

    def _raise_if_visible(self) -> None:
        # ToolTip 窗口与播放窗口同层, 全屏/置顶时保持在上。
        if self._popup.isVisible():
            self._popup.raise_()

    def _show_frame(
        self,
        sheet: QPixmap,
        url: str,
        x: int,
        y: int,
        frame_width: int,
        frame_height: int,
    ) -> None:
        display_size = self._popup.frame_label.size()
        shown_key = (url, x, y, display_size)
        if shown_key != self._last_shown_key:
            self._last_shown_key = shown_key
            # 裁剪用声明的原始帧像素, 再放大到显示尺寸(雪碧图不能整图缩放)。
            crop = sheet.copy(x, y, frame_width, frame_height)
            crop = _remove_portrait_padding(crop, display_size)
            self._popup.set_frame(
                crop.scaled(
                    display_size,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

    def _request_sheet(self, url: str) -> None:
        with self._lock:
            if url in self._in_flight or url in self._sheets or url in self._failed:
                return
            self._in_flight.add(url)

        def load() -> None:
            image = self._fetch(url)
            with self._lock:
                self._in_flight.discard(url)
            self._bridge.sheet_ready.emit(url, image)

        threading.Thread(target=load, daemon=True).start()

    def _on_sheet_ready(self, url: str, image: object) -> None:
        thumbs = self._thumbs
        if thumbs is None or url not in thumbs.urls:
            return  # 换媒体后迟到的旧结果(含失败)整体丢弃, 不污染新媒体的熔断记录。
        if not isinstance(image, QImage) or image.isNull():
            self._failed.add(url)
            return
        pixmap = QPixmap.fromImage(image)
        self._sheets[url] = pixmap
        while len(self._sheets) > _SHEET_CACHE_LIMIT:
            self._sheets.popitem(last=False)
        frame = self._current_frame
        # 悬停还停在原处且等的就是这张图:补帧。
        if self._popup.isVisible() and frame is not None and frame[0] == url:
            self._show_frame(pixmap, url, frame[1], frame[2], frame[3], frame[4])
