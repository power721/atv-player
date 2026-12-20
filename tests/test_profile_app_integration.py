"""profile 与应用装配的接缝:启动闸门、同步闸门、应用内切换。

这里只验证"profile 改变了哪些既有行为",profile 自身的规则在 test_user_profiles.py。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon

import atv_player.app as app_module
from atv_player import paths
from atv_player import user_profiles as up
from atv_player.app import AppCoordinator
from atv_player.models import AppConfig, AppIdentity, HistoryRecord


@pytest.fixture(autouse=True)
def _reset_profile_state():
    previous_argv = sys.argv[:]
    previous_profile = up.get_active_profile()
    yield
    sys.argv[:] = previous_argv
    up.take_pending_relaunch()
    paths.set_active_profile()
    up.set_active_profile(previous_profile)


def _fast_hash(password: str, **_kwargs) -> up.PasswordHash:
    return up.hash_password(password, iterations=1_000)


def _make_store(tmp_path) -> up.ProfileStore:
    return up.ProfileStore(
        tmp_path / "share" / "atv-player",
        tmp_path / "cache" / "atv-player",
        hasher=_fast_hash,
    )


# ── 启动装配 ────────────────────────────────────────────────────────────────


class _FakeApplication:
    def __init__(self, args) -> None:
        self.args = args
        self.window_icon = None

    def setApplicationName(self, name: str) -> None:
        self.application_name = name

    def setApplicationVersion(self, version: str) -> None:
        self.application_version = version

    def setWindowIcon(self, icon: QIcon) -> None:
        self.window_icon = icon


def _boot(tmp_path, monkeypatch):
    """让真实的 build_application() 跑在临时目录上:只挪走系统标准路径。"""

    class FakeThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self._target = target
            self.daemon = daemon

        def start(self) -> None:
            self._target()

    def writable_location(location):
        kind = (
            "share"
            if location == paths.QStandardPaths.StandardLocation.GenericDataLocation
            else "cache"
        )
        return str(tmp_path / kind)

    monkeypatch.setattr(paths.QStandardPaths, "writableLocation", writable_location)
    monkeypatch.setattr(app_module, "QApplication", _FakeApplication)
    monkeypatch.setattr(app_module.threading, "Thread", FakeThread)


def _root(tmp_path) -> Path:
    return tmp_path / "share" / "atv-player"


def _gate_must_not_open(monkeypatch) -> None:
    def unexpected_gate(*_args, **_kwargs):
        raise AssertionError("profile gate must not open")

    monkeypatch.setattr(app_module, "run_profile_gate", unexpected_gate)


def test_build_application_boots_single_profile_without_gate_and_leaves_argv_alone(
    monkeypatch, tmp_path
) -> None:
    _boot(tmp_path, monkeypatch)
    _gate_must_not_open(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["atv-player", "--foo", "bar"], raising=False)

    app, _repo, _service = app_module.build_application()

    # 只有一个未上锁的 profile 时与引入 profile 之前完全一致:不弹界面、不写注册表。
    assert app.args == ["atv-player", "--foo", "bar"]
    assert up.get_active_profile().is_default
    assert paths.app_data_dir() == paths.app_root_data_dir() == _root(tmp_path)
    assert not (_root(tmp_path) / up.REGISTRY_FILENAME).exists()


def test_build_application_enters_requested_profile_and_strips_the_argument(
    monkeypatch, tmp_path
) -> None:
    _boot(tmp_path, monkeypatch)
    store = _make_store(tmp_path)
    created = store.create("孩子")
    _boot(tmp_path, monkeypatch)
    _gate_must_not_open(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["atv-player", "--profile", created.id, "--foo"], raising=False
    )

    app, repo, _service = app_module.build_application()

    assert app.args == ["atv-player", "--foo"]
    assert sys.argv == ["atv-player", "--foo"]
    assert up.get_active_profile().id == created.id
    assert up.get_active_profile().name == "孩子"
    assert paths.app_data_dir() == _root(tmp_path) / "profiles" / created.id
    # 缓存不随 profile 走:海报、元数据等缓存各 profile 共用。
    assert paths.app_cache_dir() == tmp_path / "cache" / "atv-player"
    # 仓储跟着 profile 走,默认 profile 的 app.db 不会被碰到。
    assert repo.database_path == paths.app_data_dir() / "app.db"
    assert repo.database_path.is_file()
    assert not (_root(tmp_path) / "app.db").exists()
    assert _make_store(tmp_path).active_id == created.id


def test_build_application_unlocks_requested_profile_with_environment_ticket(
    monkeypatch, tmp_path
) -> None:
    _boot(tmp_path, monkeypatch)
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")
    ticket = store.issue_unlock_ticket(created.id)
    store.save()
    _gate_must_not_open(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["atv-player", "--profile", created.id], raising=False
    )
    monkeypatch.setenv(up.UNLOCK_TICKET_ENV, ticket)

    app_module.build_application()

    assert up.get_active_profile().id == created.id
    # 票据读走即从环境里删掉,免得之后拉起的子进程继承;注册表里也已消费。
    import os

    assert up.UNLOCK_TICKET_ENV not in os.environ
    assert _make_store(tmp_path).registry.tickets == []


def test_build_application_opens_gate_when_requested_profile_is_locked(
    monkeypatch, tmp_path
) -> None:
    _boot(tmp_path, monkeypatch)
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")
    monkeypatch.setattr(
        sys, "argv", ["atv-player", "--profile", created.id], raising=False
    )
    gate_calls: list[str | None] = []

    def gate(_store, *, requested_id=None, parent=None):
        gate_calls.append(requested_id)
        return store.get(created.id)

    monkeypatch.setattr(app_module, "run_profile_gate", gate)

    app_module.build_application()

    assert gate_calls == [created.id]
    assert up.get_active_profile().id == created.id


def test_build_application_raises_gate_cancelled_when_user_backs_out(
    monkeypatch, tmp_path
) -> None:
    _boot(tmp_path, monkeypatch)
    store = _make_store(tmp_path)
    store.create("孩子")
    store.set_startup(up.STARTUP_PICKER)
    monkeypatch.setattr(app_module, "run_profile_gate", lambda *_args, **_kwargs: None)

    with pytest.raises(up.ProfileGateCancelled):
        app_module.build_application()

    assert up.get_active_profile().is_default
    assert paths.app_data_dir() == paths.app_root_data_dir()


# ── 同步闸门 ────────────────────────────────────────────────────────────────


class _FakeApiClient:
    playback_sync_identity = "identity-1"

    def __init__(self, base_url: str, token: str = "", vod_token: str = "") -> None:
        self.base_url = base_url
        self.token = token
        self.vod_token = vod_token

    def set_vod_token(self, vod_token: str) -> None:
        self.vod_token = vod_token

    def get_capabilities(self) -> dict[str, bool]:
        return {"emby": True, "jellyfin": True, "feiniu": True, "bilibili": True}


class _StubPluginManager:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def backfill_source_metadata(self) -> None:
        return None

    def handle_spider_proxy_request(self, *_args, **_kwargs):
        return None

    def load_enabled_plugins(self, drive_detail_loader=None):
        return []


class _StubMainWindow(QObject):
    logout_requested = Signal()

    def __init__(self, **kwargs) -> None:
        super().__init__()
        self.kwargs = kwargs


class _RepoWithDatabase:
    def __init__(self, database_path) -> None:
        self.database_path = database_path
        self.config = AppConfig(
            base_url="http://127.0.0.1:4567",
            username="alice",
            token="auth-123",
            vod_token="vod-123",
        )

    def load_config(self) -> AppConfig:
        return self.config

    def save_config(self, config: AppConfig) -> None:
        self.config = config

    def clear_token(self) -> None:
        self.config.token = ""

    def ensure_app_identity(self) -> AppIdentity:
        return AppIdentity(installation_id="installation-id", created_at=0)


def _show_main_with_real_repositories(
    tmp_path, monkeypatch, *, profile: up.ActiveProfile
):
    sync_services: list[object] = []

    class FakeSyncService:
        def __init__(self, api_client, repository, **_kwargs) -> None:
            self.repository = repository
            self.started = False
            sync_services.append(self)

        def start(self) -> None:
            self.started = True

        def flush(self) -> None:
            return None

        def deleteLater(self) -> None:
            return None

    monkeypatch.setattr(app_module, "ApiClient", _FakeApiClient)
    monkeypatch.setattr(app_module, "SpiderPluginLoader", lambda cache_dir: object())
    monkeypatch.setattr(app_module, "SpiderPluginManager", _StubPluginManager)
    monkeypatch.setattr(app_module, "MainWindow", _StubMainWindow)
    monkeypatch.setattr(app_module, "PlaybackHistorySyncService", FakeSyncService)
    coordinator = AppCoordinator(
        _RepoWithDatabase(tmp_path / "app.db"), profile=profile
    )
    monkeypatch.setattr(
        coordinator,
        "_build_api_client",
        lambda: _FakeApiClient("http://127.0.0.1:4567", "auth-123", "vod-123"),
    )
    monkeypatch.setattr(
        coordinator, "_start_live_background_refresh", lambda *args: None
    )
    try:
        window = coordinator._show_main()
    finally:
        coordinator.close()
    return window, sync_services


def test_default_profile_still_syncs_playback_progress(tmp_path, monkeypatch) -> None:
    window, sync_services = _show_main_with_real_repositories(
        tmp_path,
        monkeypatch,
        profile=up.ActiveProfile(
            id=up.DEFAULT_PROFILE_ID, name=up.DEFAULT_PROFILE_NAME
        ),
    )

    assert len(sync_services) == 1
    assert sync_services[0].started is True
    assert window.kwargs["history_controller"]._remote_sync_enabled is True
    assert window.kwargs["profile_name"] == up.DEFAULT_PROFILE_NAME
    assert callable(window.kwargs["open_profile_picker"])


def test_non_default_profile_keeps_playback_history_local(
    tmp_path, monkeypatch
) -> None:
    window, sync_services = _show_main_with_real_repositories(
        tmp_path,
        monkeypatch,
        profile=up.ActiveProfile(id="abcd1234", name="孩子"),
    )

    # 只有默认 profile 参与远程播放进度同步。
    assert sync_services == []
    # 没有同步服务消费待上报删除,删除记录时也就不再往队列里写。
    assert window.kwargs["history_controller"]._remote_sync_enabled is False
    assert window.kwargs["profile_name"] == "孩子"


def _history_record() -> HistoryRecord:
    return HistoryRecord(
        id=1,
        key="vod-1",
        vod_name="",
        vod_pic="",
        vod_remarks="",
        episode=0,
        episode_url="",
        position=0,
        opening=0,
        ending=0,
        speed=1.0,
        create_time=10,
        source_kind="browse",
        source_key="",
    )


def test_history_controller_skips_pending_deletions_when_remote_sync_is_off(
    tmp_path,
) -> None:
    from atv_player.controllers.history_controller import HistoryController
    from atv_player.local_playback_history import LocalPlaybackHistoryRepository

    repository = LocalPlaybackHistoryRepository(tmp_path / "app.db")
    record = _history_record()
    HistoryController(None, repository).delete_one(record)
    HistoryController(None, repository, remote_sync_enabled=False).delete_many(
        [record, record]
    )

    assert repository.list_pending_deletions() == [
        ("browse", "", "vod-1", 10),
    ]


# ── 应用内切换 ──────────────────────────────────────────────────────────────


class _FakePicker:
    result: int = 1
    selected: up.ProfileRecord | None = None
    created: list[_FakePicker] = []

    def __init__(
        self,
        store,
        *,
        mode,
        current_id=None,
        requested_id=None,
        parent=None,
    ):
        self.init_kwargs = {"mode": mode, "current_id": current_id}
        _FakePicker.created.append(self)

    def exec(self) -> int:
        return type(self).result


def _coordinator_for_switch(
    tmp_path, monkeypatch, calls: list[tuple]
) -> AppCoordinator:
    coordinator = AppCoordinator(
        _RepoWithDatabase(tmp_path / "app.db"),
        profile=up.ActiveProfile(
            id=up.DEFAULT_PROFILE_ID, name=up.DEFAULT_PROFILE_NAME
        ),
    )
    monkeypatch.setattr(app_module, "ProfilePickerDialog", _FakePicker)
    monkeypatch.setattr(
        app_module,
        "request_relaunch",
        lambda profile_id, ticket="": calls.append(("relaunch", profile_id, ticket)),
    )
    monkeypatch.setattr(
        coordinator, "_quit_for_profile_switch", lambda: calls.append(("quit",))
    )
    coordinator.close()
    return coordinator


def test_in_app_profile_store_knows_it_is_inside_the_active_profile(
    tmp_path, monkeypatch
) -> None:
    calls: list[tuple] = []
    coordinator = _coordinator_for_switch(tmp_path, monkeypatch, calls)

    # 应用内的存储带着"当前所在的 profile":上锁的它也能从自己的会话里被复制。
    store = coordinator._profile_store_factory()
    assert store.session_profile_id == up.DEFAULT_PROFILE_ID
    assert calls == []


def test_switching_to_locked_profile_requests_relaunch_with_one_time_ticket(
    tmp_path, monkeypatch
) -> None:
    calls: list[tuple] = []
    coordinator = _coordinator_for_switch(tmp_path, monkeypatch, calls)
    store = _make_store(tmp_path)
    target = store.create("孩子", password="pw")
    coordinator._profile_store_factory = lambda: store
    _FakePicker.created = []
    _FakePicker.result = 1
    _FakePicker.selected = store.get(target.id)

    coordinator.open_profile_picker()

    picker = _FakePicker.created[0]
    # 以"切换"模式打开,复制配置的来源和当前 profile 都交给对话框。
    assert picker.init_kwargs == {
        "mode": app_module.PICKER_MODE_SWITCH,
        "current_id": up.DEFAULT_PROFILE_ID,
    }
    assert calls[0][0] == "relaunch" and calls[0][1] == target.id
    # 目标上锁:密码在对话框里验过了,发一张一次性票据让新进程免于再问。
    ticket = calls[0][2]
    assert ticket
    assert len(_make_store(tmp_path).registry.tickets) == 1
    assert calls[1] == ("quit",)


def test_switching_to_unlocked_profile_needs_no_ticket(tmp_path, monkeypatch) -> None:
    calls: list[tuple] = []
    coordinator = _coordinator_for_switch(tmp_path, monkeypatch, calls)
    store = _make_store(tmp_path)
    target = store.create("孩子")
    coordinator._profile_store_factory = lambda: store
    _FakePicker.result = 1
    _FakePicker.selected = store.get(target.id)

    coordinator.open_profile_picker()

    assert calls == [("relaunch", target.id, ""), ("quit",)]


def test_cancelling_or_picking_current_profile_does_not_restart(
    tmp_path, monkeypatch
) -> None:
    calls: list[tuple] = []
    coordinator = _coordinator_for_switch(tmp_path, monkeypatch, calls)
    store = _make_store(tmp_path)
    store.create("孩子")
    coordinator._profile_store_factory = lambda: store

    _FakePicker.result = 0
    _FakePicker.selected = store.get(up.DEFAULT_PROFILE_ID)
    coordinator.open_profile_picker()
    _FakePicker.result = 1
    coordinator.open_profile_picker()

    assert calls == []


def test_switch_confirms_only_when_something_is_playing(tmp_path, monkeypatch) -> None:
    calls: list[tuple] = []
    coordinator = _coordinator_for_switch(tmp_path, monkeypatch, calls)
    target = up.ProfileRecord(id="abcd1234", name="孩子")
    questions: list[str] = []
    monkeypatch.setattr(
        app_module.QMessageBox,
        "question",
        lambda *_args: (
            questions.append("asked") or app_module.QMessageBox.StandardButton.No
        ),
    )

    class _Window:
        player_window = None
        manga_window = None

    coordinator.main_window = _Window()
    assert coordinator._confirm_profile_switch(target) is True

    coordinator.main_window.player_window = object()
    assert coordinator._confirm_profile_switch(target) is False
    assert questions == ["asked"]


def test_quit_for_profile_switch_lets_each_window_finish_its_own_shutdown(
    tmp_path, monkeypatch
) -> None:
    calls: list[tuple] = []

    class _Window:
        def __init__(self, name: str) -> None:
            self.name = name

        def _quit_application(self) -> None:
            calls.append(("quit-window", self.name))

    class _Main(_Window):
        def __init__(self) -> None:
            super().__init__("main")
            self.manga_window = _Window("manga")
            self.player_window = _Window("player")

    coordinator = AppCoordinator(
        _RepoWithDatabase(tmp_path / "app.db"),
        profile=up.ActiveProfile(
            id=up.DEFAULT_PROFILE_ID, name=up.DEFAULT_PROFILE_NAME
        ),
    )
    try:
        coordinator.main_window = _Main()

        coordinator._quit_for_profile_switch()
    finally:
        coordinator.close()

    # 播放窗和阅读窗先按各自的退出路径上报进度、落盘,主窗口最后收尾。
    assert calls == [
        ("quit-window", "manga"),
        ("quit-window", "player"),
        ("quit-window", "main"),
    ]


def test_plugin_cache_dir_follows_the_cache_root_the_app_is_given(
    tmp_path, monkeypatch
) -> None:
    """缓存各 profile 共用一棵目录:插件缓存只从本次运行拿到的缓存根往下找。

    插件缓存文件按插件行 id 命名,各 profile 的行 id 会重叠,所以非默认 profile 的那一份
    收在 plugins/profiles/<id>/ 下。
    """
    seen: list[Path] = []

    def fake_loader(cache_dir):
        seen.append(cache_dir)
        return object()

    monkeypatch.setattr(app_module, "SpiderPluginLoader", fake_loader)
    monkeypatch.setattr(app_module, "SpiderPluginManager", _StubPluginManager)
    redirected = tmp_path / "redirected-cache"
    monkeypatch.setattr(app_module, "app_cache_dir", lambda: redirected)

    for profile_id in (up.DEFAULT_PROFILE_ID, "abcd1234"):
        coordinator = AppCoordinator(
            _RepoWithDatabase(tmp_path / "app.db"),
            profile=up.ActiveProfile(id=profile_id, name="孩子"),
        )
        coordinator.close()

    assert seen == [
        redirected / "plugins",
        redirected / "plugins" / "profiles" / "abcd1234",
    ]
