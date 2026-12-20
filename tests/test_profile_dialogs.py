from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox

from atv_player import paths
from atv_player import user_profiles as up
from atv_player.ui import profile_dialogs as dialogs
from atv_player.ui.theme import (
    build_form_combobox_qss,
    build_form_line_edit_qss,
    current_tokens,
)


@pytest.fixture(autouse=True)
def _reset_profile_state():
    previous = up.get_active_profile()
    yield
    up.take_pending_relaunch()
    paths.set_active_profile()
    up.set_active_profile(previous)


def _fast_hash(password: str, **_kwargs) -> up.PasswordHash:
    return up.hash_password(password, iterations=1_000)


def _make_store(tmp_path: Path, *, locked: bool = True) -> up.ProfileStore:
    store = up.ProfileStore(tmp_path / "data", tmp_path / "cache", hasher=_fast_hash)
    store.create("孩子", password="pw" if locked else "")
    store.create("访客")
    return store


def _reload(tmp_path: Path) -> up.ProfileStore:
    return up.ProfileStore(tmp_path / "data", tmp_path / "cache", hasher=_fast_hash)


def _profile_ids(dialog) -> list[str]:
    return [
        str(dialog.profile_list.item(row).data(Qt.ItemDataRole.UserRole))
        for row in range(dialog.profile_list.count())
    ]


def _select(dialog, profile_id: str) -> None:
    for row in range(dialog.profile_list.count()):
        item = dialog.profile_list.item(row)
        if item.data(Qt.ItemDataRole.UserRole) == profile_id:
            dialog.profile_list.setCurrentItem(item)
            return
    raise AssertionError(f"profile {profile_id} is not listed")


def _switch_picker(store: up.ProfileStore, qtbot) -> dialogs.ProfilePickerDialog:
    dialog = dialogs.ProfilePickerDialog(
        store,
        mode=dialogs.PICKER_MODE_SWITCH,
        current_id=up.DEFAULT_PROFILE_ID,
    )
    qtbot.addWidget(dialog)
    return dialog


def test_switch_picker_lists_everyone_and_marks_current_profile(
    qtbot, tmp_path: Path
) -> None:
    store = _make_store(tmp_path)

    dialog = _switch_picker(store, qtbot)

    assert dialog.windowTitle() == "切换 profile"
    assert dialog.enter_button.text() == "切换"
    assert _profile_ids(dialog) == [
        up.DEFAULT_PROFILE_ID,
        store.profiles[1].id,
        store.profiles[2].id,
    ]
    current_item = dialog.profile_list.item(0)
    assert current_item.text().endswith("（当前）")
    assert not (current_item.flags() & Qt.ItemFlag.ItemIsEnabled)


