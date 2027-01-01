import threading

import pytest
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtWidgets import QAbstractItemView, QComboBox, QHeaderView, QMenu, QSizePolicy, QSplitter, QTableWidgetItem

from atv_player.api import ApiError, UnauthorizedError
from atv_player.models import AppConfig, HistoryRecord, OpenPlayerRequest, PlayItem, VodItem
from atv_player.ui.browse_page import BrowsePage
from atv_player.ui.history_page import HistoryPage
from atv_player.ui.search_page import SearchPage


class FakeBrowseController:
    def __init__(self, total: int = 0) -> None:
        self.loaded_paths: list[str] = []
        self.load_calls: list[tuple[str, int, int]] = []
        self.total = total

    def load_folder(self, path: str, page: int = 1, size: int = 50):
        self.loaded_paths.append(path)
        self.load_calls.append((path, page, size))
        return [], self.total


class ErroringBrowseController(FakeBrowseController):
    def load_folder(self, path: str, page: int = 1, size: int = 50):
        raise ApiError("加载文件列表超时")


class FakeHistoryController:
    def load_page(self, page: int, size: int):
        return [], 0


class AsyncHistoryPageController:
    def __init__(self) -> None:
        self.load_calls: list[tuple[int, int]] = []
        self.delete_one_calls: list[HistoryRecord] = []
        self.delete_many_calls: list[list[HistoryRecord]] = []
        self.clear_page_calls: list[list[HistoryRecord]] = []
        self._main_thread_id = threading.get_ident()
        self._load_events_by_request: dict[tuple[int, int], list[threading.Event]] = {}
        self._load_results_by_request: dict[tuple[int, int], list[tuple[list[HistoryRecord], int]]] = {}
        self._delete_one_events: list[threading.Event] = []
        self._delete_many_events: list[threading.Event] = []
        self._clear_all_events: list[threading.Event] = []

    def load_page(self, page: int, size: int):
        self.load_calls.append((page, size))
        assert threading.get_ident() != self._main_thread_id
        key = (page, size)
        event = threading.Event()
        self._load_events_by_request.setdefault(key, []).append(event)
        assert event.wait(timeout=5), f"history load for {key!r} was never released"
        results = self._load_results_by_request.get(key)
        if results:
            return results.pop(0)
        return [], 0

    def finish_load(self, page: int, size: int, *, records: list[HistoryRecord], total: int) -> None:
        key = (page, size)
        self._load_results_by_request.setdefault(key, []).append((records, total))
        self._load_events_by_request[key].pop(0).set()

    def delete_one(self, record: HistoryRecord) -> None:
        self.delete_one_calls.append(record)
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._delete_one_events.append(event)
        assert event.wait(timeout=5), "delete_one was never released"

    def finish_delete_one(self) -> None:
        self._delete_one_events.pop(0).set()

    def delete_many(self, records: list[HistoryRecord]) -> None:
        self.delete_many_calls.append(list(records))
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._delete_many_events.append(event)
        assert event.wait(timeout=5), "delete_many was never released"

    def finish_delete_many(self) -> None:
        self._delete_many_events.pop(0).set()

    def clear_page(self, records: list[HistoryRecord]) -> None:
        self.clear_page_calls.append(list(records))
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._clear_all_events.append(event)
        assert event.wait(timeout=5), "clear_page was never released"

    def finish_clear_all(self) -> None:
        self._clear_all_events.pop(0).set()


class FakeSearchController:
    pass


class AsyncSearchController:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._main_thread_id = threading.get_ident()
        self._events_by_keyword: dict[str, list[threading.Event]] = {}
        self._results_by_keyword: dict[str, list[VodItem]] = {}

    def search(self, keyword: str) -> list[VodItem]:
        self.calls.append(keyword)
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._events_by_keyword.setdefault(keyword, []).append(event)
        assert event.wait(timeout=5), f"search for {keyword!r} was never released"
        return self._results_by_keyword.get(keyword, [])

    def finish(self, keyword: str, results: list[VodItem]) -> None:
        self._results_by_keyword[keyword] = results
        self._events_by_keyword[keyword].pop(0).set()


