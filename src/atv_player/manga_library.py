"""当前用户配置下的本地漫画阅读状态。"""

from __future__ import annotations

import json
import logging
import sqlite3
from hashlib import sha256

from atv_player.models import HistoryRecord
from atv_player.paths import app_data_dir
from atv_player.sqlite_utils import managed_connection

logger = logging.getLogger(__name__)


def work_key(session) -> str:
    return json.dumps([session.source_kind, session.source_key, session.vod.vod_id], ensure_ascii=False)


def chapter_key(session, index: int) -> str:
    item = session.playlist[index]
    return json.dumps([session.playlist_index, item.play_id or item.title or index], ensure_ascii=False)


def chapter_digest(session, index: int) -> str:
    return sha256(chapter_key(session, index).encode()).hexdigest()


def remember_chapter(session, index: int, page_keys: list[str]) -> None:
    """每部作品仅保留最近一章的图片缓存索引。图片地址和请求头可能带临时凭据。"""
    if session.is_placeholder or not session.vod.vod_id or not page_keys:
        return
    try:
        with managed_connection(app_data_dir() / "manga.sqlite3") as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS resume_chapter "
                "(work TEXT PRIMARY KEY, volume INTEGER, episode INTEGER, chapter TEXT, pages TEXT)"
            )
            db.execute(
                "INSERT OR REPLACE INTO resume_chapter VALUES (?, ?, ?, ?, ?)",
                (work_key(session), session.playlist_index, index, chapter_digest(session, index), json.dumps(page_keys)),
            )
    except (sqlite3.Error, OSError):
        logger.debug("Failed to cache manga chapter", exc_info=True)


def cached_chapter(session, record: HistoryRecord) -> tuple[str, list[str]] | None:
    try:
        with managed_connection(app_data_dir() / "manga.sqlite3") as db:
            row = db.execute(
                "SELECT chapter, pages FROM resume_chapter WHERE work=? AND volume=? AND episode=?",
                (work_key(session), record.playlist_index, record.episode),
            ).fetchone()
        if not row:
            return None
        # 同一卷的章节顺序可能调整。历史带有 play_id@分组@下标 时再核对章节身份。
        parts = record.episode_url.rsplit("@", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            key = json.dumps([record.playlist_index, parts[0]], ensure_ascii=False)
            if sha256(key.encode()).hexdigest() != row[0]:
                return None
        pages = json.loads(row[1])
        if isinstance(pages, list) and len(pages) * 1000 == record.duration:
            return row[0], pages
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    return None


def read_chapters(session, *, finished: str | None = None) -> set[str]:
    if not session.vod.vod_id or session.is_placeholder:
        return set()
    try:
        with managed_connection(app_data_dir() / "manga.sqlite3") as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS read_chapters (work TEXT, chapter TEXT, PRIMARY KEY(work, chapter))"
            )
            work = work_key(session)
            if finished is not None:
                db.execute("INSERT OR IGNORE INTO read_chapters VALUES (?, ?)", (work, finished))
                return {finished}
            return {row[0] for row in db.execute("SELECT chapter FROM read_chapters WHERE work=?", (work,))}
    except (sqlite3.Error, OSError):
        logger.exception("Failed to access manga reading history")
        return set()


def reading_preferences(session, *, save: dict | None = None) -> dict:
    """同一来源的同一作品共用布局,不同卷之间沿用设置。"""
    if session is None or (session.is_placeholder and save is not None) or not session.vod.vod_id:
        return {}
    try:
        with managed_connection(app_data_dir() / "manga.sqlite3") as db:
            db.execute("CREATE TABLE IF NOT EXISTS preferences (work TEXT PRIMARY KEY, settings TEXT NOT NULL)")
            work = work_key(session)
            if save is not None:
                db.execute("INSERT OR REPLACE INTO preferences VALUES (?, ?)", (work, json.dumps(save)))
                return save
            row = db.execute("SELECT settings FROM preferences WHERE work=?", (work,)).fetchone()
            data = json.loads(row[0]) if row else {}
            return data if isinstance(data, dict) else {}
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("Failed to access manga preferences")
        return {}
