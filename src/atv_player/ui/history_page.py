from __future__ import annotations

import inspect
import re
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from atv_player.api import ApiError, UnauthorizedError
from atv_player.models import HistoryRecord
from atv_player.ui.async_guard import AsyncGuardMixin
from atv_player.ui.icon_cache import load_tinted_icon
from atv_player.ui.poster_loader import (
    load_local_poster_image,
    load_remote_poster_image,
    normalize_poster_url,
    poster_load_slot,
)
from atv_player.ui.table_utils import configure_table_columns
from atv_player.ui.theme import (
    FlatComboBox,
    build_pill_button_qss,
    build_placeholder_label_qss,
    build_search_line_edit_qss,
    current_tokens,
)

# 播放记录页的三种视图: 表格 / 列表(信息流, 横向缩略图一行一条) / 卡片(海报网格, 默认)
HISTORY_VIEW_TABLE = "table"
HISTORY_VIEW_LIST = "list"
HISTORY_VIEW_CARD = "card"
HISTORY_VIEW_MODES = (HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST, HISTORY_VIEW_CARD)
DEFAULT_HISTORY_PAGE_SIZE = 60

_ICONS_DIR = Path(__file__).resolve().parent.parent / "icons"
_RECORD_ROLE = Qt.ItemDataRole.UserRole + 1
_META_PRIMARY_ROLE = Qt.ItemDataRole.UserRole + 2
_SOURCE_ROLE = Qt.ItemDataRole.UserRole + 3
_TIME_ROLE = Qt.ItemDataRole.UserRole + 4
_PROGRESS_ROLE = Qt.ItemDataRole.UserRole + 5
# 卡片第二行整行(来源 · 短时间), 卡片窄, 不用列表里的完整时间
_CARD_META_ROLE = Qt.ItemDataRole.UserRole + 6

_CARD_SPACING = 16
# 卡片网格每行最多几列(与首页海报网格一致), 容器再宽也不多排
_CARD_MAX_COLUMNS = 6
# QWidget 默认的最大宽度(1<<24 - 1), 即不限宽
_UNLIMITED_WIDTH = (1 << 24) - 1
# 卡片最窄 220(与首页海报网格同宽); 一行有余量时按 12px 一档加宽铺满, 封面(2:3)跟着放大
_CARD_MIN_WIDTH = 220
_CARD_WIDTH_STEP = 12
_CARD_PADDING_X = 12
_CARD_PADDING_TOP = 10
_CARD_RADIUS = 12
_POSTER_RADIUS = 8
_PROGRESS_HEIGHT = 4
_CARD_TITLE_LINES = 2
_CARD_TITLE_GAP = 10
_CARD_META_GAP = 4
_CARD_PADDING_BOTTOM = 10
# 信息流列表的一行: 左边 16:9 缩略图, 右边三行——标题(来源靠右) / 集数·进度 / 完整时间
_ROW_THUMB_SIZE = QSize(160, 90)
_ROW_SPACING = 8
_ROW_PADDING_X = 14
_ROW_PADDING_Y = 10
_ROW_RADIUS = 12
_ROW_TEXT_GAP = 16
_ROW_LINE_GAP = 6
_ROW_SIDE_GAP = 16
_WRAP_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|\s+|.")