class RecordingSearchController(FakeBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self.search_calls: list[str] = []

    def search(self, keyword: str):
        self.search_calls.append(keyword)
        return []


class RecordingAListSearchController(FakeBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self.alist_calls: list[str] = []

    def search_alist(self, keyword: str):
        self.alist_calls.append(keyword)
        return []


class AsyncBrowseController(FakeBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self._main_thread_id = threading.get_ident()
        self._events_by_request: dict[tuple[str, int, int], list[threading.Event]] = {}
        self._results_by_request: dict[tuple[str, int, int], tuple[list[VodItem], int]] = {}

    def load_folder(self, path: str, page: int = 1, size: int = 50):
        self.loaded_paths.append(path)
        self.load_calls.append((path, page, size))
        assert threading.get_ident() != self._main_thread_id
        key = (path, page, size)
        event = threading.Event()
        self._events_by_request.setdefault(key, []).append(event)
        assert event.wait(timeout=5), f"folder load for {key!r} was never released"
        return self._results_by_request.get(key, ([], 0))

    def finish(self, path: str, *, page: int = 1, size: int = 50, items: list[VodItem], total: int) -> None:
        key = (path, page, size)
        self._results_by_request[key] = (items, total)
        self._events_by_request[key].pop(0).set()


class AsyncOpenController(FakeBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self._main_thread_id = threading.get_ident()
        self._events_by_key: dict[tuple[str, str], list[threading.Event]] = {}
        self._results_by_key: dict[tuple[str, str], list[OpenPlayerRequest]] = {}
        self._errors_by_key: dict[tuple[str, str], list[Exception]] = {}

    def build_request_from_detail(self, vod_id: str):
        return self._wait_for_request(("detail", vod_id), _make_open_request(vod_id, "Detail"))

    def build_request_from_folder_item(self, item, folder_items):
        return self._wait_for_request(("folder", item.vod_id), _make_open_request(item.vod_id, item.vod_name))

    def _wait_for_request(self, key: tuple[str, str], default_request: OpenPlayerRequest):
        self.calls.append(key)
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._events_by_key.setdefault(key, []).append(event)
        assert event.wait(timeout=5), f"open request for {key!r} was never released"
        errors = self._errors_by_key.get(key)
        if errors:
            raise errors.pop(0)
        results = self._results_by_key.get(key)
        if results:
            return results.pop(0)
        return default_request

    def finish(
        self,
        kind: str,
        vod_id: str,
        *,
        request: OpenPlayerRequest | None = None,
        exc: Exception | None = None,
    ) -> None:
        key = (kind, vod_id)
        if request is not None:
            self._results_by_key.setdefault(key, []).append(request)
        if exc is not None:
            self._errors_by_key.setdefault(key, []).append(exc)
        self._events_by_key[key].pop(0).set()


class AsyncResolveController(FakeBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self.resolve_calls: list[str] = []
        self._main_thread_id = threading.get_ident()
        self._events_by_vod_id: dict[str, list[threading.Event]] = {}
        self._paths_by_vod_id: dict[str, list[str]] = {}
        self._errors_by_vod_id: dict[str, list[Exception]] = {}

    def resolve_search_result(self, item: VodItem) -> str:
        self.resolve_calls.append(item.vod_id)
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._events_by_vod_id.setdefault(item.vod_id, []).append(event)
        assert event.wait(timeout=5), f"resolve request for {item.vod_id!r} was never released"
        errors = self._errors_by_vod_id.get(item.vod_id)
        if errors:
            raise errors.pop(0)
        paths = self._paths_by_vod_id.get(item.vod_id)
        if paths:
            return paths.pop(0)
        return f"/resolved/{item.vod_id}"

    def finish_resolve(self, vod_id: str, *, path: str | None = None, exc: Exception | None = None) -> None:
        if path is not None:
            self._paths_by_vod_id.setdefault(vod_id, []).append(path)
        if exc is not None:
            self._errors_by_vod_id.setdefault(vod_id, []).append(exc)
        self._events_by_vod_id[vod_id].pop(0).set()


class AsyncFileActionController(AsyncBrowseController):
    def __init__(self) -> None:
        super().__init__()
        self.rename_calls: list[tuple[VodItem, str]] = []
        self.delete_calls: list[VodItem] = []
        self._rename_events: list[threading.Event] = []
        self._delete_events: list[threading.Event] = []

    def rename_file(self, item: VodItem, name: str) -> None:
        self.rename_calls.append((item, name))
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._rename_events.append(event)
        assert event.wait(timeout=5), "rename_file was never released"

    def finish_rename(self) -> None:
        self._rename_events.pop(0).set()

    def delete_file(self, item: VodItem) -> None:
        self.delete_calls.append(item)
        assert threading.get_ident() != self._main_thread_id
        event = threading.Event()
        self._delete_events.append(event)
        assert event.wait(timeout=5), "delete_file was never released"

    def finish_delete(self) -> None:
        self._delete_events.pop(0).set()


def _make_open_request(vod_id: str, vod_name: str) -> OpenPlayerRequest:
    return OpenPlayerRequest(
        vod=VodItem(vod_id=vod_id, vod_name=vod_name),
        playlist=[PlayItem(title="Episode 1", url="", vod_id=f"{vod_id}-ep-1")],
        clicked_index=0,
        source_mode="detail",
        source_vod_id=vod_id,
    )


def _wait_for_folder_load(qtbot, controller: FakeBrowseController, path: str, page: int = 1, size: int = 50) -> None:
    qtbot.waitUntil(lambda: (path, page, size) in controller.load_calls, timeout=1000)


def _wait_for_folder_result(
    qtbot,
    page: BrowsePage,
    controller: FakeBrowseController,
    path: str,
    page_number: int = 1,
    size: int = 50,
) -> None:
    _wait_for_folder_load(qtbot, controller, path, page_number, size)
    qtbot.waitUntil(
        lambda: page._page_state_by_path.get(path) == (page_number, size) and page.total_items == controller.total,
        timeout=1000,
    )


def _wait_for_open_call(qtbot, controller: AsyncOpenController, kind: str, vod_id: str) -> None:
    qtbot.waitUntil(lambda: (kind, vod_id) in controller.calls, timeout=1000)


def _wait_for_resolve_call(qtbot, controller: AsyncResolveController, vod_id: str) -> None:
    qtbot.waitUntil(lambda: vod_id in controller.resolve_calls, timeout=1000)


def _wait_for_history_load(qtbot, controller: AsyncHistoryPageController, page: int, size: int) -> None:
    qtbot.waitUntil(lambda: (page, size) in controller.load_calls, timeout=1000)


def test_browse_page_uses_split_view_for_search_and_file_list(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    assert isinstance(page.content_splitter, QSplitter)
    assert page.content_splitter.orientation() == Qt.Orientation.Horizontal
    assert page.content_splitter.indexOf(page.search_panel) == 0
    assert page.content_splitter.indexOf(page.file_panel) == 1
    assert page.results_table.columnCount() == 2
    assert page.table.columnCount() == 6


def test_browse_page_hides_search_results_panel_when_empty(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.show()

    assert page.search_panel.isHidden() is True
    assert page.filter_combo.isHidden() is True
    assert page.clear_button.isHidden() is True


def test_browse_page_shows_search_results_panel_at_one_quarter_width(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.resize(1200, 800)
    page.show()

    page._show_search_results_panel()

    left, right = page.content_splitter.sizes()
    assert 200 <= left <= 400
    assert right > left


def test_search_page_centers_content_container(qtbot) -> None:
    page = SearchPage(FakeSearchController())
    qtbot.addWidget(page)
    page.resize(2000, 900)
    page.show()
    qtbot.wait(50)

    container_center = page.content_container.geometry().center().x()
    page_center = page.rect().center().x()

    assert abs(container_center - page_center) <= 5


def test_browse_page_centers_content_container(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.resize(2200, 1000)
    page.show()
    qtbot.wait(50)

    container_center = page.content_container.geometry().center().x()
    page_center = page.rect().center().x()

    assert abs(container_center - page_center) <= 5


def test_history_page_centers_content_container(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)
    page.resize(2200, 1000)
    page.show()
    qtbot.wait(50)

    container_center = page.content_container.geometry().center().x()
    page_center = page.rect().center().x()

    assert abs(container_center - page_center) <= 5


def test_history_page_exposes_refresh_button(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)

    assert page.refresh_button.text() == "刷新"


def test_browse_page_persists_and_restores_content_splitter_state(qtbot) -> None:
    saved = {"count": 0}
    config = AppConfig()
    page = BrowsePage(FakeBrowseController(), config=config, save_config=lambda: saved.__setitem__("count", saved["count"] + 1))
    qtbot.addWidget(page)
    page.resize(1400, 900)
    page.show()

    page._show_search_results_panel()
    page.content_splitter.setSizes([320, 880])
    page._persist_content_splitter_state()

    assert config.browse_content_splitter_state is not None
    assert saved["count"] >= 1

    restored = BrowsePage(FakeBrowseController(), config=config, save_config=lambda: None)
    qtbot.addWidget(restored)
    restored.resize(1400, 900)
    restored.show()
    restored._show_search_results_panel()

    assert restored.content_splitter.saveState() == QByteArray(config.browse_content_splitter_state)


def test_browse_page_search_keyword_sets_input_and_starts_search(qtbot) -> None:
    controller = RecordingSearchController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.search_keyword("霸王别姬")

    assert controller.search_calls == ["霸王别姬"]
    assert page.keyword_edit.text() == "霸王别姬"


def test_browse_page_alist_search_button_invokes_controller_search_alist(qtbot) -> None:
    controller = RecordingAListSearchController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.alist_keyword_edit.setText("疑犯追踪")
    page.alist_search_button.click()

    qtbot.waitUntil(lambda: controller.alist_calls == ["疑犯追踪"], timeout=1000)
    assert page._result_source == "alist"


def test_browse_page_alist_result_opens_detail_for_playback(qtbot) -> None:
    controller = AsyncOpenController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page._result_source = "alist"
    page._results = [VodItem(vod_id="40$abc$1", vod_name="疑犯追踪")]
    page._filtered_results = list(page._results)

    opened: list[OpenPlayerRequest] = []
    page.open_requested.connect(opened.append)

    page._open_search_result(0, 0)
    _wait_for_open_call(qtbot, controller, "detail", "40$abc$1")
    controller.finish("detail", "40$abc$1")

    qtbot.waitUntil(lambda: len(opened) == 1, timeout=1000)
    assert opened[0].source_vod_id == "40$abc$1"


def test_tables_are_read_only(qtbot) -> None:
    browse_page = BrowsePage(FakeBrowseController())
    history_page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(browse_page)
    qtbot.addWidget(history_page)

    assert browse_page.results_table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    assert browse_page.table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    assert history_page.table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers


def test_browse_page_breadcrumb_click_loads_target_folder(qtbot) -> None:
    controller = FakeBrowseController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.load_path("/电影/国产/动作")
    _wait_for_folder_result(qtbot, page, controller, "/电影/国产/动作")

    assert [button.text() for button in page.breadcrumb_buttons] == ["🏠首页", "电影", "国产", "动作"]

    controller.loaded_paths.clear()
    controller.load_calls.clear()
    page.breadcrumb_buttons[2].click()

    assert controller.loaded_paths == ["/电影/国产"]
    assert controller.load_calls == [("/电影/国产", 1, 50)]


def test_browse_page_shows_folder_timeout_in_breadcrumb_status(qtbot) -> None:
    page = BrowsePage(ErroringBrowseController())
    qtbot.addWidget(page)

    page.load_path("/电影")
    qtbot.waitUntil(
        lambda: page.breadcrumb_layout.count() > 0
        and page.breadcrumb_layout.itemAt(0).widget() is not None
        and page.breadcrumb_layout.itemAt(0).widget().text() == "/电影 | 加载文件列表超时",
        timeout=1000,
    )

    status_widget = page.breadcrumb_layout.itemAt(0).widget()
    assert status_widget.text() == "/电影 | 加载文件列表超时"
    assert page.table.rowCount() == 0


def test_browse_page_loads_folders_outside_the_main_thread(qtbot) -> None:
    controller = AsyncBrowseController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.load_path("/电影")

    _wait_for_folder_load(qtbot, controller, "/电影")
    controller.finish("/电影", items=[VodItem(vod_id="movie-1", vod_name="电影A", type=2)], total=1)

    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=1000)

    assert page.table.item(0, 1).text() == "电影A"
    assert page.current_path == "/电影"


def test_browse_page_uses_latest_async_folder_result(qtbot) -> None:
    controller = AsyncBrowseController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.load_path("/电影")
    _wait_for_folder_load(qtbot, controller, "/电影")

    page.load_path("/剧集")
    _wait_for_folder_load(qtbot, controller, "/剧集")

    controller.finish("/剧集", items=[VodItem(vod_id="show-1", vod_name="剧集B", type=2)], total=1)
    qtbot.waitUntil(lambda: page.table.rowCount() == 1 and page.table.item(0, 1).text() == "剧集B", timeout=1000)

    controller.finish("/电影", items=[VodItem(vod_id="movie-1", vod_name="电影A", type=2)], total=1)
    qtbot.wait(100)

    assert page.table.item(0, 1).text() == "剧集B"
    assert page.current_path == "/剧集"


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_browse_page_ignores_async_folder_result_after_widget_deletion(qtbot) -> None:
    controller = AsyncBrowseController()
    page = BrowsePage(controller)
    destroyed = {"count": 0}
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))

    page.load_path("/电影")
    _wait_for_folder_load(qtbot, controller, "/电影")

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish("/电影", items=[VodItem(vod_id="movie-1", vod_name="电影A", type=2)], total=1)
    qtbot.wait(100)

    assert destroyed["count"] == 1


def test_browse_page_shows_size_dbid_and_rating_columns(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    page._populate_table(
        [
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Episode 1",
                "vod_time": "2026-04-14",
                "vod_remarks": "1.4 GB",
                "dbid": 123456,
            })(),
            type("Item", (), {
                "type": 1,
                "vod_tag": "folder",
                "vod_name": "Movie Folder",
                "vod_time": "2026-04-14",
                "vod_remarks": "8.6",
                "dbid": 654321,
            })(),
        ]
    )

    assert page.table.horizontalHeaderItem(2).text() == "大小"
    assert page.table.horizontalHeaderItem(3).text() == "豆瓣ID"
    assert page.table.horizontalHeaderItem(4).text() == "评分"
    assert page.table.item(0, 2).text() == "1.4 GB"
    assert page.table.item(0, 3).text() == "123456"
    assert page.table.item(0, 4).text() == ""
    assert page.table.item(1, 2).text() == "-"
    assert page.table.item(1, 3).text() == "654321"
    assert page.table.item(1, 4).text() == "8.6"
    assert page.table.item(0, 1).toolTip() == "Episode 1"
    assert page.table.item(1, 1).toolTip() == "Movie Folder"


def test_browse_page_exposes_rename_and_delete_file_actions(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    assert page.rename_file_button.text() == "重命名"
    assert page.delete_file_button.text() == "删除"
    assert page.rename_file_button.isEnabled() is False
    assert page.delete_file_button.isEnabled() is False


def test_browse_page_enables_file_actions_for_non_playlist_selection(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    page._populate_table(
        [
            VodItem(vod_id="1$91483$1", vod_name="Episode 1", type=2),
            VodItem(vod_id="playlist", vod_name="Playlist", type=9),
        ]
    )

    page.table.selectRow(0)
    assert page.rename_file_button.isEnabled() is True
    assert page.delete_file_button.isEnabled() is True


def test_browse_page_video_context_menu_shows_favorite_toggle(qtbot) -> None:
    toggles: list[str] = []

    class Controller(FakeBrowseController):
        def load_folder(self, path: str, page: int = 1, size: int = 50):
            return [VodItem(vod_id="detail-1", vod_name="庆余年", type=2, path="/庆余年")], 1

    page = BrowsePage(Controller())
    page.set_favorite_handlers(
        is_favorited=lambda item: False,
        toggle_favorite=lambda item: toggles.append(item.vod_id),
    )
    qtbot.addWidget(page)
    page.load_path("/")
    qtbot.waitUntil(lambda: page.table.rowCount() == 1)

    menu = page._build_item_context_menu(0)

    assert isinstance(menu, QMenu)
    assert [action.text() for action in menu.actions()] == ["加入收藏"]

    page.set_favorite_handlers(
        is_favorited=lambda item: item.vod_id == "detail-1",
        toggle_favorite=lambda item: toggles.append(item.vod_id),
    )
    menu = page._build_item_context_menu(0)

    assert [action.text() for action in menu.actions()] == ["取消收藏"]
    menu.actions()[0].trigger()
    assert toggles == ["detail-1"]

    page.table.selectRow(1)
    assert page.rename_file_button.isEnabled() is False
    assert page.delete_file_button.isEnabled() is False


def test_browse_page_renames_selected_file_outside_main_thread_and_refreshes(qtbot, monkeypatch) -> None:
    controller = AsyncFileActionController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.current_path = "/电影"
    item = VodItem(vod_id="1$91483$1", vod_name="旧名.mkv", type=2)
    page._populate_table([item])
    page.table.selectRow(0)
    monkeypatch.setattr(page, "_prompt_rename_file", lambda selected: "新名.mkv")

    page._rename_selected_file()

    qtbot.waitUntil(lambda: len(controller.rename_calls) == 1, timeout=1000)
    assert controller.rename_calls[0] == (item, "新名.mkv")

    controller.finish_rename()
    _wait_for_folder_load(qtbot, controller, "/电影")
    controller.finish("/电影", items=[], total=0)
    qtbot.waitUntil(lambda: page.table.rowCount() == 0, timeout=1000)


def test_browse_page_deletes_selected_file_outside_main_thread_and_refreshes(qtbot, monkeypatch) -> None:
    controller = AsyncFileActionController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.current_path = "/电影"
    item = VodItem(vod_id="1$91483$1", vod_name="旧名.mkv", type=2)
    page._populate_table([item])
    page.table.selectRow(0)
    monkeypatch.setattr(page, "_confirm_delete_file", lambda selected: True)

    page._delete_selected_file()

    qtbot.waitUntil(lambda: controller.delete_calls == [item], timeout=1000)
    controller.finish_delete()
    _wait_for_folder_load(qtbot, controller, "/电影")
    controller.finish("/电影", items=[], total=0)
    qtbot.waitUntil(lambda: page.table.rowCount() == 0, timeout=1000)


def test_main_text_columns_stretch_and_other_columns_fit_content(qtbot) -> None:
    browse_page = BrowsePage(FakeBrowseController())
    history_page = HistoryPage(FakeHistoryController())
    search_page = SearchPage(FakeSearchController())
    qtbot.addWidget(browse_page)
    qtbot.addWidget(history_page)
    qtbot.addWidget(search_page)

    browse_results_header = browse_page.results_table.horizontalHeader()
    assert browse_results_header.sectionResizeMode(0) == QHeaderView.ResizeMode.ResizeToContents
    assert browse_results_header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch

    browse_files_header = browse_page.table.horizontalHeader()
    assert browse_files_header.sectionResizeMode(0) == QHeaderView.ResizeMode.ResizeToContents
    assert browse_files_header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
    assert browse_files_header.sectionResizeMode(2) == QHeaderView.ResizeMode.ResizeToContents
    assert browse_files_header.sectionResizeMode(3) == QHeaderView.ResizeMode.ResizeToContents
    assert browse_files_header.sectionResizeMode(4) == QHeaderView.ResizeMode.ResizeToContents
    assert browse_files_header.sectionResizeMode(5) == QHeaderView.ResizeMode.ResizeToContents

    history_header = history_page.table.horizontalHeader()
    assert history_header.sectionResizeMode(0) == QHeaderView.ResizeMode.Stretch
    assert history_header.sectionResizeMode(1) == QHeaderView.ResizeMode.ResizeToContents
    assert history_header.sectionResizeMode(2) == QHeaderView.ResizeMode.ResizeToContents
    assert history_header.sectionResizeMode(3) == QHeaderView.ResizeMode.ResizeToContents
    assert history_header.sectionResizeMode(4) == QHeaderView.ResizeMode.ResizeToContents

    search_header = search_page.results_table.horizontalHeader()
    assert search_header.sectionResizeMode(0) == QHeaderView.ResizeMode.ResizeToContents
    assert search_header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch


def test_search_results_tables_show_source_channel_time_and_name_columns(qtbot) -> None:
    browse_page = BrowsePage(FakeBrowseController())
    search_page = SearchPage(FakeSearchController())
    qtbot.addWidget(browse_page)
    qtbot.addWidget(search_page)

    expected_headers = ["来源", "名称"]

    assert [browse_page.results_table.horizontalHeaderItem(index).text() for index in range(2)] == expected_headers
    assert [search_page.results_table.horizontalHeaderItem(index).text() for index in range(2)] == expected_headers


def test_history_page_formats_episode_progress_time_and_source(qtbot) -> None:
    class Controller:
        def load_page(self, page: int, size: int):
            return [
                HistoryRecord(
                    id=1,
                    key="movie-1",
                    vod_name="Movie",
                    vod_pic="pic",
                    vod_remarks="Episode 2",
                    episode=1,
                    episode_url="2.m3u8",
                    position=90000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=1713168000000,
                    source_kind="spider_plugin",
                    source_plugin_id=7,
                    source_plugin_name="红果短剧",
                )
            ], 1

    page = HistoryPage(Controller())
    qtbot.addWidget(page)

    page.load_history()
    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=1000)

    assert page.table.columnCount() == 6
    assert page.table.horizontalHeaderItem(1).text() == "集数"
    assert page.table.item(0, 1).text() == "2"
    assert page.table.item(0, 3).text() == "01:30"
    assert page.table.item(0, 4).text() != "1713168000000"
    assert ":" in page.table.item(0, 4).text()
    assert page.table.horizontalHeaderItem(5).text() == "来源"
    assert page.table.item(0, 5).text() == "红果短剧"


def test_browse_page_handles_open_errors_without_missing_widget_crash(qtbot) -> None:
    class Controller(FakeBrowseController):
        def build_request_from_detail(self, vod_id: str):
            raise ApiError("detail failed")

    page = BrowsePage(Controller())
    qtbot.addWidget(page)
    page.current_items = [type("Item", (), {"type": 9, "vod_id": "movie-1"})()]
    page.current_path = "/Movies"

    page._handle_open(0, 0)

    qtbot.waitUntil(
        lambda: page.breadcrumb_layout.count() > 0 and page.breadcrumb_layout.itemAt(0).widget() is not None,
        timeout=1000,
    )
    breadcrumb_label = page.breadcrumb_layout.itemAt(0).widget()
    assert breadcrumb_label.text() == "/Movies | detail failed"


def test_search_filter_options_cover_web_drive_types(qtbot) -> None:
    browse_page = BrowsePage(FakeBrowseController())
    search_page = SearchPage(FakeSearchController())
    qtbot.addWidget(browse_page)
    qtbot.addWidget(search_page)

    expected_values = {"", "0", "1", "2", "3", "5", "6", "7", "8", "9", "10", "12", "magnet", "ed2k", "video"}

    browse_values = {browse_page.filter_combo.itemData(index) for index in range(browse_page.filter_combo.count())}
    search_values = {search_page.filter_combo.itemData(index) for index in range(search_page.filter_combo.count())}

    assert browse_values == expected_values
    assert search_values == expected_values


def test_search_filter_options_show_pure_drive_names(qtbot) -> None:
    browse_page = BrowsePage(FakeBrowseController())
    search_page = SearchPage(FakeSearchController())
    qtbot.addWidget(browse_page)
    qtbot.addWidget(search_page)

    expected_labels = ["全部", "百度", "天翼", "夸克", "UC", "阿里", "115", "123", "迅雷", "移动", "PikPak", "光鸭", "磁力", "电驴", "视频"]

    browse_labels = [browse_page.filter_combo.itemText(index) for index in range(browse_page.filter_combo.count())]
    search_labels = [search_page.filter_combo.itemText(index) for index in range(search_page.filter_combo.count())]

    assert browse_labels == expected_labels
    assert search_labels == expected_labels


def test_search_page_allows_empty_keyword_and_shows_loading_until_worker_finishes(qtbot) -> None:
    controller = AsyncSearchController()
    page = SearchPage(controller)
    qtbot.addWidget(page)

    page.keyword_edit.setText("")
    page.search()

    qtbot.waitUntil(lambda: controller.calls == [""], timeout=1000)

    assert page.status_label.text() == "搜索中..."
    assert page.keyword_edit.isEnabled() is False
    assert page.search_button.isEnabled() is False
    assert page.filter_combo.isEnabled() is False
    assert page.clear_button.isEnabled() is False

    controller.finish(
        "",
        [VodItem(vod_id="1", vod_name="全集", type_name="阿里", vod_play_from="频道A", vod_time="2026-04-15")],
    )

    qtbot.waitUntil(lambda: page.status_label.text() == "1 条结果", timeout=1000)

    assert page.results_table.rowCount() == 1
    assert page.results_table.item(0, 0).text() == "阿里"
    assert page.results_table.item(0, 1).text() == "全集"
    assert page.results_table.item(0, 1).toolTip() == "全集"
    assert page.keyword_edit.isEnabled() is True
    assert page.search_button.isEnabled() is True
    assert page.filter_combo.isEnabled() is True
    assert page.clear_button.isEnabled() is True


def test_search_page_clear_results_clears_keyword(qtbot) -> None:
    page = SearchPage(FakeSearchController())
    qtbot.addWidget(page)

    page.keyword_edit.setText("霸王别姬")
    page._results = [VodItem(vod_id="1", vod_name="全集", type_name="阿里")]
    page._filtered_results = list(page._results)
    page.results_table.setRowCount(1)
    page.status_label.setText("1 条结果")

    page.clear_results()

    assert page.keyword_edit.text() == ""
    assert page.results_table.rowCount() == 0
    assert page.status_label.text() == ""


def test_search_page_clear_results_resets_drive_filter(qtbot) -> None:
    page = SearchPage(FakeSearchController())
    qtbot.addWidget(page)

    page.filter_combo.setCurrentIndex(page.filter_combo.findData("10"))
    page.keyword_edit.setText("霸王别姬")
    page._results = [VodItem(vod_id="1", vod_name="全集", type_name="百度", share_type="10")]
    page._filtered_results = list(page._results)
    page.results_table.setRowCount(1)
    page.status_label.setText("1 条结果")

    page.clear_results()

    assert page.filter_combo.currentData() == ""


def test_search_page_updates_status_count_after_filtering(qtbot) -> None:
    page = SearchPage(FakeSearchController())
    qtbot.addWidget(page)

    page._results = [
        VodItem(vod_id="1", vod_name="阿里资源", type_name="阿里", share_type="0"),
        VodItem(vod_id="2", vod_name="百度资源", type_name="百度", share_type="10"),
    ]
    page._apply_filter()

    assert page.status_label.text() == "2 条结果"

    ali_index = next(index for index in range(page.filter_combo.count()) if page.filter_combo.itemText(index) == "阿里")
    page.filter_combo.setCurrentIndex(ali_index)

    assert page.results_table.rowCount() == 1
    assert page.status_label.text() == "1 条结果"


def test_search_page_clears_loading_status_after_unauthorized(qtbot) -> None:
    class Controller:
        def search(self, keyword: str):
            raise UnauthorizedError("登录已失效")

    page = SearchPage(Controller())
    qtbot.addWidget(page)
    unauthorized = []
    page.unauthorized.connect(lambda: unauthorized.append(True))
    page.keyword_edit.setText("霸王别姬")

    page.search()

    qtbot.waitUntil(lambda: unauthorized == [True], timeout=1000)

    assert page.keyword_edit.isEnabled() is True
    assert page.search_button.isEnabled() is True
    assert page.filter_combo.isEnabled() is True
    assert page.clear_button.isEnabled() is True
    assert page.status_label.text() == ""


def test_search_page_resolves_selected_result_outside_main_thread(qtbot) -> None:
    controller = AsyncResolveController()
    page = SearchPage(controller)
    qtbot.addWidget(page)

    page._results = [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")]
    page._filtered_results = list(page._results)
    page._apply_filter()

    browsed: list[str] = []
    page.browse_requested.connect(browsed.append)

    page._open_selected(0, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-1")
    controller.finish_resolve("movie-1", path="/movies/1")

    qtbot.waitUntil(lambda: browsed == ["/movies/1"], timeout=1000)
    assert page.status_label.text() != "打开失败"


def test_search_page_uses_latest_async_resolve_result(qtbot) -> None:
    controller = AsyncResolveController()
    page = SearchPage(controller)
    qtbot.addWidget(page)

    page._results = [
        VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里"),
        VodItem(vod_id="movie-2", vod_name="电影2", type_name="阿里"),
    ]
    page._filtered_results = list(page._results)
    page._apply_filter()

    browsed: list[str] = []
    page.browse_requested.connect(browsed.append)

    page._open_selected(0, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-1")

    page._open_selected(1, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-2")

    controller.finish_resolve("movie-2", path="/movies/2")
    qtbot.waitUntil(lambda: browsed == ["/movies/2"], timeout=1000)

    controller.finish_resolve("movie-1", path="/movies/1")
    qtbot.wait(100)

    assert browsed == ["/movies/2"]


def test_search_page_shows_latest_async_resolve_error(qtbot) -> None:
    controller = AsyncResolveController()
    page = SearchPage(controller)
    qtbot.addWidget(page)

    page._results = [VodItem(vod_id="broken", vod_name="坏结果", type_name="阿里")]
    page._filtered_results = list(page._results)
    page._apply_filter()

    page._open_selected(0, 0)
    _wait_for_resolve_call(qtbot, controller, "broken")
    controller.finish_resolve("broken", exc=ApiError("打开失败"))

    qtbot.waitUntil(lambda: page.status_label.text() == "打开失败", timeout=1000)


def test_search_page_restores_result_count_after_resolve_unauthorized(qtbot) -> None:
    class Controller:
        def resolve_search_result(self, item: VodItem) -> str:
            raise UnauthorizedError("登录已失效")

    page = SearchPage(Controller())
    qtbot.addWidget(page)
    unauthorized = []
    page.unauthorized.connect(lambda: unauthorized.append(True))
    page._results = [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")]
    page._filtered_results = list(page._results)
    page._apply_filter()

    page._open_selected(0, 0)

    qtbot.waitUntil(lambda: unauthorized == [True], timeout=1000)

    assert page.status_label.text() == "1 条结果"


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_search_page_ignores_async_search_result_after_widget_deletion(qtbot) -> None:
    controller = AsyncSearchController()
    page = SearchPage(controller)
    destroyed = {"count": 0}
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))

    page.keyword_edit.setText("霸王别姬")
    page.search()
    qtbot.waitUntil(lambda: controller.calls == ["霸王别姬"], timeout=1000)

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish("霸王别姬", [VodItem(vod_id="1", vod_name="全集", type_name="阿里")])
    qtbot.wait(100)

    assert destroyed["count"] == 1


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_search_page_ignores_async_resolve_result_after_widget_deletion(qtbot) -> None:
    controller = AsyncResolveController()
    page = SearchPage(controller)
    destroyed = {"count": 0}
    browsed: list[str] = []
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))
    page.browse_requested.connect(browsed.append)

    page._results = [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")]
    page._filtered_results = list(page._results)
    page._apply_filter()
    page._open_selected(0, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-1")

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish_resolve("movie-1", path="/movies/1")
    qtbot.wait(100)

    assert destroyed["count"] == 1
    assert browsed == []


def test_browse_page_allows_empty_keyword_and_displays_loading_during_async_search(qtbot) -> None:
    controller = AsyncSearchController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page.keyword_edit.setText("")
    page.search()

    qtbot.waitUntil(lambda: controller.calls == [""], timeout=1000)

    assert page.search_panel.isHidden() is False
    assert page.status_label.isHidden() is False
    assert page.status_label.text() == "搜索中..."
    assert page.keyword_edit.isEnabled() is False
    assert page.search_button.isEnabled() is False
    assert page.filter_combo.isEnabled() is False
    assert page.clear_button.isEnabled() is False

    controller.finish(
        "",
        [VodItem(vod_id="1", vod_name="全集", type_name="阿里", vod_play_from="频道A", vod_time="2026-04-15")],
    )

    qtbot.waitUntil(lambda: page.status_label.text() == "1 条结果", timeout=1000)

    assert page.results_table.rowCount() == 1
    assert page.results_table.item(0, 0).text() == "阿里"
    assert page.results_table.item(0, 1).text() == "全集"
    assert page.results_table.item(0, 1).toolTip() == "全集"
    assert page.keyword_edit.isEnabled() is True
    assert page.search_button.isEnabled() is True
    assert page.filter_combo.isEnabled() is True
    assert page.clear_button.isEnabled() is True


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_browse_page_ignores_async_search_result_after_widget_deletion(qtbot) -> None:
    controller = AsyncSearchController()
    page = BrowsePage(controller)
    destroyed = {"count": 0}
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))

    page.keyword_edit.setText("霸王别姬")
    page.search()
    qtbot.waitUntil(lambda: controller.calls == ["霸王别姬"], timeout=1000)

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish("霸王别姬", [VodItem(vod_id="1", vod_name="全集", type_name="阿里")])
    qtbot.wait(100)

    assert destroyed["count"] == 1


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_browse_page_ignores_async_resolve_result_after_widget_deletion(qtbot) -> None:
    controller = AsyncResolveController()
    page = BrowsePage(controller)
    destroyed = {"count": 0}
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))

    page._search_request_id = 1
    page._handle_search_succeeded(1, [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")])
    page._open_search_result(0, 0)
    qtbot.waitUntil(lambda: controller.resolve_calls == ["movie-1"], timeout=1000)

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish_resolve("movie-1", path="/movies/1")
    qtbot.wait(100)

    assert destroyed["count"] == 1


def test_browse_page_clear_results_clears_keyword(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.show()

    page.keyword_edit.setText("霸王别姬")
    page._search_request_id = 1
    page._handle_search_succeeded(1, [VodItem(vod_id="1", vod_name="全集", type_name="阿里")])

    page.clear_results()

    assert page.keyword_edit.text() == ""
    assert page.results_table.rowCount() == 0
    assert page.status_label.text() == ""
    assert page.search_panel.isHidden() is True


def test_browse_page_clear_results_resets_drive_filter(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.show()

    page.filter_combo.setCurrentIndex(page.filter_combo.findData("10"))
    page.keyword_edit.setText("霸王别姬")
    page._search_request_id = 1
    page._handle_search_succeeded(
        1,
        [VodItem(vod_id="1", vod_name="全集", share_type="10", type_name="百度", vod_play_from="频道A", vod_time="2026-04-15")],
    )

    page.clear_results()

    assert page.filter_combo.currentData() == ""


def test_browse_page_keeps_search_panel_visible_when_filter_has_no_matches(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)
    page.show()
    page._search_request_id = 1

    page._handle_search_succeeded(
        1,
        [VodItem(vod_id="1", vod_name="全集", share_type="0", type_name="阿里", vod_play_from="频道A", vod_time="2026-04-15")],
    )

    assert page.results_table.rowCount() == 1
    assert page.search_panel.isHidden() is False
    assert page.filter_combo.isHidden() is False

    page.filter_combo.setCurrentIndex(page.filter_combo.findData("10"))

    assert page.results_table.rowCount() == 0
    assert page.search_panel.isHidden() is False
    assert page.filter_combo.isHidden() is False
    assert page.status_label.text() == "0 条结果"

    page.filter_combo.setCurrentIndex(page.filter_combo.findData(""))

    assert page.results_table.rowCount() == 1
    assert page.search_panel.isHidden() is False
    assert page.filter_combo.isHidden() is False
    assert page.status_label.text() == "1 条结果"


def test_browse_page_clears_loading_status_after_unauthorized(qtbot) -> None:
    class Controller(FakeBrowseController):
        def search(self, keyword: str):
            raise UnauthorizedError("登录已失效")

    page = BrowsePage(Controller())
    qtbot.addWidget(page)
    page.show()
    unauthorized = []
    page.unauthorized.connect(lambda: unauthorized.append(True))
    page.keyword_edit.setText("霸王别姬")

    page.search()

    qtbot.waitUntil(lambda: unauthorized == [True], timeout=1000)

    assert page.keyword_edit.isEnabled() is True
    assert page.search_button.isEnabled() is True
    assert page.filter_combo.isEnabled() is True
    assert page.clear_button.isEnabled() is True
    assert page.status_label.text() == ""


def test_browse_page_uses_latest_async_search_result(qtbot) -> None:
    controller = AsyncSearchController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.keyword_edit.setText("旧结果")
    page.search()
    qtbot.waitUntil(lambda: controller.calls == ["旧结果"], timeout=1000)

    page.keyword_edit.setText("新结果")
    page.search()
    qtbot.waitUntil(lambda: controller.calls == ["旧结果", "新结果"], timeout=1000)

    controller.finish(
        "新结果",
        [VodItem(vod_id="2", vod_name="新的", type_name="阿里", vod_play_from="频道B", vod_time="2026-04-16")],
    )
    qtbot.waitUntil(lambda: page.status_label.text() == "1 条结果", timeout=1000)
    assert page.results_table.item(0, 1).text() == "新的"
    assert page.results_table.item(0, 1).toolTip() == "新的"

    controller.finish(
        "旧结果",
        [VodItem(vod_id="1", vod_name="旧的", type_name="阿里", vod_play_from="频道A", vod_time="2026-04-15")],
    )
    qtbot.wait(100)

    assert page.results_table.item(0, 1).text() == "新的"
    assert page.results_table.item(0, 1).toolTip() == "新的"


def test_browse_page_resolves_search_result_outside_main_thread(qtbot) -> None:
    controller = AsyncResolveController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page._search_request_id = 1
    page._handle_search_succeeded(1, [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")])

    page._open_search_result(0, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-1")
    controller.finish_resolve("movie-1", path="/movies/1")

    qtbot.waitUntil(lambda: page.current_path == "/movies/1", timeout=1000)


def test_browse_page_restores_result_count_after_resolve_unauthorized(qtbot) -> None:
    class Controller(FakeBrowseController):
        def resolve_search_result(self, item: VodItem) -> str:
            raise UnauthorizedError("登录已失效")

    page = BrowsePage(Controller())
    qtbot.addWidget(page)
    page.show()
    unauthorized = []
    page.unauthorized.connect(lambda: unauthorized.append(True))
    page._search_request_id = 1
    page._handle_search_succeeded(1, [VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里")])

    page._open_search_result(0, 0)

    qtbot.waitUntil(lambda: unauthorized == [True], timeout=1000)

    assert page.status_label.text() == "1 条结果"


def test_browse_page_uses_latest_async_search_result_resolution(qtbot) -> None:
    controller = AsyncResolveController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    page._search_request_id = 1
    page._handle_search_succeeded(
        1,
        [
            VodItem(vod_id="movie-1", vod_name="电影1", type_name="阿里"),
            VodItem(vod_id="movie-2", vod_name="电影2", type_name="阿里"),
        ],
    )

    page._open_search_result(0, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-1")

    page._open_search_result(1, 0)
    _wait_for_resolve_call(qtbot, controller, "movie-2")

    controller.finish_resolve("movie-2", path="/movies/2")
    qtbot.waitUntil(lambda: page.current_path == "/movies/2", timeout=1000)

    controller.finish_resolve("movie-1", path="/movies/1")
    qtbot.wait(100)

    assert page.current_path == "/movies/2"


def test_browse_page_loads_selected_page_and_page_size(qtbot) -> None:
    controller = FakeBrowseController(total=120)
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影", 1, 30)
    controller.load_calls.clear()

    page.next_page()
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 30)

    assert controller.load_calls[-1] == ("/电影", 2, 30)
    assert page.page_label.text() == "第 2 / 4 页"


def test_browse_page_resets_to_first_page_for_new_path(qtbot) -> None:
    controller = FakeBrowseController(total=120)
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影")
    page.next_page()
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 50)
    page.load_path("/剧集")
    _wait_for_folder_result(qtbot, page, controller, "/剧集", 1, 50)

    assert controller.load_calls[-1] == ("/剧集", 1, 50)
    assert page.current_page == 1


def test_browse_page_remembers_page_state_per_path(qtbot) -> None:
    controller = FakeBrowseController(total=120)
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影", 1, 30)
    page.next_page()
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 30)
    page.load_path("/剧集")
    _wait_for_folder_result(qtbot, page, controller, "/剧集", 1, 30)
    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 30)

    assert controller.load_calls[-1] == ("/电影", 2, 30)
    assert page.current_page == 2
    assert page.page_size == 30


def test_browse_page_disables_prev_and_next_when_unavailable(qtbot) -> None:
    controller = FakeBrowseController(total=30)
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影", 1, 30)

    assert page.prev_page_button.isEnabled() is False
    assert page.next_page_button.isEnabled() is False


def test_history_page_loads_selected_page_and_page_size(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def load_page(self, page: int, size: int):
            self.calls.append((page, size))
            return [], 120

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    qtbot.waitUntil(
        lambda: bool(controller.calls) and controller.calls[-1] == (1, 30) and page.page_label.text() == "第 1 / 4 页",
        timeout=1000,
    )
    controller.calls.clear()

    page.next_page()

    qtbot.waitUntil(
        lambda: bool(controller.calls) and controller.calls[-1] == (2, 30) and page.page_label.text() == "第 2 / 4 页",
        timeout=1000,
    )


def test_history_page_disables_prev_and_next_when_unavailable(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def load_page(self, page: int, size: int):
            self.calls.append((page, size))
            return [], 20

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("20")

    qtbot.waitUntil(
        lambda: controller.calls == [(1, 20)]
        and page.total_items == 20
        and page.page_label.text() == "第 1 / 1 页"
        and page.prev_page_button.isEnabled() is False
        and page.next_page_button.isEnabled() is False,
        timeout=1000,
    )


def test_history_page_disables_delete_without_selection(qtbot) -> None:
    page = HistoryPage(FakeHistoryController(), view_mode="table")
    qtbot.addWidget(page)
    page.records = [
        HistoryRecord(
            id=1,
            key="movie-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
        )
    ]
    page.table.setRowCount(1)
    page.table.setItem(0, 0, QTableWidgetItem("Movie"))

    assert page.delete_button.isEnabled() is False

    page.table.selectRow(0)
    assert page.delete_button.isEnabled() is True

    page.table.clearSelection()
    assert page.delete_button.isEnabled() is False


def test_history_page_disables_clear_without_records(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)

    assert page.clear_button.isEnabled() is False

    page.records = [
        HistoryRecord(
            id=1,
            key="movie-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
        )
    ]
    page.table.setRowCount(1)
    page.table.setItem(0, 0, QTableWidgetItem("Movie"))
    page._sync_action_state()

    assert page.clear_button.isEnabled() is True

    page.records = []
    page.table.setRowCount(0)
    page._sync_action_state()

    assert page.clear_button.isEnabled() is False


def test_history_page_delete_reloads_previous_page_when_last_page_becomes_empty(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []
            self.records = {
                2: [
                    HistoryRecord(
                        id=9,
                        key="movie-1",
                        vod_name="Movie",
                        vod_pic="",
                        vod_remarks="Ep",
                        episode=0,
                        episode_url="",
                        position=0,
                        opening=0,
                        ending=0,
                        speed=1.0,
                        create_time=1,
                    )
                ],
                1: [],
            }

        def load_page(self, page: int, size: int):
            self.calls.append((page, size))
            total = 51 if page == 2 else 50
            return self.records.get(page, []), total

        def delete_many(self, records: list[HistoryRecord]) -> None:
            self.records[2] = []

    controller = Controller()
    page = HistoryPage(controller, view_mode="table")
    qtbot.addWidget(page)
    page.current_page = 2
    page.page_size = 50

    page.load_history()
    qtbot.waitUntil(
        lambda: controller.calls[0] == (2, 50) and page.table.rowCount() == 1 and page.page_label.text() == "第 2 / 2 页",
        timeout=1000,
    )
    page.table.selectRow(0)
    page.delete_selected()

    qtbot.waitUntil(lambda: controller.calls[-1] == (1, 50) and page.current_page == 1, timeout=1000)


def test_history_page_clear_all_resets_to_first_page(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []
            self.cleared = False

        def load_page(self, page: int, size: int):
            self.calls.append((page, size))
            if self.cleared:
                return [], 0
            return [
                HistoryRecord(
                    id=9,
                    key="movie-1",
                    vod_name="Movie",
                    vod_pic="",
                    vod_remarks="Ep",
                    episode=0,
                    episode_url="",
                    position=0,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=1,
                )
            ], 60

        def clear_page(self, records: list[HistoryRecord]) -> None:
            self.cleared = True

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)
    page.current_page = 2
    page.page_size = 50

    page.load_history()
    qtbot.waitUntil(
        lambda: controller.calls == [(2, 50)] and page.table.rowCount() == 1 and page.page_label.text() == "第 2 / 2 页",
        timeout=1000,
    )
    controller.calls.clear()
    page.clear_all()

    qtbot.waitUntil(
        lambda: page.current_page == 1 and controller.calls == [(1, 50)] and page.page_label.text() == "第 1 / 1 页",
        timeout=1000,
    )


def test_history_page_refresh_reuses_current_page_state(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def load_page(self, page: int, size: int):
            self.calls.append((page, size))
            return [], 120

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    qtbot.waitUntil(
        lambda: bool(controller.calls) and controller.calls[-1] == (1, 30) and page.page_label.text() == "第 1 / 4 页",
        timeout=1000,
    )
    page.next_page()
    qtbot.waitUntil(lambda: controller.calls[-1] == (2, 30) and page.page_label.text() == "第 2 / 4 页", timeout=1000)
    controller.calls.clear()

    page.refresh_button.click()

    qtbot.waitUntil(lambda: controller.calls == [(2, 30)], timeout=1000)


def test_history_page_loads_history_outside_main_thread(qtbot) -> None:
    controller = AsyncHistoryPageController()
    page = HistoryPage(controller)
    qtbot.addWidget(page)

    page.load_history()
    _wait_for_history_load(qtbot, controller, 1, 100)
    controller.finish_load(
        1,
        100,
        records=[
            HistoryRecord(
                id=1,
                key="movie-1",
                vod_name="Movie",
                vod_pic="",
                vod_remarks="Episode 1",
                episode=0,
                episode_url="",
                position=60000,
                opening=0,
                ending=0,
                speed=1.0,
                create_time=1,
            )
        ],
        total=1,
    )

    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=1000)
    assert page.table.item(0, 0).text() == "Movie"


def test_history_page_formats_emby_jellyfin_feiniu_bilibili_and_direct_parse_source_labels(qtbot) -> None:
    class Controller:
        def load_page(self, page: int, size: int):
            return [
                HistoryRecord(
                    id=0,
                    key="emby-1",
                    vod_name="Emby Movie",
                    vod_pic="",
                    vod_remarks="Episode 2",
                    episode=1,
                    episode_url="",
                    position=45000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=1,
                    source_kind="emby",
                    source_name="Emby",
                ),
                HistoryRecord(
                    id=0,
                    key="jf-1",
                    vod_name="Jellyfin Movie",
                    vod_pic="",
                    vod_remarks="Episode 1",
                    episode=0,
                    episode_url="",
                    position=15000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=2,
                    source_kind="jellyfin",
                    source_name="Jellyfin",
                ),
                HistoryRecord(
                    id=0,
                    key="fn-1",
                    vod_name="Feiniu Movie",
                    vod_pic="",
                    vod_remarks="Episode 3",
                    episode=2,
                    episode_url="",
                    position=30000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=3,
                    source_kind="feiniu",
                    source_name="飞牛影视",
                ),
                HistoryRecord(
                    id=0,
                    key="BV1xx411c7mD",
                    vod_name="B站视频",
                    vod_pic="",
                    vod_remarks="第1话",
                    episode=0,
                    episode_url="",
                    position=5000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=4,
                    source_kind="bilibili",
                    source_name="B站",
                ),
                HistoryRecord(
                    id=0,
                    key="https://v.qq.com/x/cover/demo.html",
                    vod_name="解析视频",
                    vod_pic="",
                    vod_remarks="第10话",
                    episode=9,
                    episode_url="",
                    position=5000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=5,
                    source_kind="direct_parse",
                    source_name="全局解析",
                ),
            ], 5

    page = HistoryPage(Controller())
    qtbot.addWidget(page)

    page.load_history()
    qtbot.waitUntil(lambda: page.table.rowCount() == 5, timeout=1000)

    assert page.table.item(0, 5).text() == "Emby"
    assert page.table.item(1, 5).text() == "Jellyfin"
    assert page.table.item(2, 5).text() == "飞牛影视"
    assert page.table.item(3, 5).text() == "B站"
    assert page.table.item(4, 5).text() == "全局解析"


def test_history_page_formats_telegram_source_label(qtbot) -> None:
    class Controller:
        def load_page(self, page: int, size: int):
            return [
                HistoryRecord(
                    id=0,
                    key="tg-1",
                    vod_name="电报影视剧",
                    vod_pic="",
                    vod_remarks="第1集",
                    episode=0,
                    episode_url="",
                    position=5000,
                    opening=0,
                    ending=0,
                    speed=1.0,
                    create_time=1,
                    source_kind="telegram",
                    source_name="电报影视",
                ),
            ], 1

    page = HistoryPage(Controller())
    qtbot.addWidget(page)

    page.load_history()
    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=1000)

    assert page.table.item(0, 5).text() == "电报影视"


def test_history_page_source_filter_includes_telegram(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)

    values = [page.source_combo.itemData(index) for index in range(page.source_combo.count())]
    labels = [page.source_combo.itemText(index) for index in range(page.source_combo.count())]

    assert "telegram" in values
    assert "电报影视" in labels


def test_history_page_filter_combos_reserve_readable_text_width(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)

    assert page.source_combo.sizeAdjustPolicy() == QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    assert page.source_combo.minimumContentsLength() == 8
    assert page.time_combo.sizeAdjustPolicy() == QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    assert page.time_combo.minimumContentsLength() == 6


def test_history_page_filter_combos_reserve_minimum_width_for_longest_label(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(page.isVisible)

    for combo in (page.source_combo, page.time_combo):
        longest_label_width = max(combo.fontMetrics().horizontalAdvance(combo.itemText(index)) for index in range(combo.count()))
        left_padding = int(combo.property("flat_combo_left_padding") or 12)
        indicator_padding = int(combo.property("flat_combo_indicator_padding") or 40)
        assert combo.minimumWidth() >= longest_label_width + left_padding + indicator_padding


def test_history_page_keeps_search_edit_as_primary_flexible_filter_control(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)
    page.resize(1200, 700)
    page.show()
    qtbot.waitUntil(page.isVisible)

    assert page.search_edit.width() > page.source_combo.width()
    assert page.search_edit.width() > page.time_combo.width()
    assert page.source_combo.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Preferred
    assert page.time_combo.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Preferred


def test_history_page_uses_latest_async_load_result(qtbot) -> None:
    controller = AsyncHistoryPageController()
    page = HistoryPage(controller)
    qtbot.addWidget(page)
    page.page_size = 50

    page.load_history()
    _wait_for_history_load(qtbot, controller, 1, 50)

    page.current_page = 2
    page.load_history()
    _wait_for_history_load(qtbot, controller, 2, 50)

    controller.finish_load(
        2,
        50,
        records=[
            HistoryRecord(
                id=2,
                key="movie-2",
                vod_name="Second",
                vod_pic="",
                vod_remarks="Episode 2",
                episode=1,
                episode_url="",
                position=0,
                opening=0,
                ending=0,
                speed=1.0,
                create_time=1,
            )
        ],
        total=120,
    )
    qtbot.waitUntil(lambda: page.table.rowCount() == 1 and page.table.item(0, 0).text() == "Second", timeout=1000)

    controller.finish_load(
        1,
        50,
        records=[
            HistoryRecord(
                id=1,
                key="movie-1",
                vod_name="First",
                vod_pic="",
                vod_remarks="Episode 1",
                episode=0,
                episode_url="",
                position=0,
                opening=0,
                ending=0,
                speed=1.0,
                create_time=1,
            )
        ],
        total=120,
    )
    qtbot.wait(100)

    assert page.table.item(0, 0).text() == "Second"
    assert page.current_page == 2


def test_history_page_delete_selected_runs_off_main_thread_and_reloads(qtbot) -> None:
    controller = AsyncHistoryPageController()
    page = HistoryPage(controller, view_mode="table")
    qtbot.addWidget(page)
    page.records = [
        HistoryRecord(
            id=9,
            key="movie-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
        )
    ]
    page.total_items = 1
    page.table.setRowCount(1)
    page.table.setItem(0, 0, QTableWidgetItem("Movie"))
    page.table.selectRow(0)

    page.delete_selected()
    qtbot.waitUntil(
        lambda: [[record.id for record in records] for records in controller.delete_many_calls] == [[9]],
        timeout=1000,
    )
    controller.finish_delete_many()
    _wait_for_history_load(qtbot, controller, 1, 100)
    controller.finish_load(1, 100, records=[], total=0)

    qtbot.waitUntil(lambda: page.table.rowCount() == 0 and page.page_label.text() == "第 1 / 1 页", timeout=1000)


def test_history_page_clear_all_runs_off_main_thread_and_resets_first_page(qtbot) -> None:
    controller = AsyncHistoryPageController()
    page = HistoryPage(controller)
    qtbot.addWidget(page)
    page.current_page = 2
    page.page_size = 50

    page.clear_all()
    qtbot.waitUntil(lambda: [[record.id for record in records] for records in controller.clear_page_calls] == [[]], timeout=1000)
    controller.finish_clear_all()
    _wait_for_history_load(qtbot, controller, 1, 50)
    controller.finish_load(1, 50, records=[], total=0)

    qtbot.waitUntil(lambda: page.current_page == 1 and page.page_label.text() == "第 1 / 1 页", timeout=1000)


def test_history_page_delete_selected_passes_records_to_controller(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.deleted_records: list[list[HistoryRecord]] = []

        def load_page(self, page: int, size: int):
            return [], 0

        def delete_many(self, records: list[HistoryRecord]) -> None:
            self.deleted_records.append(records)

    controller = Controller()
    page = HistoryPage(controller, view_mode="table")
    qtbot.addWidget(page)
    page.records = [
        HistoryRecord(
            id=0,
            key="detail-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
            source_kind="spider_plugin",
            source_plugin_id=3,
            source_plugin_name="红果短剧",
        )
    ]
    page.total_items = 1
    page.table.setColumnCount(6)
    page.table.setRowCount(1)
    page.table.setItem(0, 0, QTableWidgetItem("Movie"))
    page.table.selectRow(0)

    page.delete_selected()

    qtbot.waitUntil(lambda: len(controller.deleted_records) == 1, timeout=1000)
    assert controller.deleted_records[0][0].key == "detail-1"


def test_history_page_row_context_menu_matches_video_cards(qtbot) -> None:
    page = HistoryPage(FakeHistoryController())
    qtbot.addWidget(page)

    menu = page._build_row_context_menu(0)

    assert [action.text() for action in menu.actions()] == ["打开播放", "全局搜索", "加入收藏", "删除记录"]


def test_history_page_row_context_actions_open_search_and_delete(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.deleted_records: list[list[HistoryRecord]] = []

        def load_page(self, page: int, size: int):
            return [], 0

        def delete_many(self, records: list[HistoryRecord]) -> None:
            self.deleted_records.append(records)

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)
    page.records = [
        HistoryRecord(
            id=0,
            key="detail-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
            source_kind="spider_plugin",
            source_plugin_id=3,
            source_plugin_name="红果短剧",
        )
    ]
    opened = []
    searched = []
    page.open_detail_requested.connect(opened.append)
    page.global_search_requested.connect(searched.append)
    favorited = []
    page.favorite_requested.connect(favorited.append)

    page._handle_row_context_action(0, "open")
    page._handle_row_context_action(0, "search")
    page._handle_row_context_action(0, "favorite")
    page._handle_row_context_action(0, "delete")

    qtbot.waitUntil(lambda: len(controller.deleted_records) == 1, timeout=1000)
    assert [record.key for record in opened] == ["detail-1"]
    assert searched == ["Movie"]
    assert [record.key for record in favorited] == ["detail-1"]
    assert controller.deleted_records[0][0].key == "detail-1"


def test_history_page_clear_all_passes_current_page_records_to_controller(qtbot) -> None:
    class Controller:
        def __init__(self) -> None:
            self.cleared_records: list[list[HistoryRecord]] = []

        def load_page(self, page: int, size: int):
            return [], 0

        def clear_page(self, records: list[HistoryRecord]) -> None:
            self.cleared_records.append(records)

    controller = Controller()
    page = HistoryPage(controller)
    qtbot.addWidget(page)
    page.records = [
        HistoryRecord(
            id=9,
            key="movie-1",
            vod_name="Movie",
            vod_pic="",
            vod_remarks="Ep",
            episode=0,
            episode_url="",
            position=0,
            opening=0,
            ending=0,
            speed=1.0,
            create_time=1,
            source_kind="remote",
        )
    ]

    page.clear_all()

    qtbot.waitUntil(lambda: len(controller.cleared_records) == 1, timeout=1000)
    assert controller.cleared_records[0][0].key == "movie-1"


def test_browse_page_refresh_reuses_current_page_state(qtbot) -> None:
    controller = FakeBrowseController(total=120)
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page.page_size_combo.setCurrentText("30")
    page.load_path("/电影")
    _wait_for_folder_result(qtbot, page, controller, "/电影", 1, 30)
    page.next_page()
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 30)
    controller.load_calls.clear()

    page.reload()
    _wait_for_folder_result(qtbot, page, controller, "/电影", 2, 30)

    assert controller.load_calls == [("/电影", 2, 30)]


def test_browse_page_sorts_current_rows_by_name_from_header_click(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    page._populate_table(
        [
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Zulu",
                "vod_time": "2026-04-14 12:00",
                "vod_remarks": "2 GB",
                "dbid": 2,
            })(),
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Alpha",
                "vod_time": "2026-04-13 12:00",
                "vod_remarks": "10 GB",
                "dbid": 1,
            })(),
        ]
    )

    header = page.table.horizontalHeader()
    header.sectionClicked.emit(1)

    assert [page.table.item(row, 1).text() for row in range(page.table.rowCount())] == ["Alpha", "Zulu"]

    header.sectionClicked.emit(1)

    assert [page.table.item(row, 1).text() for row in range(page.table.rowCount())] == ["Zulu", "Alpha"]


def test_browse_page_sorts_size_by_numeric_value_not_text(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    page._populate_table(
        [
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Ten",
                "vod_time": "2026-04-14",
                "vod_remarks": "10 GB",
                "dbid": 10,
            })(),
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Two",
                "vod_time": "2026-04-14",
                "vod_remarks": "2 GB",
                "dbid": 20,
            })(),
        ]
    )

    page.table.sortItems(2)

    assert [page.table.item(row, 1).text() for row in range(page.table.rowCount())] == ["Two", "Ten"]


def test_browse_page_sorting_does_not_reload_folder_data(qtbot) -> None:
    controller = FakeBrowseController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    page._populate_table(
        [
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Beta",
                "vod_time": "2026-04-14",
                "vod_remarks": "1 GB",
                "dbid": 0,
            })(),
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Alpha",
                "vod_time": "2026-04-14",
                "vod_remarks": "2 GB",
                "dbid": 0,
            })(),
        ]
    )

    controller.load_calls.clear()
    page.table.horizontalHeader().sectionClicked.emit(1)

    assert controller.load_calls == []


def test_browse_page_sorts_rows_with_empty_sortable_values_without_crashing(qtbot) -> None:
    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    page._populate_table(
        [
            type("Item", (), {
                "type": 1,
                "vod_tag": "folder",
                "vod_name": "Folder",
                "vod_time": "",
                "vod_remarks": "8.6",
                "dbid": 0,
            })(),
            type("Item", (), {
                "type": 2,
                "vod_tag": "file",
                "vod_name": "Movie",
                "vod_time": "2026-04-14 08:00",
                "vod_remarks": "1.4 GB",
                "dbid": 123456,
            })(),
        ]
    )

    page.table.sortItems(2)
    page.table.sortItems(4)
    page.table.sortItems(5)

    assert page.table.rowCount() == 2
    assert {page.table.item(row, 1).text() for row in range(page.table.rowCount())} == {"Folder", "Movie"}


def test_browse_page_opens_item_from_sorted_row_order(qtbot) -> None:
    class Controller(FakeBrowseController):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[str] = []

        def build_request_from_folder_item(self, item, folder_items):
            self.requests.append(item.vod_id)
            return {"vod_id": item.vod_id, "folder_items": folder_items}

    controller = Controller()
    page = BrowsePage(controller)
    qtbot.addWidget(page)

    first_item = type("Item", (), {
        "type": 2,
        "vod_id": "zulu-id",
        "vod_tag": "file",
        "vod_name": "Zulu",
        "vod_time": "2026-04-14",
        "vod_remarks": "1 GB",
        "dbid": 0,
        "path": "/Movies/Zulu.mkv",
        "vod_pic": "",
        "type_name": "",
        "vod_content": "",
        "vod_year": "",
        "vod_area": "",
        "vod_lang": "",
        "vod_director": "",
        "vod_actor": "",
        "vod_play_url": "http://example.com/zulu.m3u8",
    })()
    second_item = type("Item", (), {
        "type": 2,
        "vod_id": "alpha-id",
        "vod_tag": "file",
        "vod_name": "Alpha",
        "vod_time": "2026-04-14",
        "vod_remarks": "2 GB",
        "dbid": 0,
        "path": "/Movies/Alpha.mkv",
        "vod_pic": "",
        "type_name": "",
        "vod_content": "",
        "vod_year": "",
        "vod_area": "",
        "vod_lang": "",
        "vod_director": "",
        "vod_actor": "",
        "vod_play_url": "http://example.com/alpha.m3u8",
    })()
    page.current_items = [first_item, second_item]
    page._populate_table(page.current_items)
    opened: list[object] = []
    page.open_requested.connect(opened.append)

    page.table.horizontalHeader().sectionClicked.emit(1)
    page._handle_open(0, 0)

    qtbot.waitUntil(lambda: controller.requests == ["alpha-id"] and len(opened) == 1, timeout=1000)


def test_browse_page_builds_open_requests_outside_the_main_thread(qtbot) -> None:
    controller = AsyncOpenController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()
    page.current_items = [type("Item", (), {"type": 9, "vod_id": "movie-1"})()]

    opened: list[OpenPlayerRequest] = []
    page.open_requested.connect(opened.append)

    page._handle_open(0, 0)
    _wait_for_open_call(qtbot, controller, "detail", "movie-1")
    controller.finish("detail", "movie-1")

    qtbot.waitUntil(lambda: len(opened) == 1, timeout=1000)

    assert opened[0].vod.vod_name == "Detail"
    assert opened[0].source_vod_id == "movie-1"


def test_browse_page_uses_latest_async_open_request(qtbot) -> None:
    controller = AsyncOpenController()
    page = BrowsePage(controller)
    qtbot.addWidget(page)
    page.show()

    first_item = type("Item", (), {"type": 9, "vod_id": "movie-1", "vod_name": "Movie 1", "vod_time": "", "vod_remarks": "", "dbid": 0})()
    second_item = type("Item", (), {"type": 9, "vod_id": "movie-2", "vod_name": "Movie 2", "vod_time": "", "vod_remarks": "", "dbid": 0})()
    page.current_items = [first_item, second_item]
    page._populate_table(page.current_items)

    opened: list[OpenPlayerRequest] = []
    page.open_requested.connect(opened.append)

    page._handle_open(0, 0)
    _wait_for_open_call(qtbot, controller, "detail", "movie-1")

    page._handle_open(1, 0)
    _wait_for_open_call(qtbot, controller, "detail", "movie-2")

    controller.finish("detail", "movie-2", request=_make_open_request("movie-2", "Second"))
    qtbot.waitUntil(lambda: len(opened) == 1 and opened[0].source_vod_id == "movie-2", timeout=1000)

    controller.finish("detail", "movie-1", request=_make_open_request("movie-1", "First"))
    qtbot.wait(100)

    assert len(opened) == 1
    assert opened[0].vod.vod_name == "Second"
    assert opened[0].source_vod_id == "movie-2"


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_browse_page_ignores_async_open_request_after_widget_deletion(qtbot) -> None:
    controller = AsyncOpenController()
    page = BrowsePage(controller)
    destroyed = {"count": 0}
    page.destroyed.connect(lambda *_args: destroyed.__setitem__("count", destroyed["count"] + 1))

    page.current_items = [
        type("Item", (), {"type": 9, "vod_id": "movie-1", "vod_name": "Movie 1", "vod_time": "", "vod_remarks": "", "dbid": 0})()
    ]
    page._populate_table(page.current_items)
    page._handle_open(0, 0)
    _wait_for_open_call(qtbot, controller, "detail", "movie-1")

    page.deleteLater()
    qtbot.waitUntil(lambda: destroyed["count"] == 1, timeout=1000)

    controller.finish("detail", "movie-1")
    qtbot.wait(100)

    assert destroyed["count"] == 1


def test_browse_page_search_field_uses_history_style_search_qss(qtbot) -> None:
    from PySide6.QtWidgets import QApplication

    from atv_player.ui.theme import ThemeManager, install_theme

    app = QApplication.instance() or QApplication([])
    manager = ThemeManager(system_theme_getter=lambda: "dark")
    install_theme(app, manager, "dark")

    page = BrowsePage(FakeBrowseController())
    qtbot.addWidget(page)

    tokens = manager.tokens_for("dark")
    assert page.keyword_edit.isClearButtonEnabled() is True
    assert tokens.input_border in page.keyword_edit.styleSheet()
