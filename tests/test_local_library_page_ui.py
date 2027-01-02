from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from atv_player.controllers.local_media_controller import LocalMediaController
from atv_player.local_media import LOCAL_LIBRARY_VIEW_BROWSE, LOCAL_LIBRARY_VIEW_POSTER
from atv_player.models import AppConfig, VodItem
from atv_player.ui.local_library_page import LocalLibraryPage, _SCRAPE_INTERVAL_MS


class _FakeConfig:
    def __init__(self, view: str = LOCAL_LIBRARY_VIEW_POSTER) -> None:
        self.local_library_view = view
        self.local_library_roots: list[str] = []


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")


@pytest.fixture
def library(tmp_path: Path):
    for name in ("Alpha", "Beta", "Gamma"):
        _write(tmp_path / name / f"{name}.S01E01.mkv")
    return tmp_path


def _make_page(qtbot, library: Path, *, view: str = LOCAL_LIBRARY_VIEW_POSTER, work_metadata=None):
    config = _FakeConfig(view)
    config.local_library_roots = [str(library)]
    controller = LocalMediaController(config_loader=lambda: config, work_metadata=work_metadata)
    page = LocalLibraryPage(controller, config=config, save_config=lambda: None)
    qtbot.addWidget(page)
    return page, controller, config


def _wait_idle(page, timeout_ms: int = 5000) -> None:
    from PySide6.QtTest import QTest
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if not page._scrape_queue and not page._scrape_in_flight:
            return
        QTest.qWait(20)
    raise AssertionError("scrape queue did not drain")


def test_page_defaults_to_poster_wall_and_lists_works(qtbot, library: Path) -> None:
    page, _controller, _config = _make_page(qtbot, library)
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(page.items) == 3, timeout=3000)
    assert {item.vod_tag for item in page.items} == {"work"}
    assert page.poster_view_button.isChecked() and not page.browse_view_button.isChecked()


def test_view_toggle_switches_listing_and_persists(qtbot, library: Path) -> None:
    page, _controller, config = _make_page(qtbot, library)
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(page.items) == 3, timeout=3000)

    page.set_view_mode(LOCAL_LIBRARY_VIEW_BROWSE)
    qtbot.waitUntil(lambda: {item.vod_tag for item in page.items} == {"folder"}, timeout=3000)
    assert config.local_library_view == LOCAL_LIBRARY_VIEW_BROWSE
    assert page.browse_view_button.isChecked()

    page.set_view_mode(LOCAL_LIBRARY_VIEW_POSTER)
    qtbot.waitUntil(lambda: {item.vod_tag for item in page.items} == {"work"}, timeout=3000)
    assert config.local_library_view == LOCAL_LIBRARY_VIEW_POSTER


def test_scrape_queue_enriches_bare_cards_one_by_one(qtbot, library: Path) -> None:
    hydrated: list[str] = []
    release = threading.Event()

    class _Metadata:
        def enrich_cached(self, item):
            if item.vod_id in hydrated:
                item.vod_pic = f"http://img/{Path(item.vod_id).name}.jpg"

        def detail_identity(self, item):
            return ("tv", "1") if item.vod_id in hydrated else None

        def hydrate(self, item):
            hydrated.append(item.vod_id)
            release.wait(2.0)
            return item

    page, _controller, _config = _make_page(qtbot, library, work_metadata=_Metadata())
    page.ensure_loaded()
    # 第一张卡已在后台刮(队列在途),此时列表上三张都还是光着的
    qtbot.waitUntil(lambda: len(hydrated) == 1, timeout=3000)
    release.set()
    qtbot.waitUntil(lambda: len(hydrated) == 3, timeout=8000)
    _wait_idle(page)
    # 每张刮完后页面用缓存重新 enrich 了那张卡
    qtbot.waitUntil(lambda: all(item.vod_pic for item in page.items), timeout=3000)
    assert all(item.vod_pic.startswith("http://img/") for item in page.items)
    assert not page.status_label.text().startswith("正在刮削")


def test_scrape_queue_skips_cards_with_cache_and_respects_attempted(qtbot, library: Path) -> None:
    hydrated: list[str] = []

    class _Metadata:
        def enrich_cached(self, item):
            if Path(item.vod_id).name == "Alpha":
                item.vod_pic = "http://img/alpha.jpg"

        def detail_identity(self, item):
            return ("tv", "1") if Path(item.vod_id).name == "Alpha" else None

        def hydrate(self, item):
            hydrated.append(item.vod_id)
            return item  # 刮了也没改进(模拟失败):下一次不该再排

    page, controller, _config = _make_page(qtbot, library, work_metadata=_Metadata())
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(hydrated) == 2, timeout=5000)  # Beta, Gamma(Alpha 有缓存不排)
    _wait_idle(page)
    assert {Path(v).name for v in hydrated} == {"Beta", "Gamma"}

    # 没改进的作品本轮不再排队(避免看一页刮一页死循环)
    assert all(not controller.work_needs_scrape(item) for item in page.items if Path(item.vod_id).name != "Alpha")


def test_refresh_clears_attempted_memory(qtbot, library: Path) -> None:
    hydrated: list[str] = []

    class _Metadata:
        def enrich_cached(self, item):
            return None

        def detail_identity(self, item):
            return None

        def hydrate(self, item):
            hydrated.append(item.vod_id)
            return item

    page, _controller, _config = _make_page(qtbot, library, work_metadata=_Metadata())
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(hydrated) == 3, timeout=5000)
    _wait_idle(page)

    page.refresh_button.click()
    qtbot.waitUntil(lambda: len(hydrated) == 6, timeout=5000)  # 刷新后又刮了三张


def test_browse_view_never_queues_scrapes(qtbot, library: Path) -> None:
    hydrated: list[str] = []

    class _Metadata:
        def enrich_cached(self, item):
            return None

        def detail_identity(self, item):
            return None

        def hydrate(self, item):
            hydrated.append(item.vod_id)

    page, _controller, _config = _make_page(qtbot, library, view=LOCAL_LIBRARY_VIEW_BROWSE, work_metadata=_Metadata())
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(page.items) == 3, timeout=3000)
    from PySide6.QtTest import QTest
    QTest.qWait(200)
    assert hydrated == []


def test_page_works_without_metadata_backend(qtbot, library: Path) -> None:
    page, _controller, _config = _make_page(qtbot, library, work_metadata=None)
    page.ensure_loaded()
    qtbot.waitUntil(lambda: len(page.items) == 3, timeout=3000)
    assert all(not item.vod_pic for item in page.items)
    assert not page.status_label.text().startswith("正在刮削")


def test_empty_state_hint_without_roots(qtbot, tmp_path: Path) -> None:
    page, _controller, _config = _make_page(qtbot, tmp_path / "does-not-exist")
    page.show()
    page.ensure_loaded()
    qtbot.waitUntil(lambda: page._empty_hint_label.isVisible(), timeout=3000)
    assert "高级设置" in page._empty_hint_label.text()
    # 有目录时空态提示收起
    page._config.local_library_roots = [str(tmp_path)]
    tmp_path.mkdir(exist_ok=True)
    page.refresh_library_state()
    assert not page._empty_hint_label.isVisible()