def normalize_history_view_mode(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if text in HISTORY_VIEW_MODES else HISTORY_VIEW_CARD


def _card_poster_size(card_width: int) -> QSize:
    """卡片里的封面区: 卡片宽减左右留白, 2:3。"""
    width = max(1, card_width - _CARD_PADDING_X * 2)
    return QSize(width, width * 3 // 2)


def card_width_for(host_width: int, scroll_extent: int = 0) -> tuple[int, int]:
    """给定外层容器宽度和竖滚动条位置, 算出(列数, 卡片宽): 每行最多 _CARD_MAX_COLUMNS 列、每列不窄于
    _CARD_MIN_WIDTH, 余量按档加宽卡片把行铺满(最后一档放不下就不加, 右侧留不到一档的空)。

    每个单元 = 卡片宽 + 间距, 一行 N 列占 N×单元宽。图标模式要视口宽**严格大于** N×单元宽才排得下 N 列
    (刚好等于会掉成 N-1 列), 而限宽后的列表只能占满容器、不能超出, 所以 N×单元宽最大只能到
    "容器宽度 - 滚动条 - 1"。按这个上限定列数, 再按档把卡片加宽到刚好不超。
    """
    limit = max(host_width - scroll_extent, 2) - 1
    columns = max(1, min(_CARD_MAX_COLUMNS, limit // (_CARD_MIN_WIDTH + _CARD_SPACING)))
    # 从最小宽起按档加宽: 最小宽 + k×档
    steps = max(0, (limit // columns - _CARD_SPACING - _CARD_MIN_WIDTH) // _CARD_WIDTH_STEP)
    return columns, _CARD_MIN_WIDTH + steps * _CARD_WIDTH_STEP


def _card_text_metrics(font: QFont, card_width: int) -> tuple[int, int]:
    """按视图字体和卡片宽算出(标题行高, 卡片高度), 网格尺寸与绘制共用同一套数字。"""
    title_font = QFont(font)
    title_font.setBold(True)
    title_line = QFontMetrics(title_font).height()
    meta_line = QFontMetrics(font).height()
    height = (
        _CARD_PADDING_TOP
        + _card_poster_size(card_width).height()
        + _CARD_TITLE_GAP
        + title_line * _CARD_TITLE_LINES
        + _CARD_META_GAP
        + meta_line * 2
        + _CARD_PADDING_BOTTOM
    )
    return title_line, height


def _row_text_metrics(font: QFont) -> tuple[int, int, int]:
    """按视图字体算出(标题行高, 次要行高, 三行文字块高度)。"""
    title_font = QFont(font)
    title_font.setBold(True)
    title_line = QFontMetrics(title_font).height()
    meta_line = QFontMetrics(font).height()
    return title_line, meta_line, title_line + _ROW_LINE_GAP + meta_line * 2


def _row_height(font: QFont | None = None) -> int:
    """行高取缩略图和三行文字里较高的那个, 加上下留白。"""
    _, _, text_height = _row_text_metrics(font or QFont())
    return max(_ROW_THUMB_SIZE.height(), text_height) + _ROW_PADDING_Y * 2


def _wrap_elided_text(metrics: QFontMetrics, text: str, width: int, max_lines: int) -> list[str]:
    """按宽度折成最多 max_lines 行; 还有余下的文字时最后一行以省略号收尾。"""
    normalized = " ".join(str(text or "").split())
    if not normalized or width <= 0 or max_lines <= 0:
        return []
    tokens: list[str] = []
    for match in _WRAP_TOKEN_RE.finditer(normalized):
        token = match.group(0)
        # 单个记号就超宽(很长的英文/数字串): 拆成单字符逐个排
        if metrics.horizontalAdvance(token) > width:
            tokens.extend(token)
        else:
            tokens.append(token)
    lines: list[str] = []
    current = ""
    for position, token in enumerate(tokens):
        if current and metrics.horizontalAdvance(current + token) > width:
            rest = "".join(tokens[position:])
            if len(lines) == max_lines - 1 and rest.strip():
                # 已是最后一行: 接上余下的文字按宽度省略
                lines.append(metrics.elidedText(current + rest, Qt.TextElideMode.ElideRight, width))
                return lines
            lines.append(current.rstrip())
            current = ""
            token = token.lstrip()
            if not token:
                continue
        current += token
    if current:
        lines.append(current.rstrip())
    return [metrics.elidedText(line, Qt.TextElideMode.ElideRight, width) for line in lines]


class _HistoryLoadSignals(QObject):
    succeeded = Signal(int, int, int, object, int)
    failed = Signal(int)
    unauthorized = Signal(int)


class _HistoryMutationSignals(QObject):
    succeeded = Signal(int, int)
    failed = Signal(int)
    unauthorized = Signal(int)


class _PosterStore(QObject):
    """封面内存缓存: 按(来源, 目标尺寸)存, 工作线程按需加载; 失败的也记住, 同一页内不反复重试。"""

    loaded = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pixmaps: dict[tuple[str, int, int], QPixmap] = {}
        self._loaded_images: dict[tuple[str, int, int], QImage] = {}
        self._failed: set[str] = set()
        self._pending: set[tuple[str, int, int]] = set()

    @staticmethod
    def _key(source: str, target_size: QSize) -> tuple[str, int, int]:
        return str(source or "").strip(), target_size.width(), target_size.height()

    def pixmap_for(self, source: str, target_size: QSize) -> QPixmap | None:
        key = self._key(source, target_size)
        if key[0] in self._failed:
            return None
        return self._pixmaps.get(key)

    def request(self, source: str, target_size: QSize) -> None:
        key = self._key(source, target_size)
        if not key[0] or key in self._pixmaps or key[0] in self._failed or key in self._pending:
            return
        image_url = normalize_poster_url(key[0])
        if not image_url:
            self._failed.add(key[0])
            return
        self._pending.add(key)

        def load() -> None:
            with poster_load_slot():
                image = load_local_poster_image(key[0], target_size)
                if image is None:
                    image = load_remote_poster_image(image_url, target_size)
            self._loaded_images[key] = image
            self.loaded.emit(key)

        threading.Thread(target=load, daemon=True).start()

    def install(self, key: tuple[str, int, int]) -> None:
        """主线程: 把工作线程取回的图转成 QPixmap(失败也记下)。"""
        self._pending.discard(key)
        image = self._loaded_images.pop(key, None)
        if image is None or image.isNull():
            self._failed.add(key[0])
            return
        self._pixmaps[key] = QPixmap.fromImage(image)

    def forget_failures(self) -> None:
        self._failed.clear()


class HistoryRecordModel(QAbstractListModel):
    def __init__(
        self,
        *,
        format_meta: Callable[[HistoryRecord], tuple[str, str, str, str]],
        progress_ratio: Callable[[HistoryRecord], float],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._format_meta = format_meta
        self._progress_ratio = progress_ratio
        self._records: list[HistoryRecord] = []
        self._meta: list[tuple[str, str, str, str]] = []
        self._progress: list[float] = []

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        if parent is not None and parent.isValid():
            return 0
        return len(self._records)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._records)):
            return None
        row = index.row()
        if role == _RECORD_ROLE:
            return self._records[row]
        if role == _META_PRIMARY_ROLE:
            return self._meta[row][0]
        if role == _SOURCE_ROLE:
            return self._meta[row][1]
        if role == _TIME_ROLE:
            return self._meta[row][2]
        if role == _CARD_META_ROLE:
            return self._meta[row][3]
        if role == _PROGRESS_ROLE:
            return self._progress[row]
        if role == Qt.ItemDataRole.DisplayRole:
            return self._records[row].vod_name
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._records[row].vod_name
        if role == Qt.ItemDataRole.AccessibleTextRole:
            # 无障碍朗读只要标题 / 集数进度 / 来源 / 时间, 不重复卡片的第二行
            return "，".join(part for part in (self._records[row].vod_name, *self._meta[row][:3]) if part)
        return None

    def set_records(self, records: Sequence[HistoryRecord]) -> None:
        self.beginResetModel()
        self._records = list(records)
        self._meta = [self._format_meta(record) for record in self._records]
        self._progress = [self._progress_ratio(record) for record in self._records]
        self.endResetModel()

    def record_at(self, row: int) -> HistoryRecord | None:
        if 0 <= row < len(self._records):
            return self._records[row]
        return None

    def rows_for_pic(self, source: str) -> list[int]:
        key = str(source or "").strip()
        return [row for row, record in enumerate(self._records) if str(record.vod_pic or "").strip() == key]


class HistoryItemDelegate(QStyledItemDelegate):
    """列表视图与卡片视图共用: 同一份选中/悬停底板和缩略图绘制, 只换排版。"""

    def __init__(self, store: _PosterStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._store = store
        self._layout = HISTORY_VIEW_CARD
        self._card_width = _CARD_MIN_WIDTH
        self._placeholders: dict[tuple[str, int], QPixmap] = {}

    @property
    def layout(self) -> str:
        return self._layout

    @property
    def card_width(self) -> int:
        return self._card_width

    def set_card_width(self, width: int) -> None:
        width = max(_CARD_MIN_WIDTH, int(width))
        if width == self._card_width:
            return
        self._card_width = width
        self.sizeHintChanged.emit(QModelIndex())

    def set_layout(self, mode: str) -> None:
        if mode not in (HISTORY_VIEW_LIST, HISTORY_VIEW_CARD):
            return
        if mode == self._layout:
            return
        self._layout = mode
        self.sizeHintChanged.emit(QModelIndex())

    def _view_font(self) -> QFont:
        view = self.parent()
        return view.font() if isinstance(view, QWidget) else QFont()

    def grid_size(self) -> QSize:
        _, height = _card_text_metrics(self._view_font(), self._card_width)
        return QSize(self._card_width + _CARD_SPACING, height + _CARD_SPACING)

    def sizeHint(self, option: QStyleOptionViewItem | None, index: QModelIndex) -> QSize:
        if self._layout == HISTORY_VIEW_LIST:
            return QSize(1, _row_height(self._view_font()))
        font = option.font if option is not None else self._view_font()
        _, height = _card_text_metrics(font, self._card_width)
        return QSize(self._card_width + _CARD_SPACING, height + _CARD_SPACING)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        record = index.data(_RECORD_ROLE)
        if not isinstance(record, HistoryRecord):
            return
        tokens = current_tokens()
        state = option.state
        selected = bool(state & QStyle.StateFlag.State_Selected)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        if selected:
            border_color, background = tokens.accent, tokens.panel_alt_bg
        elif hovered:
            border_color, background = tokens.accent_hover, tokens.panel_bg
        else:
            border_color, background = tokens.border_subtle, tokens.panel_bg

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        base_font = painter.font()
        if self._layout == HISTORY_VIEW_LIST:
            # 列表模式的行宽随视口, option.rect 就是整行
            rect = option.rect
            radius = _ROW_RADIUS
        else:
            rect = option.rect.adjusted(
                _CARD_SPACING // 2,
                _CARD_SPACING // 2,
                -_CARD_SPACING // 2,
                -_CARD_SPACING // 2,
            )
            radius = _CARD_RADIUS
        painter.setBrush(QColor(background))
        painter.setPen(QPen(QColor(border_color), 1))
        painter.drawRoundedRect(rect, radius, radius)

        ratio = float(index.data(_PROGRESS_ROLE) or 0.0)
        if self._layout == HISTORY_VIEW_LIST:
            self._paint_row(painter, rect, index, record, ratio, tokens, base_font)
        else:
            self._paint_card(painter, rect, index, record, ratio, tokens, base_font)
        painter.restore()

    def _paint_card(self, painter: QPainter, rect: QRect, index: QModelIndex, record: HistoryRecord, ratio: float, tokens, base_font: QFont) -> None:
        poster_size = _card_poster_size(rect.width())
        poster_rect = QRect(rect.left() + _CARD_PADDING_X, rect.top() + _CARD_PADDING_TOP, poster_size.width(), poster_size.height())
        self._paint_thumbnail(painter, poster_rect, record, tokens, poster_size, placeholder=44)
        self._paint_progress(painter, poster_rect, ratio, tokens)

        text_left = rect.left() + _CARD_PADDING_X
        text_width = rect.width() - _CARD_PADDING_X * 2
        y = poster_rect.bottom() + 1 + _CARD_TITLE_GAP

        title_font = QFont(base_font)
        title_font.setBold(True)
        painter.setFont(title_font)
        title_metrics = painter.fontMetrics()
        title_line = title_metrics.height()
        painter.setPen(QColor(tokens.text_primary))
        title_lines = _wrap_elided_text(title_metrics, record.vod_name, text_width, _CARD_TITLE_LINES)
        for line_number, line in enumerate(title_lines):
            painter.drawText(
                QRect(text_left, y + line_number * title_line, text_width, title_line),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                line,
            )
        y += title_line * _CARD_TITLE_LINES + _CARD_META_GAP

        painter.setFont(base_font)
        meta_metrics = painter.fontMetrics()
        meta_line = meta_metrics.height()
        painter.setPen(QColor(tokens.text_secondary))
        # 卡片第二行: 来源 · 短时间
        meta_lines = (str(index.data(_META_PRIMARY_ROLE) or ""), str(index.data(_CARD_META_ROLE) or ""))
        for line_number, text in enumerate(meta_lines):
            if text:
                painter.drawText(
                    QRect(text_left, y + line_number * meta_line, text_width, meta_line),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    meta_metrics.elidedText(text, Qt.TextElideMode.ElideRight, text_width),
                )

    def _paint_row(self, painter: QPainter, rect: QRect, index: QModelIndex, record: HistoryRecord, ratio: float, tokens, base_font: QFont) -> None:
        thumb_rect = QRect(
            rect.left() + _ROW_PADDING_X,
            rect.top() + (rect.height() - _ROW_THUMB_SIZE.height()) // 2,
            _ROW_THUMB_SIZE.width(),
            _ROW_THUMB_SIZE.height(),
        )
        self._paint_thumbnail(painter, thumb_rect, record, tokens, _ROW_THUMB_SIZE, placeholder=36)
        self._paint_progress(painter, thumb_rect, ratio, tokens)

        text_left = thumb_rect.right() + 1 + _ROW_TEXT_GAP
        right = rect.right() + 1 - _ROW_PADDING_X
        title_font = QFont(base_font)
        title_font.setBold(True)
        title_metrics = QFontMetrics(title_font)
        meta_metrics = QFontMetrics(base_font)
        title_line = title_metrics.height()
        meta_line = meta_metrics.height()
        # 标题 / 集数·进度 / 时间三行整体在行里垂直居中; 没有时间也留着第三行的位置, 行与行对齐
        top = rect.top() + (rect.height() - (title_line + _ROW_LINE_GAP + meta_line * 2)) // 2

        # 来源单独靠右画在标题同一行; 标题给它让位
        source_text = str(index.data(_SOURCE_ROLE) or "")
        source_width = meta_metrics.horizontalAdvance(source_text) if source_text else 0
        title_width = right - text_left - (source_width + _ROW_SIDE_GAP if source_text else 0)
        painter.setFont(title_font)
        painter.setPen(QColor(tokens.text_primary))
        painter.drawText(
            QRect(text_left, top, title_width, title_line),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            title_metrics.elidedText(record.vod_name, Qt.TextElideMode.ElideRight, title_width),
        )
        if source_text:
            painter.setFont(base_font)
            painter.setPen(QColor(tokens.text_secondary))
            painter.drawText(
                QRect(right - source_width, top, source_width, title_line),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                source_text,
            )
        # 第二行: 集数 / 进度; 第三行: 完整时间
        painter.setFont(base_font)
        painter.setPen(QColor(tokens.text_secondary))
        for line_number, text in enumerate(
            (str(index.data(_META_PRIMARY_ROLE) or ""), str(index.data(_TIME_ROLE) or ""))
        ):
            if text:
                line_rect = QRect(text_left, top + title_line + (line_number + 1) * _ROW_LINE_GAP + line_number * meta_line, right - text_left, meta_line)
                painter.drawText(
                    line_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    meta_metrics.elidedText(text, Qt.TextElideMode.ElideRight, line_rect.width()),
                )

    def _paint_thumbnail(self, painter: QPainter, thumb_rect: QRect, record: HistoryRecord, tokens, target_size: QSize, *, placeholder: int) -> None:
        source = str(record.vod_pic or "").strip()
        pixmap = self._store.pixmap_for(source, target_size)
        if pixmap is None:
            self._store.request(source, target_size)
        thumb_path = QPainterPath()
        thumb_path.addRoundedRect(QRectF(thumb_rect), _POSTER_RADIUS, _POSTER_RADIUS)

        painter.save()
        painter.setClipPath(thumb_path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(tokens.panel_alt_bg))
        painter.drawRect(thumb_rect)
        if pixmap is None:
            icon = self._placeholder_pixmap(tokens, placeholder)
            if not icon.isNull():
                painter.drawPixmap(
                    thumb_rect.center().x() - icon.width() // 2,
                    thumb_rect.center().y() - icon.height() // 2,
                    icon,
                )
        else:
            painter.drawPixmap(
                thumb_rect.left() + (thumb_rect.width() - pixmap.width()) // 2,
                thumb_rect.top() + (thumb_rect.height() - pixmap.height()) // 2,
                pixmap,
            )
        painter.restore()

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(tokens.border_subtle), 1))
        painter.drawRoundedRect(QRectF(thumb_rect), _POSTER_RADIUS, _POSTER_RADIUS)

    def _placeholder_pixmap(self, tokens, size: int) -> QPixmap:
        key = (tokens.text_secondary, size)
        cached = self._placeholders.get(key)
        if cached is None:
            cached = load_tinted_icon(_ICONS_DIR / "poster.svg", tokens.text_secondary, size=size).pixmap(size, size)
            self._placeholders[key] = cached
        return cached

    def _paint_progress(self, painter: QPainter, thumb_rect: QRect, ratio: float, tokens) -> None:
        if ratio <= 0:
            return
        thumb_frame = QRectF(thumb_rect)
        track = QRectF(
            thumb_frame.left(),
            thumb_frame.bottom() - _PROGRESS_HEIGHT,
            thumb_frame.width(),
            _PROGRESS_HEIGHT,
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 120))
        painter.drawRect(track)
        painter.setBrush(QColor(tokens.accent))
        painter.drawRect(QRectF(track.left(), track.top(), track.width() * ratio, track.height()))


class HistoryPage(QWidget, AsyncGuardMixin):
    open_detail_requested = Signal(object)
    global_search_requested = Signal(str)
    favorite_requested = Signal(object)
    unauthorized = Signal()
    view_mode_changed = Signal(str)

    def __init__(self, controller, *, view_mode: str = HISTORY_VIEW_CARD) -> None:
        super().__init__()
        self._init_async_guard()
        self.controller = controller
        self._initial_load_started = False
        self._view_mode = normalize_history_view_mode(view_mode)
        self.delete_button = QPushButton("删除")
        self.clear_button = QPushButton("清空")
        self.refresh_button = QPushButton("刷新")
        self.prev_page_button = QPushButton("上一页")
        self.next_page_button = QPushButton("下一页")
        self.page_label = QLabel("第 1 / 1 页")
        self.page_size_combo = FlatComboBox()
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["标题", "集数", "当前播放", "进度", "时间", "来源"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        configure_table_columns(self.table, stretch_column=0)
        # 列表视图和卡片视图共用同一个视图 / 模型, 切换时只换排版
        self._poster_store = _PosterStore(self)
        self.record_model = HistoryRecordModel(
            format_meta=self._record_meta_texts,
            progress_ratio=self._record_progress_ratio,
            parent=self,
        )
        self.record_list = QListView()
        self.record_list.setObjectName("historyRecordList")
        self.record_list.setFrameShape(QFrame.Shape.NoFrame)
        self.record_list.setStyleSheet("QListView { background: transparent; border: none; }")
        self.record_list.setModel(self.record_model)
        # 代理挂在视图下: 尺寸按视图字体算
        self.record_delegate = HistoryItemDelegate(self._poster_store, self.record_list)
        self.record_list.setItemDelegate(self.record_delegate)
        self.record_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.record_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.record_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.record_list.setMovement(QListView.Movement.Static)
        self.record_list.setUniformItemSizes(True)
        self.record_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.record_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.record_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self.record_list.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.record_list.viewport().installEventFilter(self)
        self.record_empty_label = QLabel("", self.record_list.viewport())
        self.record_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.record_empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.record_empty_label.hide()

        self.table_view_button = QPushButton()
        self.list_view_button = QPushButton()
        self.card_view_button = QPushButton()
        self._view_buttons = (
            (self.table_view_button, "table.svg", HISTORY_VIEW_TABLE, "表格视图"),
            (self.list_view_button, "list.svg", HISTORY_VIEW_LIST, "列表视图"),
            (self.card_view_button, "grid.svg", HISTORY_VIEW_CARD, "卡片视图"),
        )
        self._view_button_group = QButtonGroup(self)
        self._view_button_group.setExclusive(True)
        for button, _icon_name, mode, tip in self._view_buttons:
            button.setCheckable(True)
            button.setIconSize(QSize(18, 18))
            button.setFixedSize(36, 30)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(tip)
            button.clicked.connect(lambda _checked=False, target=mode: self.set_view_mode(target))
            button.toggled.connect(lambda _checked=False: self._refresh_view_toggle_icons())
            self._view_button_group.addButton(button)

        self.records: list[HistoryRecord] = []
        self.current_page = 1
        self.page_size = DEFAULT_HISTORY_PAGE_SIZE
        self.total_items = 0
        self._load_request_id = 0
        self._mutation_request_id = 0
        self._keyword = ""
        self._source_kind = ""
        self._time_range = ""
        self._external_results_active = False
        self._external_page_loader = None
        self._external_loading = False
        self._load_signals = _HistoryLoadSignals()
        self._connect_async_signal(self._load_signals.succeeded, self._handle_load_succeeded)
        self._connect_async_signal(self._load_signals.failed, self._handle_load_failed)
        self._connect_async_signal(self._load_signals.unauthorized, self._handle_load_unauthorized)
        self._mutation_signals = _HistoryMutationSignals()
        self._connect_async_signal(self._mutation_signals.succeeded, self._handle_mutation_succeeded)
        self._connect_async_signal(self._mutation_signals.failed, self._handle_mutation_failed)
        self._connect_async_signal(self._mutation_signals.unauthorized, self._handle_mutation_unauthorized)
        self._connect_async_signal(self._poster_store.loaded, self._handle_poster_loaded)
        for size in (20, 30, 50, DEFAULT_HISTORY_PAGE_SIZE, 100):
            self.page_size_combo.addItem(str(size), size)
        self.page_size_combo.setCurrentText(str(self.page_size))

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索标题...")
        self.search_edit.setClearButtonEnabled(True)
        tokens = current_tokens()
        self.search_edit.setStyleSheet(build_search_line_edit_qss(tokens))

        self.source_combo = FlatComboBox()
        for label, value in (
            ("全部来源", ""),
            ("追剧", "msub"),
            ("本地媒体", "local"),
            ("远程", "remote"),
            ("网盘文件", "browse"),
            ("电报影视", "telegram"),
            ("电报频道", "telegram_channel"),
            ("插件", "spider_plugin"),
            ("Emby", "emby"),
            ("B站", "bilibili"),
            ("Jellyfin", "jellyfin"),
            ("飞牛影视", "feiniu"),
            ("全局解析", "direct_parse"),
        ):
            self.source_combo.addItem(label, value)

        self.time_combo = FlatComboBox()
        self.time_combo.addItem("全部时间", "")
        self.time_combo.addItem("最近7天", "7d")
        self.time_combo.addItem("最近30天", "30d")
        self._configure_filter_combo(self.source_combo, minimum_contents_length=8)
        self._configure_filter_combo(self.time_combo, minimum_contents_length=6)

        self.continue_button = QPushButton("继续观看")
        self.continue_button.setCheckable(True)
        self.reading_button = QPushButton("继续阅读")
        self.reading_button.setCheckable(True)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)

        actions = QHBoxLayout()
        actions.addWidget(self.delete_button)
        actions.addWidget(self.clear_button)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        actions.addWidget(self.prev_page_button)
        actions.addWidget(self.page_label)
        actions.addWidget(self.next_page_button)
        actions.addWidget(self.page_size_combo)

        self.content_container = QWidget()
        self.content_container.setMaximumWidth(1800)
        self.content_container.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )

        content_layout = QVBoxLayout(self.content_container)
        content_layout.setContentsMargins(0, 0, 0, 0)

        filters = QHBoxLayout()
        filters.addWidget(self.search_edit, 1)
        filters.addWidget(self.source_combo)
        filters.addWidget(self.time_combo)
        filters.addWidget(self.continue_button)
        filters.addWidget(self.reading_button)
        for button, _icon_name, _mode, _tip in self._view_buttons:
            filters.addWidget(button)
        content_layout.addLayout(filters)

        content_layout.addLayout(actions)
        content_layout.addWidget(self.table)
        # 列表/卡片视图外面套一层: 卡片网格限宽(最多 N 列)后不再横向扩展, 这层布局把它在容器里居中;
        # 直接放在 QVBoxLayout 里会和工具栏一样被拉到左侧
        self.record_list_host = QWidget(self.content_container)
        record_list_host_layout = QHBoxLayout(self.record_list_host)
        record_list_host_layout.setContentsMargins(0, 0, 0, 0)
        record_list_host_layout.addWidget(self.record_list)
        # 卡片网格按这层的宽度定列数和卡片宽, 它变宽变窄时要重算
        self.record_list_host.installEventFilter(self)
        content_layout.addWidget(self.record_list_host)

        layout = QHBoxLayout(self)
        layout.addStretch(1)
        layout.addWidget(self.content_container, 100)
        layout.addStretch(1)

        self.delete_button.clicked.connect(self.delete_selected)
        self.clear_button.clicked.connect(self.clear_all)
        self.refresh_button.clicked.connect(self.load_history)
        self.table.cellDoubleClicked.connect(self._open_selected)
        self.table.customContextMenuRequested.connect(self._handle_table_context_menu_requested)
        self.table.itemSelectionChanged.connect(self._sync_action_state)
        self.record_list.selectionModel().selectionChanged.connect(lambda *_args: self._sync_action_state())
        # 模型重置会清掉选中但不发 selectionChanged, 按钮状态要另外同步
        self.record_model.modelReset.connect(lambda *_args: self._sync_action_state())
        self.record_list.clicked.connect(self._handle_record_clicked)
        self.record_list.customContextMenuRequested.connect(self._handle_record_context_menu_requested)
        self.prev_page_button.clicked.connect(self.previous_page)
        self.next_page_button.clicked.connect(self.next_page)
        self.page_size_combo.currentIndexChanged.connect(self._change_page_size)
        self._search_timer.timeout.connect(self._apply_search)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        self.time_combo.currentIndexChanged.connect(self._on_time_changed)
        self.continue_button.clicked.connect(self._on_continue_filter_clicked)
        self.reading_button.clicked.connect(self._on_continue_filter_clicked)
        self._apply_view_mode()
        self._apply_theme()
        self._update_pagination_controls()
        self._sync_action_state()

    @property
    def view_mode(self) -> str:
        return self._view_mode

    def _configure_filter_combo(self, combo: QComboBox, *, minimum_contents_length: int) -> None:
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(minimum_contents_length)
        combo.setMaxVisibleItems(12)
        longest_label_width = max(combo.fontMetrics().horizontalAdvance(combo.itemText(index)) for index in range(combo.count()))
        left_padding = int(combo.property("flat_combo_left_padding") or 12)
        indicator_padding = int(combo.property("flat_combo_indicator_padding") or 40)
        combo.setMinimumWidth(longest_label_width + left_padding + indicator_padding)
        combo.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def _apply_theme(self) -> None:
        tokens = current_tokens()
        self.search_edit.setStyleSheet(build_search_line_edit_qss(tokens))
        for button in (self.continue_button, self.reading_button):
            button.setStyleSheet(build_pill_button_qss(tokens, checked_accent=True))
        for button, _icon_name, _mode, _tip in self._view_buttons:
            button.setStyleSheet(
                build_pill_button_qss(
                    tokens,
                    checked_accent=True,
                    border_radius=15,
                    vertical_padding=4,
                    horizontal_padding=8,
                )
            )
        self.record_empty_label.setStyleSheet(build_placeholder_label_qss(tokens))
        self._refresh_view_toggle_icons()
        self._sync_card_grid_size()
        self.record_list.viewport().update()

    def _refresh_view_toggle_icons(self) -> None:
        tokens = current_tokens()
        for button, icon_name, _mode, _tip in self._view_buttons:
            color = tokens.accent if button.isChecked() else tokens.text_secondary
            button.setIcon(load_tinted_icon(_ICONS_DIR / icon_name, color, size=18))

    def _sync_card_grid_size(self) -> None:
        """卡片网格按外层容器宽度重算(窗口缩放 / 主题切换字体变了): 列数、卡片宽、单元高度。"""
        if self._view_mode != HISTORY_VIEW_CARD:
            return
        scroll_extent = self.record_list.verticalScrollBar().sizeHint().width()
        columns, card_width = card_width_for(self.record_list_host.width(), scroll_extent)
        self.record_delegate.set_card_width(card_width)
        grid = self.record_delegate.grid_size()
        if self.record_list.gridSize() != grid:
            self.record_list.setGridSize(grid)
        # 限宽 = N 个单元 + 滚动条位置 + 1px(见 card_width_for), 外层布局再把它居中
        self.record_list.setMaximumWidth(columns * grid.width() + scroll_extent + 1)

    def set_view_mode(self, mode: str) -> None:
        normalized = normalize_history_view_mode(mode)
        if normalized == self._view_mode:
            return
        selected_rows = self._selected_rows()
        self._view_mode = normalized
        self._apply_view_mode(select_rows=selected_rows)
        self.view_mode_changed.emit(normalized)

    def _configure_record_list(self) -> None:
        view = self.record_list
        if self._view_mode == HISTORY_VIEW_CARD:
            view.setViewMode(QListView.ViewMode.IconMode)
            view.setFlow(QListView.Flow.LeftToRight)
            view.setWrapping(True)
            view.setSpacing(0)
            view.setSelectionRectVisible(True)
            self._sync_card_grid_size()
        else:
            # 信息流: 一行一条, 行宽随视口, 高度由代理给
            view.setViewMode(QListView.ViewMode.ListMode)
            view.setFlow(QListView.Flow.TopToBottom)
            view.setWrapping(False)
            view.setGridSize(QSize())
            view.setSpacing(_ROW_SPACING)
            view.setSelectionRectVisible(False)
            view.setMaximumWidth(_UNLIMITED_WIDTH)
        view.setResizeMode(QListView.ResizeMode.Adjust)
        view.setMovement(QListView.Movement.Static)
        view.setWordWrap(False)
        self.record_delegate.set_layout(self._view_mode)
        view.doItemsLayout()

    def _apply_view_mode(self, *, select_rows: Sequence[int] = ()) -> None:
        table = self._view_mode == HISTORY_VIEW_TABLE
        active = self.table if table else self.record_list
        inactive = self.record_list if table else self.table
        # 离开的视图不留旧选中, 否则切回来时会"复活"
        if inactive.selectionModel() is not None:
            inactive.clearSelection()
        if not table:
            self._configure_record_list()
        self.table.setVisible(table)
        self.record_list.setVisible(not table)
        self.record_list_host.setVisible(not table)
        for button, _icon_name, mode, _tip in self._view_buttons:
            button.setChecked(mode == self._view_mode)
        self._select_rows(active, select_rows)
        self._sync_record_empty_hint()
        self._sync_action_state()

    def _select_rows(self, view: QAbstractItemView, rows: Sequence[int]) -> None:
        selection_model = view.selectionModel()
        model = view.model()
        if selection_model is None or model is None:
            return
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        for row in rows:
            index = model.index(row, 0)
            if index.isValid():
                selection_model.select(index, flags)
                selection_model.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)

    def _active_view(self) -> QAbstractItemView:
        return self.table if self._view_mode == HISTORY_VIEW_TABLE else self.record_list

    def _selected_rows(self) -> list[int]:
        selection_model = self._active_view().selectionModel()
        if selection_model is None:
            return []
        return sorted({index.row() for index in selection_model.selectedRows()})

    def _sync_record_empty_hint(self) -> None:
        self.record_empty_label.setText("无搜索结果" if self._external_results_active else "暂无播放记录")
        self.record_empty_label.setVisible(self._view_mode != HISTORY_VIEW_TABLE and not self.records)
        self.record_empty_label.setGeometry(self.record_list.viewport().rect())

    def _record_episode_text(self, record: HistoryRecord) -> str:
        return f"第{record.episode + 1}集" if record.episode >= 0 else ""

    def _record_meta_texts(self, record: HistoryRecord) -> tuple[str, str, str, str]:
        """(集数/备注/进度, 来源, 完整时间, 卡片第二行)"""
        episode_text = self._record_episode_text(record)
        remarks = str(record.vod_remarks or "").strip()
        # 备注常常就是「第N集」, 与集数重复时不重复显示
        if remarks == episode_text:
            remarks = ""
        primary = " · ".join(part for part in (episode_text, remarks, self._format_progress(record)) if part)
        source = self._source_label(record)
        card_meta = " · ".join(part for part in (source, self._format_card_time(record.create_time)) if part)
        return primary, source, self._format_full_time(record.create_time), card_meta

    def _format_full_time(self, milliseconds: int) -> str:
        if milliseconds <= 0:
            return ""
        return datetime.fromtimestamp(milliseconds / 1000).strftime("%Y-%m-%d %H:%M")

    def _record_progress_ratio(self, record: HistoryRecord) -> float:
        duration = int(record.duration or 0)
        position = int(record.position or 0)
        if duration <= 0 or position <= 0:
            return 0.0
        return min(max(position / duration, 0.0), 1.0)

    def _format_card_time(self, milliseconds: int) -> str:
        if milliseconds <= 0:
            return ""
        moment = datetime.fromtimestamp(milliseconds / 1000)
        if moment.year == datetime.now().year:
            return moment.strftime("%m-%d %H:%M")
        return moment.strftime("%Y-%m-%d")

    def _handle_poster_loaded(self, key: tuple[str, int, int]) -> None:
        self._poster_store.install(key)
        for row in self.record_model.rows_for_pic(key[0]):
            index = self.record_model.index(row, 0)
            self.record_model.dataChanged.emit(index, index)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            if watched is self.record_list_host:
                self._sync_card_grid_size()
            elif watched is self.record_list.viewport():
                self.record_empty_label.setGeometry(self.record_list.viewport().rect())
        return super().eventFilter(watched, event)

    def _handle_record_clicked(self, index: QModelIndex) -> None:
        if QApplication.keyboardModifiers() == Qt.KeyboardModifier.NoModifier:
            self._open_selected(index.row(), 0)

    def _handle_record_context_menu_requested(self, pos) -> None:
        index = self.record_list.indexAt(pos)
        if not index.isValid():
            return
        selection_model = self.record_list.selectionModel()
        if selection_model is not None and not selection_model.isSelected(index):
            selection_model.select(index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            selection_model.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.Current)
        menu = self._build_row_context_menu(index.row())
        chosen = menu.exec(self.record_list.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        self._handle_row_context_action(index.row(), str(chosen.data() or ""))

    def ensure_loaded(self) -> None:
        if self._initial_load_started:
            return
        self._initial_load_started = True
        self.load_history()

    def load_history(self) -> None:
        self._initial_load_started = True
        self._external_results_active = False
        self._external_page_loader = None
        self._external_loading = False
        self._load_request_id += 1
        request_id = self._load_request_id
        page = self.current_page
        size = self.page_size
        keyword = self._keyword
        source_kind = self._source_kind
        time_range = self._time_range
        continue_watching = self.continue_button.isChecked()
        continue_reading = self.reading_button.isChecked()

        def run() -> None:
            try:
                records, total = self._load_page_from_controller(
                    page=page,
                    size=size,
                    keyword=keyword,
                    source_kind=source_kind,
                    time_range=time_range,
                    continue_watching=continue_watching,
                    continue_reading=continue_reading,
                )
            except UnauthorizedError:
                if not self._can_deliver_worker_result():
                    return
                self._load_signals.unauthorized.emit(request_id)
                return
            except ApiError:
                if not self._can_deliver_worker_result():
                    return
                self._load_signals.failed.emit(request_id)
                return
            if not self._can_deliver_worker_result():
                return
            self._load_signals.succeeded.emit(request_id, page, size, records, total)

        threading.Thread(target=run, daemon=True).start()

    def _load_page_from_controller(
        self,
        *,
        page: int,
        size: int,
        keyword: str,
        source_kind: str,
        time_range: str,
        continue_watching: bool,
        continue_reading: bool,
    ) -> tuple[list[HistoryRecord], int]:
        load_page = self.controller.load_page
        parameters = inspect.signature(load_page).parameters.values()
        accepts_var_kwargs = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters)
        if accepts_var_kwargs:
            return load_page(
                page=page,
                size=size,
                keyword=keyword,
                source_kind=source_kind,
                time_range=time_range,
                continue_watching=continue_watching,
                continue_reading=continue_reading,
            )
        supported_keys = {parameter.name for parameter in parameters}
        kwargs = {"page": page, "size": size}
        optional_kwargs = {
            "keyword": keyword,
            "source_kind": source_kind,
            "time_range": time_range,
            "continue_watching": continue_watching,
            "continue_reading": continue_reading,
        }
        for key, value in optional_kwargs.items():
            if key in supported_keys:
                kwargs[key] = value
        return load_page(**kwargs)

    def delete_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        records = [self.records[row] for row in rows]
        self._delete_records(records)

    def _delete_records(self, records: list[HistoryRecord]) -> None:
        if not records:
            return
        next_page = (
            self.current_page - 1 if len(records) == len(self.records) and self.current_page > 1 else self.current_page
        )

        def run() -> None:
            try:
                self.controller.delete_many(records)
            except UnauthorizedError:
                if not self._can_deliver_worker_result():
                    return
                self._mutation_signals.unauthorized.emit(request_id)
                return
            except ApiError:
                if not self._can_deliver_worker_result():
                    return
                self._mutation_signals.failed.emit(request_id)
                return
            if not self._can_deliver_worker_result():
                return
            self._mutation_signals.succeeded.emit(request_id, next_page)

        self._mutation_request_id += 1
        request_id = self._mutation_request_id
        threading.Thread(target=run, daemon=True).start()

    def clear_all(self) -> None:
        records = list(self.records)
        self._mutation_request_id += 1
        request_id = self._mutation_request_id

        def run() -> None:
            try:
                self.controller.clear_page(records)
            except UnauthorizedError:
                if not self._can_deliver_worker_result():
                    return
                self._mutation_signals.unauthorized.emit(request_id)
                return
            except ApiError:
                if not self._can_deliver_worker_result():
                    return
                self._mutation_signals.failed.emit(request_id)
                return
            if not self._can_deliver_worker_result():
                return
            self._mutation_signals.succeeded.emit(request_id, 1)

        threading.Thread(target=run, daemon=True).start()

    def _open_selected(self, row: int, _column: int) -> None:
        if not (0 <= row < len(self.records)):
            return
        self.open_detail_requested.emit(self.records[row])

    def _build_row_context_menu(self, row: int) -> QMenu:
        del row
        menu = QMenu(self)
        open_action = menu.addAction("打开播放")
        open_action.setData("open")
        search_action = menu.addAction("全局搜索")
        search_action.setData("search")
        favorite_action = menu.addAction("加入收藏")
        favorite_action.setData("favorite")
        delete_action = menu.addAction("删除记录")
        delete_action.setData("delete")
        return menu

    def _handle_table_context_menu_requested(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self.records)):
            return
        menu = self._build_row_context_menu(row)
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        self._handle_row_context_action(row, str(chosen.data() or ""))

    def _handle_row_context_action(self, row: int, action_id: str) -> None:
        if not (0 <= row < len(self.records)):
            return
        record = self.records[row]
        if action_id == "open":
            self.open_detail_requested.emit(record)
            return
        if action_id == "search":
            keyword = str(record.vod_name or "").strip()
            if keyword:
                self.global_search_requested.emit(keyword)
            return
        if action_id == "favorite":
            self.favorite_requested.emit(record)
            return
        if action_id == "delete":
            self._delete_records([record])

    def _on_search_text_changed(self) -> None:
        self._search_timer.start()

    def _apply_search(self) -> None:
        keyword = self.search_edit.text().strip()
        if keyword == self._keyword:
            return
        self._keyword = keyword
        self.current_page = 1
        self.load_history()

    def _on_source_changed(self) -> None:
        self._source_kind = self.source_combo.currentData() or ""
        self.current_page = 1
        self.load_history()

    def _on_time_changed(self) -> None:
        self._time_range = self.time_combo.currentData() or ""
        self.current_page = 1
        self.load_history()

    def _on_continue_filter_clicked(self, checked: bool) -> None:
        if checked:
            other = self.reading_button if self.sender() is self.continue_button else self.continue_button
            other.setChecked(False)
        self.current_page = 1
        self.load_history()

    def _source_label(self, record: HistoryRecord) -> str:
        if record.source_kind == "msub":
            return "追剧"
        if record.source_kind == "telegram":
            return record.source_name or "电报影视"
        if record.source_kind == "browse":
            # 网盘文件是单一内置来源:存量记录存的来源名是 AList,其他客户端同步来的也不固定,显示不看存的值
            return "网盘文件"
        if record.source_kind == "telegram_channel":
            return record.source_name or "电报频道"
        if record.source_kind == "spider_plugin":
            return record.source_name or record.source_plugin_name or "插件"
        if record.source_kind == "emby":
            return record.source_name or "Emby"
        if record.source_kind == "bilibili":
            return record.source_name or "B站"
        if record.source_kind == "youtube":
            return record.source_name or "YouTube"
        if record.source_kind == "jellyfin":
            return record.source_name or "Jellyfin"
        if record.source_kind == "feiniu":
            return record.source_name or "飞牛影视"
        if record.source_kind == "local":
            # 本地媒体按文件绝对路径存身份,来源显示固定名(与网盘文件同做法)
            return "本地媒体"
        if record.source_kind == "direct_parse":
            return record.source_name or "全局解析"
        return "远程"

    def _format_episode(self, episode: int) -> str:
        return str(episode + 1) if episode >= 0 else ""

    def _format_duration(self, milliseconds: int) -> str:
        total_seconds = max(milliseconds // 1000, 0)
        minutes, seconds = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def _format_progress(self, record: HistoryRecord) -> str:
        if record.no_sync:
            # 漫画阅读进度:position/duration 借用毫秒字段,单位实际是页。
            page = max(record.position // 1000, 0) + 1
            total = record.duration // 1000
            return f"{page}/{total} 页" if total > 0 else f"{page} 页"
        return self._format_duration(record.position)

    def _format_timestamp(self, milliseconds: int) -> str:
        return datetime.fromtimestamp(milliseconds / 1000).strftime("%Y-%m-%d %H:%M:%S")

    def previous_page(self) -> None:
        if self._external_results_active:
            if self._external_page_loader is None or self._external_loading or self.current_page <= 1:
                return
            self._external_loading = True
            self._update_pagination_controls()
            self._external_page_loader(self.current_page - 1)
            return
        if self.current_page <= 1:
            return
        self.current_page -= 1
        self.load_history()

    def next_page(self) -> None:
        if self._external_results_active:
            if self._external_page_loader is None or self._external_loading or self.current_page >= self._total_pages():
                return
            self._external_loading = True
            self._update_pagination_controls()
            self._external_page_loader(self.current_page + 1)
            return
        if self.current_page >= self._total_pages():
            return
        self.current_page += 1
        self.load_history()

    def _change_page_size(self) -> None:
        page_size = self.page_size_combo.currentData()
        if page_size is None:
            return
        page_size = int(page_size)
        if page_size == self.page_size:
            return
        self.page_size = page_size
        self.current_page = 1
        self.load_history()

    def _total_pages(self) -> int:
        return max(1, (self.total_items + self.page_size - 1) // self.page_size)

    def _update_pagination_controls(self) -> None:
        total_pages = self._total_pages()
        self.page_label.setText(f"第 {self.current_page} / {total_pages} 页")
        if self._external_results_active:
            pagination_enabled = self._external_page_loader is not None and not self._external_loading
            self.prev_page_button.setEnabled(pagination_enabled and self.current_page > 1)
            self.next_page_button.setEnabled(pagination_enabled and self.current_page < total_pages)
            return
        self.prev_page_button.setEnabled(self.current_page > 1)
        self.next_page_button.setEnabled(self.current_page < total_pages)

    def _sync_action_state(self) -> None:
        has_selection = bool(self._selected_rows())
        self.delete_button.setEnabled(has_selection)
        self.clear_button.setEnabled(bool(self.records))

    def _handle_load_succeeded(
        self,
        request_id: int,
        page: int,
        size: int,
        records: list[HistoryRecord],
        total: int,
    ) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._load_request_id:
            return
        if page != self.current_page or size != self.page_size:
            return
        self._render_records(records, total, page=page)

    def show_external_results(self, records: list[HistoryRecord], total: int, page: int = 1, page_loader=None) -> None:
        self._external_results_active = True
        self._external_page_loader = page_loader
        self._external_loading = False
        self._render_records(records, total, page=page)

    def clear_external_results(self) -> None:
        if not self._external_results_active:
            return
        self._external_results_active = False
        self._external_page_loader = None
        self._external_loading = False
        self.records = []
        self.total_items = 0
        self.current_page = 1
        self.table.setRowCount(0)
        self.record_model.set_records([])
        self._sync_record_empty_hint()
        self._sync_action_state()
        self._update_pagination_controls()

    def _render_records(self, records: list[HistoryRecord], total: int, *, page: int) -> None:
        self.current_page = page
        self.total_items = total
        self.records = list(records)
        self.table.setRowCount(len(records))
        for row, record in enumerate(records):
            self.table.setItem(row, 0, QTableWidgetItem(record.vod_name))
            self.table.setItem(row, 1, QTableWidgetItem(self._format_episode(record.episode)))
            self.table.setItem(row, 2, QTableWidgetItem(record.vod_remarks))
            self.table.setItem(row, 3, QTableWidgetItem(self._format_progress(record)))
            self.table.setItem(row, 4, QTableWidgetItem(self._format_timestamp(record.create_time)))
            self.table.setItem(row, 5, QTableWidgetItem(self._source_label(record)))
        self._poster_store.forget_failures()
        self.record_model.set_records(records)
        self._sync_record_empty_hint()
        self._sync_action_state()
        self._update_pagination_controls()

    def _handle_load_failed(self, request_id: int) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._load_request_id:
            return

    def _handle_load_unauthorized(self, request_id: int) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._load_request_id:
            return
        self.unauthorized.emit()

    def _handle_mutation_succeeded(self, request_id: int, next_page: int) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._mutation_request_id:
            return
        self.current_page = next_page
        self.load_history()

    def _handle_mutation_failed(self, request_id: int) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._mutation_request_id:
            return

    def _handle_mutation_unauthorized(self, request_id: int) -> None:
        if not self._can_deliver_worker_result():
            return
        if request_id != self._mutation_request_id:
            return
        self.unauthorized.emit()

    def _can_deliver_worker_result(self) -> bool:
        return self._can_deliver_async_result()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._deactivate_async_guard()
        super().closeEvent(event)
