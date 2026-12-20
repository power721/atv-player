from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from atv_player import user_profiles as up
from atv_player.favorite_tmdb_bindings import FavoriteTMDBBindingRepository
from atv_player.favorites_repository import FavoritesRepository
from atv_player.following_repository import FollowingRepository
from atv_player.live_epg_repository import LiveEpgRepository
from atv_player.live_source_repository import LiveSourceRepository
from atv_player.local_playback_history import LocalPlaybackHistoryRepository
from atv_player.metadata.bindings import MetadataBindingRepository
from atv_player.metadata.episode_title_overrides import EpisodeTitleOverrideRepository
from atv_player.plugins.repository import SpiderPluginRepository
from atv_player.storage import SettingsRepository

_ALL_REPOSITORIES = (
    LocalPlaybackHistoryRepository,
    FavoritesRepository,
    FollowingRepository,
    SpiderPluginRepository,
    LiveSourceRepository,
    LiveEpgRepository,
    FavoriteTMDBBindingRepository,
    MetadataBindingRepository,
    EpisodeTitleOverrideRepository,
)
_ALL_CLASSIFIED_TABLES = (
    *up.SEED_CONFIG_TABLES,
    *up.SEED_SOURCE_TABLES,
    *up.SEED_PERSONAL_TABLES,
)


@pytest.fixture(autouse=True)
def _reset_active_profile() -> None:
    previous = up.get_active_profile()
    up.take_pending_relaunch()
    yield
    up.take_pending_relaunch()
    up.set_active_profile(previous)


def _fast_hash(password: str, **_kwargs) -> up.PasswordHash:
    return up.hash_password(password, iterations=1_000)


def _make_store(tmp_path: Path, **kwargs) -> up.ProfileStore:
    return up.ProfileStore(
        tmp_path / "data", tmp_path / "cache", hasher=_fast_hash, **kwargs
    )


