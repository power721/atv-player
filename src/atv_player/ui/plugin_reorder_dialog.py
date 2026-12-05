from __future__ import annotations

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)
from atv_player.plugins.ordering import order_after_edge_move, order_after_step_move
from atv_player.ui.theme import build_search_line_edit_qss, current_tokens
from atv_player.ui.window_chrome import ThemedDialogBase


class PluginReorderDialog(ThemedDialogBase):
    def __init__(self, plugin_manager, parent=None) -> None:
        super().__init__(title="调整插件顺序", parent=parent)
        self.plugin_manager = plugin_manager
        self.resize(520, 460)

        self.plugin_list = QListWidget(self)
        self.plugin_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.plugin_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        # 多选整体移动:拖拽仍是单项,成批挪位靠下方按钮。
        self.plugin_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("搜索插件，回车选中匹配项")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setStyleSheet(build_search_line_edit_qss(current_tokens()))

        self.top_button = QPushButton("置顶", self)
        self.up_button = QPushButton("上移", self)
        self.down_button = QPushButton("下移", self)
        self.bottom_button = QPushButton("置底", self)
        self.save_button = QPushButton("保存", self)
        self.cancel_button = QPushButton("取消", self)

        controls = QHBoxLayout()
        for button in (self.top_button, self.up_button, self.down_button, self.bottom_button):
            controls.addWidget(button)

        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(self.save_button)
        footer.addWidget(self.cancel_button)

        layout = self.content_layout()
        layout.addWidget(self.search_input)
        layout.addWidget(self.plugin_list)
        layout.addLayout(controls)
        layout.addLayout(footer)

        self.top_button.clicked.connect(self._move_to_top)
        self.up_button.clicked.connect(self._move_up)
        self.down_button.clicked.connect(self._move_down)
        self.bottom_button.clicked.connect(self._move_to_bottom)
        self.save_button.clicked.connect(self._save)
        self.cancel_button.clicked.connect(self.reject)
        self.search_input.textChanged.connect(self._apply_search_filter)
        self.search_input.returnPressed.connect(self._select_visible_matches)
        self.plugin_list.itemSelectionChanged.connect(self._sync_action_state)

        self._load_plugins()

    def _load_plugins(self) -> None:
        self.plugin_list.clear()
        for plugin in self.plugin_manager.list_plugins():
            label = f"{plugin.display_name}（{'启用' if plugin.enabled else '禁用'}）"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, plugin.id)
            self.plugin_list.addItem(item)
        if self.plugin_list.count():
            self.plugin_list.setCurrentRow(0)
        self._sync_action_state()

    def _apply_search_filter(self, text: str) -> None:
        # 只隐藏不重排:列表始终是完整草稿序;回车把匹配项收进多选,清空后整批挪位。
        term = text.strip().casefold()
        first_visible_row = -1
        first_selected_row = -1
        for row in range(self.plugin_list.count()):
            item = self.plugin_list.item(row)
            item.setHidden(bool(term) and term not in item.text().casefold())
            if first_visible_row < 0 and not item.isHidden():
                first_visible_row = row
            if first_selected_row < 0 and not item.isHidden() and item.isSelected():
                first_selected_row = row
        # 清空过滤后视口回选中锚点,而不是拉回列表顶部。
        if first_selected_row >= 0:
            anchor_row = first_selected_row
        else:
            anchor_row = first_visible_row
        if anchor_row >= 0:
            self.plugin_list.scrollToItem(
                self.plugin_list.item(anchor_row),
                QAbstractItemView.ScrollHint.EnsureVisible,
            )
        self._sync_action_state()

    def _select_visible_matches(self) -> None:
        visible_rows = [
            row
            for row in range(self.plugin_list.count())
            if not self.plugin_list.item(row).isHidden()
        ]
        self.plugin_list.clearSelection()
        for row in visible_rows:
            self.plugin_list.item(row).setSelected(True)
        if visible_rows:
            self.plugin_list.setCurrentRow(
                visible_rows[0],
                QItemSelectionModel.SelectionFlag.NoUpdate,
            )
            self.plugin_list.scrollToItem(
                self.plugin_list.item(visible_rows[0]),
                QAbstractItemView.ScrollHint.EnsureVisible,
            )
        self._sync_action_state()

    def _selected_plugin_ids(self) -> list[int]:
        plugin_ids: list[int] = []
        for row in range(self.plugin_list.count()):
            item = self.plugin_list.item(row)
            if item is not None and item.isSelected():
                plugin_ids.append(int(item.data(Qt.ItemDataRole.UserRole)))
        return plugin_ids

    def _move_to_top(self) -> None:
        self._move_selection_to_edge(top=True)

    def _move_up(self) -> None:
        self._move_selection(-1)

    def _move_down(self) -> None:
        self._move_selection(1)

    def _move_to_bottom(self) -> None:
        self._move_selection_to_edge(top=False)

    def _move_selection(self, direction: int) -> None:
        selected_plugin_ids = self._selected_plugin_ids()
        if not selected_plugin_ids:
            return
        new_order = order_after_step_move(
            self._ordered_plugin_ids(), selected_plugin_ids, direction
        )
        self._apply_plugin_order(new_order, selected_plugin_ids)

    def _move_selection_to_edge(self, *, top: bool) -> None:
        selected_plugin_ids = self._selected_plugin_ids()
        if not selected_plugin_ids:
            return
        new_order = order_after_edge_move(
            self._ordered_plugin_ids(), selected_plugin_ids, top
        )
        self._apply_plugin_order(new_order, selected_plugin_ids)

    def _apply_plugin_order(
        self,
        plugin_ids: list[int],
        selected_plugin_ids: list[int],
    ) -> None:
        # 重排现有条目而非重建,保留草稿项数据;期间屏蔽信号,结束后一次恢复选中。
        items: dict[int, QListWidgetItem] = {}
        while self.plugin_list.count():
            item = self.plugin_list.takeItem(0)
            items[int(item.data(Qt.ItemDataRole.UserRole))] = item
        selected = set(selected_plugin_ids)
        first_selected_row = -1
        self.plugin_list.blockSignals(True)
        try:
            for plugin_id in plugin_ids:
                self.plugin_list.addItem(items[plugin_id])
            for row in range(self.plugin_list.count()):
                item = self.plugin_list.item(row)
                is_selected = int(item.data(Qt.ItemDataRole.UserRole)) in selected
                item.setSelected(is_selected)
                if is_selected and first_selected_row < 0:
                    first_selected_row = row
            if first_selected_row >= 0:
                # NoUpdate:默认的 ClearAndSelect 会把多选清成单选
                self.plugin_list.setCurrentRow(
                    first_selected_row,
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )
        finally:
            self.plugin_list.blockSignals(False)
        if first_selected_row >= 0:
            # 长列表挪动后视口跟回选中区,避免“挪完找不到刚才动过的项”。
            self.plugin_list.scrollToItem(
                self.plugin_list.item(first_selected_row),
                QAbstractItemView.ScrollHint.EnsureVisible,
            )
        self._sync_action_state()

    def _ordered_plugin_ids(self) -> list[int]:
        return [
            int(self.plugin_list.item(row).data(Qt.ItemDataRole.UserRole))
            for row in range(self.plugin_list.count())
        ]

    def _save(self) -> None:
        try:
            self.plugin_manager.reorder_plugins(self._ordered_plugin_ids())
        except Exception as exc:
            QMessageBox.warning(self, "排序保存失败", str(exc))
            return
        self.accept()

    def _sync_action_state(self, *_args) -> None:
        # 过滤中禁用挪位:隐藏邻居让"上移一格"看不见效果,清空搜索再整批移动。
        if self.search_input.text().strip():
            for button in (
                self.top_button,
                self.up_button,
                self.down_button,
                self.bottom_button,
            ):
                button.setEnabled(False)
            return
        selected_rows = [
            row
            for row in range(self.plugin_list.count())
            if self.plugin_list.item(row) is not None
            and self.plugin_list.item(row).isSelected()
        ]
        can_move_up = bool(selected_rows) and min(selected_rows) > 0
        can_move_down = (
            bool(selected_rows) and max(selected_rows) < self.plugin_list.count() - 1
        )
        self.top_button.setEnabled(can_move_up)
        self.up_button.setEnabled(can_move_up)
        self.down_button.setEnabled(can_move_down)
        self.bottom_button.setEnabled(can_move_down)
