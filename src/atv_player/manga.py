"""漫画(图片)内容的宿主侧约定。纯逻辑,不依赖 Qt。

章节列表完全复用视频契约(`vod_play_from`=卷/线路,`vod_play_url` 的每一集=一章),
只多出"一章是一组图片"这一个语义。爬虫按三级声明,任一命中即按漫画处理:

1. 列表/详情条目带 ``vod_tag: "manga"``——点开前就能路由到漫画阅读窗口,
   不会先闪一下播放窗口;
2. ``playerContent`` 的 ``url`` 返回 ``pics://图1&&图2&&...``(对齐 drpy 约定)——
   兜底:声明缺失时播放窗口解析到图片页,再移交给漫画阅读窗口。
"""

from __future__ import annotations

MANGA_VOD_TAG = "manga"
PICS_URL_PREFIX = "pics://"
_PICS_SEPARATOR = "&&"


def is_pics_url(value: object) -> bool:
    return str(value or "").strip().lower().startswith(PICS_URL_PREFIX)


def parse_pics_url(value: object) -> list[str]:
    """``pics://a&&b`` → ``["a", "b"]``;不是 pics 协议或拆不出地址时返回空列表。"""
    text = str(value or "").strip()
    if not is_pics_url(text):
        return []
    return [page.strip() for page in text[len(PICS_URL_PREFIX) :].split(_PICS_SEPARATOR) if page.strip()]


def is_manga_vod(vod: object) -> bool:
    return str(getattr(vod, "vod_tag", "") or "").strip().lower() == MANGA_VOD_TAG


def is_manga_play_item(item: object) -> bool:
    return bool(getattr(item, "manga_pages", None))


def is_manga_session(session: object) -> bool:
    if session is None:
        return False
    if is_manga_vod(getattr(session, "vod", None)):
        return True
    # 声明缺失、但已有章节解析出图片页(播放窗口移交场景)。
    return any(is_manga_play_item(item) for item in getattr(session, "playlist", None) or [])
