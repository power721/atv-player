from __future__ import annotations

import re
import time
from datetime import datetime

import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QListView

import atv_player.ui.history_page as history_page_module
from atv_player.models import AppConfig, HistoryRecord
from atv_player.ui.history_page import (
    _CARD_META_ROLE,
    _META_PRIMARY_ROLE,
    _PROGRESS_ROLE,
    _RECORD_ROLE,
    _ROW_THUMB_SIZE,
    _SOURCE_ROLE,
    _TIME_ROLE,
    HISTORY_VIEW_CARD,
    HISTORY_VIEW_LIST,
    HISTORY_VIEW_TABLE,
    HistoryPage,
    _card_poster_size,
    _wrap_elided_text,
    normalize_history_view_mode,
)
from atv_player.ui.main_window import MainWindow
from atv_player.ui.theme import current_tokens
from tests.test_main_window_ui import (
    DummyHistoryController,
    FakePlayerController,
    FakeStaticController,
)

_DAY_MS = 24 * 60 * 60 * 1000


def _record(**overrides) -> HistoryRecord:
    values = dict(
        id=1,
        key="k1",
        vod_name="测试剧",
        vod_pic="",
        vod_remarks="",
        episode=0,
        episode_url="",
        position=0,
        opening=0,
        ending=0,
        speed=1.0,
        create_time=0,
        duration=0,
    )
    values.update(overrides)
    return HistoryRecord(**values)


class Controller:
    def __init__(self) -> None:
        self.deleted: list[list[HistoryRecord]] = []
        self.load_calls: list[tuple[int, int]] = []

    def load_page(self, page: int, size: int):
        self.load_calls.append((page, size))
        return [], 0

    def delete_many(self, records) -> None:
        self.deleted.append(list(records))


class _StubAction:
    def __init__(self, text: str) -> None:
        self.text = text
        self._data = None

    def setData(self, value) -> None:
        self._data = value

    def data(self):
        return self._data


class _StubMenu:
    chosen: str | None = None
    exec_calls: list[QPoint] = []
    instances: list[_StubMenu] = []

    def __init__(self, parent=None) -> None:
        self.actions: list[_StubAction] = []
        _StubMenu.instances.append(self)

    def addAction(self, text: str) -> _StubAction:
        action = _StubAction(text)
        self.actions.append(action)
        return action

    def exec(self, pos: QPoint):
        _StubMenu.exec_calls.append(pos)
        if _StubMenu.chosen is None:
            return None
        return next(action for action in self.actions if action._data == _StubMenu.chosen)


@pytest.fixture
def stub_menu(monkeypatch: pytest.MonkeyPatch) -> type[_StubMenu]:
    _StubMenu.chosen = None
    _StubMenu.exec_calls.clear()
    _StubMenu.instances.clear()
    # 真 QMenu.exec 在离屏下会把测试挂死, 换成模块里的名字
    monkeypatch.setattr(history_page_module, "QMenu", _StubMenu)
    return _StubMenu


@pytest.fixture
def fake_posters(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, QSize]]:
    """封面加载打桩: 每张图按请求的目标尺寸返回纯色(偶数次蓝, 奇数次红), 记录请求的尺寸。"""
    calls: list[tuple[str, QSize]] = []

    def fake_remote(url: str, target_size: QSize, *args, **kwargs) -> QImage:
        calls.append((url, QSize(target_size)))
        image = QImage(target_size.width(), target_size.height(), QImage.Format.Format_RGB32)
        image.fill(QColor("#336699") if len(calls) % 2 else QColor("#993366"))
        return image

    monkeypatch.setattr(history_page_module, "load_local_poster_image", lambda source, target_size: None)
    monkeypatch.setattr(history_page_module, "load_remote_poster_image", fake_remote)
    return calls


def _show_page(qtbot, page: HistoryPage) -> None:
    page.resize(1000, 700)
    page.show()
    qtbot.waitUntil(lambda: page.record_list.viewport().width() > 0, timeout=2000)


def _wait_item_laid_out(qtbot, page: HistoryPage, row: int) -> QPoint:
    index = page.record_model.index(row, 0)
    qtbot.waitUntil(lambda: not page.record_list.visualRect(index).isEmpty(), timeout=2000)
    return page.record_list.visualRect(index).center()


def _pixel(widget, x: int, y: int) -> str:
    return widget.grab().toImage().pixelColor(x, y).name()


# ── 视图切换 ──────────────────────────────────────────────────────────────


def test_history_page_defaults_to_card_view_and_cycles_through_views(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)
    changes: list[str] = []
    page.view_mode_changed.connect(changes.append)

    assert page.view_mode == HISTORY_VIEW_CARD
    assert page.table.isHidden() and not page.record_list.isHidden()
    assert page.record_list.viewMode() == QListView.ViewMode.IconMode
    assert page.record_list.gridSize() == page.record_delegate.grid_size()
    assert page.card_view_button.isChecked()
    assert not page.table_view_button.isChecked() and not page.list_view_button.isChecked()

    page.table_view_button.click()
    assert page.view_mode == HISTORY_VIEW_TABLE
    assert not page.table.isHidden() and page.record_list.isHidden()
    assert changes == [HISTORY_VIEW_TABLE]

    page.list_view_button.click()
    assert page.view_mode == HISTORY_VIEW_LIST
    assert page.table.isHidden() and not page.record_list.isHidden()
    assert page.list_view_button.isChecked() and not page.table_view_button.isChecked()
    assert changes == [HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST]

    # 从列表切到卡片: 回到图标网格, 网格尺寸按代理给
    page.card_view_button.click()
    assert page.view_mode == HISTORY_VIEW_CARD
    assert page.record_list.viewMode() == QListView.ViewMode.IconMode
    assert page.record_list.gridSize() == page.record_delegate.grid_size()
    assert page.record_list.spacing() == 0
    assert page.card_view_button.isChecked() and not page.list_view_button.isChecked()
    assert changes == [HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST, HISTORY_VIEW_CARD]

    # 从卡片切回列表: 网格尺寸清掉, 回到一行一条
    page.list_view_button.click()
    assert page.view_mode == HISTORY_VIEW_LIST
    assert page.record_list.viewMode() == QListView.ViewMode.ListMode
    assert page.record_list.gridSize().isValid() is False
    assert page.record_list.spacing() == history_page_module._ROW_SPACING
    assert changes == [HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST, HISTORY_VIEW_CARD, HISTORY_VIEW_LIST]

    page.table_view_button.click()
    assert page.view_mode == HISTORY_VIEW_TABLE
    assert not page.table.isHidden() and page.record_list.isHidden()
    expected = [HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST, HISTORY_VIEW_CARD, HISTORY_VIEW_LIST, HISTORY_VIEW_TABLE]
    assert changes == expected
    # 视图没变化时不重复发信号
    page.set_view_mode(HISTORY_VIEW_TABLE)
    page.table_view_button.click()
    assert changes == expected


