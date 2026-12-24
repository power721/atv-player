import threading
from datetime import datetime

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QMenu, QTableWidget

from atv_player.models import LiveSourceConfig, LiveSourceEntry
from atv_player.ui import live_source_manager_dialog
from atv_player.ui.live_source_manager_dialog import LiveSourceManagerDialog
from atv_player.ui.manual_live_source_dialog import ManualLiveSourceDialog, _ManualEntryFormDialog


class FakeLiveSourceManager:
    def __init__(self) -> None:
        self.epg_config = type(
            "Config",
            (),
            {
                "epg_url": "https://example.com/epg-1.xml\nhttps://example.com/epg-2.xml",
                "last_error": "",
                "last_refreshed_at": 12,
            },
        )()
        self.sources = [
            LiveSourceConfig(
                id=1,
                source_type="remote",
                source_value="https://example.com/live.m3u",
                display_name="远程源",
                enabled=True,
                sort_order=0,
            ),
            LiveSourceConfig(
                id=2,
                source_type="manual",
                source_value="",
                display_name="手动源",
                enabled=True,
                sort_order=1,
            ),
        ]
        self.entries = {
            2: [
                LiveSourceEntry(
                    id=10,
                    source_id=2,
                    group_name="央视",
                    channel_name="CCTV-1",
                    stream_url="https://live.example/cctv1.m3u8",
                    logo_url="https://img.example/cctv1.png",
                    sort_order=0,
                )
            ]
        }
        self.add_remote_calls = []
        self.add_local_calls = []
        self.add_manual_calls = []
        self.rename_calls = []
        self.delete_calls = []
        self.toggle_calls = []
        self.refresh_calls = []
        self.save_epg_url_calls = []
        self.refresh_epg_calls = []
        self.add_entry_calls = []
        self.update_entry_calls = []
        self.delete_entry_calls = []
        self.move_entry_calls = []
        self.move_source_calls = []

    def load_epg_config(self):
        return self.epg_config

    def save_epg_url(self, url: str):
        self.save_epg_url_calls.append(url)
        self.epg_config.epg_url = url

    def refresh_epg(self):
        self.refresh_epg_calls.append(None)

    def list_sources(self):
        return list(self.sources)

    def add_remote_source(self, url: str, display_name: str):
        self.add_remote_calls.append((url, display_name))

    def add_local_source(self, path: str, display_name: str):
        self.add_local_calls.append((path, display_name))

    def add_manual_source(self, display_name: str):
        self.add_manual_calls.append(display_name)

    def rename_source(self, source_id: int, display_name: str):
        self.rename_calls.append((source_id, display_name))

    def delete_source(self, source_id: int):
        self.delete_calls.append(source_id)

    def refresh_source(self, source_id: int):
        self.refresh_calls.append(source_id)

    def set_source_enabled(self, source_id: int, enabled: bool):
        self.toggle_calls.append((source_id, enabled))

    def list_manual_entries(self, source_id: int):
        return list(self.entries.get(source_id, []))

    def add_manual_entry(self, source_id: int, *, group_name: str, channel_name: str, stream_url: str, logo_url: str):
        self.add_entry_calls.append((source_id, group_name, channel_name, stream_url, logo_url))

    def update_manual_entry(
        self,
        entry_id: int,
        *,
        group_name: str,
        channel_name: str,
        stream_url: str,
        logo_url: str,
    ):
        self.update_entry_calls.append((entry_id, group_name, channel_name, stream_url, logo_url))

    def delete_manual_entry(self, entry_id: int):
        self.delete_entry_calls.append(entry_id)

    def move_manual_entry(self, entry_id: int, direction: int):
        self.move_entry_calls.append((entry_id, direction))

    def move_source(self, source_id: int, direction: int):
        self.move_source_calls.append((source_id, direction))


