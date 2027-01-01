"""当前用户配置下的本地漫画阅读状态。"""

from __future__ import annotations

import json
import logging
import sqlite3

from atv_player.paths import app_data_dir
from atv_player.sqlite_utils import managed_connection

logger = logging.getLogger(__name__)


def work_key(session) -> str:
    return json.dumps([session.source_kind, session.source_key, session.vod.vod_id], ensure_ascii=False)


def chapter_key(session, index: int) -> str:
    item = session.playlist[index]
    return json.dumps([session.playlist_index, item.play_id or item.title or index], ensure_ascii=False)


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
