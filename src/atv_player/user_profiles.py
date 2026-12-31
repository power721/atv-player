"""本地 profile:注册表、密码、解锁票据与 profile 目录生命周期。

纯逻辑模块,不依赖 Qt。界面在 ``atv_player.ui.profile_dialogs``,启动装配在
``atv_player.app``。

隔离方式:每个 profile 一个数据目录(默认 profile 就是数据根目录),``paths.app_data_dir()``
在启动时指向它,现有仓储与配置代码不用逐处改。注册表 ``profiles.json`` 放在数据根目录下,
不随 profile 走,密码哈希也只存在这里。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from atv_player.paths import PROFILE_DIR_NAME

logger = logging.getLogger(__name__)

REGISTRY_FILENAME = "profiles.json"
REGISTRY_VERSION = 1

DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "默认"
MAX_PROFILE_NAME_LENGTH = 24
_PROFILE_ID_PATTERN = re.compile(r"^[a-f0-9]{8}$")
_TICKET_DIGEST_PATTERN = re.compile(r"^[a-f0-9]{64}$")

# 启动方式:last=直接进入上次使用的 profile(上锁才弹密码);picker=每次启动先选。
STARTUP_LAST = "last"
STARTUP_PICKER = "picker"
VALID_STARTUP_MODES = (STARTUP_LAST, STARTUP_PICKER)

# 新建 profile 的初始内容:空白 / 复制系统配置 / 再加插件与直播源。
SEED_BLANK = "blank"
SEED_CONFIG = "config"
SEED_SOURCES = "sources"
VALID_SEED_MODES = (SEED_BLANK, SEED_CONFIG, SEED_SOURCES)

# 密码:PBKDF2-HMAC-SHA256,只用标准库。算法与参数随记录保存,日后升级不丢旧哈希。
PASSWORD_ALGO = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 600_000
PASSWORD_SALT_LENGTH = 16
PASSWORD_KEY_LENGTH = 32
MAX_PASSWORD_LENGTH = 64

# 连续答错的等待:前 5 次不等待,之后从 1 秒起每次翻倍,封顶 30 秒。
PASSWORD_FREE_ATTEMPTS = 5
PASSWORD_DELAY_BASE_SECONDS = 1.0
PASSWORD_DELAY_MAX_SECONDS = 30.0

# 切换 profile 走重启:新进程靠一次性票据免于再问一遍密码。
UNLOCK_TICKET_TTL_SECONDS = 30
UNLOCK_TICKET_ENV = "ATV_USER_PROFILE_TICKET"
_UNLOCK_TICKET_BYTES = 32

# 复制 profile 时的表归类:整库复制后,只保留"系统配置"表,复制来源时再保留"来源"表,
# 其余一律删表。新 profile 的库因此介于全新安装和原库之间,而应用本来就必须能在一张表
# 都没有的全新库上运行,所以少表永远是安全状态。新增表请归到下面某一组——不认识的表会被
# 当作个人数据直接丢掉(不复制过去),tests 里扫描源码的护栏测试会在开发时拦住漏归类。
SEED_CONFIG_TABLES = ("app_config", "metadata_bindings", "episode_title_overrides")
SEED_SOURCE_TABLES = (
    "spider_plugins",
    "live_source",
    "live_source_entry",
    "live_epg_config",
)
SEED_PERSONAL_TABLES = (
    "media_playback_history",
    "media_playback_history_account",
    "playback_sync_state",
    "playback_sync_snapshot",
    "playback_sync_pending_deletions",
    "spider_plugin_playback_history",
    "spider_plugin_logs",
    "favorites",
    "favorite_tmdb_bindings",
    "following",
    "following_detail_snapshots",
    "app_identity",
    # telegram-search 分支的本地电报媒体搜索。telegram_chats 是登录账号的频道/群列表及
    # 各自的启用开关,telegram_resources 及其全文索引是从这些频道抓下来的资源:都跟着
    # Telegram 账号走,登录会话本身在数据目录的 telegram/ 下,已随 profile 隔离。
    "telegram_chats",
    "telegram_resources",
    "telegram_resources_fts",
)

# FTS / rtree 虚拟表的影子表由 SQLite 自己维护:随虚拟表一起删,不能单独动。
_VIRTUAL_TABLE_SHADOW_SUFFIXES = frozenset(
    {
        "_config",
        "_content",
        "_data",
        "_docsize",
        "_idx",
        "_segments",
        "_segdir",
        "_stat",
        "_node",
        "_parent",
        "_rowid",
    }
)

# 续播与界面状态:复制出来的 profile 不应一启动就恢复来源 profile 的播放窗。
_RESUME_STATE_COLUMNS = frozenset(
    {
        "main_window_geometry",
        "player_window_geometry",
        "mini_player_geometry",
        "player_main_splitter_state",
        "browse_content_splitter_state",
    }
)
# app_config 里跟着人走的个人数据(搜索历史),复制时一并清空。
_PERSONAL_CONFIG_COLUMNS = ("global_search_history",)
# 只有默认 profile 参与远程同步,复制出来的 profile 不继承这些开关。
_REMOTE_SYNC_SWITCH_COLUMNS = (
    "following_backend_enabled",
    "following_backend_auto_subscribe",
)


class ProfileError(Exception):
    """profile 操作失败;消息可以直接展示给用户。"""


class WrongPasswordError(ProfileError):
    pass


class ProfileNotFoundError(ProfileError):
    pass


class ProfileGateCancelled(Exception):
    """启动闸门被用户取消,应用应直接退出。"""


def is_valid_profile_id(profile_id: object) -> bool:
    """注册表里的合法 id:默认 profile 的固定 id,或 8 位十六进制。"""
    return profile_id == DEFAULT_PROFILE_ID or _is_scoped_profile_id(profile_id)


def _is_scoped_profile_id(profile_id: object) -> bool:
    """会拼进目录名的 id:只认 8 位十六进制,不给路径 traversal 留口子。"""
    return bool(_PROFILE_ID_PATTERN.match(str(profile_id or "")))


def plugin_cache_dir_under(cache_root: Path, profile_id: str) -> Path:
    """某个 profile 的插件缓存目录。

    缓存各 profile 共用一棵目录。只是插件源码缓存按插件行 id 命名、运行时目录按行 id 分,
    各 profile 的行 id 各编各的会撞,
    所以非默认 profile 的那一份收在 plugins/profiles/<id>/ 下。
    """
    if profile_id == DEFAULT_PROFILE_ID:
        return Path(cache_root) / "plugins"
    if not _is_scoped_profile_id(profile_id):
        raise ProfileNotFoundError("profile 不存在")
    return Path(cache_root) / "plugins" / PROFILE_DIR_NAME / profile_id


def default_profile_record() -> ProfileRecord:
    return ProfileRecord(id=DEFAULT_PROFILE_ID, name=DEFAULT_PROFILE_NAME)


@dataclass(frozen=True)
class PasswordHash:
    iterations: int
    salt: bytes
    digest: bytes

    def to_json(self) -> dict[str, object]:
        return {
            "algo": PASSWORD_ALGO,
            "iterations": self.iterations,
            "salt": self.salt.hex(),
            "digest": self.digest.hex(),
        }

    @classmethod
    def from_json(cls, value: object) -> PasswordHash | None:
        if not isinstance(value, dict) or value.get("algo") != PASSWORD_ALGO:
            return None
        try:
            iterations = int(value["iterations"])
            salt = bytes.fromhex(str(value["salt"]))
            digest = bytes.fromhex(str(value["digest"]))
        except (KeyError, TypeError, ValueError):
            return None
        if iterations <= 0 or not salt or not digest:
            return None
        return cls(iterations=iterations, salt=salt, digest=digest)


@dataclass
class ProfileRecord:
    id: str
    name: str
    created_at: int = 0
    password: PasswordHash | None = None

    @property
    def is_default(self) -> bool:
        return self.id == DEFAULT_PROFILE_ID

    @property
    def has_password(self) -> bool:
        return self.password is not None

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "password": self.password.to_json() if self.password is not None else None,
        }


@dataclass(frozen=True)
class UnlockTicket:
    profile_id: str
    digest: str
    expires_at: int

    def to_json(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "digest": self.digest,
            "expires_at": self.expires_at,
        }


@dataclass
class ProfileRegistry:
    profiles: list[ProfileRecord]
    active_id: str = DEFAULT_PROFILE_ID
    startup: str = STARTUP_LAST
    tickets: list[UnlockTicket] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path, *, now: float | None = None) -> ProfileRegistry:
        """读注册表。文件不存在按"只有默认 profile"处理;内容损坏则挪开并回到默认。"""
        path = Path(path)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls(profiles=[default_profile_record()])
        except OSError:
            logger.warning("Profile registry unreadable path=%s", path, exc_info=True)
            return cls(profiles=[default_profile_record()])
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("registry root must be an object")
            profiles = _parse_profiles(payload.get("profiles"))
            known_ids = {record.id for record in profiles}
            active_id = str(payload.get("active_id") or DEFAULT_PROFILE_ID)
            startup = str(payload.get("startup") or STARTUP_LAST)
            tickets = _parse_tickets(
                payload.get("unlock_tickets"), known_ids=known_ids, now=now
            )
        except ValueError:
            quarantine_path = path.with_name(
                f"{path.name}.corrupt-{int(now or time.time())}"
            )
            logger.warning(
                "Profile registry corrupt, moved to %s", quarantine_path, exc_info=True
            )
            try:
                os.replace(path, quarantine_path)
            except OSError:
                logger.warning(
                    "Profile registry corrupt and could not be moved aside path=%s",
                    path,
                )
            return cls(profiles=[default_profile_record()])
        return cls(
            profiles=profiles,
            active_id=active_id if active_id in known_ids else DEFAULT_PROFILE_ID,
            startup=startup if startup in VALID_STARTUP_MODES else STARTUP_LAST,
            tickets=tickets,
        )

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                json.dump(self.to_json(), temp_file, ensure_ascii=False, indent=2)
                temp_file.flush()
                os.fsync(temp_file.fileno())
                temp_path = Path(temp_file.name)
            temp_path.replace(path)
            temp_path = None
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def to_json(self) -> dict[str, object]:
        return {
            "version": REGISTRY_VERSION,
            "active_id": self.active_id,
            "startup": self.startup,
            "profiles": [record.to_json() for record in self.profiles],
            "unlock_tickets": [ticket.to_json() for ticket in self.tickets],
        }

    def get(self, profile_id: str) -> ProfileRecord | None:
        for record in self.profiles:
            if record.id == profile_id:
                return record
        return None

    def drop_expired_tickets(self, *, now: float) -> None:
        current = int(now)
        self.tickets = [
            ticket for ticket in self.tickets if ticket.expires_at > current
        ]


def _parse_profiles(value: object) -> list[ProfileRecord]:
    records: list[ProfileRecord] = []
    default_record: ProfileRecord | None = None
    seen: set[str] = set()
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        profile_id = str(item.get("id") or "").strip()
        name = normalize_profile_name(item.get("name"))
        if not is_valid_profile_id(profile_id) or profile_id in seen or not name:
            continue
        record = ProfileRecord(
            id=profile_id,
            name=name,
            created_at=_as_int(item.get("created_at")),
            password=PasswordHash.from_json(item.get("password")),
        )
        seen.add(profile_id)
        if record.is_default:
            default_record = record
        else:
            records.append(record)
    if default_record is None:
        default_record = default_profile_record()
    return [default_record, *records]


def _parse_tickets(
    value: object,
    *,
    known_ids: set[str],
    now: float | None,
) -> list[UnlockTicket]:
    tickets: list[UnlockTicket] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        profile_id = str(item.get("profile_id") or "")
        digest = str(item.get("digest") or "")
        expires_at = _as_int(item.get("expires_at"))
        if profile_id not in known_ids or not _TICKET_DIGEST_PATTERN.match(digest):
            continue
        if now is not None and expires_at <= int(now):
            continue
        tickets.append(
            UnlockTicket(profile_id=profile_id, digest=digest, expires_at=expires_at)
        )
    return tickets


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def normalize_profile_name(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def validate_profile_name(
    name: object, *, taken: dict[str, str], self_id: str = ""
) -> str:
    """校验并归一 profile 名称;``taken`` 是其他 profile 的 id→名称。"""
    normalized = normalize_profile_name(name)
    if not normalized:
        raise ProfileError("名称不能为空")
    if len(normalized) > MAX_PROFILE_NAME_LENGTH:
        raise ProfileError(f"名称最多 {MAX_PROFILE_NAME_LENGTH} 个字符")
    folded = normalized.casefold()
    for other_id, other_name in taken.items():
        if (
            other_id != self_id
            and normalize_profile_name(other_name).casefold() == folded
        ):
            raise ProfileError(f"已有名为“{normalized}”的 profile")
    return normalized


def validate_profile_password(password: object) -> str:
    normalized = str(password or "").strip()
    if len(normalized) > MAX_PASSWORD_LENGTH:
        raise ProfileError(f"密码最多 {MAX_PASSWORD_LENGTH} 个字符")
    return normalized


def hash_password(
    password: str,
    *,
    iterations: int = PASSWORD_ITERATIONS,
    salt: bytes | None = None,
) -> PasswordHash:
    actual_salt = (
        salt if salt is not None else secrets.token_bytes(PASSWORD_SALT_LENGTH)
    )
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        actual_salt,
        max(1, int(iterations)),
        dklen=PASSWORD_KEY_LENGTH,
    )
    return PasswordHash(iterations=int(iterations), salt=actual_salt, digest=digest)


def verify_password(password: str, stored: PasswordHash | None) -> bool:
    """没设密码时恒为 True;调用方要区分"没上锁"请先看 ``has_password``。"""
    if stored is None:
        return True
    normalized = str(password or "").strip()
    if not normalized or len(normalized) > MAX_PASSWORD_LENGTH:
        return False
    candidate = hash_password(
        normalized, iterations=stored.iterations, salt=stored.salt
    )
    return hmac.compare_digest(candidate.digest, stored.digest)


def password_failure_delay_seconds(consecutive_failures: int) -> float:
    """连续答错后的等待秒数。"""
    excess = max(0, int(consecutive_failures) - PASSWORD_FREE_ATTEMPTS)
    if excess == 0:
        return 0.0
    return min(
        PASSWORD_DELAY_BASE_SECONDS * (2 ** (excess - 1)), PASSWORD_DELAY_MAX_SECONDS
    )


class ProfileStore:
    """注册表与 profile 目录的统一入口。所有写操作立即落盘。"""

    def __init__(
        self,
        root_data_dir: Path,
        root_cache_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
        hasher: Callable[..., PasswordHash] = hash_password,
        session_profile_id: str | None = None,
    ) -> None:
        self._root_data_dir = Path(root_data_dir)
        self._root_cache_dir = Path(root_cache_dir)
        self._clock = clock
        self._hasher = hasher
        # 当前所在的 profile:它的会话已经解锁。
        # 启动闸门里还没进入任何 profile 时为 None。
        self._session_profile_id = session_profile_id
        self.registry_path = self._root_data_dir / REGISTRY_FILENAME
        self.registry = ProfileRegistry.load(self.registry_path, now=clock())

    # ── 查询 ────────────────────────────────────────────────────────────────

    @property
    def profiles(self) -> list[ProfileRecord]:
        return list(self.registry.profiles)

    def get(self, profile_id: str) -> ProfileRecord | None:
        return self.registry.get(str(profile_id or ""))

    @property
    def active_id(self) -> str:
        return self.registry.active_id

    @property
    def startup(self) -> str:
        return self.registry.startup

    @property
    def session_profile_id(self) -> str | None:
        return self._session_profile_id

    def copyable_sources(self) -> list[ProfileRecord]:
        """可以复制配置的 profile。

        没上锁的 profile 谁都能直接进入,复制它的配置不构成绕过;上锁的只能从它自己的
        会话里复制。
        """
        return [
            record
            for record in self.registry.profiles
            if not record.has_password or record.id == self._session_profile_id
        ]

    def data_dir(self, profile_id: str) -> Path:
        """profile 的数据目录;默认 profile 就是数据根目录。"""
        if profile_id == DEFAULT_PROFILE_ID:
            return self._root_data_dir
        if not _is_scoped_profile_id(profile_id):
            raise ProfileNotFoundError("profile 不存在")
        return self._root_data_dir / PROFILE_DIR_NAME / profile_id

    def plugin_cache_dir(self, profile_id: str) -> Path:
        return plugin_cache_dir_under(self._root_cache_dir, profile_id)

    def save(self) -> None:
        self.registry.drop_expired_tickets(now=self._clock())
        self.registry.save(self.registry_path)

    def set_active(self, profile_id: str) -> None:
        if profile_id not in {record.id for record in self.registry.profiles}:
            return
        if self.registry.active_id == profile_id:
            return
        self.registry.active_id = profile_id
        self.save()

    def set_startup(self, mode: str) -> None:
        if mode not in VALID_STARTUP_MODES or mode == self.registry.startup:
            return
        self.registry.startup = mode
        self.save()

    # ── 启动决策 ────────────────────────────────────────────────────────────

    def resolve_startup(
        self,
        *,
        requested_id: str | None = None,
        unlock_ticket: str | None = None,
    ) -> ProfileRecord | None:
        """决定启动直接进入哪个 profile;需要用户选择或解锁时返回 None。

        票据命中即被消费,调用方随后要 ``save()``。
        """
        registry = self.registry
        registry.drop_expired_tickets(now=self._clock())
        if requested_id is not None:
            record = registry.get(requested_id)
            if record is None:
                logger.warning("Requested profile not found id=%s", requested_id)
                return None
            if not record.has_password:
                return record
            if unlock_ticket and self.consume_unlock_ticket(record.id, unlock_ticket):
                return record
            return None
        if registry.startup == STARTUP_PICKER and len(registry.profiles) > 1:
            return None
        record = registry.get(registry.active_id)
        if record is not None and not record.has_password:
            return record
        return None

    def consume_unlock_ticket(self, profile_id: str, ticket: str) -> bool:
        """票据命中才消费;答错不动已有的票据。"""
        supplied = hashlib.sha256(str(ticket or "").encode("utf-8")).hexdigest()
        now = int(self._clock())
        for index, item in enumerate(self.registry.tickets):
            if item.profile_id != profile_id or item.expires_at <= now:
                continue
            if not hmac.compare_digest(item.digest, supplied):
                return False
            del self.registry.tickets[index]
            return True
        return False

    def issue_unlock_ticket(self, profile_id: str) -> str:
        if self.registry.get(profile_id) is None:
            raise ProfileNotFoundError("profile 不存在")
        token = secrets.token_hex(_UNLOCK_TICKET_BYTES)
        now = int(self._clock())
        self.registry.tickets = [
            item for item in self.registry.tickets if item.profile_id != profile_id
        ]
        self.registry.tickets.append(
            UnlockTicket(
                profile_id=profile_id,
                digest=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                expires_at=now + UNLOCK_TICKET_TTL_SECONDS,
            )
        )
        return token

    # ── 管理 ────────────────────────────────────────────────────────────────

    def _name_index(self) -> dict[str, str]:
        return {record.id: record.name for record in self.registry.profiles}

    def create(
        self,
        name: str,
        *,
        password: str = "",
        seed: str = SEED_BLANK,
        seed_source_id: str = "",
    ) -> ProfileRecord:
        """新建 profile。

        ``seed`` 非 blank 时整库复制 ``seed_source_id``,再删掉不该带走的表。来源必须是
        ``copyable_sources()`` 里的一个,否则等于绕过它的密码。
        """
        seed_mode = seed if seed in VALID_SEED_MODES else SEED_BLANK
        normalized_name = validate_profile_name(name, taken=self._name_index())
        secret = validate_profile_password(password)
        source = None
        if seed_mode != SEED_BLANK:
            if not seed_source_id:
                raise ProfileError("请选择要复制的 profile")
            source = self.registry.get(seed_source_id)
            if source is None:
                raise ProfileNotFoundError("要复制的 profile 不存在")
            if source not in self.copyable_sources():
                raise ProfileError("只能复制未上锁的 profile，或当前所在的 profile")

        profile_id = self._generate_profile_id()
        data_dir = self.data_dir(profile_id)
        plugin_cache_dir = self.plugin_cache_dir(profile_id)
        if data_dir.exists():
            raise ProfileError("新建 profile 失败:目录已存在")
        data_dir.mkdir(parents=True)
        try:
            if source is not None:
                self._seed_from(
                    source, profile_id, include_sources=seed_mode == SEED_SOURCES
                )
        except sqlite3.Error as exc:
            shutil.rmtree(data_dir, ignore_errors=True)
            shutil.rmtree(plugin_cache_dir, ignore_errors=True)
            raise ProfileError(f"复制 profile 失败: {exc}") from exc
        except Exception:
            shutil.rmtree(data_dir, ignore_errors=True)
            shutil.rmtree(plugin_cache_dir, ignore_errors=True)
            raise

        record = ProfileRecord(
            id=profile_id,
            name=normalized_name,
            created_at=int(self._clock()),
            password=self._hasher(secret) if secret else None,
        )
        self.registry.profiles.append(record)
        self.save()
        logger.info("Profile created id=%s seed=%s", profile_id, seed_mode)
        return record

    def _generate_profile_id(self) -> str:
        taken = {record.id for record in self.registry.profiles}
        taken |= {
            path.name
            for path in _safe_iterdir(self._root_data_dir / PROFILE_DIR_NAME)
            if path.is_dir()
        }
        while True:
            candidate = secrets.token_hex(4)
            if candidate not in taken:
                return candidate

    def _seed_from(
        self, source: ProfileRecord, target_id: str, *, include_sources: bool
    ) -> None:
        source_db = self.data_dir(source.id) / "app.db"
        target_db = self.data_dir(target_id) / "app.db"
        if not source_db.is_file():
            return
        source_connection = sqlite3.connect(
            f"{source_db.resolve().as_uri()}?mode=ro", uri=True
        )
        target_connection = sqlite3.connect(target_db)
        try:
            source_connection.backup(target_connection)
            with target_connection:
                strip_personal_data(target_connection, include_sources=include_sources)
            # 删表只是把页还给空闲列表,文件不会变小。
            # 原库可能有上百兆,整理一次把空间还回去。
            target_connection.execute("VACUUM")
        finally:
            target_connection.close()
            source_connection.close()
        if include_sources:
            self._copy_plugin_cache(source.id, target_id)

    def _copy_plugin_cache(self, source_id: str, target_id: str) -> int:
        """复制插件源码缓存并改写库里的绝对路径;站点 cookie 与本地存储不复制。"""
        source_dir = self.plugin_cache_dir(source_id)
        target_dir = self.plugin_cache_dir(target_id)
        if not source_dir.is_dir():
            return 0
        target_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        connection = sqlite3.connect(self.data_dir(target_id) / "app.db")
        try:
            updates: list[tuple[str, int]] = []
            for plugin_id, cached_path in connection.execute(
                "SELECT id, cached_file_path FROM spider_plugins"
            ).fetchall():
                source_file = Path(str(cached_path or ""))
                if not cached_path:
                    continue
                target_file = target_dir / source_file.name
                if source_file.is_file():
                    shutil.copy2(source_file, target_file)
                    updates.append((str(target_file), int(plugin_id)))
                    copied += 1
                else:
                    # 缓存已被清理:清空路径,加载器下次自己重新下载。
                    updates.append(("", int(plugin_id)))
            if updates:
                with connection:
                    connection.executemany(
                        "UPDATE spider_plugins SET cached_file_path = ? WHERE id = ?",
                        updates,
                    )
        finally:
            connection.close()
        if copied == 0:
            _remove_profile_dir(target_dir.parent, target_dir)
        return copied

    def rename(self, profile_id: str, name: str) -> ProfileRecord:
        record = self.get(profile_id)
        if record is None:
            raise ProfileNotFoundError("profile 不存在")
        if record.is_default:
            # 只有默认 profile 参与远程同步:名字固定,列表里才看得出哪一个会同步。
            raise ProfileError("默认 profile 不能重命名")
        record.name = validate_profile_name(
            name,
            taken=self._name_index(),
            self_id=record.id,
        )
        self.save()
        return record

    def verify_password(self, profile_id: str, password: str) -> bool:
        record = self.get(profile_id)
        if record is None:
            raise ProfileNotFoundError("profile 不存在")
        return verify_password(password, record.password)

    def set_password(
        self,
        profile_id: str,
        new_password: str,
        *,
        current_password: str = "",
    ) -> None:
        """设置、更换或清除(传空)密码;已上锁时要先验证当前密码。"""
        record = self.get(profile_id)
        if record is None:
            raise ProfileNotFoundError("profile 不存在")
        if record.has_password and not verify_password(
            current_password, record.password
        ):
            raise WrongPasswordError("当前密码错误")
        secret = validate_profile_password(new_password)
        if not secret and not record.has_password:
            return
        record.password = self._hasher(secret) if secret else None
        self.save()

    def delete(self, profile_id: str, *, password: str = "") -> ProfileRecord:
        """删除 profile 及其数据目录和插件缓存目录。默认 profile 不能删。"""
        record = self.get(profile_id)
        if record is None:
            raise ProfileNotFoundError("profile 不存在")
        if record.is_default:
            raise ProfileError("默认 profile 不能删除")
        if not verify_password(password, record.password):
            raise WrongPasswordError("密码错误")
        _remove_profile_dir(
            self._root_data_dir / PROFILE_DIR_NAME, self.data_dir(record.id)
        )
        _remove_profile_dir(
            self._root_cache_dir / "plugins" / PROFILE_DIR_NAME,
            self.plugin_cache_dir(record.id),
        )
        self.registry.profiles = [
            item for item in self.registry.profiles if item.id != record.id
        ]
        self.registry.tickets = [
            item for item in self.registry.tickets if item.profile_id != record.id
        ]
        if self.registry.active_id == record.id:
            self.registry.active_id = DEFAULT_PROFILE_ID
        self.save()
        logger.info("Profile deleted id=%s", record.id)
        return record


def strip_personal_data(
    connection: sqlite3.Connection, *, include_sources: bool
) -> list[str]:
    """在整库复制出的副本上删掉不该带走的表;返回被删的表名。

    默认丢弃,不认识的表也按个人数据处理(删掉并记日志)。所有版本共用同一个 app.db,库里有
    当前代码不认识的表是常态:宁可新 profile 少一份配置,也不能把别的版本存下的个人数据
    带过去,更不能让复制整个失败。删表而不是逐行清空,是因为全新安装的库一张表都没有,
    应用照样能跑;身份表的不可删触发器、全文索引这些也就不用逐个特判。
    """
    tables = {
        str(row[0]): str(row[1] or "")
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
        )
    }
    virtual_tables = {
        name
        for name, sql in tables.items()
        if sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE")
    }
    kept = set(SEED_CONFIG_TABLES)
    if include_sources:
        kept |= set(SEED_SOURCE_TABLES)
    known = set(SEED_SOURCE_TABLES) | set(SEED_PERSONAL_TABLES)
    dropped: list[str] = []
    unknown: list[str] = []
    for name in sorted(tables):
        if name.startswith("sqlite_") or name in kept:
            continue
        root, underscore, suffix = name.rpartition("_")
        if (
            underscore
            and root in virtual_tables
            and f"_{suffix}" in _VIRTUAL_TABLE_SHADOW_SUFFIXES
        ):
            continue  # 影子表跟着虚拟表走
        quoted = name.replace('"', '""')
        connection.execute(f'DROP TABLE IF EXISTS "{quoted}"')
        dropped.append(name)
        if name not in known:
            unknown.append(name)
    reset_personal_config_state(connection)
    reset_remote_sync_switches(connection)
    if unknown:
        logger.warning(
            "Profile copy dropped unclassified tables: %s", ", ".join(unknown)
        )
    return dropped


def reset_personal_config_state(connection: sqlite3.Connection) -> int:
    """把续播/界面状态(last_*、窗口几何)和搜索历史恢复为建表默认值;返回重置的列数。"""
    columns = connection.execute("PRAGMA table_info(app_config)").fetchall()
    assignments: list[str] = []
    for _cid, name, column_type, not_null, default, _pk in columns:
        is_personal = (
            name.startswith("last_")
            or name in _RESUME_STATE_COLUMNS
            or name in _PERSONAL_CONFIG_COLUMNS
        )
        if not is_personal:
            continue
        if name == "last_active_window":
            assignments.append("\"last_active_window\" = 'main'")
        elif default is not None:
            assignments.append(f'"{name}" = {default}')
        elif not_null:
            zero = (
                "0"
                if any(tag in str(column_type).upper() for tag in ("INT", "REAL"))
                else "''"
            )
            assignments.append(f'"{name}" = {zero}')
        else:
            assignments.append(f'"{name}" = NULL')
    if assignments:
        connection.execute(
            f"UPDATE app_config SET {', '.join(assignments)} WHERE id = 1"
        )
    return len(assignments)


def reset_remote_sync_switches(connection: sqlite3.Connection) -> None:
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(app_config)")
    }
    assignments = [
        f'"{name}" = 0' for name in _REMOTE_SYNC_SWITCH_COLUMNS if name in columns
    ]
    if assignments:
        connection.execute(
            f"UPDATE app_config SET {', '.join(assignments)} WHERE id = 1"
        )


def _remove_profile_dir(base_dir: Path, target: Path) -> None:
    # 只删 <base>/<8 位 id> 这一层,防止路径拼接出错时删到别处。
    if target.parent != base_dir or not _is_scoped_profile_id(target.name):
        raise ProfileError(f"拒绝删除意外的目录: {target}")
    shutil.rmtree(target, ignore_errors=True)


def _safe_iterdir(path: Path) -> tuple[Path, ...]:
    try:
        return tuple(path.iterdir())
    except OSError:
        return ()


# ── 当前 profile 与重启 ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class ActiveProfile:
    id: str
    name: str

    @property
    def is_default(self) -> bool:
        return self.id == DEFAULT_PROFILE_ID


_active_profile = ActiveProfile(id=DEFAULT_PROFILE_ID, name=DEFAULT_PROFILE_NAME)
_pending_relaunch: tuple[str, str] | None = None


def set_active_profile(record: ProfileRecord | ActiveProfile) -> ActiveProfile:
    global _active_profile
    if isinstance(record, ProfileRecord):
        _active_profile = ActiveProfile(id=record.id, name=record.name)
    else:
        _active_profile = record
    return _active_profile


def get_active_profile() -> ActiveProfile:
    """当前所在的 profile;启动装配没设置过就是默认 profile。"""
    return _active_profile


def extract_launch_options(argv: list[str]) -> tuple[list[str], str | None]:
    """摘掉 ``--profile <id>`` / ``--profile=<id>``,返回 (剩余参数, profile id)。"""
    remaining: list[str] = []
    profile_id: str | None = None
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--profile" and index + 1 < len(argv):
            profile_id = argv[index + 1]
            index += 2
            continue
        if argument.startswith("--profile="):
            profile_id = argument.split("=", 1)[1]
            index += 1
            continue
        remaining.append(argument)
        index += 1
    normalized = str(profile_id or "").strip()
    return remaining, (normalized or None)


def build_relaunch_command(profile_id: str) -> tuple[str, list[str]]:
    """重启到指定 profile 的 (program, arguments)。

    AppImage 必须拉起 ``$APPIMAGE`` 本身:AppRun 负责设平台插件路径和 QT_OPENGL,
    直接拉内部二进制会丢掉这些环境。
    """
    profile_arguments = ["--profile", profile_id]
    if getattr(sys, "frozen", False):
        appimage = str(os.environ.get("APPIMAGE") or "").strip()
        if appimage:
            return appimage, profile_arguments
        return sys.executable, profile_arguments
    script = Path(sys.argv[0] or "").resolve() if sys.argv and sys.argv[0] else None
    if script is not None and script.is_file():
        return sys.executable, [str(script), *profile_arguments]
    return sys.executable, ["-m", "atv_player.main", *profile_arguments]


def request_relaunch(profile_id: str, ticket: str = "") -> None:
    global _pending_relaunch
    _pending_relaunch = (profile_id, ticket)


def take_pending_relaunch() -> tuple[str, str] | None:
    global _pending_relaunch
    pending = _pending_relaunch
    _pending_relaunch = None
    return pending


def run_pending_relaunch() -> bool:
    """应用完全退出后拉起新进程;票据经环境变量传过去,不进命令行。"""
    pending = take_pending_relaunch()
    if pending is None:
        return False
    profile_id, ticket = pending
    program, arguments = build_relaunch_command(profile_id)
    previous = os.environ.get(UNLOCK_TICKET_ENV)
    if ticket:
        os.environ[UNLOCK_TICKET_ENV] = ticket
    try:
        from PySide6.QtCore import QProcess

        result = QProcess.startDetached(program, arguments)
    except Exception:  # noqa: BLE001 - 退出路径不能抛
        logger.exception("Profile relaunch failed program=%s", program)
        return False
    finally:
        if ticket:
            if previous is None:
                os.environ.pop(UNLOCK_TICKET_ENV, None)
            else:
                os.environ[UNLOCK_TICKET_ENV] = previous
    started = result[0] if isinstance(result, (tuple, list)) else bool(result)
    if not started:
        logger.error(
            "Profile relaunch was not started program=%s args=%s", program, arguments
        )
    return bool(started)