def test_live_source_manager_dialog_uses_custom_title_bar(qtbot) -> None:
    dialog = LiveSourceManagerDialog(FakeLiveSourceManager())
    qtbot.addWidget(dialog)

    assert dialog.title_bar().title_label.text() == "直播源管理"


def test_live_source_manager_dialog_hides_maximize_button(qtbot) -> None:
    dialog = LiveSourceManagerDialog(FakeLiveSourceManager())
    qtbot.addWidget(dialog)

    assert dialog.title_bar().maximize_button.isHidden() is True


def test_manual_live_source_dialog_uses_custom_title_bar(qtbot) -> None:
    dialog = ManualLiveSourceDialog(FakeLiveSourceManager(), source_id=2)
    qtbot.addWidget(dialog)

    assert dialog.title_bar().title_label.text() == "管理频道"


def test_manual_live_source_dialog_hides_maximize_button(qtbot) -> None:
    dialog = ManualLiveSourceDialog(FakeLiveSourceManager(), source_id=2)
    qtbot.addWidget(dialog)

    assert dialog.title_bar().maximize_button.isHidden() is True


def test_manual_entry_form_dialog_uses_custom_title_bar(qtbot) -> None:
    dialog = _ManualEntryFormDialog()
    qtbot.addWidget(dialog)

    assert dialog.title_bar().title_label.text() == "频道信息"


def test_live_source_manager_dialog_renders_rows_and_actions(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)
    monkeypatch.setattr(dialog, "_prompt_remote_source", lambda: "https://example.com/iptv.m3u")

    dialog._add_remote_source()
    dialog._refresh_selected()

    assert dialog.source_table.rowCount() == 2
    assert dialog.source_table.item(0, 0).text() == "远程源"
    assert dialog.source_table.item(0, 1).text() == "远程"
    assert dialog.source_table.item(1, 1).text() == "手动"
    assert manager.add_remote_calls == [("https://example.com/iptv.m3u", "iptv")]
    assert manager.refresh_calls == [1]


def test_live_source_manager_dialog_renders_multiline_epg_editor(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)

    assert dialog.epg_url_edit.toPlainText() == (
        "https://example.com/epg-1.xml\nhttps://example.com/epg-2.xml"
    )
    assert dialog.save_epg_button.text() == "保存"
    assert dialog.refresh_epg_button.text() == "立即更新"


def test_live_source_manager_dialog_formats_source_refresh_time(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.sources[0].last_refreshed_at = 1_713_168_000
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)

    expected = datetime.fromtimestamp(1_713_168_000).strftime("%Y-%m-%d %H:%M:%S")
    assert dialog.source_table.item(0, 5).text() == expected


def test_live_source_manager_dialog_formats_epg_refresh_time_when_no_error(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.epg_config.last_refreshed_at = 1_713_168_000
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)

    expected = datetime.fromtimestamp(1_713_168_000).strftime("%Y-%m-%d %H:%M:%S")
    assert dialog.epg_status_label.text() == expected


def test_live_source_manager_dialog_hides_legacy_refresh_counters(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)

    assert dialog.source_table.item(0, 5).text() == ""
    assert dialog.epg_status_label.text() == ""


