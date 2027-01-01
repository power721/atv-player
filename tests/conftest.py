import os

import pytest
from PySide6.QtWidgets import QApplication

import atv_player.danmaku.cache as danmaku_cache_module
import atv_player.image_headers as image_headers_module
import atv_player.plugins.compat.base.spider as spider_base_module
import atv_player.ui.poster_loader as poster_loader_module

# Force a headless Qt backend so pytest-qt does not depend on a live X server.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def isolate_danmaku_cache_dir(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(
        danmaku_cache_module,
        "app_cache_dir",
        lambda: tmp_path / "app-cache",
    )


@pytest.fixture(autouse=True)
def isolate_proxy_decider_loaders():
    poster_loader_module.set_proxy_decider_loader(None)
    spider_base_module.set_proxy_decider_loader(None)
    spider_base_module.set_proxy_server_provider(None)
    yield
    poster_loader_module.set_proxy_decider_loader(None)
    spider_base_module.set_proxy_decider_loader(None)
    spider_base_module.set_proxy_server_provider(None)


@pytest.fixture(autouse=True)
def isolate_pic_headers_registry():
    image_headers_module.reset_pic_headers()
    yield
    image_headers_module.reset_pic_headers()


@pytest.fixture(autouse=True)
def cleanup_qt_top_level_widgets(request: pytest.FixtureRequest):
    yield

    if "qtbot" not in request.fixturenames:
        return
    app = QApplication.instance()
    if app is None:
        return

    widgets = list(app.topLevelWidgets())
    for widget in widgets:
        if hasattr(widget, "_quit_requested"):
            widget._quit_requested = True
        if hasattr(widget, "_app_quit_requested"):
            widget._app_quit_requested = True
    for widget in widgets:
        widget.close()


@pytest.fixture(autouse=True)
def isolate_manga_library(request, monkeypatch, tmp_path_factory):
    if "qtbot" in request.fixturenames:
        directory = None

        def data_directory():
            nonlocal directory
            if directory is None:
                directory = tmp_path_factory.mktemp("manga-library")
            return directory

        monkeypatch.setattr("atv_player.manga_library.app_data_dir", data_directory)
