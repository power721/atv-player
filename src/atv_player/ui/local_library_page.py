"""「本地媒体」内置源页面:海报网格 + 目录下钻,复用 Emby 的浏览形态。

与其它 PosterGridPage 内置源的唯一差别是空态:没配置媒体目录时给一条
引导提示(去高级设置添加目录,或直接拖文件进窗口),而不是一张空页。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from atv_player.ui.poster_grid_page import PosterGridPage


class _EmptyLocalMediaController:
    def load_categories(self):
        return []

    def load_items(self, category_id: str, page: int):
        return [], 0

    def load_folder_items(self, folder_id: str, page: int = 1):
        return [], 0

    def search_items(self, keyword: str, page: int, category_id: str = ""):
        return [], 0

    def build_request(self, vod_id: str):
        raise ValueError(f"没有可播放的项目: {vod_id}")


class LocalLibraryPage(PosterGridPage):
    def __init__(self, controller=None, parent=None) -> None:
        super().__init__(
            controller or _EmptyLocalMediaController(),
            click_action="open",
            search_enabled=True,
            folder_navigation_enabled=True,
            parent=parent,
        )
        self._local_controller = controller
        self._empty_hint_label = QLabel(
            "本地媒体库还没有目录。到「高级设置 → 本地媒体库」添加媒体目录,或把文件拖进窗口直接播放。",
            self,
        )
        self._empty_hint_label.setWordWrap(True)
        self._empty_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_hint_label.hide()

    # ── 空态提示 ─────────────────────────────────────────────────────────

    def _library_roots(self) -> list[Path]:
        if self._local_controller is None or not hasattr(self._local_controller, "library_roots"):
            return []
        try:
            return list(self._local_controller.library_roots())
        except Exception:
            return []

    def _sync_empty_hint(self) -> None:
        self._empty_hint_label.setVisible(not self._library_roots())

    def refresh_library_state(self) -> None:
        """设置里开关/目录变化后由主窗口调用:更新空态,已加载过就就地重载分类。"""
        roots = self._library_roots()
        self._empty_hint_label.setVisible(not roots)
        if roots and self._initial_load_started:
            self.reload_categories()

    def ensure_loaded(self) -> None:
        self._sync_empty_hint()
        super().ensure_loaded()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._empty_hint_label.isVisible():
            self._empty_hint_label.setGeometry(self.rect().adjusted(24, 24, -24, -24))