def test_picker_unlocked_target_enters_without_password(qtbot, tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    guest = store.profiles[2]
    dialog = _switch_picker(store, qtbot)

    _select(dialog, guest.id)

    assert dialog.password_row.isHidden()
    dialog._handle_enter()
    assert dialog.selected is not None and dialog.selected.id == guest.id
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_picker_rejects_wrong_password_then_accepts_right_one(
    qtbot, tmp_path: Path
) -> None:
    store = _make_store(tmp_path)
    locked = store.profiles[1]
    dialog = _switch_picker(store, qtbot)

    _select(dialog, locked.id)

    assert not dialog.password_row.isHidden()
    dialog.password_edit.setText("wrong")
    dialog._handle_enter()
    assert dialog.selected is None
    assert dialog.result() != QDialog.DialogCode.Accepted
    assert dialog.hint_label.text() == "密码错误"
    assert dialog.enter_button.isEnabled()

    dialog.password_edit.setText("pw")
    dialog._handle_enter()

    assert dialog.selected is not None and dialog.selected.id == locked.id
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_switch_picker_never_switches_to_current_profile(qtbot, tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    dialog = _switch_picker(store, qtbot)

    dialog.profile_list.setCurrentItem(None)
    dialog._handle_enter()
    assert dialog.selected is None

    # 即使把"当前"那一项强行改成可选(模拟界面状态被外部改动),也不会把自己切给自己。
    current_item = dialog.profile_list.item(0)
    current_item.setFlags(current_item.flags() | Qt.ItemFlag.ItemIsEnabled)
    dialog.profile_list.setCurrentItem(current_item)
    dialog._handle_enter()
    assert dialog.selected is None


def test_startup_picker_persists_startup_choice(qtbot, tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    dialog = dialogs.ProfilePickerDialog(store, mode=dialogs.PICKER_MODE_STARTUP)
    qtbot.addWidget(dialog)

    assert dialog.windowTitle() == "选择 profile"
    assert dialog.enter_button.text() == "进入"
    assert dialog.startup_checkbox.isChecked() is False

    dialog.startup_checkbox.setChecked(True)
    assert _reload(tmp_path).startup == up.STARTUP_PICKER

    dialog.startup_checkbox.setChecked(False)
    assert _reload(tmp_path).startup == up.STARTUP_LAST


def test_picker_throttles_after_repeated_misses(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    class FakeTimer:
        @staticmethod
        def singleShot(_msec, _callback) -> None:
            return None

    monkeypatch.setattr(dialogs, "QTimer", FakeTimer)
    store = _make_store(tmp_path)
    locked = store.profiles[1]
    dialog = dialogs.ProfilePickerDialog(store, mode=dialogs.PICKER_MODE_STARTUP)
    qtbot.addWidget(dialog)
    _select(dialog, locked.id)
    dialog.password_edit.setText("wrong")

    for _ in range(up.PASSWORD_FREE_ATTEMPTS):
        dialog._handle_enter()

    assert dialog.enter_button.isEnabled()
    assert dialog.hint_label.text() == "密码错误"

    dialog._handle_enter()

    assert not dialog.enter_button.isEnabled()
    assert "尝试次数过多" in dialog.hint_label.text()


def test_run_profile_gate_returns_selected_profile_or_none(
    monkeypatch, tmp_path: Path
) -> None:
    store = _make_store(tmp_path)

    class FakePicker:
        result = QDialog.DialogCode.Rejected
        selected: up.ProfileRecord | None = None

        def __init__(
            self, given_store, *, mode, requested_id=None, parent=None
        ) -> None:
            assert given_store is store
            assert mode == dialogs.PICKER_MODE_STARTUP

        def exec(self) -> int:
            return type(self).result

    monkeypatch.setattr(dialogs, "ProfilePickerDialog", FakePicker)

    assert dialogs.run_profile_gate(store, requested_id="abcd1234") is None

    FakePicker.result = QDialog.DialogCode.Accepted
    FakePicker.selected = store.profiles[1]
    assert dialogs.run_profile_gate(store) is FakePicker.selected


def test_manager_creates_renames_protects_and_deletes_profiles(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    store = _make_store(tmp_path, locked=False)
    created_id: list[str] = []

    class FakeCreate:
        def __init__(self, sources, *, preferred_source_id=None, parent=None) -> None:
            # 这个 store 没有会话:可复制的是全部未上锁的 profile。
            assert [record.name for record in sources] == ["默认", "孩子", "访客"]
            assert preferred_source_id is None

        def source_id(self) -> str:
            return up.DEFAULT_PROFILE_ID

        def exec(self) -> int:
            return QDialog.DialogCode.Accepted

        def profile_name(self) -> str:
            return " 新人 "

        def password(self) -> str:
            return "pw"

        def seed_mode(self) -> str:
            return up.SEED_CONFIG

    class FakePrompt:
        answer = "改名"

        def __init__(
            self, *, title: str, label: str, ok_text: str = "确定", **_kwargs
        ) -> None:
            self.title = title

        def exec(self) -> int:
            return QDialog.DialogCode.Accepted

        def value(self) -> str:
            return type(self).answer

    class FakePasswordDialog:
        def __init__(self, *, has_password: bool, parent=None) -> None:
            # 新建时设了密码,所以改密码要先验证当前密码。
            assert has_password is True

        def exec(self) -> int:
            return QDialog.DialogCode.Accepted

        def current_password(self) -> str:
            return "pw"

        def new_password(self) -> str:
            return "new-pw"

    warnings: list[str] = []
    monkeypatch.setattr(dialogs, "CreateProfileDialog", FakeCreate)
    monkeypatch.setattr(dialogs, "TextPromptDialog", FakePrompt)
    monkeypatch.setattr(dialogs, "ProfilePasswordDialog", FakePasswordDialog)
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append(f"{title}: {message}"),
    )

    dialog = dialogs.ProfileManagerDialog(
        store,
        protected_profile_id=up.DEFAULT_PROFILE_ID,
    )
    qtbot.addWidget(dialog)

    dialog._create_profile()
    created = next(
        record for record in _reload(tmp_path).profiles if record.name == "新人"
    )
    created_id.append(created.id)
    assert _profile_ids(dialog)[-1] == created.id

    # 重名的新建失败:报错、不留半截 profile。
    FakeCreate.profile_name = lambda self: "访客"
    dialog._create_profile()
    assert len(warnings) == 1 and "已有名为" in warnings[0]
    assert len(_reload(tmp_path).profiles) == 4

    _select(dialog, created.id)
    dialog._rename_profile()
    assert _reload(tmp_path).get(created.id).name == "改名"

    dialog._change_password()
    assert _reload(tmp_path).verify_password(created.id, "new-pw")

    FakePrompt.answer = "new-pw"
    dialog._delete_profile()
    assert _reload(tmp_path).get(created.id) is None
    assert dialog.deleted_ids == {created.id}
    assert not store.data_dir(created.id).exists()


def test_manager_only_lets_unprotected_profiles_be_deleted(
    qtbot, tmp_path: Path
) -> None:
    store = _make_store(tmp_path)
    locked, guest = store.profiles[1], store.profiles[2]
    dialog = dialogs.ProfileManagerDialog(store, protected_profile_id=locked.id)
    qtbot.addWidget(dialog)

    # 默认 profile 不能改名也不能删,但可以设密码。
    _select(dialog, up.DEFAULT_PROFILE_ID)
    assert not dialog.rename_button.isEnabled()
    assert not dialog.delete_button.isEnabled()
    assert dialog.password_button.isEnabled()

    _select(dialog, locked.id)
    assert dialog.rename_button.isEnabled()
    assert not dialog.delete_button.isEnabled()
    assert "正在使用的 profile" in dialog.delete_button.toolTip()

    _select(dialog, guest.id)
    assert dialog.delete_button.isEnabled()


def test_create_dialog_validates_input_and_offers_copy_only_with_copyable_sources(
    qtbot,
) -> None:
    without_source = dialogs.CreateProfileDialog()
    qtbot.addWidget(without_source)
    assert without_source.seed_combo.count() == 1
    assert without_source.seed_mode() == up.SEED_BLANK

    without_source.name_edit.setText("   ")
    assert without_source.validate() is False
    assert "名称" in without_source.hint_label.text()

    without_source.name_edit.setText("孩子")
    without_source.password_edit.setText("a")
    without_source.confirm_edit.setText("b")
    assert without_source.validate() is False
    assert "密码" in without_source.hint_label.text()

    without_source.confirm_edit.setText("a")
    assert without_source.validate() is True
    assert without_source.password() == "a"

    default = up.ProfileRecord(id=up.DEFAULT_PROFILE_ID, name="默认")
    guest = up.ProfileRecord(id="abcd1234", name="访客")
    with_sources = dialogs.CreateProfileDialog(
        [default, guest], preferred_source_id=guest.id
    )
    qtbot.addWidget(with_sources)

    assert with_sources.seed_combo.count() == 3
    assert with_sources.source_id() == ""
    assert not with_sources.source_combo.isEnabled()

    with_sources.seed_combo.setCurrentIndex(1)
    assert with_sources.seed_mode() == up.SEED_CONFIG
    assert with_sources.source_combo.isEnabled()
    assert with_sources.source_id() == guest.id

    with_sources.source_combo.setCurrentIndex(0)
    with_sources.seed_combo.setCurrentIndex(2)
    assert with_sources.seed_mode() == up.SEED_SOURCES
    assert with_sources.source_id() == default.id


def test_password_dialog_confirms_new_password(qtbot) -> None:
    dialog = dialogs.ProfilePasswordDialog(has_password=True)
    qtbot.addWidget(dialog)

    assert dialog.current_password() == ""
    dialog.new_edit.setText("x")
    dialog.confirm_edit.setText("y")
    assert dialog.validate() is False
    assert "不一致" in dialog.hint_label.text()

    dialog.confirm_edit.setText("x")
    assert dialog.validate() is True
    assert dialog.new_password() == "x"

    bare = dialogs.ProfilePasswordDialog(has_password=False)
    qtbot.addWidget(bare)
    assert bare.current_password() == ""


def test_form_inputs_use_the_advanced_settings_form_style(qtbot) -> None:
    """输入框、下拉框和高级设置里的同一套:同一份 QSS、同样的 42 高。"""
    dialog = dialogs.CreateProfileDialog(
        [up.ProfileRecord(id=up.DEFAULT_PROFILE_ID, name="默认")]
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(dialog.isVisible)

    expected = build_form_line_edit_qss(current_tokens())
    edits = (dialog.name_edit, dialog.password_edit, dialog.confirm_edit)
    assert [edit.styleSheet() for edit in edits] == [expected] * 3
    assert {edit.height() for edit in edits} == {42}
    assert dialog.seed_combo.styleSheet() == build_form_combobox_qss(current_tokens())
    assert dialog.source_combo.styleSheet() == dialog.seed_combo.styleSheet()
    assert dialog.source_combo.property("flat_combo_height") == 42

    # 换主题走的就是这条路。
    dialog.name_edit.setStyleSheet("")
    dialog.seed_combo.setStyleSheet("")

    dialog._apply_theme()

    assert dialog.name_edit.styleSheet() == expected
    assert dialog.seed_combo.styleSheet() == build_form_combobox_qss(current_tokens())


def test_password_fields_in_picker_and_prompt_use_the_form_style(
    qtbot, tmp_path: Path
) -> None:
    picker = _switch_picker(_make_store(tmp_path), qtbot)
    prompt = dialogs.TextPromptDialog(title="删除 profile", label="密码", password=True)
    qtbot.addWidget(prompt)

    expected = build_form_line_edit_qss(current_tokens())
    assert picker.password_edit.styleSheet() == expected
    assert prompt.edit.styleSheet() == expected
    assert prompt.edit.echoMode() == QLineEdit.EchoMode.Password
