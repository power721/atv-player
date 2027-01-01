"""视频和漫画共用的进度条。区间以控件自身的进度单位表示。"""

from collections.abc import Iterable

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import QSlider, QWidget

from atv_player.ui.theme import (
    ThemeTokens,
    build_slider_qss,
    current_resolved_theme,
    current_theme_manager,
)


class ProgressSlider(QSlider):
    TRACK_HEIGHT = 4
    HANDLE_DIAMETER = 12

    def __init__(
        self,
        orientation: Qt.Orientation,
        parent: QWidget | None = None,
        *,
        handle_diameter: int = HANDLE_DIAMETER,
    ) -> None:
        super().__init__(orientation, parent)
        self.handle_diameter = handle_diameter
        if not handle_diameter:
            self.setFixedHeight(self.TRACK_HEIGHT)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        elif orientation == Qt.Orientation.Horizontal:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFixedHeight(24)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        # 保持 Qt 用来判断拖动的滑块尺寸和绘制尺寸一致。
        if self.handle_diameter:
            self.setStyleSheet(
                build_slider_qss(
                    tokens,
                    groove_height=self.TRACK_HEIGHT,
                    handle_diameter=self.handle_diameter,
                )
            )
        self.update()

    def _chapter_segments(
        self, handle_diameter: int, available_width: int
    ) -> list[tuple[float, float]]:
        return []

    def _track_spans(self) -> Iterable[tuple[float, float, str]]:
        """返回需要额外标色的 (起点, 终点, 状态) 区间。"""
        return ()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self.orientation() != Qt.Orientation.Horizontal:
            super().paintEvent(event)
            return

        tokens = current_theme_manager().player_tokens_for(current_resolved_theme())
        diameter = self.handle_diameter
        width = max(0, self.width() - diameter)
        minimum, maximum = self.minimum(), self.maximum()
        scale = width / max(1, maximum - minimum)
        center = diameter / 2 + (self.value() - minimum) * scale
        height = self.TRACK_HEIGHT
        top = (self.height() - height) / 2
        radius = height / 2

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        if diameter:
            painter.fillRect(self.rect(), QColor(tokens.player_overlay_bg))

        # 同一个裁剪路径约束底色、进度和缓存,章节间隙始终透出背景。
        path = QPainterPath()
        segments = self._chapter_segments(diameter, width) or [(0, self.width())]
        for x, length in segments:
            path.addRoundedRect(x, top, length, height, radius, radius)
        painter.setClipPath(path)
        track = (
            tokens.player_button_border if self.isEnabled() else tokens.border_subtle
        )
        painter.fillRect(self.rect(), QColor(track))
        if self.isEnabled():
            if self.value() > minimum:
                painter.fillRect(QRectF(0, top, center, height), QColor(tokens.accent))
            colors = {
                "cached": QColor(tokens.player_buffer),
                "sponsor": QColor("#35d58b"),
                "loading": QColor("#56a6ff"),
                "failed": QColor("#ff6767"),
            }
            for start, end, status in self._track_spans():
                left = (
                    0
                    if start <= minimum
                    else round(diameter / 2 + (start - minimum) * scale)
                )
                right = (
                    self.width()
                    if end >= maximum
                    else round(diameter / 2 + (end - minimum) * scale)
                )
                if status == "sponsor":
                    # 长视频中的短广告也至少显示一个像素。
                    rect = QRectF(left, top, max(1, right - left), height)
                elif status == "cached":
                    rect = QRectF(left, top, right - left, height)
                else:
                    # 加载中或失败只占轨道底部两像素。
                    length = max(1, right - left - int(right - left > 4))
                    rect = QRectF(left, top + height - 2, length, 2)
                painter.fillRect(rect, colors[status])

        if diameter:
            painter.setClipping(False)
            color = tokens.player_text_on_dark
            if not self.isEnabled():
                color = tokens.text_secondary
            elif self.isSliderDown():
                color = tokens.accent_hover
            elif self.underMouse():
                color = tokens.accent
            painter.setBrush(QColor(color))
            painter.drawEllipse(
                QRectF(
                    center - diameter / 2,
                    (self.height() - diameter) / 2,
                    diameter,
                    diameter,
                )
            )
        painter.end()
