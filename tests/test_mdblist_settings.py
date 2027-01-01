import sqlite3
from pathlib import Path

from atv_player.metadata.mdblist_client import MDBListAccount, MDBListError
from atv_player.models import AppConfig
from atv_player.storage import SettingsRepository
from atv_player.ui import advanced_settings_dialog as dialog_module
from atv_player.ui.advanced_settings_dialog import (
    AdvancedSettingsDialog,
    _InitialContentSignals,
    _test_mdblist_in_background,
)


def _dialog(qtbot, config: AppConfig, save_config=lambda: None) -> AdvancedSettingsDialog:
    dialog = AdvancedSettingsDialog(config, save_config=save_config)
    qtbot.addWidget(dialog)
    return dialog


def test_advanced_settings_dialog_loads_mdblist_fields(qtbot) -> None:
    config = AppConfig(
        metadata_mdblist_api_key="secret-key",
        metadata_mdblist_lists=["https://mdblist.com/lists/snoak/imdb-top-250-movies", "a/b"],
    )

    dialog = _dialog(qtbot, config)

    assert dialog.mdblist_api_key_edit.text() == "secret-key"
    assert dialog.mdblist_lists_edit.toPlainText() == "https://mdblist.com/lists/snoak/imdb-top-250-movies\na/b"
    assert dialog.mdblist_test_status_label.text() == ""


def test_advanced_settings_dialog_saves_mdblist_fields(qtbot) -> None:
    config = AppConfig()
    saved: list[tuple[str, list[str]]] = []
    dialog = _dialog(
        qtbot,
        config,
        save_config=lambda: saved.append((config.metadata_mdblist_api_key, config.metadata_mdblist_lists)),
    )

    dialog.mdblist_api_key_edit.setText("  secret-key  ")
    dialog.mdblist_lists_edit.setPlainText(" https://mdblist.com/lists/snoak/imdb-top-250-movies \n\n  a/b  \n")
    dialog._save()

    assert config.metadata_mdblist_api_key == "secret-key"
    assert config.metadata_mdblist_lists == ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "a/b"]
    assert saved == [("secret-key", ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "a/b"])]


def test_advanced_settings_dialog_mdblist_test_requires_key(qtbot) -> None:
    dialog = _dialog(qtbot, AppConfig())

    dialog._test_mdblist()

    assert dialog.mdblist_test_status_label.text() == "请先填写 MDBList API Key"
    assert dialog.mdblist_test_button.isEnabled()
    assert dialog.mdblist_test_button.text() == "测试连接"


def test_advanced_settings_dialog_mdblist_test_result_updates_status(qtbot) -> None:
    dialog = _dialog(qtbot, AppConfig())

    dialog._apply_mdblist_test_result((True, "账户 snoak(free),剩余请求额度 988"))
    assert dialog.mdblist_test_status_label.text() == "✅ 账户 snoak(free),剩余请求额度 988"
    assert dialog.mdblist_test_button.isEnabled()

    dialog._apply_mdblist_test_result((False, "MDBList 密钥无效或已过期,请在高级设置中检查"))
    assert dialog.mdblist_test_status_label.text() == "❌ MDBList 密钥无效或已过期,请在高级设置中检查"


def _collect_background_result(monkeypatch, fake_client, api_key, lists):
    results: list[tuple[bool, str]] = []
    signals = _InitialContentSignals()
    signals.mdblist_test_finished.connect(lambda result: results.append(result))
    monkeypatch.setattr(dialog_module, "MDBListClient", fake_client)

    _test_mdblist_in_background(signals, api_key, lists)

    assert len(results) == 1
    return results[0]


def test_mdblist_background_test_reports_account_quota_and_parseable_lists(monkeypatch) -> None:
    seen_keys: list[str] = []

    class FakeClient:
        def __init__(self, api_key: str) -> None:
            seen_keys.append(api_key)

        def get_user(self) -> MDBListAccount:
            return MDBListAccount(username="snoak", plan="free", rate_limit_remaining=988)

    ok, message = _collect_background_result(
        monkeypatch,
        FakeClient,
        "secret-key",
        ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "not a list", "a/b"],
    )

    assert seen_keys == ["secret-key"]
    assert ok is True
    assert message == "账户 snoak(free),剩余请求额度 988;片单地址 2 条可用,1 条无法识别"


def test_mdblist_background_test_without_lists_only_reports_account(monkeypatch) -> None:
    class FakeClient:
        def __init__(self, api_key: str) -> None:
            pass

        def get_user(self) -> MDBListAccount:
            return MDBListAccount(username="snoak")

    ok, message = _collect_background_result(monkeypatch, FakeClient, "secret-key", [])

    assert (ok, message) == (True, "账户 snoak")


def test_mdblist_background_test_turns_api_error_into_failure_message(monkeypatch) -> None:
    class FakeClient:
        def __init__(self, api_key: str) -> None:
            pass

        def get_user(self) -> MDBListAccount:
            raise MDBListError("MDBList 密钥无效或已过期,请在高级设置中检查", 401)

    ok, message = _collect_background_result(monkeypatch, FakeClient, "secret-key", [])

    assert (ok, message) == (False, "MDBList 密钥无效或已过期,请在高级设置中检查")


# ---------- 存储 ----------


def test_settings_repository_saves_mdblist_config(tmp_path: Path) -> None:
    repo = SettingsRepository(tmp_path / "app.db")
    config = repo.load_config()
    assert config.metadata_mdblist_api_key == ""
    assert config.metadata_mdblist_lists == []
    config.metadata_mdblist_api_key = "secret-key"
    config.metadata_mdblist_lists = ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "a/b"]

    repo.save_config(config)
    saved = SettingsRepository(tmp_path / "app.db").load_config()

    assert saved.metadata_mdblist_api_key == "secret-key"
    assert saved.metadata_mdblist_lists == ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "a/b"]


def test_settings_repository_migrates_legacy_row_without_mdblist_columns(tmp_path: Path) -> None:
    repo = SettingsRepository(tmp_path / "app.db")
    config = repo.load_config()
    config.metadata_tmdb_api_key = "tmdb-keep"
    config.metadata_mdblist_api_key = "secret-key"
    repo.save_config(config)
    legacy_path = tmp_path / "legacy.db"
    legacy_path.write_bytes((tmp_path / "app.db").read_bytes())
    connection = sqlite3.connect(legacy_path)
    connection.execute("ALTER TABLE app_config DROP COLUMN metadata_mdblist_api_key")
    connection.execute("ALTER TABLE app_config DROP COLUMN metadata_mdblist_lists")
    connection.commit()
    connection.close()

    migrated = SettingsRepository(legacy_path).load_config()

    assert migrated.metadata_mdblist_api_key == ""
    assert migrated.metadata_mdblist_lists == []
    assert migrated.metadata_tmdb_api_key == "tmdb-keep"
