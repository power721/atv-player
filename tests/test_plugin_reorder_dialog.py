from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView

from atv_player.models import SpiderPluginConfig
from atv_player.ui.plugin_reorder_dialog import PluginReorderDialog


def _ordered_plugin_ids(dialog: PluginReorderDialog) -> list[int]:
    return [
        dialog.plugin_list.item(row).data(Qt.ItemDataRole.UserRole)
        for row in range(dialog.plugin_list.count())
    ]


def _selected_plugin_ids(dialog: PluginReorderDialog) -> list[int]:
    return dialog._selected_plugin_ids()


def _select_plugin_rows(dialog: PluginReorderDialog, *rows: int) -> None:
    dialog.plugin_list.clearSelection()
    for row in rows:
        dialog.plugin_list.item(row).setSelected(True)
    dialog._sync_action_state()


class FakePluginManager:
    def __init__(self) -> None:
        self.plugins = [
            SpiderPluginConfig(
                id=1,
                source_type="local",
                source_value="/plugins/1.py",
                display_name="插件1",
                enabled=True,
                sort_order=0,
            ),
            SpiderPluginConfig(
                id=2,
                source_type="local",
                source_value="/plugins/2.py",
                display_name="插件2",
                enabled=False,
                sort_order=1,
            ),
            SpiderPluginConfig(
                id=3,
                source_type="local",
                source_value="/plugins/3.py",
                display_name="插件3",
                enabled=True,
                sort_order=2,
            ),
        ]
        self.reorder_calls: list[list[int]] = []
        self.reorder_error: Exception | None = None

    def list_plugins(self):
        return list(self.plugins)

    def reorder_plugins(self, plugin_ids_in_order: list[int]) -> None:
        if self.reorder_error is not None:
            raise self.reorder_error
        self.reorder_calls.append(list(plugin_ids_in_order))
        by_id = {plugin.id: plugin for plugin in self.plugins}
        self.plugins = [by_id[plugin_id] for plugin_id in plugin_ids_in_order]
        for sort_order, plugin in enumerate(self.plugins):
            plugin.sort_order = sort_order