def _open(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


def _count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _insert_minimal_row(connection: sqlite3.Connection, table: str) -> None:
    """给表塞一行:只填没有默认值的 NOT NULL 列。"""
    names: list[str] = []
    values: list[object] = []
    for _cid, name, column_type, not_null, default, _pk in connection.execute(
        f"PRAGMA table_info({table})"
    ).fetchall():
        if not not_null or default is not None:
            continue
        names.append(str(name))
        column_kind = str(column_type).upper()
        values.append(
            0 if "INT" in column_kind else 0.0 if "REAL" in column_kind else ""
        )
    if not names:
        connection.execute(f"INSERT INTO {table} DEFAULT VALUES")
        return
    connection.execute(
        f"INSERT INTO {table} ({', '.join(names)}) "
        f"VALUES ({', '.join('?' * len(names))})",
        values,
    )


def _build_used_default_profile(tmp_path: Path) -> up.ProfileStore:
    """在数据根里造一个"用过"的默认 profile:全部表都有数据,插件缓存文件也在。"""
    store = _make_store(tmp_path)
    db_path = store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db"
    SettingsRepository(db_path)
    for repository_class in _ALL_REPOSITORIES:
        repository_class(db_path)
    plugin_dir = store.plugin_cache_dir(up.DEFAULT_PROFILE_ID)
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin_1.py").write_text("# plugin", encoding="utf-8")
    connection = _open(db_path)
    try:
        with connection:
            for table in _ALL_CLASSIFIED_TABLES:
                if table == "app_config":
                    continue  # SettingsRepository 已插入唯一一行
                try:
                    _insert_minimal_row(connection, table)
                except sqlite3.Error:
                    continue  # media_playback_history_account 只在旧库迁移途中存在
            connection.execute(
                """
                UPDATE app_config SET
                    last_active_window = 'player',
                    last_path = '/movie',
                    last_selected_tab = 'live',
                    global_search_history = '["secret"]',
                    following_backend_enabled = 1, following_backend_auto_subscribe = 1
                """
            )
            connection.execute(
                "UPDATE spider_plugins SET cached_file_path = ? WHERE id = 1",
                (str(plugin_dir / "plugin_1.py"),),
            )
    finally:
        connection.close()
    return store


# ── 注册表 ──────────────────────────────────────────────────────────────────


def test_every_app_db_table_is_classified_for_profile_copy(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    db_path = store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db"
    SettingsRepository(db_path)
    for repository_class in _ALL_REPOSITORIES:
        repository_class(db_path)
    connection = _open(db_path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()

    # 新增表必须进 SEED_*_TABLES 之一,否则复制 profile 会把漏归类的个人数据原样带走。
    assert tables - {"sqlite_sequence"} <= set(_ALL_CLASSIFIED_TABLES)


def test_registry_missing_file_is_default_only_and_not_written(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    assert [record.id for record in store.profiles] == [up.DEFAULT_PROFILE_ID]
    assert store.profiles[0].name == up.DEFAULT_PROFILE_NAME
    assert not store.registry_path.exists()


def test_registry_roundtrip_keeps_profiles_password_and_startup(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")

    store.set_startup(up.STARTUP_PICKER)
    store.set_active(created.id)
    reloaded = _make_store(tmp_path)

    assert [record.id for record in reloaded.profiles] == [
        up.DEFAULT_PROFILE_ID,
        created.id,
    ]
    assert reloaded.get(created.id).name == "孩子"
    assert reloaded.get(created.id).has_password
    assert reloaded.verify_password(created.id, "pw")
    assert reloaded.startup == up.STARTUP_PICKER
    assert reloaded.active_id == created.id
    payload = json.loads(store.registry_path.read_text(encoding="utf-8"))
    assert payload["version"] == up.REGISTRY_VERSION
    # 落盘的只有哈希,不能有明文密码。
    assert "pw" not in json.dumps(payload)


def test_registry_corrupt_file_is_moved_aside(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.registry_path.parent.mkdir(parents=True, exist_ok=True)
    store.registry_path.write_text("{not json", encoding="utf-8")

    recovered = _make_store(tmp_path)

    assert [record.id for record in recovered.profiles] == [up.DEFAULT_PROFILE_ID]
    quarantined = list(store.registry_path.parent.glob("profiles.json.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == "{not json"


def test_registry_invalid_entries_are_dropped_and_default_always_first(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    store.registry_path.parent.mkdir(parents=True, exist_ok=True)
    store.registry_path.write_text(
        json.dumps(
            {
                "version": 1,
                "active_id": "missing-profile",
                "startup": "nonsense",
                "profiles": [
                    {"id": "abcd1234", "name": "  孩子  "},
                    {"id": "../escape", "name": "坏 id"},
                    {"id": "abcd1234", "name": "重复 id"},
                    {"id": "beef0001", "name": "   "},
                    "garbage",
                    {"id": "default", "name": "爸爸", "password": {"algo": "unknown"}},
                ],
            }
        ),
        encoding="utf-8",
    )

    recovered = _make_store(tmp_path)

    assert [record.id for record in recovered.profiles] == [
        up.DEFAULT_PROFILE_ID,
        "abcd1234",
    ]
    assert recovered.profiles[0].name == "爸爸"
    assert recovered.profiles[0].has_password is False
    assert recovered.profiles[1].name == "孩子"
    assert recovered.active_id == up.DEFAULT_PROFILE_ID
    assert recovered.startup == up.STARTUP_LAST


# ── 密码 ────────────────────────────────────────────────────────────────────


def test_password_hash_roundtrip_and_verify() -> None:
    stored = up.hash_password("正确的马蹄钉", iterations=2_000)

    assert stored.to_json()["algo"] == up.PASSWORD_ALGO
    restored = up.PasswordHash.from_json(stored.to_json())
    assert restored is not None
    assert up.verify_password("正确的马蹄钉", restored)
    assert not up.verify_password("错误的马蹄钉", restored)
    # 首尾空白不算密码的一部分,避免看不见的空格把人锁在外面。
    assert up.verify_password("  正确的马蹄钉 \n", restored)
    assert not up.verify_password("", restored)
    assert up.verify_password("", None)


def test_password_hash_rejects_unknown_algo_or_malformed_payload() -> None:
    stored = up.hash_password("pw", iterations=1_000)

    unknown = dict(stored.to_json(), algo="md5")
    missing_salt = dict(stored.to_json(), salt="")
    bad_iterations = dict(stored.to_json(), iterations="many")

    assert up.PasswordHash.from_json(unknown) is None
    assert up.PasswordHash.from_json(missing_salt) is None
    assert up.PasswordHash.from_json(bad_iterations) is None
    assert up.PasswordHash.from_json(None) is None


def test_failure_delay_starts_after_five_misses_and_caps_at_thirty_seconds() -> None:
    delays = [up.password_failure_delay_seconds(failures) for failures in range(0, 13)]

    assert delays[:6] == [0.0] * 6
    assert delays[6:9] == [1.0, 2.0, 4.0]
    assert delays[-1] == 30.0


def test_validate_profile_name_rules() -> None:
    taken = {"abcd1234": "孩子"}

    assert up.validate_profile_name("  爸爸  ", taken=taken) == "爸爸"
    assert up.validate_profile_name("孩子", taken=taken, self_id="abcd1234") == "孩子"
    with pytest.raises(up.ProfileError):
        up.validate_profile_name("   ", taken=taken)
    with pytest.raises(up.ProfileError):
        up.validate_profile_name("x" * (up.MAX_PROFILE_NAME_LENGTH + 1), taken=taken)
    with pytest.raises(up.ProfileError):
        up.validate_profile_name("孩子 ", taken=taken)
    with pytest.raises(up.ProfileError):
        up.validate_profile_name("孩子", taken=taken, self_id="default")


# ── 启动决策 ────────────────────────────────────────────────────────────────


def test_startup_single_unlocked_profile_enters_directly_without_writing_registry(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)

    record = store.resolve_startup()

    assert record is not None and record.id == up.DEFAULT_PROFILE_ID
    assert not store.registry_path.exists()


def test_startup_picker_mode_requires_gate(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子")

    assert store.resolve_startup() is not None
    store.set_startup(up.STARTUP_PICKER)
    assert store.resolve_startup() is None
    # 只剩一个 profile 时选择器没有意义,照样直接进入。
    store.delete(created.id)
    assert store.resolve_startup() is not None


def test_startup_last_profile_locked_requires_gate(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")
    store.set_active(created.id)

    assert _make_store(tmp_path).resolve_startup() is None
    store.set_password(created.id, "", current_password="pw")
    assert _make_store(tmp_path).resolve_startup() is not None


def test_startup_requested_profile_needs_ticket_only_when_locked(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")

    assert store.resolve_startup(requested_id="deadbeef") is None
    assert store.resolve_startup(requested_id=created.id) is None

    ticket = store.issue_unlock_ticket(created.id)
    assert store.resolve_startup(requested_id=created.id, unlock_ticket="wrong") is None
    # 答错不能把有效票据一起作废。
    accepted = store.resolve_startup(requested_id=created.id, unlock_ticket=ticket)
    assert accepted is not None and accepted.id == created.id
    store.save()
    # 票据一次性:落盘再读回来也用不了第二遍。
    assert (
        _make_store(tmp_path).resolve_startup(
            requested_id=created.id, unlock_ticket=ticket
        )
        is None
    )

    unlocked = store.create("访客")
    assert store.resolve_startup(requested_id=unlocked.id) is not None


def test_unlock_ticket_expires(tmp_path: Path) -> None:
    now = [1_000.0]
    store = _make_store(tmp_path, clock=lambda: now[0])
    created = store.create("孩子", password="pw")
    ticket = store.issue_unlock_ticket(created.id)
    store.save()

    now[0] += up.UNLOCK_TICKET_TTL_SECONDS + 1
    assert (
        _make_store(tmp_path).resolve_startup(
            requested_id=created.id, unlock_ticket=ticket
        )
        is None
    )


# ── 新建与复制 ──────────────────────────────────────────────────────────────


def test_create_blank_profile_writes_registry_and_empty_dir(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    created = store.create("孩子", password="pw")

    assert store.data_dir(created.id).is_dir()
    assert not (store.data_dir(created.id) / "app.db").exists()
    assert store.get(created.id).has_password
    assert store.registry_path.exists()
    assert not store.plugin_cache_dir(created.id).exists()


def test_plugin_cache_of_other_profiles_lives_under_the_shared_plugins_dir(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)

    created = store.create("孩子")

    # 缓存各 profile 共用,缓存清理只认 plugins/。插件缓存文件按插件行 id 命名,
    # 各 profile 的行 id 会重叠,所以非默认的那一份收在 plugins/profiles/<id>/ 下。
    assert (
        store.plugin_cache_dir(up.DEFAULT_PROFILE_ID) == tmp_path / "cache" / "plugins"
    )
    assert (
        store.plugin_cache_dir(created.id)
        == tmp_path / "cache" / "plugins" / "profiles" / created.id
    )
    with pytest.raises(up.ProfileNotFoundError):
        store.plugin_cache_dir("../escape")


def test_create_rejects_duplicate_name_and_missing_seed_source(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create("孩子")
    profiles_dir = tmp_path / "data" / "profiles"
    dirs_before = set(profiles_dir.iterdir())

    with pytest.raises(up.ProfileError):
        store.create("孩子")
    with pytest.raises(up.ProfileError):
        store.create("访客", seed=up.SEED_CONFIG)
    with pytest.raises(up.ProfileNotFoundError):
        store.create("访客", seed=up.SEED_CONFIG, seed_source_id="deadbeef")

    assert len(store.profiles) == 2
    # 失败的新建不留半截目录。
    assert set(profiles_dir.iterdir()) == dirs_before


def test_create_rolls_back_directory_when_copy_fails(tmp_path: Path) -> None:
    store = _build_used_default_profile(tmp_path)
    store.data_dir(up.DEFAULT_PROFILE_ID).joinpath("app.db").write_bytes(
        b"not a database"
    )

    # 数据库层面的错误也包装成 ProfileError,界面才显示得出来。
    with pytest.raises(up.ProfileError, match="复制 profile 失败"):
        store.create("孩子", seed=up.SEED_SOURCES, seed_source_id=up.DEFAULT_PROFILE_ID)

    assert [record.id for record in _make_store(tmp_path).profiles] == [
        up.DEFAULT_PROFILE_ID
    ]
    profiles_dir = tmp_path / "data" / "profiles"
    assert not profiles_dir.exists() or list(profiles_dir.iterdir()) == []


def test_copyable_sources_are_unlocked_profiles_plus_the_current_session(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    guest = store.create("访客")
    locked = store.create("孩子", password="pw")

    # 没有会话(启动闸门里的管理对话框):只能复制未上锁的。
    assert [record.id for record in store.copyable_sources()] == [
        up.DEFAULT_PROFILE_ID,
        guest.id,
    ]
    with pytest.raises(up.ProfileError, match="只能复制"):
        store.create("副本", seed=up.SEED_CONFIG, seed_source_id=locked.id)
    # 失败的新建不留任何痕迹。
    assert [record.id for record in _make_store(tmp_path).profiles] == [
        up.DEFAULT_PROFILE_ID,
        guest.id,
        locked.id,
    ]

    # 当前所在的上锁 profile 可以从自己的会话里复制。
    inside = _make_store(tmp_path, session_profile_id=locked.id)
    assert [record.id for record in inside.copyable_sources()] == [
        up.DEFAULT_PROFILE_ID,
        guest.id,
        locked.id,
    ]
    copied = inside.create("副本", seed=up.SEED_SOURCES, seed_source_id=locked.id)
    assert copied.name == "副本"

    # 别的上锁 profile 仍然不行:等于绕过它的密码。
    other = inside.create("别人", password="pw2")
    with pytest.raises(up.ProfileError, match="只能复制"):
        inside.create("再副本", seed=up.SEED_CONFIG, seed_source_id=other.id)


def test_copy_drops_unknown_tables_instead_of_failing(tmp_path: Path) -> None:
    store = _build_used_default_profile(tmp_path)
    source_db = store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db"
    connection = _open(source_db)
    try:
        with connection:
            connection.execute(
                "CREATE TABLE future_personal_data (id INTEGER PRIMARY KEY, note TEXT)"
            )
            connection.execute(
                "INSERT INTO future_personal_data (note) VALUES ('secret')"
            )
    finally:
        connection.close()

    created = store.create(
        "孩子", seed=up.SEED_SOURCES, seed_source_id=up.DEFAULT_PROFILE_ID
    )

    # 所有版本共用一个 app.db,库里有当前代码不认识的表是常态:复制不能因此失败,
    # 但不认识的表一律当作个人数据,不带回新 profile。
    connection = _open(store.data_dir(created.id) / "app.db")
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()
    assert "future_personal_data" not in tables
    connection = _open(source_db)
    try:
        assert _count(connection, "future_personal_data") == 1
    finally:
        connection.close()


def test_copy_drops_telegram_search_tables_and_fts_shadow_tables(
    tmp_path: Path,
) -> None:
    """复刻 telegram-search 分支在真实 app.db 里留下的表(2026-12-20 用户实测撞上)。"""
    store = _build_used_default_profile(tmp_path)
    source_db = store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db"
    connection = _open(source_db)
    try:
        with connection:
            connection.execute(
                "CREATE TABLE telegram_chats ("
                "chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL, "
                "enabled INTEGER NOT NULL DEFAULT 1)"
            )
            connection.execute(
                "CREATE TABLE telegram_resources ("
                "key TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, "
                "title TEXT NOT NULL DEFAULT '')"
            )
            connection.execute(
                "CREATE VIRTUAL TABLE telegram_resources_fts "
                "USING fts5(key UNINDEXED, title)"
            )
            connection.execute(
                "INSERT INTO telegram_chats (chat_id, title) "
                "VALUES (1, 'private-channel')"
            )
            connection.execute(
                "INSERT INTO telegram_resources (key, chat_id, title) "
                "VALUES ('k1', 1, 'resource')"
            )
            connection.execute(
                "INSERT INTO telegram_resources_fts (key, title) "
                "VALUES ('k1', 'resource')"
            )
    finally:
        connection.close()

    for seed in (up.SEED_CONFIG, up.SEED_SOURCES):
        created = store.create(
            f"copy-{seed}", seed=seed, seed_source_id=up.DEFAULT_PROFILE_ID
        )
        connection = _open(store.data_dir(created.id) / "app.db")
        try:
            objects = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master")
            }
            assert [name for name in objects if name.startswith("telegram_")] == []
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            connection.close()

    # 来源 profile 里的电报频道列表和索引原样保留。
    connection = _open(source_db)
    try:
        assert _count(connection, "telegram_chats") == 1
        assert _count(connection, "telegram_resources") == 1
        assert _count(connection, "telegram_resources_fts") == 1
    finally:
        connection.close()


def test_copy_keeps_shadow_tables_of_a_kept_virtual_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _build_used_default_profile(tmp_path)
    monkeypatch.setattr(
        up, "SEED_SOURCE_TABLES", (*up.SEED_SOURCE_TABLES, "catalog_fts")
    )
    source_db = store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db"
    connection = _open(source_db)
    try:
        with connection:
            connection.execute("CREATE VIRTUAL TABLE catalog_fts USING fts5(title)")
            connection.execute("INSERT INTO catalog_fts (title) VALUES ('kept')")
    finally:
        connection.close()

    with_sources = store.create(
        "孩子", seed=up.SEED_SOURCES, seed_source_id=up.DEFAULT_PROFILE_ID
    )
    connection = _open(store.data_dir(with_sources.id) / "app.db")
    try:
        hits = connection.execute(
            "SELECT COUNT(*) FROM catalog_fts WHERE catalog_fts MATCH 'kept'"
        ).fetchone()[0]
        assert hits == 1
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()

    config_only = store.create(
        "访客", seed=up.SEED_CONFIG, seed_source_id=up.DEFAULT_PROFILE_ID
    )
    connection = _open(store.data_dir(config_only.id) / "app.db")
    try:
        objects = {
            str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master")
        }
        assert [name for name in objects if name.startswith("catalog_fts")] == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_every_table_created_in_source_is_classified_for_profile_copy() -> None:
    """源码里建的新表必须归进 SEED_*_TABLES 之一;归类名单里也不能有写错的名字。"""
    import re

    import atv_player

    pattern = re.compile(
        r"CREATE\s+(?:VIRTUAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"[\"'`\[]?([A-Za-z_][A-Za-z0-9_]*)",
        re.IGNORECASE,
    )
    created: set[str] = set()
    for path in Path(atv_player.__file__).parent.rglob("*.py"):
        created.update(pattern.findall(path.read_text(encoding="utf-8")))
    classified = (
        set(up.SEED_CONFIG_TABLES)
        | set(up.SEED_SOURCE_TABLES)
        | set(up.SEED_PERSONAL_TABLES)
    )

    assert sorted(created - classified) == []

    # 当前源码不建、但真实库里有的表只能登记在这里(其他分支建的、迁移途中的),
    # 这样归类名单里出现拼错的名字时上面那条断言才会发现。
    created_elsewhere = {
        "media_playback_history_account",
        "telegram_chats",
        "telegram_resources",
        "telegram_resources_fts",
    }
    assert sorted(classified - created - created_elsewhere) == []


def test_seed_config_keeps_settings_but_drops_personal_data_and_sources(
    tmp_path: Path,
) -> None:
    store = _build_used_default_profile(tmp_path)
    connection = _open(store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db")
    try:
        connection.execute(
            "UPDATE app_config SET base_url = 'http://nas:4567', token = 'auth-1'"
        )
        connection.commit()
    finally:
        connection.close()

    created = store.create(
        "孩子", seed=up.SEED_CONFIG, seed_source_id=up.DEFAULT_PROFILE_ID
    )

    connection = _open(store.data_dir(created.id) / "app.db")
    try:
        config = connection.execute("SELECT * FROM app_config").fetchone()
        assert config["base_url"] == "http://nas:4567"
        assert config["token"] == "auth-1"
        for table in up.SEED_CONFIG_TABLES:
            assert _count(connection, table) >= 1, table
        for table in (*up.SEED_PERSONAL_TABLES, *up.SEED_SOURCE_TABLES):
            present = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            assert present is None or _count(connection, table) == 0, table
    finally:
        connection.close()
    assert not store.plugin_cache_dir(created.id).exists()


def test_seed_sources_keeps_plugins_and_rewrites_cached_file_path(
    tmp_path: Path,
) -> None:
    store = _build_used_default_profile(tmp_path)

    created = store.create(
        "孩子", seed=up.SEED_SOURCES, seed_source_id=up.DEFAULT_PROFILE_ID
    )

    connection = _open(store.data_dir(created.id) / "app.db")
    try:
        rows = connection.execute(
            "SELECT id, cached_file_path FROM spider_plugins"
        ).fetchall()
        assert [row["id"] for row in rows] == [1]
        copied_path = Path(rows[0]["cached_file_path"])
        assert copied_path == store.plugin_cache_dir(created.id) / "plugin_1.py"
        assert copied_path.read_text(encoding="utf-8") == "# plugin"
        for table in up.SEED_SOURCE_TABLES:
            assert _count(connection, table) >= 1, table
        for table in up.SEED_PERSONAL_TABLES:
            present = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            assert present is None or _count(connection, table) == 0, table
    finally:
        connection.close()
    # 来源 profile 的缓存文件原样保留。
    assert (store.plugin_cache_dir(up.DEFAULT_PROFILE_ID) / "plugin_1.py").is_file()


def test_seeded_profile_resumes_at_main_window_with_fresh_immutable_identity(
    tmp_path: Path,
) -> None:
    store = _build_used_default_profile(tmp_path)
    source_repo = SettingsRepository(store.data_dir(up.DEFAULT_PROFILE_ID) / "app.db")
    source_identity = source_repo.ensure_app_identity().installation_id

    created = store.create(
        "孩子", seed=up.SEED_CONFIG, seed_source_id=up.DEFAULT_PROFILE_ID
    )

    seeded_repo = SettingsRepository(store.data_dir(created.id) / "app.db")
    config = seeded_repo.load_config()
    assert config.last_active_window == "main"
    assert config.last_path == ""
    assert config.last_selected_tab == "douban"
    assert config.following_backend_enabled is False
    assert config.following_backend_auto_subscribe is False
    seeded_identity = seeded_repo.ensure_app_identity().installation_id
    connection = _open(store.data_dir(created.id) / "app.db")
    try:
        search_history = connection.execute(
            "SELECT global_search_history FROM app_config"
        ).fetchone()[0]
        assert json.loads(search_history) == []
        identity = connection.execute(
            "SELECT installation_id FROM app_identity"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            with connection:
                connection.execute(
                    "UPDATE app_identity SET installation_id = 'tampered'"
                )
    finally:
        connection.close()
    assert identity == seeded_identity != source_identity


# ── 重命名、密码、删除 ──────────────────────────────────────────────────────


def test_rename_and_password_flows(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子")

    renamed = store.rename(created.id, " 小孩 ")
    assert renamed.name == "小孩"
    # 默认 profile 名字固定:它是唯一参与远程同步的那个,列表里要认得出来。
    with pytest.raises(up.ProfileError):
        store.rename(up.DEFAULT_PROFILE_ID, "小孩")
    with pytest.raises(up.ProfileError):
        store.rename(up.DEFAULT_PROFILE_ID, "爸爸")

    store.set_password(created.id, "pw")
    assert store.verify_password(created.id, "pw")
    with pytest.raises(up.WrongPasswordError):
        store.set_password(created.id, "new", current_password="wrong")
    store.set_password(created.id, "new", current_password="pw")
    assert store.verify_password(created.id, "new")
    with pytest.raises(up.WrongPasswordError):
        store.set_password(created.id, "", current_password="pw")
    store.set_password(created.id, "", current_password="new")
    assert _make_store(tmp_path).get(created.id).has_password is False


def test_delete_rules_and_cleanup(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    created = store.create("孩子", password="pw")
    (store.data_dir(created.id) / "app.db").write_bytes(b"db")
    store.plugin_cache_dir(created.id).mkdir(parents=True, exist_ok=True)
    (store.plugin_cache_dir(created.id) / "plugin_1.py").write_text(
        "x", encoding="utf-8"
    )
    store.plugin_cache_dir(up.DEFAULT_PROFILE_ID).mkdir(parents=True, exist_ok=True)
    (store.plugin_cache_dir(up.DEFAULT_PROFILE_ID) / "keep.py").write_text(
        "x", encoding="utf-8"
    )
    store.set_active(created.id)

    with pytest.raises(up.ProfileError):
        store.delete(up.DEFAULT_PROFILE_ID)
    with pytest.raises(up.WrongPasswordError):
        store.delete(created.id, password="wrong")
    assert store.data_dir(created.id).is_dir()

    store.delete(created.id, password="pw")

    reloaded = _make_store(tmp_path)
    assert [record.id for record in reloaded.profiles] == [up.DEFAULT_PROFILE_ID]
    assert reloaded.active_id == up.DEFAULT_PROFILE_ID
    assert not store.data_dir(created.id).exists()
    assert not store.plugin_cache_dir(created.id).exists()
    assert (store.plugin_cache_dir(up.DEFAULT_PROFILE_ID) / "keep.py").is_file()
    with pytest.raises(up.ProfileNotFoundError):
        store.data_dir("../escape")
    with pytest.raises(up.ProfileNotFoundError):
        store.delete("deadbeef")


# ── 当前 profile 与重启 ─────────────────────────────────────────────────────


def test_active_profile_defaults_to_default_profile() -> None:
    assert up.get_active_profile().id == up.DEFAULT_PROFILE_ID
    assert up.get_active_profile().is_default

    active = up.set_active_profile(up.ProfileRecord(id="abcd1234", name="孩子"))

    assert active.name == "孩子"
    assert active.is_default is False
    assert up.get_active_profile() is active


def test_extract_launch_options_strips_only_profile_arguments() -> None:
    assert up.extract_launch_options(
        ["app", "--profile", "abcd1234", "--flag", "pos"]
    ) == (
        ["app", "--flag", "pos"],
        "abcd1234",
    )
    assert up.extract_launch_options(["app", "--profile=abcd1234"]) == (
        ["app"],
        "abcd1234",
    )
    assert up.extract_launch_options(["app", "--profile"]) == (
        ["app", "--profile"],
        None,
    )
    assert up.extract_launch_options(["app", "other"]) == (["app", "other"], None)


def test_build_relaunch_command_follows_how_the_app_was_launched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = tmp_path / "atv-player"
    script.write_text("#!/usr/bin/env python\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(script), "--profile", "abcd1234"])
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert up.build_relaunch_command("abcd1234") == (
        sys.executable,
        [str(script.resolve()), "--profile", "abcd1234"],
    )

    # AppImage 必须拉起 $APPIMAGE 本身,AppRun 才会补上平台插件路径等环境。
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/tmp/.mount_X/usr/bin/atv-player")
    monkeypatch.setenv("APPIMAGE", "/home/me/atv-player.AppImage")
    assert up.build_relaunch_command("abcd1234") == (
        "/home/me/atv-player.AppImage",
        ["--profile", "abcd1234"],
    )

    monkeypatch.delenv("APPIMAGE")
    monkeypatch.setattr(sys, "executable", "C:/Apps/atv-player.exe")
    # QProcess.startDetached 把 program 原样当作 argv[0],参数表里不必再带一份。
    assert up.build_relaunch_command("abcd1234") == (
        "C:/Apps/atv-player.exe",
        ["--profile", "abcd1234"],
    )

    monkeypatch.setattr(sys, "argv", ["atv-player"])
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert up.build_relaunch_command("abcd1234")[1] == [
        "-m",
        "atv_player.main",
        "--profile",
        "abcd1234",
    ]


def test_pending_relaunch_is_consumed_once() -> None:
    assert up.take_pending_relaunch() is None

    up.request_relaunch("abcd1234", "ticket")

    assert up.take_pending_relaunch() == ("abcd1234", "ticket")
    assert up.take_pending_relaunch() is None


def test_run_pending_relaunch_passes_ticket_through_environment_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started: list[tuple[str, list[str], str | None]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program: str, arguments: list[str]) -> tuple[bool, int]:
            started.append((program, arguments, os.environ.get(up.UNLOCK_TICKET_ENV)))
            return (True, 4242)

    script = tmp_path / "atv-player"
    script.write_text("#!/usr/bin/env python\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(script)])
    monkeypatch.setattr("PySide6.QtCore.QProcess", FakeProcess)
    monkeypatch.delenv(up.UNLOCK_TICKET_ENV, raising=False)

    assert up.run_pending_relaunch() is False

    up.request_relaunch("abcd1234", "ticket")

    assert up.run_pending_relaunch() is True

    program, arguments, child_environment = started[0]
    assert program == sys.executable
    assert arguments[-2:] == ["--profile", "abcd1234"]
    # 票据只经环境变量传给新进程:不进命令行,用完即从本进程环境里拿掉。
    assert "ticket" not in arguments
    assert child_environment == "ticket"
    assert up.UNLOCK_TICKET_ENV not in os.environ


def test_run_pending_relaunch_reports_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeProcess:
        @staticmethod
        def startDetached(program: str, arguments: list[str]) -> bool:
            return False

    script = tmp_path / "atv-player"
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(script)])
    monkeypatch.setattr("PySide6.QtCore.QProcess", FakeProcess)

    up.request_relaunch("abcd1234")

    assert up.run_pending_relaunch() is False
    # 失败也不重试:票据已随本次请求作废。
    assert up.take_pending_relaunch() is None
