from PySide6.QtGui import QKeySequence

from atv_player.ui.help_dialog import ShortcutHelpDialog, shortcut_entries_for


def test_shortcut_help_dialog_hides_maximize_button(qtbot) -> None:
    dialog = ShortcutHelpDialog(shortcut_entries_for("main_window", QKeySequence("Ctrl+Q")))
    qtbot.addWidget(dialog)

    assert dialog.title_bar().maximize_button.isHidden() is True


def test_player_window_shortcut_entries_include_chapter_navigation() -> None:
    entries = shortcut_entries_for("player_window", QKeySequence("Ctrl+Q"))
    pairs = [(entry.key, entry.description) for entry in entries]

    assert ("Shift+Left", "上一章节") in pairs
    assert ("Shift+Right", "下一章节") in pairs


def test_manga_window_shortcut_entries_list_reader_keys_and_quit() -> None:
    entries = shortcut_entries_for("manga_window", QKeySequence("Ctrl+Q"))
    pairs = [(entry.key, entry.description) for entry in entries]

    # 三组翻页语义都在表里:方向键跳整张、空格/Backspace 翻一屏、PageUp/Down 换章
    assert ("Left", "上一张图的末尾") in pairs
    assert ("Right", "下一张图") in pairs
    assert ("Space", "翻一屏,到头翻下一张") in pairs
    assert ("Backspace", "往回翻一屏,到头翻上一张") in pairs
    assert ("Down", "翻一屏,到头翻下一张") in pairs
    assert ("Up", "往回翻一屏,到头翻上一张") in pairs
    assert ("A", "自动阅读开/关，长按左键或切出窗口暂停，松开或返回后继续，点击或滚轮停止") in pairs
    assert ("[", "自动阅读减速") in pairs
    assert ("]", "自动阅读加速") in pairs
    assert ("PgUp", "上一章") in pairs
    assert ("PgDn", "下一章") in pairs
    assert ("H", "隐藏或显示界面") in pairs
    assert pairs[-1] == ("Ctrl+Q", "退出应用")
