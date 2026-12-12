"""新版爬虫 API 的 Dialog 桥(`self.dialog`)。

契约(对齐参考实现 runtime/dialog.py):
- `spider.dialog(options, callback=None)`;options 只放数据,callback 是可选第二参。
- 返回 `{button, values}`;取消时返回 None;callback 收到 `{button, values}`,
  同步返回更新 dict 或 None;最终把 callback 的更新 dict 返回给爬虫。
- `close()` 幂等;关闭后再调用 `spider.dialog(...)` 抛 RuntimeError。

实现差异(桌面端):Qt 弹窗一律在主线程执行;爬虫线程经 BlockingQueuedConnection
信号桥接阻塞等待用户操作。回调在爬虫调用线程同步执行一次(确定按钮时),
而非逐按钮事件驱动。
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

_QT_USER_ROLE = 0x0100  # Qt.ItemDataRole.UserRole


class _WidgetTracker:
    """把 presenter 打开的弹窗登记回所属 SpiderDialog,供 close() 收口。"""

    def __init__(self, owner: SpiderDialog) -> None:
        self._owner = owner

    def add(self, widget) -> None:
        self._owner._track_widget(widget)

    def remove(self, widget) -> None:
        self._owner._forget_widget(widget)


class SpiderDialog:
    """`self.dialog` 的宿主实现;presenter 由 app 在主线程装配。"""

    def __init__(self, presenter=None) -> None:
        self._presenter = presenter
        self._lock = threading.Lock()
        self._closed = False
        self._active_widgets: set = set()

    def bind_presenter(self, presenter) -> None:
        """注入主线程弹窗呈现器(options, tracker) -> {button, values} | None。"""
        with self._lock:
            self._presenter = presenter

    def __call__(self, options, callback=None):
        if not isinstance(options, dict):
            raise TypeError("Dialog options must be a dict")
        if callback is not None and not callable(callback):
            raise TypeError("Dialog callback must be callable")
        with self._lock:
            if self._closed:
                raise RuntimeError("Dialog owner is closed")
            presenter = self._presenter
        if presenter is None:
            raise RuntimeError("Dialog presenter is unavailable")
        result = presenter(dict(options), _WidgetTracker(self))
        if result is None:
            if callback is not None:
                callback({"button": "cancel", "values": []})
            return None
        if not isinstance(result, dict):
            raise RuntimeError("Dialog presenter returned an invalid result")
        if callback is None:
            return result
        update = callback(dict(result))
        if update is None:
            return None
        if not isinstance(update, dict):
            raise TypeError("Dialog action result must be a dict")
        return update

    def _track_widget(self, widget) -> None:
        with self._lock:
            if self._closed:
                widget.close()
                return
            self._active_widgets.add(widget)

    def _forget_widget(self, widget) -> None:
        with self._lock:
            self._active_widgets.discard(widget)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            widgets = list(self._active_widgets)
            self._active_widgets.clear()
        for widget in widgets:
            _close_widget_thread_safe(widget)


def _close_widget_thread_safe(widget) -> None:
    """关闭弹窗部件:主线程直接关,其他线程经 QueuedConnection 投递(不阻塞)。"""
    if threading.current_thread() is threading.main_thread():
        try:
            widget.close()
        except Exception:
            logger.debug("Dialog widget close failed", exc_info=True)
        return
    with _dispatcher_lock:
        dispatcher = _dispatcher
    if dispatcher is None:
        return
    dispatcher.postTask.emit(lambda: _safe_widget_close(widget))


def _safe_widget_close(widget) -> None:
    try:
        widget.close()
    except Exception:
        logger.debug("Dialog widget close failed", exc_info=True)


_dispatcher = None
_dispatcher_lock = threading.Lock()


def ensure_dialog_dispatcher() -> bool:
    """在 Qt 主线程装配跨线程信号桥;返回是否装配成功。

    app 启动时从主线程调用一次;pytest 环境由测试装配或直接在主线程执行。
    """
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is not None:
            return True
    try:
        from PySide6.QtCore import QObject, Qt, Signal

        class _Dispatcher(QObject):
            runTask = Signal(object)
            postTask = Signal(object)

            def __init__(self) -> None:
                super().__init__()
                # BlockingQueuedConnection:worker emit 后阻塞,直到主线程槽返回
                self.runTask.connect(
                    self._on_run, Qt.ConnectionType.BlockingQueuedConnection
                )
                # QueuedConnection:fire-and-forget,供 worker 线程投递弹窗关闭
                self.postTask.connect(self._on_post, Qt.ConnectionType.QueuedConnection)

            def _on_run(self, task) -> None:
                function, event, box = task
                try:
                    box["result"] = function()
                except BaseException as error:  # noqa: BLE001 - 原样回传异常
                    box["error"] = error
                finally:
                    event.set()

            def _on_post(self, task) -> None:
                try:
                    task()
                except Exception:
                    logger.warning("Dialog post task failed", exc_info=True)

        candidate = _Dispatcher()
    except Exception:
        logger.warning("Dialog dispatcher bootstrap failed", exc_info=True)
        return False
    with _dispatcher_lock:
        _dispatcher = candidate
    return True


def run_in_main_thread(function):
    """把弹窗执行封送到主线程;主线程直接执行。

    未装配 dispatcher 且当前非主线程时抛 RuntimeError(如无 GUI 的后台环境)。
    """
    with _dispatcher_lock:
        dispatcher = _dispatcher
    if dispatcher is None:
        if threading.current_thread() is threading.main_thread():
            return function()
        raise RuntimeError("Dialog presenter is unavailable")
    try:
        from PySide6.QtCore import QThread

        if QThread.currentThread() is dispatcher.thread():
            return function()
    except Exception:
        pass
    event = threading.Event()
    box: dict = {}
    dispatcher.runTask.emit((function, event, box))
    event.wait()
    if "error" in box:
        raise box["error"]
    return box.get("result")


def build_qt_presenter():
    """构造 Qt 弹窗呈现器:必须在主线程装配。"""

    def present(options: dict, tracker: _WidgetTracker) -> dict | None:
        def show() -> dict | None:
            dialog = _SpiderOptionsDialog(options)
            tracker.add(dialog)
            try:
                if dialog.exec() == _SpiderOptionsDialog.Accepted:
                    return {"button": "ok", "values": dialog.collect_values()}
                return None
            finally:
                tracker.remove(dialog)

        return run_in_main_thread(show)

    return present


class _SpiderOptionsDialog:
    """TVBox 风格 options 对话框:items 列表选择 / values+types 输入行 / 均可叠加。"""

    Accepted = 1
    Rejected = 0

    def __init__(self, options: dict) -> None:
        from PySide6.QtWidgets import (
            QDialog,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QListWidget,
            QListWidgetItem,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        self._qt = QDialog()
        self._qt.setModal(True)
        self._qt.setWindowTitle(str(options.get("title") or ""))
        layout = QVBoxLayout(self._qt)
        tip = str(options.get("tip") or options.get("message") or "")
        if tip:
            label = QLabel(tip)
            label.setWordWrap(True)
            layout.addWidget(label)
        self._list: QListWidget | None = None
        self._edits: list[QLineEdit] = []
        items = options.get("items")
        if isinstance(items, list) and items:
            self._list = QListWidget()
            selects = options.get("selects")
            multi = isinstance(selects, list)
            self._list.setSelectionMode(
                QListWidget.SelectionMode.MultiSelection
                if multi
                else QListWidget.SelectionMode.SingleSelection
            )
            for index, entry in enumerate(items):
                if isinstance(entry, dict):
                    name = str(entry.get("name") or "")
                    value = str(
                        entry.get("value") if entry.get("value") is not None else name
                    )
                else:
                    name = str(entry)
                    value = name
                item = QListWidgetItem(name)
                item.setData(_QT_USER_ROLE, value)
                self._list.addItem(item)
                if multi and index < len(selects) and selects[index]:
                    item.setSelected(True)
            layout.addWidget(self._list)
        values = options.get("values")
        types = options.get("types")
        if isinstance(values, list):
            for index, raw in enumerate(values):
                edit = QLineEdit(str(raw if raw is not None else ""))
                if index < len(types) and str(types[index]).lower() in (
                    "password",
                    "secret",
                ):
                    edit.setEchoMode(QLineEdit.EchoMode.Password)
                layout.addWidget(edit)
                self._edits.append(edit)
        button_row = QWidget()
        buttons = QHBoxLayout(button_row)
        buttons.setContentsMargins(0, 0, 0, 0)
        ok_text = str(options.get("okText") or "确定")
        cancel_text = str(options.get("cancelText") or "取消")
        ok_button = QPushButton(ok_text)
        cancel_button = QPushButton(cancel_text)
        ok_button.clicked.connect(self._qt.accept)
        cancel_button.clicked.connect(self._qt.reject)
        buttons.addWidget(ok_button)
        buttons.addWidget(cancel_button)
        layout.addWidget(button_row)

    def exec(self) -> int:
        return self._qt.exec()

    def close(self) -> None:
        self._qt.close()

    def collect_values(self) -> list:
        values: list[str] = []
        if self._list is not None:
            for item in self._list.selectedItems():
                values.append(str(item.data(_QT_USER_ROLE)))
        values.extend(edit.text() for edit in self._edits)
        return values


__all__ = [
    "SpiderDialog",
    "build_qt_presenter",
    "ensure_dialog_dispatcher",
    "run_in_main_thread",
]