@pytest.mark.parametrize("mode", [HISTORY_VIEW_TABLE, HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_opens_in_requested_view_and_falls_back_to_card(qtbot, mode: str) -> None:
    page = HistoryPage(Controller(), view_mode=f" {mode.upper()} ")
    qtbot.addWidget(page)
    assert page.view_mode == mode
    assert page.page_size == page.page_size_combo.currentData() == 60
    assert (not page.table.isHidden()) is (mode == HISTORY_VIEW_TABLE)
    assert (not page.record_list.isHidden()) is (mode != HISTORY_VIEW_TABLE)
    if mode != HISTORY_VIEW_TABLE:
        assert page.record_delegate.layout == mode

    fallback = HistoryPage(Controller(), view_mode="grid")
    qtbot.addWidget(fallback)
    assert fallback.view_mode == HISTORY_VIEW_CARD
    assert fallback.table.isHidden()


def test_normalize_history_view_mode() -> None:
    assert normalize_history_view_mode(" Card ") == HISTORY_VIEW_CARD
    assert normalize_history_view_mode("list") == HISTORY_VIEW_LIST
    assert normalize_history_view_mode("table") == HISTORY_VIEW_TABLE
    assert normalize_history_view_mode(None) == HISTORY_VIEW_CARD
    assert normalize_history_view_mode("grid") == HISTORY_VIEW_CARD


def test_history_page_toggle_buttons_carry_tooltips_and_tinted_icons(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)
    tokens = current_tokens()

    assert page.table_view_button.toolTip() == "表格视图"
    assert page.list_view_button.toolTip() == "列表视图"
    assert page.card_view_button.toolTip() == "卡片视图"

    def mean_tint(button) -> tuple[int, int, int]:
        # 着色图标的所有不透明像素都是同一个色(只有 alpha 不同): 取平均色
        image = button.icon().pixmap(18, 18).toImage()
        red = green = blue = count = 0
        for x in range(image.width()):
            for y in range(image.height()):
                color = image.pixelColor(x, y)
                if color.alpha() > 0:
                    red, green, blue = red + color.red(), green + color.green(), blue + color.blue()
                    count += 1
        assert count > 0
        return red // count, green // count, blue // count

    def matches(actual: tuple[int, int, int], expected: str) -> bool:
        target = QColor(expected)
        # 细描边图标的半透明像素反预乘后有舍入误差, 平均色每通道可能差几个
        return all(abs(a - b) <= 10 for a, b in zip(actual, (target.red(), target.green(), target.blue()), strict=True))

    assert matches(mean_tint(page.card_view_button), tokens.accent)
    assert matches(mean_tint(page.table_view_button), tokens.text_secondary)
    assert matches(mean_tint(page.list_view_button), tokens.text_secondary)

    page.set_view_mode(HISTORY_VIEW_LIST)
    assert matches(mean_tint(page.list_view_button), tokens.accent)
    assert matches(mean_tint(page.card_view_button), tokens.text_secondary)


# ── 模型 / 元信息 ─────────────────────────────────────────────────────────


def test_history_page_record_model_mirrors_rendered_records(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)
    now_second = int(time.time())
    now_ms = now_second * 1000
    expected_time = datetime.fromtimestamp(now_second).strftime("%m-%d %H:%M")
    last_year_second = now_second - 400 * 86400
    last_year_time = datetime.fromtimestamp(last_year_second).strftime("%Y-%m-%d %H:%M")
    last_year_short = datetime.fromtimestamp(last_year_second).strftime("%Y-%m-%d")
    full_time = datetime.fromtimestamp(now_second).strftime("%Y-%m-%d %H:%M")
    records = [
        _record(
            id=1,
            vod_name="剧A",
            vod_pic="https://example.com/a.jpg",
            episode=2,
            vod_remarks="第3集",
            position=754000,
            duration=1320000,
            source_kind="spider_plugin",
            source_name="插件甲",
            create_time=now_ms,
        ),
        _record(
            id=2,
            vod_name="剧B",
            episode=4,
            vod_remarks="HD",
            position=45000,
            duration=900000,
            source_kind="bilibili",
            create_time=now_ms - 400 * _DAY_MS,
        ),
        _record(
            id=3,
            vod_name="漫画",
            episode=17,
            position=1000 * 17,
            duration=1000 * 40,
            source_kind="browse",
            source_name="AList",
            no_sync=True,
            create_time=0,
        ),
        _record(id=4, vod_name="没有时长", episode=-1, position=5000, duration=0),
    ]

    page._render_records(records, 4, page=1)

    # 表格与列表/卡片模型拿的是同一份记录
    assert page.record_model.rowCount() == 4
    assert page.table.rowCount() == 4
    assert [page.record_model.record_at(row) for row in range(4)] == records
    assert page.record_model.record_at(4) is None
    first = page.record_model.index(0, 0)
    assert first.data(Qt.ItemDataRole.DisplayRole) == "剧A"
    assert first.data(Qt.ItemDataRole.ToolTipRole) == "剧A"
    assert first.data(_RECORD_ROLE) is records[0]
    # 备注与集数重复时只留一个
    assert first.data(_META_PRIMARY_ROLE) == "第3集 · 12:34"
    assert first.data(_SOURCE_ROLE) == "插件甲"
    # 列表用完整时间(带年份), 卡片第二行用短时间
    assert first.data(_TIME_ROLE) == full_time
    assert first.data(_CARD_META_ROLE) == f"插件甲 · {expected_time}"
    assert first.data(_PROGRESS_ROLE) == pytest.approx(754000 / 1320000)
    assert first.data(Qt.ItemDataRole.AccessibleTextRole) == f"剧A，第3集 · 12:34，插件甲，{full_time}"

    second = page.record_model.index(1, 0)
    assert second.data(_META_PRIMARY_ROLE) == "第5集 · HD · 00:45"
    assert second.data(_SOURCE_ROLE) == "B站"
    assert second.data(_TIME_ROLE) == last_year_time
    assert second.data(_CARD_META_ROLE) == f"B站 · {last_year_short}"
    assert second.data(_PROGRESS_ROLE) == pytest.approx(45000 / 900000)

    # 漫画进度按页显示, 比例照常可算
    third = page.record_model.index(2, 0)
    assert third.data(_META_PRIMARY_ROLE) == "第18集 · 18/40 页"
    assert third.data(_PROGRESS_ROLE) == pytest.approx(17 / 40)
    assert third.data(_TIME_ROLE) == ""
    # 来源列统一显示内置源名,不看记录里存的 AList
    assert third.data(_CARD_META_ROLE) == "网盘文件"

    # 没有时长就没有进度条; 集数为 -1 不显示集数
    fourth = page.record_model.index(3, 0)
    assert fourth.data(_PROGRESS_ROLE) == 0.0
    assert fourth.data(_META_PRIMARY_ROLE) == "00:05"
    assert page.record_model.rows_for_pic("https://example.com/a.jpg") == [0]


def test_history_page_record_progress_ratio_is_clamped(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)

    assert page._record_progress_ratio(_record(position=-5, duration=100)) == 0.0
    assert page._record_progress_ratio(_record(position=50, duration=-1)) == 0.0
    assert page._record_progress_ratio(_record(position=500, duration=100)) == 1.0
    assert page._record_progress_ratio(_record(position=25, duration=100)) == 0.25


def test_history_page_record_time_formats(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)
    now_second = int(time.time())
    # 400 天前一定落在往年
    last_year_second = now_second - 400 * 86400
    # 列表: 一律完整到分
    assert page._format_full_time(now_second * 1000) == datetime.fromtimestamp(now_second).strftime("%Y-%m-%d %H:%M")
    assert page._format_full_time(last_year_second * 1000) == datetime.fromtimestamp(last_year_second).strftime("%Y-%m-%d %H:%M")
    assert page._format_full_time(0) == ""
    # 卡片: 今年只给月日时分, 往年只给日期
    assert page._format_card_time(now_second * 1000) == datetime.fromtimestamp(now_second).strftime("%m-%d %H:%M")
    assert page._format_card_time(last_year_second * 1000) == datetime.fromtimestamp(last_year_second).strftime("%Y-%m-%d")
    assert page._format_card_time(-1) == ""


def test_history_page_meta_text_matches_expected_pattern(qtbot) -> None:
    page = HistoryPage(Controller())
    qtbot.addWidget(page)
    now_ms = int(time.time()) * 1000
    primary, source, time_text, card_meta = page._record_meta_texts(_record(create_time=now_ms, source_kind="emby"))
    assert primary == "第1集 · 00:00"
    assert source == "Emby"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", time_text)
    assert re.fullmatch(r"Emby · \d{2}-\d{2} \d{2}:\d{2}", card_meta)
    assert page._record_meta_texts(_record(create_time=0, source_kind="emby"))[2:] == ("", "Emby")


# ── 选中 / 删除 / 打开 / 右键(列表与卡片共用同一个视图) ─────────────────────


@pytest.mark.parametrize("mode", [HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_selection_drives_delete(qtbot, mode: str) -> None:
    controller = Controller()
    page = HistoryPage(controller, view_mode=mode)
    qtbot.addWidget(page)
    records = [_record(id=index, key=f"k{index}", vod_name=f"剧{index}") for index in range(3)]
    page._render_records(records, 3, page=1)
    assert not page.delete_button.isEnabled()

    selection_model = page.record_list.selectionModel()
    selection_model.select(page.record_model.index(0, 0), selection_model.SelectionFlag.Select)
    selection_model.select(page.record_model.index(2, 0), selection_model.SelectionFlag.Select)

    assert page._selected_rows() == [0, 2]
    assert page.delete_button.isEnabled()
    page.delete_selected()
    qtbot.waitUntil(lambda: controller.deleted == [[records[0], records[2]]], timeout=3000)

    # 模型重置后选中清空, 删除按钮随之禁用
    page.record_model.set_records(records)
    assert page._selected_rows() == []
    assert not page.delete_button.isEnabled()


def test_history_page_keeps_selection_when_switching_views(qtbot) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_TABLE)
    qtbot.addWidget(page)
    records = [_record(id=index, key=f"k{index}", vod_name=f"剧{index}") for index in range(3)]
    page._render_records(records, 3, page=1)

    page.table.selectRow(1)
    assert page._selected_rows() == [1]

    for mode in (HISTORY_VIEW_LIST, HISTORY_VIEW_CARD):
        page.set_view_mode(mode)
        assert page._selected_rows() == [1]
        assert page.record_list.selectionModel().isSelected(page.record_model.index(1, 0))
        assert page.delete_button.isEnabled()

    # 在卡片视图里清空选中, 切回表格不能把表格的旧选中"复活"
    page.record_list.clearSelection()
    page.set_view_mode(HISTORY_VIEW_TABLE)
    assert page._selected_rows() == []
    assert not page.delete_button.isEnabled()

    # 列表里多选后切到表格也带过去
    page.set_view_mode(HISTORY_VIEW_LIST)
    for row in (0, 2):
        page.record_list.selectionModel().select(
            page.record_model.index(row, 0), page.record_list.selectionModel().SelectionFlag.Select
        )
    page.set_view_mode(HISTORY_VIEW_TABLE)
    assert page._selected_rows() == [0, 2]
    assert page.delete_button.isEnabled()


@pytest.mark.parametrize("mode", [HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_single_click_opens_record_once(qtbot, mode: str) -> None:
    page = HistoryPage(Controller(), view_mode=mode)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    records = [_record(id=index, key=f"k{index}", vod_name=f"剧{index}") for index in range(3)]
    page._render_records(records, 3, page=1)
    opened: list[HistoryRecord] = []
    page.open_detail_requested.connect(opened.append)

    center = _wait_item_laid_out(qtbot, page, 1)
    QTest.mouseClick(page.record_list.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, center)
    assert opened == [records[1]]
    assert page._selected_rows() == [1]

    QTest.mouseDClick(page.record_list.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, center)
    assert opened == [records[1]]


@pytest.mark.parametrize("mode", [HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_multiselect_does_not_open_records(qtbot, mode: str) -> None:
    page = HistoryPage(Controller(), view_mode=mode)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    records = [_record(id=index, key=f"k{index}") for index in range(3)]
    page._render_records(records, 3, page=1)
    opened: list[HistoryRecord] = []
    page.open_detail_requested.connect(opened.append)

    viewport = page.record_list.viewport()
    first = _wait_item_laid_out(qtbot, page, 0)
    last = _wait_item_laid_out(qtbot, page, 2)
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, first)
    assert page._selected_rows() == [0]
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, last)
    assert page._selected_rows() == [0, 1, 2]
    assert page.delete_button.isEnabled()
    assert opened == []


@pytest.mark.parametrize("mode", [HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_context_menu_dispatches_actions(qtbot, stub_menu: type[_StubMenu], mode: str) -> None:
    controller = Controller()
    page = HistoryPage(controller, view_mode=mode)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    records = [_record(id=index, key=f"k{index}", vod_name=f"剧{index}") for index in range(3)]
    page._render_records(records, 3, page=1)
    opened: list[HistoryRecord] = []
    searched: list[str] = []
    favorited: list[HistoryRecord] = []
    page.open_detail_requested.connect(opened.append)
    page.global_search_requested.connect(searched.append)
    page.favorite_requested.connect(favorited.append)

    # 空白处右键不弹菜单: 视口里没排到单元的地方。先看最后一个单元下方, 不在视口内就滚到底再看
    viewport = page.record_list.viewport()
    blank = QPoint(viewport.width() // 2, 0)
    candidates = []
    for scroll_to_bottom in (False, True):
        if scroll_to_bottom:
            page.record_list.scrollToBottom()
            qtbot.wait(50)
        last_bottom = page.record_list.visualRect(page.record_model.index(2, 0)).bottom()
        candidates.append(QPoint(viewport.width() // 2, viewport.height() - 2) if last_bottom + 4 < viewport.height() else None)
    blank = next((point for point in candidates if point is not None), None)
    assert blank is not None, "三种视图下三条记录都应排得下, 视口底部留空"
    assert not page.record_list.indexAt(blank).isValid()
    page._handle_record_context_menu_requested(blank)
    assert stub_menu.instances == []

    center = _wait_item_laid_out(qtbot, page, 2)
    for chosen in ("open", "search", "favorite", None, "delete"):
        stub_menu.chosen = chosen
        page._handle_record_context_menu_requested(center)

    assert opened == [records[2]]
    assert searched == ["剧2"]
    assert favorited == [records[2]]
    qtbot.waitUntil(lambda: controller.deleted == [[records[2]]], timeout=3000)
    # 菜单弹在视口坐标换算出的全局位置
    assert stub_menu.exec_calls == [viewport.mapToGlobal(center)] * 5
    # 右键未选中的条目会先选中它
    assert page._selected_rows() == [2]

    # 右键点在已选中的多选范围内时保持原选中
    selection_model = page.record_list.selectionModel()
    selection_model.select(page.record_model.index(0, 0), selection_model.SelectionFlag.Select)
    assert page._selected_rows() == [0, 2]
    stub_menu.chosen = "open"
    page._handle_record_context_menu_requested(center)
    assert page._selected_rows() == [0, 2]


# ── 排版与绘制 ───────────────────────────────────────────────────────────


def test_history_page_list_rows_stack_full_width(qtbot) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_LIST)
    qtbot.addWidget(page)
    page.resize(1200, 700)
    page.show()
    records = [_record(id=index, key=f"k{index}") for index in range(5)]
    page._render_records(records, 5, page=1)
    _wait_item_laid_out(qtbot, page, 0)
    rects = [page.record_list.visualRect(page.record_model.index(row, 0)) for row in range(5)]

    # 一行一条, 从上到下; 行高 = 缩略图 + 上下留白
    assert all(rect.x() == rects[0].x() for rect in rects)
    assert [rect.y() for rect in rects] == sorted(rect.y() for rect in rects)
    assert {rect.height() for rect in rects} == {history_page_module._row_height(page.record_list.font())}
    # 默认字体下三行文字比缩略图矮, 行高由缩略图决定
    _, _, text_height = history_page_module._row_text_metrics(page.record_list.font())
    assert text_height < _ROW_THUMB_SIZE.height()
    assert history_page_module._row_height() == _ROW_THUMB_SIZE.height() + 2 * history_page_module._ROW_PADDING_Y
    # 字体放大到三行文字比缩略图高时, 行高跟着文字走
    big_font = QFont(page.record_list.font())
    big_font.setPointSize(max(big_font.pointSize(), 8) * 3)
    assert history_page_module._row_height(big_font) > history_page_module._row_height()
    # 行宽铺满视口(留出间距)
    spacing = history_page_module._ROW_SPACING
    assert rects[0].x() == spacing
    assert rects[0].right() + 1 + spacing == page.record_list.viewport().width()

    page.resize(700, 700)
    qtbot.wait(200)
    narrow = page.record_list.visualRect(page.record_model.index(0, 0))
    assert narrow.right() + 1 + spacing == page.record_list.viewport().width()
    assert narrow.width() < rects[0].width()


def _color_distance(color: QColor, other: QColor) -> int:
    return abs(color.red() - other.red()) + abs(color.green() - other.green()) + abs(color.blue() - other.blue())


def _ink_columns(widget, region, target: QColor, *others: QColor) -> list[int]:
    """区域里颜色最接近 target 的不透明像素的 x 坐标(文字抗锯齿后的边缘也按最近的颜色归类)。

    视口背景是透明的, 圆角外和行间的像素抓下来是 alpha=0, 不算墨迹。
    """
    image = widget.grab().toImage()
    return [
        x
        for x in range(max(region.left(), 0), min(region.right(), image.width() - 1) + 1)
        for y in range(max(region.top(), 0), min(region.bottom(), image.height() - 1) + 1)
        if image.pixelColor(x, y).alpha() == 255
        and all(
            _color_distance(image.pixelColor(x, y), target) < _color_distance(image.pixelColor(x, y), other)
            for other in others
        )
    ]


def _ink_pixels(widget, region, target: QColor, *others: QColor) -> int:
    return len(_ink_columns(widget, region, target, *others))


def test_history_page_list_row_draws_three_lines_with_source_on_the_right(qtbot) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_LIST)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    now_ms = int(time.time()) * 1000
    # 比整行还宽的标题: 必须给右边的来源让位并省略
    long_title = "一个很长很长很长很长很长很长的标题需要给右边的来源让位" * 4
    records = [
        _record(id=1, vod_name=long_title, episode=1, position=30000, duration=100000, source_kind="emby", create_time=now_ms),
        _record(id=2, vod_name="没时间的记录", episode=1, position=0, duration=0, source_kind="emby"),
    ]
    page._render_records(records, 2, page=1)
    _wait_item_laid_out(qtbot, page, 0)
    tokens = current_tokens()
    viewport = page.record_list.viewport()
    panel, primary, secondary = QColor(tokens.panel_bg), QColor(tokens.text_primary), QColor(tokens.text_secondary)
    title_line, meta_line, block_height = history_page_module._row_text_metrics(page.record_list.font())
    gap = history_page_module._ROW_LINE_GAP
    source_width = QFontMetrics(page.record_list.font()).horizontalAdvance("Emby")
    assert QFontMetrics(page.record_list.font()).horizontalAdvance(long_title) > viewport.width()

    for row, expect_time in ((0, True), (1, False)):
        rect = page.record_list.visualRect(page.record_model.index(row, 0))
        text_left = rect.left() + history_page_module._ROW_PADDING_X + _ROW_THUMB_SIZE.width() + history_page_module._ROW_TEXT_GAP
        top = rect.top() + (rect.height() - block_height) // 2
        # 来源占最右 source_width 宽; 每一行文字的横带只看到来源左边
        right = rect.right() + 1 - history_page_module._ROW_PADDING_X
        source_box = QRect(right - source_width, top, source_width, title_line)
        width = source_box.left() - text_left
        bands = [
            QRect(text_left, top + offset, width, height)
            for offset, height in ((0, title_line), (title_line + gap, meta_line), (title_line + gap + meta_line, meta_line))
        ]
        # 第一行: 粗体标题; 第二行: 集数 · 进度; 第三行: 时间(没有时间就空着)
        assert _ink_pixels(viewport, bands[0], primary, secondary, panel) > 0
        assert _ink_pixels(viewport, bands[1], secondary, primary, panel) > 0
        assert (_ink_pixels(viewport, bands[2], secondary, primary, panel) > 0) is expect_time
        # 第二行只有很短的「第2集 · 00:xx」, 时间不在这一行
        assert max(_ink_columns(viewport, bands[1], secondary, primary, panel)) < text_left + 160
        # 来源靠右画在标题同一行; 长标题要给它让位(来源框里不能有标题的墨迹)
        assert _ink_pixels(viewport, source_box, secondary, primary, panel) > 0
        assert _ink_pixels(viewport, source_box, primary, secondary, panel) == 0


def _card_layout_invariants() -> list[tuple[int, int, int]]:
    """穷举容器宽度, 返回违反布局不变量的 (容器宽, 列数, 卡片宽)。"""
    min_width, spacing, step = (
        history_page_module._CARD_MIN_WIDTH,
        history_page_module._CARD_SPACING,
        history_page_module._CARD_WIDTH_STEP,
    )
    max_columns = history_page_module._CARD_MAX_COLUMNS
    scrollbar = 14
    violations = []
    for host in range(300, 4000):
        columns, card_width = history_page_module.card_width_for(host, scrollbar)
        grid = card_width + spacing
        list_width = min(columns * grid + scrollbar + 1, host)
        viewport = list_width - scrollbar
        # 图标模式: 视口严格宽于 N×单元才排得下 N 列
        fits = viewport > columns * grid
        # 没到上限时已是容器放得下的最多列(扣掉滚动条再留 1px)
        at_capacity = columns == max_columns or columns == max(1, min(max_columns, (host - scrollbar - 1) // (min_width + spacing)))
        # 卡片再加一档就放不下(行被铺满, 右侧最多空不到一档×列数)
        no_room_to_widen = (card_width + step + spacing) * columns > host - scrollbar - 1
        well_formed = 1 <= columns <= max_columns and card_width >= min_width and (card_width - min_width) % step == 0
        if not (fits and at_capacity and no_room_to_widen and well_formed):
            violations.append((host, columns, card_width))
    return violations


def test_card_width_for_fills_the_row_with_the_most_columns_up_to_six() -> None:
    assert _card_layout_invariants() == []
    min_width, step = history_page_module._CARD_MIN_WIDTH, history_page_module._CARD_WIDTH_STEP

    # 容器刚好放得下 N 列最小卡片时不多排; 每多出一张最小卡片的宽度就多一列, 6 列封顶
    spacing, scrollbar = history_page_module._CARD_SPACING, 14
    for columns in range(1, 7):
        host = columns * (min_width + spacing) + scrollbar + 1
        assert history_page_module.card_width_for(host, scrollbar)[0] == columns
    assert history_page_module.card_width_for(6 * (min_width + spacing) + 5000, scrollbar)[0] == 6

    # 6 列封顶后窗口再宽, 余量按档加宽卡片
    narrow, wide = history_page_module.card_width_for(1800, scrollbar), history_page_module.card_width_for(2300, scrollbar)
    assert narrow[0] == wide[0] == 6
    assert wide[1] > narrow[1]
    assert (wide[1] - min_width) % step == 0

    # 滚动条位置从可用宽度里扣掉: 容器放得下 N 列(不留滚动条)时, 留了滚动条列数不会更多
    for host in range(300, 4000, 7):
        no_scrollbar = history_page_module.card_width_for(host, 0)[0]
        with_scrollbar = history_page_module.card_width_for(host, 14)[0]
        assert with_scrollbar <= no_scrollbar
        assert with_scrollbar == history_page_module.card_width_for(host - 14, 0)[0]
    # 退化输入不崩
    assert history_page_module.card_width_for(0, 14) == (1, min_width)
    assert history_page_module.card_width_for(-5, 14) == (1, min_width)


def test_history_page_card_grid_reflows_and_widens_with_the_window(qtbot) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_CARD)
    qtbot.addWidget(page)
    page.resize(1200, 700)
    page.show()
    records = [_record(id=index, key=f"k{index}") for index in range(12)]
    page._render_records(records, 12, page=1)
    _wait_item_laid_out(qtbot, page, 0)
    scrollbar = page.record_list.verticalScrollBar().sizeHint().width()

    def column_of(row: int) -> int:
        return page.record_list.visualRect(page.record_model.index(row, 0)).x()

    def settled() -> tuple[int, int, int]:
        """(列数, 卡片宽, 网格宽)。"""
        return (
            len({column_of(row) for row in range(12)}),
            page.record_delegate.card_width,
            page.record_list.gridSize().width(),
        )

    def assert_matches_layout() -> tuple[int, int]:
        # 窗口宽度不是精确已知量(筛选行的控件会把最小宽度顶住), 所以等几何稳定: 连续两次取样容器宽度一致,
        # 且按这个宽度算出的那一档已经落定(列数 + 卡片宽 + 限宽都对上)
        previous: list[int] = []
        qtbot.waitUntil(
            lambda: previous.append(page.record_list_host.width()) or len(previous) >= 3 and len(set(previous[-3:])) == 1,
            timeout=2000,
        )
        host_width = page.record_list_host.width()
        expected = history_page_module.card_width_for(host_width, scrollbar)
        # 容器宽度到位后网格还要再排一次才落定: 等到列数和卡片宽都是这一档的值
        qtbot.waitUntil(
            lambda: page.record_delegate.card_width == expected[1] and page.record_list.maximumWidth() == expected[0] * (expected[1] + history_page_module._CARD_SPACING) + scrollbar + 1,
            timeout=2000,
        )
        qtbot.waitUntil(lambda: page.record_list.gridSize().width() == expected[1] + history_page_module._CARD_SPACING, timeout=2000)
        qtbot.waitUntil(lambda: page.record_list.width() == min(page.record_list.maximumWidth(), host_width), timeout=2000)
        qtbot.waitUntil(
            lambda: len({column_of(row) for row in range(12)}) == expected[0]
            and page.record_list.visualRect(page.record_model.index(0, 0)).width() == expected[1] + history_page_module._CARD_SPACING,
            timeout=2000,
        )
        columns, card_width, grid_width = settled()
        assert (columns, card_width) == expected
        # 网格单元 = 卡片 + 间距, 单元高度随封面(2:3)放大
        assert grid_width == card_width + history_page_module._CARD_SPACING
        poster = history_page_module._card_poster_size(card_width)
        assert (poster.width(), poster.height()) == (card_width - 2 * history_page_module._CARD_PADDING_X, (card_width - 24) * 3 // 2)
        # 列表限宽 = N 个单元 + 滚动条位置 + 1px(视口要严格宽于 N 个单元), 不超出容器; 外层布局把它居中
        assert page.record_list.maximumWidth() == columns * grid_width + scrollbar + 1
        # 外层布局把它居中(奇数宽度下两侧差 1px)
        assert abs(page.record_list.x() - (host_width - page.record_list.width()) // 2) <= 1
        # 视口确实排得下 N 列, 且再多一列排不下(除非已封顶)
        viewport = page.record_list.viewport().width()
        assert viewport > columns * grid_width
        if columns < history_page_module._CARD_MAX_COLUMNS:
            assert viewport <= (columns + 1) * (history_page_module._CARD_MIN_WIDTH + history_page_module._CARD_SPACING)
        return columns, card_width

    wide_columns, wide_card = assert_matches_layout()
    assert wide_columns >= 3
    assert wide_card > history_page_module._CARD_MIN_WIDTH

    # 收窄: 列数变少, 卡片按档收窄(不低于最小宽)
    page.resize(560, 700)
    narrow_columns, narrow_card = assert_matches_layout()
    assert 1 <= narrow_columns < wide_columns
    assert narrow_card < wide_card
    # 窗口收窄后卡片仍按行优先从左到右排
    assert column_of(0) == column_of(narrow_columns) == 0
    assert column_of(1) > column_of(0)

    # 放宽到内容区上限(1800): 6 列封顶, 余量把卡片加宽铺满
    page.resize(1900, 700)
    capped_columns, capped_card = assert_matches_layout()
    assert capped_columns == history_page_module._CARD_MAX_COLUMNS == 6
    assert capped_card > history_page_module._CARD_MIN_WIDTH
    assert page.record_list_host.width() == page.content_container.maximumWidth() == 1800
    # 6 列封顶后窗口再宽: 内容区最宽 1800, 列数和卡片宽都不再变
    page.resize(2300, 700)
    wider_columns, wider_card = assert_matches_layout()
    assert (wider_columns, wider_card) == (6, capped_card)
    # 滚动条出没都不改变列数和卡片宽: 这里滚动条是显示着的
    assert page.record_list.verticalScrollBar().isVisible()

    # 页面首次显示: 构造时容器还没布局, 显示后按实际容器宽度算网格
    fresh = HistoryPage(Controller(), view_mode=HISTORY_VIEW_CARD)
    qtbot.addWidget(fresh)
    fresh.resize(1000, 700)
    fresh.show()
    fresh._render_records([_record(id=index, key=f"k{index}") for index in range(12)], 12, page=1)
    _wait_item_laid_out(qtbot, fresh, 0)
    expected = history_page_module.card_width_for(fresh.record_list_host.width(), scrollbar)
    qtbot.waitUntil(
        lambda: len({fresh.record_list.visualRect(fresh.record_model.index(row, 0)).x() for row in range(12)}) == expected[0],
        timeout=2000,
    )
    assert fresh.record_delegate.card_width == expected[1]

    # 主题切换(字体可能变)后网格单元高度按当前字体重算
    grid_before = page.record_list.gridSize()
    bigger = QFont(page.record_list.font())
    bigger.setPointSize(max(bigger.pointSize(), 8) + 4)
    page.record_list.setFont(bigger)
    page._apply_theme()
    assert page.record_list.gridSize() == page.record_delegate.grid_size()
    assert page.record_list.gridSize().height() > grid_before.height()

    # 列表视图不限宽, 铺满容器
    page.set_view_mode(HISTORY_VIEW_LIST)
    assert page.record_list.maximumWidth() == history_page_module._UNLIMITED_WIDTH
    qtbot.waitUntil(lambda: page.record_list.width() >= page.record_list_host.width() - 1, timeout=2000)
    assert abs(page.record_list.x()) <= 1
    assert abs(page.record_list.geometry().right() - page.record_list_host.rect().right()) <= 1

    # 表格视图下外层容器跟着列表一起隐藏
    page.set_view_mode(HISTORY_VIEW_TABLE)
    assert page.record_list_host.isHidden()


def test_history_page_delegate_paints_selection_state_in_both_views(qtbot) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_LIST)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    page._render_records([_record(id=index, key=f"k{index}") for index in range(2)], 2, page=1)
    tokens = current_tokens()
    viewport = page.record_list.viewport()

    for mode in (HISTORY_VIEW_LIST, HISTORY_VIEW_CARD):
        page.set_view_mode(mode)
        _wait_item_laid_out(qtbot, page, 0)
        rect = page.record_list.visualRect(page.record_model.index(0, 0))
        if mode == HISTORY_VIEW_CARD:
            # 卡片的网格单元四周有间距; 取卡片左边留白里的一点(避开圆角/描边/封面)
            inside = (rect.left() + 8 + 4, rect.top() + 8 + 20)
        else:
            # 列表行右侧留白(没有时间文字时是空的), 行高中段
            inside = (rect.right() - 8, rect.center().y())
        # 未选中是面板色, 选中变浅色底
        assert _pixel(viewport, *inside) == QColor(tokens.panel_bg).name()

        page.record_list.selectionModel().select(
            page.record_model.index(0, 0), page.record_list.selectionModel().SelectionFlag.Select
        )
        assert _pixel(viewport, *inside) == QColor(tokens.panel_alt_bg).name()
        page.record_list.clearSelection()


def test_history_page_posters_are_fetched_per_target_size_and_painted(qtbot, fake_posters) -> None:
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_CARD)
    qtbot.addWidget(page)
    _show_page(qtbot, page)
    source = "https://example.com/a.jpg"
    records = [
        _record(id=1, vod_pic=source, position=30, duration=100),
        _record(id=2, vod_pic=source),
        _record(id=3, vod_pic=""),
    ]
    page._render_records(records, 3, page=1)

    # 封面区尺寸跟着卡片宽走: 按 _show_page 的窗口宽度算出来的那一档
    poster_size = _card_poster_size(page.record_delegate.card_width)
    qtbot.waitUntil(lambda: page._poster_store.pixmap_for(source, poster_size) is not None, timeout=3000)
    # 同一张封面两张卡片只取一次, 没有封面的不发请求; 请求的是当前卡片封面尺寸
    assert fake_posters == [(source, poster_size)]
    assert poster_size.width() > 196

    def thumb_origin(row: int) -> tuple[int, int]:
        # 网格单元四周各留半个间距, 卡片内再留内边距
        rect = page.record_list.visualRect(page.record_model.index(row, 0))
        half = history_page_module._CARD_SPACING // 2
        return rect.left() + half + history_page_module._CARD_PADDING_X, rect.top() + half + history_page_module._CARD_PADDING_TOP

    viewport = page.record_list.viewport()
    x, y = thumb_origin(0)
    first_color = _pixel(viewport, x + 10, y + 10)
    assert first_color in ("#336699", "#993366")
    assert first_color != QColor(current_tokens().panel_alt_bg).name()
    # 海报底部有进度条: 已播部分是主题色
    bar_y = y + poster_size.height() - 2
    assert _pixel(viewport, x + 10, bar_y) == QColor(current_tokens().accent).name()
    # 没进度的卡片不画进度条
    second_x, second_y = thumb_origin(1)
    assert _pixel(viewport, second_x + 10, second_y + poster_size.height() - 2) == first_color
    # 没有封面的卡片画占位图而不是封面色
    third_x, third_y = thumb_origin(2)
    assert _pixel(viewport, third_x + 6, third_y + 6) == QColor(current_tokens().panel_alt_bg).name()
    # 占位图(44px 的相框图标)画在封面区正中, 取它左边框上的一点
    icon_left = third_x + poster_size.width() // 2 - 22
    icon_middle_y = third_y + poster_size.height() // 2
    assert _pixel(viewport, icon_left + 9, icon_middle_y) == QColor(current_tokens().text_secondary).name()

    # 切到列表视图: 缩略图尺寸不同, 另取一份(磁盘缓存命中, 很快), 画进行里
    page.set_view_mode(HISTORY_VIEW_LIST)
    fake_posters.clear()
    qtbot.waitUntil(lambda: page._poster_store.pixmap_for(source, _ROW_THUMB_SIZE) is not None, timeout=3000)
    assert fake_posters == [(source, _ROW_THUMB_SIZE)]
    row = page.record_list.visualRect(page.record_model.index(0, 0))
    thumb_x = row.left() + history_page_module._ROW_PADDING_X
    thumb_y = row.top() + (row.height() - _ROW_THUMB_SIZE.height()) // 2
    assert _pixel(viewport, thumb_x + 10, thumb_y + 10) in ("#336699", "#993366")
    assert _pixel(viewport, thumb_x + 10, thumb_y + _ROW_THUMB_SIZE.height() - 2) == QColor(current_tokens().accent).name()


def test_history_page_poster_failure_is_not_retried_until_refresh(qtbot, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, QSize]] = []

    def fake_remote(url: str, target_size: QSize, *args, **kwargs) -> None:
        calls.append((url, QSize(target_size)))
        return None

    monkeypatch.setattr(history_page_module, "load_local_poster_image", lambda source, target_size: None)
    monkeypatch.setattr(history_page_module, "load_remote_poster_image", fake_remote)
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_CARD)
    qtbot.addWidget(page)
    source = "https://example.com/missing.jpg"
    poster_size = _card_poster_size(history_page_module._CARD_MIN_WIDTH)
    page._render_records([_record(vod_pic=source)], 1, page=1)

    # 重绘会反复 request, 失败的封面在同一页内只取一次(换了目标尺寸也不再取)
    page._poster_store.request(source, poster_size)
    qtbot.waitUntil(lambda: len(calls) == 1 and not page._poster_store._pending, timeout=3000)
    page._poster_store.request(source, poster_size)
    page._poster_store.request(source, _ROW_THUMB_SIZE)
    qtbot.wait(150)
    assert calls == [(source, poster_size)]

    # 重新渲染(刷新 / 翻页)后允许重试
    page._render_records([_record(vod_pic=source)], 1, page=1)
    page._poster_store.request(source, poster_size)
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=3000)


def test_history_page_poster_request_ignores_empty_and_unsupported_sources(qtbot, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_remote(url: str, *args, **kwargs) -> None:
        calls.append(url)
        return None

    monkeypatch.setattr(history_page_module, "load_local_poster_image", lambda source, target_size: None)
    monkeypatch.setattr(history_page_module, "load_remote_poster_image", fake_remote)
    page = HistoryPage(Controller(), view_mode=HISTORY_VIEW_CARD)
    qtbot.addWidget(page)
    poster_size = _card_poster_size(history_page_module._CARD_MIN_WIDTH)
    for source in ("", "   ", "https://www.youtube.com/watch?v=abc"):
        page._poster_store.request(source, poster_size)
    qtbot.wait(150)

    assert calls == []
    assert page._poster_store.pixmap_for("https://www.youtube.com/watch?v=abc", poster_size) is None


@pytest.mark.parametrize("mode", [HISTORY_VIEW_LIST, HISTORY_VIEW_CARD])
def test_history_page_shows_empty_hint_outside_table_view(qtbot, mode: str) -> None:
    page = HistoryPage(Controller(), view_mode=mode)
    qtbot.addWidget(page)
    _show_page(qtbot, page)

    assert page.record_empty_label.text() == "暂无播放记录"
    assert not page.record_empty_label.isHidden()
    assert page.record_empty_label.geometry() == page.record_list.viewport().rect()

    page._render_records([_record()], 1, page=1)
    assert page.record_empty_label.isHidden()

    page.show_external_results([], 0)
    assert not page.record_empty_label.isHidden()
    assert page.record_empty_label.text() == "无搜索结果"

    page.set_view_mode(HISTORY_VIEW_TABLE)
    assert page.record_empty_label.isHidden()

    page.set_view_mode(mode)
    assert not page.record_empty_label.isHidden()
    page.clear_external_results()
    assert page.record_empty_label.text() == "暂无播放记录"
    assert page.record_model.rowCount() == 0


def test_wrap_elided_text_limits_lines_and_elides(qtbot) -> None:
    metrics = QFontMetrics(QFont())
    assert _wrap_elided_text(metrics, "", 100, 2) == []
    assert _wrap_elided_text(metrics, "短标题", 100, 2) == ["短标题"]
    assert _wrap_elided_text(metrics, "短标题", 0, 2) == []

    lines = _wrap_elided_text(metrics, "进击的巨人 最终季 完结篇 一个很长很长很长很长的标题", 60, 2)
    assert len(lines) == 2
    assert lines[-1].endswith("…")
    assert all(metrics.horizontalAdvance(line) <= 60 for line in lines)

    # 正好放得下就不加省略号
    lines = _wrap_elided_text(metrics, "进击的巨人", 200, 2)
    assert lines == ["进击的巨人"]

    # 超长无分隔的英文串逐字符折行, 放不下的最后一行省略
    lines = _wrap_elided_text(metrics, "abcdefghijklmnopqrstuvwxyz", 60, 3)
    assert len(lines) == 3
    assert all(metrics.horizontalAdvance(line) <= 60 for line in lines)
    assert "".join(lines) == "abcdefghijklmnopqrstuvwxyz"
    lines = _wrap_elided_text(metrics, "a" * 60, 60, 3)
    assert len(lines) == 3
    assert all(metrics.horizontalAdvance(line) <= 60 for line in lines)
    assert lines[-1].endswith("…")

    # 单行等价于普通的右侧省略
    assert _wrap_elided_text(metrics, "abcdefghij", 30, 1) == [metrics.elidedText("abcdefghij", Qt.TextElideMode.ElideRight, 30)]


# ── 主窗口接线 ───────────────────────────────────────────────────────────


def test_main_window_shares_history_view_mode_across_pages_and_saves(qtbot) -> None:
    saved: list[str] = []
    window = MainWindow(
        FakeStaticController(),
        DummyHistoryController(),
        FakePlayerController(),
        AppConfig(history_view_mode="list"),
    )
    qtbot.addWidget(window)
    window._save_config = lambda: saved.append(window.config.history_view_mode)

    # 启动时两个播放记录页(普通页 + 全局搜索结果页)都按配置里的视图打开
    for page in (window.history_page, window.global_history_page):
        assert page.view_mode == HISTORY_VIEW_LIST
        assert page.table.isHidden()
        assert page.record_list.viewMode() == QListView.ViewMode.ListMode

    window.history_page.table_view_button.click()
    assert window.config.history_view_mode == HISTORY_VIEW_TABLE
    assert window.global_history_page.view_mode == HISTORY_VIEW_TABLE
    assert saved == [HISTORY_VIEW_TABLE]

    # 从全局搜索结果页切换: 普通页跟着变, 配置只存一次
    saved.clear()
    window.global_history_page.card_view_button.click()
    assert window.history_page.view_mode == HISTORY_VIEW_CARD
    assert window.global_history_page.view_mode == HISTORY_VIEW_CARD
    assert saved == [HISTORY_VIEW_CARD]

    # 配置里没有这一项(或值不认识)时按默认的卡片视图打开
    plain = MainWindow(FakeStaticController(), DummyHistoryController(), FakePlayerController(), AppConfig())
    qtbot.addWidget(plain)
    assert plain.history_page.view_mode == HISTORY_VIEW_CARD
    assert plain.global_history_page.view_mode == HISTORY_VIEW_CARD
    assert plain.history_page.table.isHidden()