def test_live_source_manager_dialog_saves_normalized_multiline_epg_urls(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.epg_url_edit.setPlainText(
        "  https://live.example/epg-1.xml  \n\n https://live.example/epg-2.xml.gz \n"
    )

    dialog._save_epg_url()

    assert manager.save_epg_url_calls == [
        "https://live.example/epg-1.xml\nhttps://live.example/epg-2.xml.gz"
    ]


def test_live_source_manager_dialog_refreshes_epg_in_background(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    refreshed = threading.Event()

    def fake_refresh() -> None:
        manager.refresh_epg_calls.append(None)
        refreshed.set()

    monkeypatch.setattr(manager, "refresh_epg", fake_refresh)

    dialog._refresh_epg()

    qtbot.waitUntil(refreshed.is_set, timeout=1000)


def test_live_source_manager_dialog_adds_remote_source_with_name_from_url_filename_ignoring_query(
    qtbot,
    monkeypatch,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    monkeypatch.setattr(dialog, "_prompt_remote_source", lambda: "https://example.com/live/itv.m3u8?token=1")

    dialog._add_remote_source()

    assert manager.add_remote_calls == [("https://example.com/live/itv.m3u8?token=1", "itv")]


def test_live_source_manager_dialog_adds_remote_source_with_fallback_name_when_url_has_no_filename(
    qtbot,
    monkeypatch,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    monkeypatch.setattr(dialog, "_prompt_remote_source", lambda: "https://example.com/live/")

    dialog._add_remote_source()

    assert manager.add_remote_calls == [("https://example.com/live/", "直播源")]


def test_live_source_manager_dialog_adds_local_source_with_name_from_path_stem(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    monkeypatch.setattr(dialog, "_pick_local_source", lambda: "/tmp/my.live.m3u8")

    dialog._add_local_source()

    assert manager.add_local_calls == [("/tmp/my.live.m3u8", "my.live")]


def test_live_source_manager_dialog_prompts_for_generic_live_source_url(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    asked = {}

    def fake_get_text(parent, title, label, **kwargs):
        del parent, kwargs
        asked["title"] = title
        asked["label"] = label
        return "https://example.com/live.txt", True

    monkeypatch.setattr("atv_player.ui.live_source_manager_dialog.QInputDialog.getText", fake_get_text)

    assert dialog._prompt_remote_source() == "https://example.com/live.txt"
    assert asked == {"title": "添加远程源", "label": "直播源 URL"}


def test_live_source_manager_dialog_local_picker_accepts_txt_files(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    asked = {}

    def fake_pick(parent, title, directory, file_filter):
        del parent, directory
        asked["title"] = title
        asked["filter"] = file_filter
        return "/tmp/iptv.txt", "TXT Files (*.txt)"

    monkeypatch.setattr("atv_player.ui.live_source_manager_dialog.QFileDialog.getOpenFileName", fake_pick)

    assert dialog._pick_local_source() == "/tmp/iptv.txt"
    assert asked == {
        "title": "选择直播源文件",
        "filter": "Live Source Files (*.m3u *.m3u8 *.txt)",
    }


def test_live_source_manager_dialog_shows_manual_editor_button_for_manual_source(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(1)

    dialog._sync_action_state()

    assert dialog.manage_channels_button.isEnabled() is True


def test_live_source_manager_dialog_opens_manual_editor_for_selected_source(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(1)
    opened = {}

    def fake_exec(self) -> int:
        opened["source_id"] = self.source_id
        opened["rows"] = self.entry_table.rowCount()
        return 0

    monkeypatch.setattr(ManualLiveSourceDialog, "exec", fake_exec)

    dialog._manage_selected_channels()

    assert opened == {"source_id": 2, "rows": 1}


def test_live_source_manager_dialog_toggle_disables_enabled_source(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)

    dialog._toggle_selected_enabled()

    assert manager.toggle_calls == [(1, False)]


def test_live_source_manager_dialog_toggle_enables_disabled_source(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.sources[0].enabled = False
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)

    dialog._toggle_selected_enabled()

    assert manager.toggle_calls == [(1, True)]


def test_live_source_manager_dialog_disables_rename_and_delete_without_selection(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.source_table.clearSelection()
    dialog._sync_action_state()

    assert dialog.rename_button.isEnabled() is False
    assert dialog.delete_button.isEnabled() is False


def test_live_source_manager_dialog_disables_toggle_and_refresh_without_selection(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.source_table.clearSelection()
    dialog._sync_action_state()

    assert dialog.toggle_button.isEnabled() is False
    assert dialog.refresh_button.isEnabled() is False


def test_live_source_manager_dialog_renames_selected_source(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)
    monkeypatch.setattr(dialog, "_prompt_rename_source", lambda current: "新的名称")

    dialog._rename_selected()

    assert manager.rename_calls == [(1, "新的名称")]


def test_live_source_manager_dialog_deletes_selected_source_after_confirmation(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)
    monkeypatch.setattr(dialog, "_confirm_delete_source", lambda name: True)

    dialog._delete_selected()

    assert manager.delete_calls == [1]


def _cell_center(table: QTableWidget, row: int, column: int) -> QPoint:
    return table.visualItemRect(table.item(row, column)).center()


def _right_click_cell(table: QTableWidget, pos: QPoint) -> None:
    """把右键菜单事件直接投给表格视口(pos 相对视口)。"""
    viewport = table.viewport()
    QApplication.sendEvent(
        viewport,
        QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, pos, viewport.mapToGlobal(pos)
        ),
    )


def _right_click_in_window(widget, pos: QPoint) -> None:
    """走真实路径: 右键按下/抬起投到窗口句柄, 由 Qt 自己分派并生成右键菜单事件。"""
    window = widget.window()
    window_pos = widget.mapTo(window, pos)
    global_pos = QPointF(window.mapToGlobal(window_pos))
    for event_type, buttons in (
        (QEvent.Type.MouseButtonPress, Qt.MouseButton.RightButton),
        (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
    ):
        QApplication.sendEvent(
            window.windowHandle(),
            QMouseEvent(
                event_type,
                QPointF(window_pos),
                global_pos,
                Qt.MouseButton.RightButton,
                buttons,
                Qt.KeyboardModifier.NoModifier,
            ),
        )


def _press_ctrl_c(window) -> None:
    # 按键事件投到窗口句柄上, 和真实输入走同一条路(先到窗口, 再转给焦点控件)
    for event_type in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(
            window.windowHandle(),
            QKeyEvent(event_type, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier),
        )


def _stub_source_menu(monkeypatch, popups: list) -> None:
    """菜单的 exec 会阻塞: 换成只记录弹出位置和菜单项, 并照用户选中那样触发可用项。"""

    class StubMenu(QMenu):
        def exec(self, pos=None):
            items = [(action.text(), action.isEnabled()) for action in self.actions()]
            popups.append(((pos.x(), pos.y()), items))
            for action in self.actions():
                action.trigger()
            return None

    monkeypatch.setattr(live_source_manager_dialog, "QMenu", StubMenu)


def test_live_source_manager_dialog_copy_button_tracks_selection_and_address(
    qtbot,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog.copy_address_button.isEnabled() is False
    dialog.source_table.selectRow(0)
    assert dialog.copy_address_button.isEnabled() is True
    # 手动源没有地址
    dialog.source_table.selectRow(1)
    assert dialog.copy_address_button.isEnabled() is False


def test_live_source_manager_dialog_copy_button_copies_selected_source_address(
    qtbot,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(0)

    dialog.copy_address_button.click()

    assert QApplication.clipboard().text() == "https://example.com/live.m3u"
    assert dialog.copy_address_button.text() == "已复制"
    qtbot.waitUntil(
        lambda: dialog.copy_address_button.text() == "复制地址", timeout=3000
    )


def test_live_source_manager_dialog_copy_button_copies_local_source_path(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.sources.append(
        LiveSourceConfig(
            id=3,
            source_type="local",
            source_value="/home/user/直播/iptv.m3u",
            display_name="本地源",
            enabled=True,
            sort_order=2,
        )
    )
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(2)

    dialog.copy_address_button.click()

    assert QApplication.clipboard().text() == "/home/user/直播/iptv.m3u"


def test_live_source_manager_dialog_copy_does_nothing_for_manual_source_without_address(
    qtbot,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.activateWindow()
    dialog.source_table.selectRow(1)
    dialog.source_table.setFocus()
    qtbot.waitUntil(dialog.source_table.hasFocus)
    QApplication.clipboard().setText("剪贴板原有内容")

    dialog._copy_selected_address()
    _press_ctrl_c(dialog)

    assert QApplication.clipboard().text() == "剪贴板原有内容"
    assert dialog.copy_address_button.text() == "复制地址"


def test_live_source_manager_dialog_ctrl_c_in_table_copies_selected_source_address(
    qtbot,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.activateWindow()
    dialog.source_table.selectRow(0)
    dialog.source_table.setFocus()
    qtbot.waitUntil(dialog.source_table.hasFocus)

    _press_ctrl_c(dialog)

    assert QApplication.clipboard().text() == "https://example.com/live.m3u"
    assert dialog.copy_address_button.text() == "已复制"


def test_live_source_manager_dialog_ctrl_c_in_epg_editor_copies_selected_text(
    qtbot,
) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.activateWindow()
    dialog.source_table.selectRow(0)
    dialog.epg_url_edit.selectAll()
    dialog.epg_url_edit.setFocus()
    qtbot.waitUntil(dialog.epg_url_edit.hasFocus)

    _press_ctrl_c(dialog)

    expected = "https://example.com/epg-1.xml\nhttps://example.com/epg-2.xml"
    assert QApplication.clipboard().text() == expected
    assert dialog.copy_address_button.text() == "复制地址"


def test_live_source_manager_dialog_ctrl_c_copies_selected_source_with_button_focus(
    qtbot,
) -> None:
    # 快捷键挂在对话框上: 点过别的按钮、焦点不在表格里也照样能复制
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.activateWindow()
    dialog.source_table.selectRow(0)
    dialog.refresh_button.setFocus()
    qtbot.waitUntil(dialog.refresh_button.hasFocus)

    _press_ctrl_c(dialog)

    assert QApplication.clipboard().text() == "https://example.com/live.m3u"
    assert manager.refresh_calls == []


def _global_xy(widget, pos: QPoint) -> tuple[int, int]:
    global_pos = widget.mapToGlobal(pos)
    return global_pos.x(), global_pos.y()


def _dialog_with_stubbed_menu(qtbot, monkeypatch, popups: list):
    _stub_source_menu(monkeypatch, popups)
    dialog = LiveSourceManagerDialog(FakeLiveSourceManager())
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def test_live_source_manager_dialog_right_click_copies_address_of_clicked_row(
    qtbot,
    monkeypatch,
) -> None:
    popups: list = []
    dialog = _dialog_with_stubbed_menu(qtbot, monkeypatch, popups)
    # 选区原本在手动源上: 右键哪一行就该作用在哪一行
    dialog.source_table.selectRow(1)
    pos = _cell_center(dialog.source_table, 0, 2)

    _right_click_cell(dialog.source_table, pos)

    expected = _global_xy(dialog.source_table.viewport(), pos)
    assert popups == [(expected, [("复制地址", True)])]
    assert dialog.source_table.currentRow() == 0
    assert QApplication.clipboard().text() == "https://example.com/live.m3u"


def test_live_source_manager_dialog_right_click_on_manual_source_offers_disabled_copy(
    qtbot,
    monkeypatch,
) -> None:
    popups: list = []
    dialog = _dialog_with_stubbed_menu(qtbot, monkeypatch, popups)
    QApplication.clipboard().setText("剪贴板原有内容")
    pos = _cell_center(dialog.source_table, 1, 2)

    _right_click_cell(dialog.source_table, pos)

    expected = _global_xy(dialog.source_table.viewport(), pos)
    assert popups == [(expected, [("复制地址", False)])]
    assert QApplication.clipboard().text() == "剪贴板原有内容"
    assert dialog.copy_address_button.text() == "复制地址"


def test_live_source_manager_dialog_right_click_below_rows_shows_no_menu(
    qtbot,
    monkeypatch,
) -> None:
    popups: list = []
    dialog = _dialog_with_stubbed_menu(qtbot, monkeypatch, popups)
    dialog.source_table.selectRow(0)
    viewport = dialog.source_table.viewport()

    _right_click_cell(dialog.source_table, QPoint(5, viewport.height() - 2))

    assert popups == []
    assert dialog.source_table.currentRow() == 0


def test_live_source_manager_dialog_real_right_click_targets_row_under_cursor_only(
    qtbot,
    monkeypatch,
) -> None:
    popups: list = []
    dialog = _dialog_with_stubbed_menu(qtbot, monkeypatch, popups)
    dialog.activateWindow()
    table = dialog.source_table
    # 刚显示的窗口里第一次点击不产生右键菜单事件(纯 Qt 离屏下亦然),
    # 先在表格下方的空白处点一下; 顺带确认空白处右键不弹菜单
    _right_click_in_window(table.viewport(), QPoint(5, table.viewport().height() - 2))
    assert popups == []

    table.selectRow(1)
    pos = _cell_center(table, 0, 2)
    _right_click_in_window(table.viewport(), pos)

    expected = _global_xy(table.viewport(), pos)
    assert popups == [(expected, [("复制地址", True)])]
    assert table.currentRow() == 0
    assert QApplication.clipboard().text() == "https://example.com/live.m3u"

    # 表头上右键: 不弹菜单, 选区不动
    _right_click_in_window(table.horizontalHeader(), QPoint(40, 8))

    assert len(popups) == 1
    assert table.currentRow() == 0


def test_manual_live_source_dialog_renders_existing_channels(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.reload_entries()

    assert dialog.entry_table.rowCount() == 1
    assert dialog.entry_table.item(0, 0).text() == "央视"
    assert dialog.entry_table.item(0, 1).text() == "CCTV-1"
    assert dialog.entry_table.item(0, 3).text() == "https://img.example/cctv1.png"


def test_manual_live_source_dialog_adds_entry(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    monkeypatch.setattr(
        dialog,
        "_prompt_entry",
        lambda **kwargs: ("卫视", "湖南卫视", "https://live.example/hunan.m3u8", "https://img.example/hunan.png"),
    )

    dialog._add_entry()

    assert manager.add_entry_calls == [
        (2, "卫视", "湖南卫视", "https://live.example/hunan.m3u8", "https://img.example/hunan.png")
    ]


def test_manual_live_source_dialog_edits_selected_entry(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reload_entries()
    dialog.entry_table.selectRow(0)
    monkeypatch.setattr(
        dialog,
        "_prompt_entry",
        lambda **kwargs: ("央视", "CCTV-1综合", "https://live.example/cctv1hd.m3u8", "https://img.example/cctv1hd.png"),
    )

    dialog._edit_selected_entry()

    assert manager.update_entry_calls == [
        (10, "央视", "CCTV-1综合", "https://live.example/cctv1hd.m3u8", "https://img.example/cctv1hd.png")
    ]


def test_manual_live_source_dialog_deletes_selected_entry(qtbot, monkeypatch) -> None:
    manager = FakeLiveSourceManager()
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reload_entries()
    dialog.entry_table.selectRow(0)
    monkeypatch.setattr(dialog, "_confirm_delete_entry", lambda channel_name: True)

    dialog._delete_selected_entry()

    assert manager.delete_entry_calls == [10]


def test_manual_live_source_dialog_moves_selected_entry(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.entries[2].append(
        LiveSourceEntry(
            id=11,
            source_id=2,
            group_name="央视",
            channel_name="CCTV-2",
            stream_url="https://live.example/cctv2.m3u8",
            logo_url="",
            sort_order=1,
        )
    )
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reload_entries()
    dialog.entry_table.selectRow(1)

    dialog._move_selected_entry(-1)

    assert manager.move_entry_calls == [(11, -1)]


def test_manual_live_source_dialog_disables_move_buttons_at_list_edges(qtbot) -> None:
    manager = FakeLiveSourceManager()
    manager.entries[2].append(
        LiveSourceEntry(
            id=11,
            source_id=2,
            group_name="央视",
            channel_name="CCTV-2",
            stream_url="https://live.example/cctv2.m3u8",
            logo_url="",
            sort_order=1,
        )
    )
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reload_entries()

    dialog.entry_table.selectRow(0)
    dialog._sync_action_state()
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is True

    dialog.entry_table.selectRow(1)
    dialog._sync_action_state()
    assert dialog.up_button.isEnabled() is True
    assert dialog.down_button.isEnabled() is False


def test_manual_live_source_dialog_keeps_selection_on_moved_entry(qtbot) -> None:
    class ReorderingLiveSourceManager(FakeLiveSourceManager):
        def move_manual_entry(self, entry_id: int, direction: int):
            super().move_manual_entry(entry_id, direction)
            entries = self.entries[2]
            index = next(i for i, entry in enumerate(entries) if entry.id == entry_id)
            target = index + direction
            if not (0 <= target < len(entries)):
                return
            entries[index], entries[target] = entries[target], entries[index]

    manager = ReorderingLiveSourceManager()
    manager.entries[2].append(
        LiveSourceEntry(
            id=11,
            source_id=2,
            group_name="央视",
            channel_name="CCTV-2",
            stream_url="https://live.example/cctv2.m3u8",
            logo_url="",
            sort_order=1,
        )
    )
    dialog = ManualLiveSourceDialog(manager, source_id=2)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.reload_entries()
    dialog.entry_table.selectRow(0)

    dialog._move_selected_entry(1)

    assert dialog.entry_table.currentRow() == 1
    assert dialog._selected_entry_id() == 10


def test_live_source_manager_dialog_enables_move_buttons_by_row(qtbot) -> None:
    manager = FakeLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()

    # 没选中时不能挪
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is False

    dialog.source_table.selectRow(0)
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is True

    dialog.source_table.selectRow(1)
    assert dialog.up_button.isEnabled() is True
    assert dialog.down_button.isEnabled() is False


def test_live_source_manager_dialog_moves_selected_source_and_keeps_selection(qtbot) -> None:
    class ReorderingLiveSourceManager(FakeLiveSourceManager):
        def move_source(self, source_id: int, direction: int):
            super().move_source(source_id, direction)
            sources = self.sources
            index = next(i for i, source in enumerate(sources) if source.id == source_id)
            target = index + direction
            if not (0 <= target < len(sources)):
                return
            sources[index], sources[target] = sources[target], sources[index]

    manager = ReorderingLiveSourceManager()
    dialog = LiveSourceManagerDialog(manager)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_table.selectRow(1)

    dialog._move_selected_source(-1)

    # 调用透传到管理层, 表格按新顺序重排
    assert manager.move_source_calls == [(2, -1)]
    assert [dialog.source_table.item(row, 0).text() for row in range(dialog.source_table.rowCount())] == [
        "手动源",
        "远程源",
    ]
    # 选区跟着被移动的源走: 已在最上面, 上移按钮随之禁用, 再点上移也不会发调用
    assert dialog.source_table.currentRow() == 0
    assert dialog._selected_source_id() == 2
    assert dialog.up_button.isEnabled() is False
    assert dialog.down_button.isEnabled() is True
    dialog.up_button.click()
    assert manager.move_source_calls == [(2, -1)]

    # 点下移: 源回到第二行, 选区仍然跟着它
    dialog.down_button.click()

    assert manager.move_source_calls == [(2, -1), (2, 1)]
    assert [dialog.source_table.item(row, 0).text() for row in range(dialog.source_table.rowCount())] == [
        "远程源",
        "手动源",
    ]
    assert dialog.source_table.currentRow() == 1
    assert dialog._selected_source_id() == 2
    assert dialog.up_button.isEnabled() is True
    assert dialog.down_button.isEnabled() is False
