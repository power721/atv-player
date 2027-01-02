"""评分栏:每个来源一枚徽章卡片,按宽度自动换行。

媒体详情页与追更详情页共用。条目是 ``FollowingRatingEntry(provider, label, value)``:
``provider`` 只决定圆点的品牌色(文字仍用主题色,深浅主题都不刺眼),``label``/``value``
原样显示——各来源保留自己的量表(IMDb 9.3、Letterboxd 4.6/5、烂番茄 89%),这里不做换算。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from atv_player.following_models import FollowingRatingEntry
from atv_player.ui.poster_grid_page import _FlowLayout
from atv_player.ui.theme import ThemeTokens, current_tokens

#: 来源 → 品牌色。烂番茄影评人/观众、Metacritic 影评人/用户各用同一种颜色,表示同一家。
_BRAND_COLORS = {
    "imdb": "#F5C518",
    "tomatoes": "#FA320A",
    "popcorn": "#FA320A",
    "metacritic": "#00B374",
    "metacriticuser": "#00B374",
    "letterboxd": "#00C030",
    "trakt": "#ED1C24",
    "tmdb": "#01D277",
    "douban": "#00B51D",
    "official_douban": "#00B51D",
    "local_douban": "#00B51D",
    "bangumi": "#4A90E2",
    "myanimelist": "#2E51A2",
    "rogerebert": "#D7263D",
    "mdblist": "#2F7CF6",
}

_RATING_SEPARATOR = "  ·  "


def rating_brand_color(provider: str, *, tokens: ThemeTokens | None = None) -> str:
    """来源的品牌色;没登记的来源用主题强调色。"""
    color = _BRAND_COLORS.get(str(provider or "").strip().lower())
    if color:
        return color
    return (tokens or current_tokens()).accent


def rating_badge_qss(tokens: ThemeTokens, brand_color: str) -> str:
    return f"""
    QFrame#ratingBadge {{
        background: {tokens.panel_alt_bg};
        border: 1px solid {tokens.border_subtle};
        border-radius: 9px;
    }}
    QLabel#ratingBadgeName {{
        color: {tokens.text_secondary};
        font-size: 10px;
        background: transparent;
        border: 0;
    }}
    QLabel#ratingBadgeValue {{
        color: {tokens.text_primary};
        font-size: 15px;
        font-weight: 700;
        background: transparent;
        border: 0;
    }}
    QLabel#ratingBadgeDot {{
        background: {brand_color};
        border: 0;
        border-radius: 3px;
    }}
    """


class RatingBadge(QFrame):
    """一枚评分徽章:圆点 + 来源名一行,分值一行。"""

    def __init__(self, entry: FollowingRatingEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entry = FollowingRatingEntry(
            provider=str(entry.provider or "").strip(),
            label=str(entry.label or "").strip(),
            value=str(entry.value or "").strip(),
        )
        self.setObjectName("ratingBadge")
        self.setToolTip(f"{self._entry.label} {self._entry.value}".strip())
        self.dot_label = QLabel(self)
        self.dot_label.setObjectName("ratingBadgeDot")
        self.dot_label.setFixedSize(6, 6)
        self.name_label = QLabel(self._entry.label, self)
        self.name_label.setObjectName("ratingBadgeName")
        self.value_label = QLabel(self._entry.value, self)
        self.value_label.setObjectName("ratingBadgeValue")
        for label in (self.name_label, self.value_label):
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(4)
        head.addWidget(self.dot_label)
        head.addWidget(self.name_label)
        head.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 6)
        layout.setSpacing(0)
        layout.addLayout(head)
        layout.addWidget(self.value_label)
        # 来源名短的(IMDb、MAL)也撑到这个宽度,一排徽章看起来齐整。尺寸取得紧凑:
        # 详情页的元数据面板在 1280 宽窗口里只有 450 多像素,这样十来个来源两行就放得下
        self.setMinimumWidth(76)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.retheme()

    @property
    def entry(self) -> FollowingRatingEntry:
        return self._entry

    def retheme(self) -> None:
        self.setStyleSheet(
            rating_badge_qss(current_tokens(), rating_brand_color(self._entry.provider))
        )


class RatingBadgeStrip(QWidget):
    """评分栏本体:横排徽章,放不下就换行;没有评分时整条隐藏,不占地方。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[FollowingRatingEntry] = []
        self.badges: list[RatingBadge] = []
        self._layout = _FlowLayout(self, spacing=8)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setVisible(False)

    def set_ratings(self, entries: list[FollowingRatingEntry]) -> None:
        normalized = [
            FollowingRatingEntry(
                provider=str(entry.provider or "").strip(),
                label=str(entry.label or "").strip(),
                value=str(entry.value or "").strip(),
            )
            for entry in entries or []
            if str(entry.value or "").strip()
        ]
        if normalized == self._entries:
            return  # 切元数据来源页签会重渲染,内容没变就不重建徽章
        self._entries = normalized
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.badges = [RatingBadge(entry, self) for entry in normalized]
        for badge in self.badges:
            self._layout.addWidget(badge)
        self.setVisible(bool(self.badges))
        self.updateGeometry()

    def ratings(self) -> list[FollowingRatingEntry]:
        return list(self._entries)

    def text(self) -> str:
        """评分栏的纯文本形态(「TMDB 8.7  ·  IMDb 9.3」),与旧版文本评分栏一致。"""
        return _RATING_SEPARATOR.join(
            f"{entry.label} {entry.value}" for entry in self._entries if entry.value
        )

    def retheme(self) -> None:
        for badge in self.badges:
            badge.retheme()
