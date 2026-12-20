"""profile 选择器与管理对话框。

选择器同时充当启动闸门(上锁的 profile 要先输密码)和应用内的切换入口;管理对话框负责
新建、重命名、密码与删除。业务规则都在 ``atv_player.user_profiles``,这里只做交互。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QWidget,
)

from atv_player.ui.icon_cache import load_tinted_icon
from atv_player.ui.theme import (
    FlatComboBox,
    build_form_combobox_qss,
    build_form_line_edit_qss,
    build_player_list_qss,
    configure_form_flat_combobox,
    current_tokens,
)
from atv_player.ui.window_chrome import ThemedDialogBase
from atv_player.user_profiles import (
    MAX_PROFILE_NAME_LENGTH,
    SEED_BLANK,
    SEED_CONFIG,
    SEED_SOURCES,
    STARTUP_LAST,
    STARTUP_PICKER,
    ProfileError,
    ProfileRecord,
    ProfileStore,
    password_failure_delay_seconds,
)

_ICONS_DIR = Path(__file__).resolve().parent.parent / "icons"
_USER_ICON_PATH = _ICONS_DIR / "user.svg"
_LOCK_ICON_PATH = _ICONS_DIR / "lock.svg"

PICKER_MODE_STARTUP = "startup"
PICKER_MODE_SWITCH = "switch"

_CURRENT_MARKER = "（当前）"


def _profile_item_text(record: ProfileRecord, *, is_current: bool) -> str:
    text = record.name
    if is_current:
        text += _CURRENT_MARKER
    return text


def _profile_item_icon(record: ProfileRecord) -> object:
    tokens = current_tokens()
    icon_path = _LOCK_ICON_PATH if record.has_password else _USER_ICON_PATH
    return load_tinted_icon(icon_path, tokens.text_primary, size=18)


def _populate_profile_list(
    profile_list: QListWidget,
    store: ProfileStore,
    *,
    current_id: str | None = None,
    select_id: str | None = None,
) -> str:
    """按注册表重建列表;返回实际选中的 profile id。"""
    profile_list.clear()
    selected_id = ""
    fallback_id = ""
    for record in store.profiles:
        is_current = current_id is not None and record.id == current_id
        item = QListWidgetItem(
            _profile_item_icon(record),
            _profile_item_text(record, is_current=is_current),
        )
        item.setData(Qt.ItemDataRole.UserRole, record.id)
        if record.has_password:
            item.setToolTip("已设置密码，进入前需要输入密码")
        if is_current:
            # 正在使用的 profile 不能再"切换"过去:禁用而不是隐藏,让人看得出自己在哪。
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        else:
            fallback_id = fallback_id or record.id
        profile_list.addItem(item)
        if record.id == select_id and not is_current:
            selected_id = record.id
    target_id = selected_id or fallback_id
    if target_id:
        for row in range(profile_list.count()):
            item = profile_list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == target_id:
                profile_list.setCurrentItem(item)
                break
    return target_id


def _style_form_line_edit(edit: QLineEdit) -> None:
    """和高级设置里的输入框同一套外观。"""
    edit.setStyleSheet(build_form_line_edit_qss(current_tokens()))
    edit.setFixedHeight(42)


def _style_form_combo(combo: FlatComboBox) -> None:
    tokens = current_tokens()
    combo.setStyleSheet(build_form_combobox_qss(tokens))
    configure_form_flat_combobox(combo, tokens)


class _FormDialogBase(ThemedDialogBase):
    """标题 + 表单 + 提示 + 确定/取消;子类用 add_row 摆字段,校验写在 validate。

    输入框用 add_text_row、下拉框(FlatComboBox)用 add_combo_row 加进表单,
    外观和高级设置一致;
    换主题时 ``_apply_theme`` 重新上样式。
    """

    def __init__(self, *, title: str, ok_text: str, parent=None) -> None:
        super().__init__(title=title, parent=parent)
        self.form = QFormLayout()
        self._line_edits: list[QLineEdit] = []
        self._combos: list[FlatComboBox] = []
        self.hint_label = QLabel("")
        self.hint_label.setWordWrap(True)
        self.hint_label.hide()
        self.ok_button = QPushButton(ok_text, self)
        self.ok_button.setDefault(True)
        self.cancel_button = QPushButton("取消", self)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(self.ok_button)
        actions.addWidget(self.cancel_button)
        layout = self.content_layout()
        layout.addLayout(self.form)
        layout.addWidget(self.hint_label)
        layout.addLayout(actions)
        self.ok_button.clicked.connect(self._handle_ok)
        self.cancel_button.clicked.connect(self.reject)

    def add_row(self, label: str, widget: QWidget) -> None:
        self.form.addRow(label, widget)

    def add_text_row(
        self,
        label: str,
        *,
        value: str = "",
        placeholder: str = "",
        password: bool = False,
        max_length: int = -1,
    ) -> QLineEdit:
        edit = QLineEdit(value, self)
        edit.setPlaceholderText(placeholder)
        if password:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        if max_length > 0:
            edit.setMaxLength(max_length)
        self._line_edits.append(edit)
        _style_form_line_edit(edit)
        self.add_row(label, edit)
        return edit

    def add_combo_row(self, label: str, combo: FlatComboBox) -> None:
        self._combos.append(combo)
        _style_form_combo(combo)
        self.add_row(label, combo)

    def _apply_theme(self) -> None:
        for edit in self._line_edits:
            _style_form_line_edit(edit)
        for combo in self._combos:
            _style_form_combo(combo)

    def validate(self) -> bool:
        return True

    def set_hint(self, message: str) -> None:
        self.hint_label.setText(message)
        self.hint_label.setVisible(bool(message))

    def _handle_ok(self) -> None:
        if self.validate():
            self.accept()


class TextPromptDialog(_FormDialogBase):
    """单字段输入:改名、问密码都用它。"""

    def __init__(
        self,
        *,
        title: str,
        label: str,
        ok_text: str = "确定",
        value: str = "",
        password: bool = False,
        max_length: int = -1,
        parent=None,
    ) -> None:
        super().__init__(title=title, ok_text=ok_text, parent=parent)
        self.edit = self.add_text_row(
            label, value=value, password=password, max_length=max_length
        )

    def value(self) -> str:
        return self.edit.text()


class ProfilePasswordDialog(_FormDialogBase):
    """设置、更换或清除密码;已上锁时先要当前密码。"""

    def __init__(self, *, has_password: bool, parent=None) -> None:
        super().__init__(title="profile 密码", ok_text="保存", parent=parent)
        self.current_edit = (
            self.add_text_row("当前密码", password=True) if has_password else None
        )
        self.new_edit = self.add_text_row(
            "新密码", password=True, placeholder="留空则清除密码"
        )
        self.confirm_edit = self.add_text_row("确认新密码", password=True)

    def validate(self) -> bool:
        if self.new_edit.text() != self.confirm_edit.text():
            self.set_hint("两次输入的新密码不一致")
            return False
        return True

    def current_password(self) -> str:
        return self.current_edit.text() if self.current_edit is not None else ""

    def new_password(self) -> str:
        return self.new_edit.text()


class CreateProfileDialog(_FormDialogBase):
    """新建 profile:空白,或复制某个 profile 的系统配置(可连带插件和直播源)。

    ``sources`` 是允许被复制的 profile(见 ``ProfileStore.copyable_sources``);
    一个都没有时只能新建空白的。
    """

    def __init__(
        self,
        sources: Sequence[ProfileRecord] = (),
        *,
        preferred_source_id: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(title="新建 profile", ok_text="新建", parent=parent)
        self.name_edit = self.add_text_row("名称", max_length=MAX_PROFILE_NAME_LENGTH)
        self.password_edit = self.add_text_row("密码（可选）", password=True)
        self.confirm_edit = self.add_text_row("确认密码", password=True)
        self.seed_combo = FlatComboBox(self)
        self.seed_combo.addItem("空白 profile", SEED_BLANK)
        self.source_combo = FlatComboBox(self)
        for record in sources:
            self.source_combo.addItem(record.name, record.id)
        if sources:
            self.seed_combo.addItem("复制系统配置", SEED_CONFIG)
            self.seed_combo.addItem("复制系统配置和插件", SEED_SOURCES)
            self.source_combo.setCurrentIndex(
                max(0, self.source_combo.findData(preferred_source_id))
            )
        self.add_combo_row("初始内容", self.seed_combo)
        self.add_combo_row("复制来源", self.source_combo)
        self.form.setRowVisible(self.form.rowCount() - 1, bool(sources))
        self.source_combo.setEnabled(False)
        self.seed_combo.currentIndexChanged.connect(self._sync_source_row)

    def _sync_source_row(self) -> None:
        self.source_combo.setEnabled(self.seed_mode() != SEED_BLANK)

    def validate(self) -> bool:
        if not self.name_edit.text().strip():
            self.set_hint("名称不能为空")
            return False
        if self.password_edit.text() != self.confirm_edit.text():
            self.set_hint("两次输入的密码不一致")
            return False
        return True

    def profile_name(self) -> str:
        return self.name_edit.text()

    def password(self) -> str:
        return self.password_edit.text()

    def seed_mode(self) -> str:
        return str(self.seed_combo.currentData() or SEED_BLANK)

    def source_id(self) -> str:
        if self.seed_mode() == SEED_BLANK:
            return ""
        return str(self.source_combo.currentData() or "")


class ProfileManagerDialog(ThemedDialogBase):
    """新建、重命名、改密码、删除。

    能复制哪些 profile 的配置由 ``store`` 决定(见 ``ProfileStore.copyable_sources``)。
    ``protected_profile_id`` 不会被删除(切换对话框里正在使用的那个)。
    """

    def __init__(
        self,
        store: ProfileStore,
        *,
        protected_profile_id: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(title="管理 profile", parent=parent)
        self.resize(660, 440)
        self._store = store
        self._protected_profile_id = protected_profile_id
        self.deleted_ids: set[str] = set()

        self.profile_list = QListWidget(self)
        self.profile_list.setStyleSheet(build_player_list_qss(current_tokens()))
        self.create_button = QPushButton("新建", self)
        self.rename_button = QPushButton("重命名", self)
        self.password_button = QPushButton("密码", self)
        self.delete_button = QPushButton("删除", self)
        self.note_label = QLabel(
            "各 profile 的系统配置、插件、播放记录和收藏相互独立。"
            "只有默认 profile 参与远程播放进度同步。",
            self,
        )
        self.note_label.setWordWrap(True)
        self.close_button = QPushButton("完成", self)

        actions = QHBoxLayout()
        for button in (
            self.create_button,
            self.rename_button,
            self.password_button,
            self.delete_button,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        footer = QHBoxLayout()
        footer.addWidget(self.note_label, 1)
        footer.addWidget(self.close_button)
        layout = self.content_layout()
        layout.addWidget(self.profile_list, 1)
        layout.addLayout(actions)
        layout.addLayout(footer)

        self.profile_list.itemSelectionChanged.connect(self._sync_action_state)
        self.create_button.clicked.connect(self._create_profile)
        self.rename_button.clicked.connect(self._rename_profile)
        self.password_button.clicked.connect(self._change_password)
        self.delete_button.clicked.connect(self._delete_profile)
        self.close_button.clicked.connect(self.accept)
        self._reload()

    def _reload(self, select_id: str | None = None) -> None:
        _populate_profile_list(self.profile_list, self._store, select_id=select_id)
        self._sync_action_state()

    def _selected_record(self) -> ProfileRecord | None:
        item = self.profile_list.currentItem()
        if item is None:
            return None
        return self._store.get(str(item.data(Qt.ItemDataRole.UserRole) or ""))

    def _sync_action_state(self) -> None:
        record = self._selected_record()
        editable = record is not None and not record.is_default
        self.rename_button.setEnabled(editable)
        self.password_button.setEnabled(record is not None)
        self.delete_button.setEnabled(
            editable and record is not None and record.id != self._protected_profile_id
        )
        if record is not None and record.id == self._protected_profile_id:
            self.delete_button.setToolTip("正在使用的 profile 不能删除")
        else:
            self.delete_button.setToolTip("")

    def _show_error(self, title: str, exc: Exception) -> None:
        QMessageBox.warning(self, title, str(exc))

    def _create_profile(self) -> None:
        dialog = CreateProfileDialog(
            self._store.copyable_sources(),
            preferred_source_id=self._store.session_profile_id,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            record = self._store.create(
                dialog.profile_name(),
                password=dialog.password(),
                seed=dialog.seed_mode(),
                seed_source_id=dialog.source_id(),
            )
        except ProfileError as exc:
            self._show_error("新建 profile 失败", exc)
            return
        self._reload(select_id=record.id)

    def _rename_profile(self) -> None:
        record = self._selected_record()
        if record is None or record.is_default:
            return
        dialog = TextPromptDialog(
            title="重命名 profile",
            label="名称",
            value=record.name,
            max_length=MAX_PROFILE_NAME_LENGTH,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            renamed = self._store.rename(record.id, dialog.value())
        except ProfileError as exc:
            self._show_error("重命名失败", exc)
            return
        self._reload(select_id=renamed.id)

    def _change_password(self) -> None:
        record = self._selected_record()
        if record is None:
            return
        dialog = ProfilePasswordDialog(has_password=record.has_password, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self._store.set_password(
                record.id,
                dialog.new_password(),
                current_password=dialog.current_password(),
            )
        except ProfileError as exc:
            self._show_error("修改密码失败", exc)
            return
        self._reload(select_id=record.id)

    def _delete_profile(self) -> None:
        record = self._selected_record()
        if (
            record is None
            or record.is_default
            or record.id == self._protected_profile_id
        ):
            return
        confirmed = QMessageBox.question(
            self,
            "删除 profile",
            f"确定删除“{record.name}”吗？\n"
            "该 profile 的系统配置、插件、播放记录和收藏都会被删除，无法恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmed != QMessageBox.StandardButton.Yes:
            return
        password = ""
        if record.has_password:
            prompt = TextPromptDialog(
                title="删除 profile",
                label=f"“{record.name}”的密码",
                ok_text="删除",
                password=True,
                parent=self,
            )
            if prompt.exec() != QDialog.DialogCode.Accepted:
                return
            password = prompt.value()
        try:
            self._store.delete(record.id, password=password)
        except ProfileError as exc:
            self._show_error("删除 profile 失败", exc)
            return
        self.deleted_ids.add(record.id)
        self._reload()


class ProfilePickerDialog(ThemedDialogBase):
    """选 profile 并进入;上锁的要密码。

    ``mode`` 为 ``startup`` 时是启动闸门(取消即退出应用),为 ``switch`` 时是应用内
    切换入口。
    选中的 profile 在 ``selected`` 上,取消时为 None。
    """

    def __init__(
        self,
        store: ProfileStore,
        *,
        mode: str = PICKER_MODE_STARTUP,
        current_id: str | None = None,
        requested_id: str | None = None,
        parent=None,
    ) -> None:
        is_switch = mode == PICKER_MODE_SWITCH
        super().__init__(
            title="切换 profile" if is_switch else "选择 profile", parent=parent
        )
        self.resize(520, 480)
        self._store = store
        self._mode = mode
        self._current_id = current_id
        self.selected: ProfileRecord | None = None
        self._failures = 0
        self._throttle_deadline = 0.0

        self.profile_list = QListWidget(self)
        self.profile_list.setStyleSheet(build_player_list_qss(current_tokens()))
        self.password_edit = QLineEdit(self)
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("密码")
        _style_form_line_edit(self.password_edit)
        self.password_row = QWidget(self)
        password_layout = QHBoxLayout(self.password_row)
        # 输入框有 42 高:上下各留一点,别贴着列表和按钮。
        password_layout.setContentsMargins(0, 8, 0, 8)
        password_layout.addWidget(QLabel("密码", self.password_row))
        password_layout.addWidget(self.password_edit, 1)
        self.hint_label = QLabel("")
        self.hint_label.setWordWrap(True)
        self.enter_button = QPushButton("切换" if is_switch else "进入", self)
        self.enter_button.setDefault(True)
        self.cancel_button = QPushButton("取消", self)
        self.manage_button = QPushButton("管理 profile…", self)
        self.startup_checkbox = QCheckBox("每次启动让我选择", self)
        self.startup_checkbox.setChecked(store.startup == STARTUP_PICKER)
        self.deleted_ids: set[str] = set()

        actions = QHBoxLayout()
        actions.addWidget(self.manage_button)
        actions.addStretch(1)
        actions.addWidget(self.enter_button)
        actions.addWidget(self.cancel_button)
        layout = self.content_layout()
        layout.addWidget(self.profile_list, 1)
        layout.addWidget(self.password_row)
        layout.addWidget(self.hint_label)
        layout.addLayout(actions)
        layout.addWidget(self.startup_checkbox)

        self.profile_list.itemSelectionChanged.connect(self._sync_password_row)
        self.profile_list.itemDoubleClicked.connect(lambda _item: self._handle_enter())
        self.password_edit.returnPressed.connect(self._handle_enter)
        self.enter_button.clicked.connect(self._handle_enter)
        self.cancel_button.clicked.connect(self.reject)
        self.manage_button.clicked.connect(self._open_manager)
        self.startup_checkbox.toggled.connect(self._handle_startup_toggled)

        self._reload(select_id=requested_id or store.active_id)
        self._sync_password_row()

    def _reload(self, select_id: str | None = None) -> None:
        _populate_profile_list(
            self.profile_list,
            self._store,
            current_id=self._current_id,
            select_id=select_id,
        )
        self._sync_password_row()

    def _selected_record(self) -> ProfileRecord | None:
        item = self.profile_list.currentItem()
        if item is None:
            return None
        return self._store.get(str(item.data(Qt.ItemDataRole.UserRole) or ""))

    def _sync_password_row(self) -> None:
        record = self._selected_record()
        self.password_row.setVisible(record is not None and record.has_password)
        self.enter_button.setEnabled(record is not None)
        self._set_hint("")
        if record is not None and record.has_password:
            self.password_edit.clear()
            self.password_edit.setFocus()

    def _set_hint(self, message: str) -> None:
        self.hint_label.setText(message)
        self.hint_label.setVisible(bool(message))

    def _handle_startup_toggled(self, checked: bool) -> None:
        self._store.set_startup(STARTUP_PICKER if checked else STARTUP_LAST)

    def _open_manager(self) -> None:
        manager = ProfileManagerDialog(
            self._store,
            protected_profile_id=self._current_id,
            parent=self,
        )
        manager.exec()
        self.deleted_ids |= manager.deleted_ids
        current = self._selected_record()
        self._reload(select_id=current.id if current is not None else None)

    def _handle_enter(self) -> None:
        record = self._selected_record()
        if record is None:
            return
        if self._mode == PICKER_MODE_SWITCH and record.id == self._current_id:
            return
        if record.has_password and not self._store.verify_password(
            record.id, self.password_edit.text()
        ):
            self._register_password_failure()
            return
        self.selected = record
        super().accept()

    def _register_password_failure(self) -> None:
        self._failures += 1
        self.password_edit.clear()
        self.password_edit.setFocus()
        delay = password_failure_delay_seconds(self._failures)
        if delay <= 0:
            self._set_hint("密码错误")
            return
        # 连续答错:进入按钮先禁用,倒计时走完再恢复。
        self._throttle_deadline = time.monotonic() + delay
        self.enter_button.setEnabled(False)
        self._tick_throttle()

    def _tick_throttle(self) -> None:
        remaining = self._throttle_deadline - time.monotonic()
        if remaining > 0:
            self._set_hint(f"尝试次数过多，请等待 {int(remaining) + 1} 秒")
            QTimer.singleShot(250, self._tick_throttle)
            return
        self._throttle_deadline = 0.0
        self.enter_button.setEnabled(True)
        self._set_hint("")


def run_profile_gate(
    store: ProfileStore,
    *,
    requested_id: str | None = None,
    parent=None,
) -> ProfileRecord | None:
    """启动闸门:返回要进入的 profile;用户取消返回 None。"""
    dialog = ProfilePickerDialog(
        store,
        mode=PICKER_MODE_STARTUP,
        requested_id=requested_id,
        parent=parent,
    )
    dialog.exec()
    return dialog.selected