def test_plugin_reorder_dialog_uses_custom_title_bar(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)

    assert bool(dialog.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert dialog.title_bar().title_label.text() == "调整插件顺序"


def test_plugin_reorder_dialog_uses_current_plugin_order_as_initial_draft(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    assert [
        dialog.plugin_list.item(row).data(Qt.ItemDataRole.UserRole)
        for row in range(dialog.plugin_list.count())
    ] == [1, 2, 3]


def test_plugin_reorder_dialog_buttons_only_change_local_draft_until_save(qtbot) -> None:
    manager = FakePluginManager()
    dialog = PluginReorderDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.plugin_list.setCurrentRow(2)

    dialog._move_to_top()
    dialog._move_down()

    assert [
        dialog.plugin_list.item(row).data(Qt.ItemDataRole.UserRole)
        for row in range(dialog.plugin_list.count())
    ] == [1, 3, 2]
    assert manager.reorder_calls == []


def test_plugin_reorder_dialog_save_persists_current_list_order(qtbot) -> None:
    manager = FakePluginManager()
    dialog = PluginReorderDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    item = dialog.plugin_list.takeItem(2)
    dialog.plugin_list.insertItem(0, item)
    dialog.plugin_list.setCurrentRow(0)

    dialog._save()

    assert manager.reorder_calls == [[3, 1, 2]]
    assert dialog.result() == dialog.DialogCode.Accepted


def test_plugin_reorder_dialog_cancel_discards_changes(qtbot) -> None:
    manager = FakePluginManager()
    dialog = PluginReorderDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.plugin_list.setCurrentRow(1)
    dialog._move_to_bottom()

    dialog.reject()

    assert manager.reorder_calls == []


def test_plugin_reorder_dialog_save_failure_shows_warning_and_keeps_dialog_open(qtbot, monkeypatch) -> None:
    manager = FakePluginManager()
    manager.reorder_error = ValueError("插件列表已变化，请重新打开排序窗口")
    dialog = PluginReorderDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    warnings: list[str] = []

    monkeypatch.setattr(
        "atv_player.ui.plugin_reorder_dialog.QMessageBox.warning",
        lambda *args: warnings.append(args[2]),
    )

    dialog._save()

    assert warnings == ["插件列表已变化，请重新打开排序窗口"]
    assert dialog.isVisible() is True
    assert dialog.result() == 0


def test_plugin_reorder_dialog_allows_multi_selection(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)

    assert (
        dialog.plugin_list.selectionMode()
        == QAbstractItemView.SelectionMode.ExtendedSelection
    )


def test_plugin_reorder_dialog_moves_selected_rows_up_together(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 1, 2)
    dialog._move_up()

    assert _ordered_plugin_ids(dialog) == [2, 3, 1]
    assert _selected_plugin_ids(dialog) == [2, 3]


def test_plugin_reorder_dialog_moves_selected_rows_down_together(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 0, 1)
    dialog._move_down()

    assert _ordered_plugin_ids(dialog) == [3, 1, 2]
    assert _selected_plugin_ids(dialog) == [1, 2]


def test_plugin_reorder_dialog_moves_selected_rows_to_top_together(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 1, 2)
    dialog._move_to_top()

    assert _ordered_plugin_ids(dialog) == [2, 3, 1]
    assert _selected_plugin_ids(dialog) == [2, 3]


def test_plugin_reorder_dialog_moves_selected_rows_to_bottom_together(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 0, 1)
    dialog._move_to_bottom()

    assert _ordered_plugin_ids(dialog) == [3, 1, 2]
    assert _selected_plugin_ids(dialog) == [1, 2]


def test_plugin_reorder_dialog_step_move_skips_items_already_at_edge(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    # 散选:顶行已贴边不动,其余选中项逐项上移,组内相对顺序保持
    _select_plugin_rows(dialog, 0, 2)
    dialog._move_up()

    assert _ordered_plugin_ids(dialog) == [1, 3, 2]
    assert _selected_plugin_ids(dialog) == [1, 3]


def test_plugin_reorder_dialog_save_persists_multi_move(qtbot) -> None:
    manager = FakePluginManager()
    dialog = PluginReorderDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 1, 2)
    dialog._move_to_top()
    dialog._save()

    assert manager.reorder_calls == [[2, 3, 1]]
    assert dialog.result() == dialog.DialogCode.Accepted


def test_plugin_reorder_dialog_button_state_follows_selection_edges(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    _select_plugin_rows(dialog, 0, 1, 2)
    assert dialog.top_button.isEnabled() is False
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is False
    assert dialog.bottom_button.isEnabled() is False

    _select_plugin_rows(dialog, 1)
    assert dialog.top_button.isEnabled() is True
    assert dialog.up_button.isEnabled() is True
    assert dialog.down_button.isEnabled() is True
    assert dialog.bottom_button.isEnabled() is True


def test_plugin_reorder_dialog_search_hides_non_matching_items(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.search_input.setText("插件1")

    visible_rows = [
        row
        for row in range(dialog.plugin_list.count())
        if not dialog.plugin_list.item(row).isHidden()
    ]
    assert visible_rows == [0]


def test_plugin_reorder_dialog_enter_selects_visible_matches(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.search_input.setText("插件1")
    dialog._select_visible_matches()
    assert _selected_plugin_ids(dialog) == [1]

    dialog.search_input.setText("插件")
    dialog._select_visible_matches()
    assert _selected_plugin_ids(dialog) == [1, 2, 3]


def test_plugin_reorder_dialog_disables_move_buttons_while_searching(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.plugin_list.setCurrentRow(2)
    dialog.search_input.setText("插件3")
    assert dialog.top_button.isEnabled() is False
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is False
    assert dialog.bottom_button.isEnabled() is False

    dialog.search_input.setText("")
    assert dialog.top_button.isEnabled() is True
    assert dialog.up_button.isEnabled() is True
    assert dialog.down_button.isEnabled() is False
    assert dialog.bottom_button.isEnabled() is False


def test_plugin_reorder_dialog_clearing_search_keeps_selection(qtbot) -> None:
    dialog = PluginReorderDialog(FakePluginManager())
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.search_input.setText("插件1")
    dialog._select_visible_matches()
    dialog.search_input.setText("")

    assert _selected_plugin_ids(dialog) == [1]
    assert not dialog.plugin_list.item(1).isHidden()
    assert not dialog.plugin_list.item(2).isHidden()
