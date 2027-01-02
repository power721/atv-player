"""「本地媒体」内置源页面:海报墙 / 目录浏览两视图,复用 Emby 的海报网格形态。

与其它 PosterGridPage 内置源的差异:
- 空态:没配置媒体目录时给一条引导提示(去高级设置添加目录,或直接拖文件进窗口)。
- 页面头部有视图切换:海报墙(一层目录/文件识别为作品,卡片用缓存刮削元数据)
  与目录浏览(文件夹/文件原样列出)。偏好跟配置走。
- 海报墙的后台刮削队列:列表线程只读缓存(绝不起网),把还光着的卡片排进
  后台队列逐个刮削,刮完一张刷新一张。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLabel, QPushButton, QWidget

from atv_player.local_media import LOCAL_LIBRARY_VIEW_BROWSE, LOCAL_LIBRARY_VIEW_POSTER
from atv_player.ui.icon_cache import load_tinted_icon
from atv_player.ui.poster_grid_page import PosterGridPage
from atv_player.ui.theme import current_tokens

logger = logging.getLogger(__name__)

_ICONS_DIR = Path(__file__).resolve().parent.parent / "icons"
#: 后台刮削两次之间的间隔:给网络留喘息,别一次把几十个请求砸向元数据站。
_SCRAPE_INTERVAL_MS = 400
#: 同一页最多排进队列的作品数(其余等下次刷新/翻页再排队)。
_SCRAPE_BATCH_LIMIT = 12


def _normalize_local_library_view(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if text in {LOCAL_LIBRARY_VIEW_POSTER, LOCAL_LIBRARY_VIEW_BROWSE} else LOCAL_LIBRARY_VIEW_POSTER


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


class _ScrapeSignals(QObject):
    one_done = Signal(str)  # vod_id:这个作品刮削完了(成功或失败都发),请用缓存刷新那张卡
    queue_drained = Signal()


class LocalLibraryPage(PosterGridPage):
    def __init__(self, controller=None, config=None, save_config=None, parent=None) -> None:
        super().__init__(
            controller or _EmptyLocalMediaController(),
            click_action="open",
            search_enabled=True,
            folder_navigation_enabled=True,
            parent=parent,
        )
        self._local_controller = controller
        self._config = config
        self._save_config = save_config or (lambda: None)
        self._scrape_signals = _ScrapeSignals(self)
        self._connect_async_signal(self._scrape_signals.one_done, self._handle_work_scraped)
        self._connect_async_signal(self._scrape_signals.queue_drained, self._handle_scrape_queue_drained)
        self._scrape_queue: list[str] = []
        self._scrape_in_flight = False
        self._scrape_batch_id = 0
        self._empty_hint_label = QLabel(
            "本地媒体库还没有目录。到「高级设置 → 本地媒体库」添加媒体目录,或把文件拖进窗口直接播放。",
            self,
        )
        self._empty_hint_label.setWordWrap(True)
        self._empty_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_hint_label.hide()
        self._build_view_toggle()

    # ── 视图切换 ─────────────────────────────────────────────────────────

    def _build_view_toggle(self) -> None:
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.poster_view_button = QPushButton()
        self.browse_view_button = QPushButton()
        self._view_buttons = (
            (self.poster_view_button, "grid.svg", LOCAL_LIBRARY_VIEW_POSTER, "海报墙"),
            (self.browse_view_button, "folder.svg", LOCAL_LIBRARY_VIEW_BROWSE, "目录浏览"),
        )
        self._view_button_group = QButtonGroup(self)
        self._view_button_group.setExclusive(True)
        for button, _icon_name, mode, tip in self._view_buttons:
            button.setCheckable(True)
            button.setIconSize(QSize(18, 18))
            button.setFixedSize(30, 30)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.clicked.connect(lambda _checked=False, target=mode: self.set_view_mode(target))
            button.toggled.connect(lambda _checked=False: self._refresh_view_toggle_icons())
            self._view_button_group.addButton(button)
            row.addWidget(button)
        self._sync_view_toggle_checked()
        # 搜索行最前面的常驻槽位(live 页的「电视直播」按钮同款位置)。
        self.set_leading_action(container)

    def view_mode(self) -> str:
        if self._config is not None:
            return _normalize_local_library_view(getattr(self._config, "local_library_view", ""))
        return LOCAL_LIBRARY_VIEW_POSTER

    def set_view_mode(self, mode: str) -> None:
        normalized = _normalize_local_library_view(mode)
        if normalized == self.view_mode():
            return
        if self._config is not None:
            self._config.local_library_view = normalized
        self._save_config()
        self._sync_view_toggle_checked()
        # 切视图要回到分类第一页重取:作品卡与目录条目不是同一批东西。
        if self._search_mode:
            self.clear_search()
            return
        self.reset_folder_breadcrumbs_to_root()
        self._refresh_current_view()

    def _sync_view_toggle_checked(self) -> None:
        mode = self.view_mode()
        for button, _icon_name, button_mode, _tip in self._view_buttons:
            button.setChecked(button_mode == mode)
        self._refresh_view_toggle_icons()

    def _refresh_view_toggle_icons(self) -> None:
        buttons = getattr(self, "_view_buttons", None)
        if not buttons:
            # 基类 __init__ 末尾就调 _apply_theme,那时切换按钮还没建。
            return
        tokens = current_tokens()
        for button, icon_name, _mode, _tip in buttons:
            color = tokens.accent if button.isChecked() else tokens.text_secondary
            button.setIcon(load_tinted_icon(_ICONS_DIR / icon_name, color, size=18))

    def _refresh_current_view(self) -> None:
        # 手动刷新:清掉"本轮已试过"记忆,让上次刮削失败的作品再试一次。
        reset = getattr(self._local_controller, "reset_scrape_memory", None)
        if callable(reset):
            reset()
        super()._refresh_current_view()

    def _apply_theme(self) -> None:
        super()._apply_theme()
        self._refresh_view_toggle_icons()

    # ── 海报墙后台刮削队列 ───────────────────────────────────────────────

    def _is_poster_wall(self) -> bool:
        # 只有海报墙的"作品"卡片参与刮削;目录浏览视图与下钻后的文件列表不排。
        return self.view_mode() == LOCAL_LIBRARY_VIEW_POSTER and not self._folder_view_active

    def _schedule_scrape_for_visible_items(self) -> None:
        """列表落定后排队:把还光着的作品卡交给后台队列,一次最多一批。"""
        controller = self._local_controller
        if controller is None or not self._is_poster_wall():
            return
        needs_scrape = getattr(controller, "work_needs_scrape", None)
        scrape = getattr(controller, "scrape_work", None)
        if not callable(needs_scrape) or not callable(scrape):
            return
        self._scrape_batch_id += 1
        batch_id = self._scrape_batch_id
        candidates = [
            item for item in self.items
            if getattr(item, "vod_tag", "") == "work" and needs_scrape(item)
        ]
        self._scrape_queue = [str(item.vod_id) for item in candidates[:_SCRAPE_BATCH_LIMIT]]
        if not self._scrape_queue:
            return
        self.status_label.setText(f"正在刮削海报 {len(self._scrape_queue)} 项...")
        self._pump_scrape_queue(batch_id)

    def _pump_scrape_queue(self, batch_id: int) -> None:
        if batch_id != self._scrape_batch_id or self._scrape_in_flight or not self._scrape_queue:
            return
        vod_id = self._scrape_queue.pop(0)
        item = next((entry for entry in self.items if str(entry.vod_id) == vod_id), None)
        if item is None:
            self._pump_scrape_queue(batch_id)
            return
        self._scrape_in_flight = True
        signals = self._scrape_signals

        def run() -> None:
            try:
                self._local_controller.scrape_work(item)
            except Exception:
                logger.debug("本地作品刮削失败 vod_id=%s", vod_id, exc_info=True)
            finally:
                if self._can_deliver_async_result():
                    signals.one_done.emit(vod_id)

        threading.Thread(target=run, daemon=True).start()

    def _handle_work_scraped(self, vod_id: str) -> None:
        self._scrape_in_flight = False
        # 用缓存重新 enrich 这一张(不直接用线程返回值,保证与播放会话同一份缓存)。
        item = next((entry for entry in self.items if str(entry.vod_id) == vod_id), None)
        enrich = getattr(self._local_controller, "enrich_work_cached", None)
        if item is not None and callable(enrich):
            enrich(item)
            self._refresh_card(item)
        if self._scrape_queue:
            QTimer.singleShot(_SCRAPE_INTERVAL_MS, lambda: self._pump_scrape_queue(self._scrape_batch_id))
        else:
            self._scrape_signals.queue_drained.emit()

    def _refresh_card(self, item) -> None:
        index = next((i for i, entry in enumerate(self.items) if entry is item), None)
        if index is None or index >= len(self.card_buttons):
            return
        old_button = self.card_buttons[index]
        new_button = self._build_card_button(item)
        self.cards_layout.replaceWidget(old_button, new_button)
        old_button.deleteLater()
        self.card_buttons[index] = new_button
        self._start_card_poster_load(new_button, item)

    def _handle_scrape_queue_drained(self) -> None:
        if self._scrape_queue or self._scrape_in_flight:
            return
        # 队列空了:状态栏还停在"正在刮削"的话清掉,别盖住"暂无内容"之类的真话。
        if self.status_label.text().startswith("正在刮削海报"):
            self.status_label.setText("" if self.items else self._current_empty_message)

    def invalidate_pending_item_requests(self) -> None:
        # 翻页/切分类:作废在途刮削的回调,让旧队列不再刷新新列表。
        self._scrape_batch_id += 1
        self._scrape_queue = []
        super().invalidate_pending_item_requests()

    def show_items(self, items, total, page=None, empty_message="当前分类暂无内容") -> None:
        super().show_items(items, total, page=page, empty_message=empty_message)
        QTimer.singleShot(0, self._schedule_scrape_for_visible_items)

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
