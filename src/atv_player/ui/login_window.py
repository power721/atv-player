import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from atv_player.ui.async_guard import AsyncGuardMixin
from atv_player.ui.theme import build_form_line_edit_qss, current_tokens
from atv_player.ui.window_chrome import ThemedWidgetWindowBase


class _LoginWindowSignals(QObject):
    defaults_loaded = Signal(object)
    login_succeeded = Signal()
    login_failed = Signal(str)


class LoginWindow(ThemedWidgetWindowBase, AsyncGuardMixin):
    login_succeeded = Signal()

    def __init__(
        self,
        controller,
        *,
        profile_name: str = "",
        on_switch_profile=None,
    ) -> None:
        super().__init__(title="alist-tvbox 登录", allow_minimize=True, allow_maximize=True, resizable=True)
        self._init_async_guard()
        self._controller = controller
        self._login_request_id = 0
        self._signals = _LoginWindowSignals()
        self._connect_async_signal(self._signals.defaults_loaded, self._handle_defaults_loaded)
        self._connect_async_signal(self._signals.login_succeeded, self._handle_login_succeeded)
        self._connect_async_signal(self._signals.login_failed, self._handle_login_failed)
        self.resize(720, 520)

        self.base_url_edit = QLineEdit()
        self.username_edit = QLineEdit()
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        self.login_button = QPushButton("登录")
        self.login_button.clicked.connect(self._on_login_clicked)
        # 空白 profile 会落在登录页:不登录也得能切到别的 profile 去。
        self.switch_profile_button = QPushButton(
            f"切换 profile（当前：{profile_name}）" if profile_name else "切换 profile"
        )
        self.switch_profile_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.switch_profile_button.setStyleSheet(
            "QPushButton { border: none; background: transparent; "
            "padding: 4px 2px; text-align: left; }"
            "QPushButton:hover { text-decoration: underline; }"
        )
        self.switch_profile_button.setVisible(on_switch_profile is not None)
        if on_switch_profile is not None:
            self.switch_profile_button.clicked.connect(on_switch_profile)

        form = QFormLayout()
        form.addRow("后端地址", self.base_url_edit)
        form.addRow("用户名", self.username_edit)
        form.addRow("密码", self.password_edit)

        self.content_container = QWidget()
        self.content_container.setMinimumWidth(460)
        self.content_container.setMaximumWidth(520)
        self.content_container.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )

        content_layout = QVBoxLayout(self.content_container)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.addLayout(form)
        content_layout.addWidget(self.error_label)
        content_layout.addWidget(self.login_button)
        content_layout.addWidget(
            self.switch_profile_button, 0, Qt.AlignmentFlag.AlignLeft
        )

        centered_row = QHBoxLayout()
        centered_row.addStretch(1)
        centered_row.addWidget(self.content_container, 100)
        centered_row.addStretch(1)

        layout = self.content_layout()
        layout.setContentsMargins(0, self.title_bar().height(), 0, 0)
        layout.addStretch(1)
        layout.addLayout(centered_row)
        layout.addStretch(1)

        self._apply_theme()
        self._load_defaults()

    def _apply_theme(self) -> None:
        """输入框和高级设置里的同一套外观。"""
        line_edit_qss = build_form_line_edit_qss(current_tokens())
        for edit in (self.base_url_edit, self.username_edit, self.password_edit):
            edit.setStyleSheet(line_edit_qss)
            edit.setFixedHeight(42)

    def _load_defaults(self) -> None:
        def run() -> None:
            defaults = self._controller.load_defaults()
            if not self._can_deliver_worker_result():
                return
            self._signals.defaults_loaded.emit(defaults)

        threading.Thread(target=run, daemon=True).start()

    def _on_login_clicked(self) -> None:
        self._login_request_id += 1
        request_id = self._login_request_id
        base_url = self.base_url_edit.text().strip()
        username = self.username_edit.text().strip()
        password = self.password_edit.text()
        self.login_button.setEnabled(False)

        def run() -> None:
            try:
                self._controller.login(base_url, username, password)
            except Exception as exc:
                if not self._can_deliver_worker_result():
                    return
                if request_id != self._login_request_id:
                    return
                self._signals.login_failed.emit(str(exc))
                return
            if not self._can_deliver_worker_result():
                return
            if request_id != self._login_request_id:
                return
            self._signals.login_succeeded.emit()

        threading.Thread(target=run, daemon=True).start()

    def set_error_message(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _handle_defaults_loaded(self, defaults) -> None:
        if not self.base_url_edit.text():
            self.base_url_edit.setText(defaults.base_url)
        if not self.username_edit.text():
            self.username_edit.setText(defaults.username)

    def _handle_login_succeeded(self) -> None:
        self.login_button.setEnabled(True)
        self.login_succeeded.emit()

    def _handle_login_failed(self, message: str) -> None:
        self.login_button.setEnabled(True)
        QMessageBox.critical(self, "登录失败", message)

    def _can_deliver_worker_result(self) -> bool:
        return self._can_deliver_async_result()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._deactivate_async_guard()
        super().closeEvent(event)
