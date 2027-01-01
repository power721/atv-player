from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from cachetools import TTLCache

from atv_player.bilibili_sponsor import (
    DEFAULT_SPONSOR_SERVER,
    normalize_server,
    sponsor_query_url,
    sponsor_ranges,
)
from atv_player.controllers.browse_controller import _map_vod_item
from atv_player.controllers.douban_controller import _map_categories, _map_item
from atv_player.controllers.pagination import page_count_from_payload
from atv_player.controllers.telegram_search_controller import _parse_playlist
from atv_player.models import (
    DoubanCategory,
    ExternalSubtitleOption,
    HistoryRecord,
    OpenPlayerRequest,
    PlayChapter,
    PlayItem,
    PlaybackDetailAction,
    PlaybackDetailField,
    PlaybackDetailFieldAction,
    PlaybackDetailValuePart,
    PreviewThumbs,
    VodItem,
)
from atv_player.request_headers import BROWSER_USER_AGENT

_JAVA_MAP_HEADER_ENTRY_RE = re.compile(r"(?:^|,\s*)([A-Za-z0-9-]+)=(.*?)(?=,\s*[A-Za-z0-9-]+=|$)")
_BILIBILI_DANMAKU_URL_RE = re.compile(r"^https?://comment\.bilibili\.com/(\d+)\.xml(?:\?.*)?$", re.IGNORECASE)
_BILIBILI_BVID_RE = re.compile(r"^BV[0-9A-Za-z]+$")
_BILIBILI_SS_ID_RE = re.compile(r"^ss(\d+)$", re.IGNORECASE)
_BILIBILI_SEASON_ID_RE = re.compile(r"^season\$(\d+)$", re.IGNORECASE)
# view 接口认得的单视频 id:BV / 纯 aid / aid-cid(相关视频、UP主线路条目)。
_BILIBILI_VIDEO_ID_RE = re.compile(r"^(?:BV[0-9A-Za-z]+|\d+(?:-\d+)?)$")
_BILIBILI_VIEW_API = "https://api.bilibili.com/x/web-interface/view"
_BILIBILI_INTERACTIVE_PROBE_TIMEOUT_SECONDS = 3.0
# 探测与详情请求并行,详情回来后至多再等这么久:接口正常时(~100ms)早已返回,
# 客户端连不上 B站时也不拖慢打开。
_BILIBILI_INTERACTIVE_PROBE_GRACE_SECONDS = 1.0
_BILIBILI_DETAIL_FIELD_SPECS = (
    ("coin", "投币"),
    ("like", "点赞"),
    ("favorite", "收藏"),
    ("reply", "回复"),
    ("danmaku", "弹幕"),
)

logger = logging.getLogger(__name__)


def _parse_bilibili_headers(headers: object) -> dict[str, str]:
    if isinstance(headers, dict):
        return {str(key): str(value) for key, value in headers.items()}
    if not isinstance(headers, str):
        return {}
    text = headers.strip()
    if not text:
        return {}
    try:
        parsed_headers = json.loads(text)
    except json.JSONDecodeError:
        parsed_headers = None
    if isinstance(parsed_headers, dict):
        return {str(key): str(value) for key, value in parsed_headers.items()}
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1].strip()
    parsed: dict[str, str] = {}
    for match in _JAVA_MAP_HEADER_ENTRY_RE.finditer(text):
        key = match.group(1).strip()
        value = match.group(2).strip()
        if key:
            parsed[key] = value
    return parsed


def _parse_bilibili_chapters(raw: object) -> list[PlayChapter]:
    if not isinstance(raw, list):
        return []
    chapters: list[PlayChapter] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        raw_from = entry.get("from")
        if isinstance(raw_from, bool) or raw_from is None:
            continue
        try:
            start = float(raw_from)
        except (TypeError, ValueError, OverflowError):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        try:
            end = float(entry.get("to") or 0)
        except (TypeError, ValueError, OverflowError):
            end = 0.0
        chapters.append(
            PlayChapter(title=title, start_seconds=max(0.0, start), end_seconds=max(0.0, end))
        )
    chapters.sort(key=lambda chapter: chapter.start_seconds)
    return chapters


def _map_detail_actions(payload: object) -> list[PlaybackDetailAction]:
    if not isinstance(payload, list):
        return []
    actions: list[PlaybackDetailAction] = []
    for raw_action in payload:
        if not isinstance(raw_action, dict):
            continue
        action_id = str(raw_action.get("id") or "").strip()
        label = str(raw_action.get("label") or "").strip()
        if not action_id or not label:
            continue
        visible = bool(raw_action.get("visible", True))
        if not visible:
            continue
        actions.append(
            PlaybackDetailAction(
                id=action_id,
                label=label,
                active=bool(raw_action.get("active")),
                enabled=bool(raw_action.get("enabled", True)),
                tooltip=str(raw_action.get("tooltip") or "").strip(),
                icon=str(raw_action.get("icon") or "").strip(),
            )
        )
    return actions


def _map_bilibili_detail_fields(payload: object, vod_id: object | None = None) -> list[PlaybackDetailField]:
    if not isinstance(payload, dict):
        return []
    normalized_vod_id = str(vod_id or "").strip()
    comments_bvid = normalized_vod_id if _BILIBILI_BVID_RE.match(normalized_vod_id) else ""
    fields: list[PlaybackDetailField] = []
    for key, label in _BILIBILI_DETAIL_FIELD_SPECS:
        raw_value = payload.get(key)
        if raw_value is None:
            continue
        value = _format_bilibili_stat_value(raw_value)
        if not value:
            continue
        if key == "reply" and comments_bvid:
            # BV 视频的评论总数可点开评论对话框;ss 番剧评论区类型不同,保持纯文本
            fields.append(
                PlaybackDetailField(
                    label=label,
                    value_parts=[
                        PlaybackDetailValuePart(
                            label=value,
                            action=PlaybackDetailFieldAction(type="comments", value=comments_bvid, target="bilibili"),
                        )
                    ],
                )
            )
            continue
        fields.append(PlaybackDetailField(label=label, value=value))
    return fields


def _map_bilibili_tags_field(ext_payload: object) -> PlaybackDetailField | None:
    if not isinstance(ext_payload, dict):
        return None
    raw_tags = ext_payload.get("tags")
    if not isinstance(raw_tags, list):
        return None
    tags: list[str] = []
    for raw_tag in raw_tags:
        # 后端下发 tag 名列表;dict 形态({tag_name: ...})兜底取值,防未来后端直透上游对象
        raw_text = raw_tag.get("tag_name") if isinstance(raw_tag, dict) else raw_tag
        text = str(raw_text or "").strip()
        if text:
            tags.append(text)
    if not tags:
        return None
    return PlaybackDetailField(
        label="标签",
        value_parts=[
            PlaybackDetailValuePart(
                label=tag,
                action=PlaybackDetailFieldAction(type="category", value=f"search:{tag}", target="bilibili"),
            )
            for tag in tags
        ],
    )


def _bilibili_link_field(label: str, display_value: str, action_value: str) -> PlaybackDetailField:
    return PlaybackDetailField(
        label=label,
        value_parts=[
            PlaybackDetailValuePart(
                label=display_value,
                action=PlaybackDetailFieldAction(type="link", value=action_value, target="bilibili"),
            )
        ],
    )


@dataclass(frozen=True)
class BilibiliInteractiveVideo:
    """互动视频探测结果:url 为网页观看地址,node_count 为剧情节点数(上游 videos)。"""

    url: str
    node_count: int
    bvid: str


def _map_bilibili_interactive_field(
    interactive: BilibiliInteractiveVideo,
) -> PlaybackDetailField:
    value_parts: list[PlaybackDetailValuePart] = []
    if interactive.node_count > 0:
        value_parts.append(
            PlaybackDetailValuePart(label=f"{interactive.node_count} 个节点")
        )
    value_parts.append(
        PlaybackDetailValuePart(
            label="网页观看",
            action=PlaybackDetailFieldAction(
                type="link", value=interactive.url, target="bilibili"
            ),
        )
    )
    return PlaybackDetailField(label="互动视频", value_parts=value_parts)


def _bilibili_item_belongs_to_vod(item_vod_id: str, vod_id: str) -> bool:
    """条目 id 是否就是该视频:BV 本身,或多 P 条目形态 `BV-cid`。"""
    if not vod_id:
        return False
    return item_vod_id == vod_id or item_vod_id.startswith(f"{vod_id}-")


def _bilibili_view_query(vod_id: str) -> str:
    """view 接口查询串:BV 走 bvid,纯 aid / aid-cid 取首段走 aid。"""
    if vod_id.startswith("BV"):
        return f"bvid={vod_id}"
    return f"aid={vod_id.split('-', 1)[0]}"


def _map_bilibili_web_id_fields(vod_id: object, ext_payload: object) -> list[PlaybackDetailField]:
    fields: list[PlaybackDetailField] = []
    normalized_vod_id = str(vod_id or "").strip()
    if _BILIBILI_BVID_RE.match(normalized_vod_id):
        fields.append(_bilibili_link_field("BVID", normalized_vod_id, normalized_vod_id))

    season_id = ""
    season_action_value = ""
    ss_match = _BILIBILI_SS_ID_RE.match(normalized_vod_id)
    if ss_match is not None:
        season_id = ss_match.group(1)
        season_action_value = normalized_vod_id
    if isinstance(ext_payload, dict):
        ids = str(ext_payload.get("ids") or "").strip()
        season_match = _BILIBILI_SEASON_ID_RE.match(ids)
        if season_match is not None and not season_id:
            season_id = season_match.group(1)
            season_action_value = f"season${season_id}"
    if season_id:
        fields.append(_bilibili_link_field("Season ID", season_id, season_action_value))
    return fields


def _format_bilibili_stat_value(raw_value: object) -> str:
    if isinstance(raw_value, bool):
        return str(raw_value)
    if isinstance(raw_value, int | float):
        if raw_value >= 10000:
            return f"{raw_value / 10000:.1f}万"
        if isinstance(raw_value, float) and raw_value.is_integer():
            return str(int(raw_value))
        return str(raw_value)
    value = str(raw_value).strip()
    if not value:
        return ""
    try:
        numeric_value = float(value)
    except ValueError:
        return value
    if numeric_value >= 10000:
        return f"{numeric_value / 10000:.1f}万"
    if numeric_value.is_integer():
        return str(int(numeric_value))
    return value


class BilibiliController:
    _PAGE_SIZE = 30
    uses_page_count_for_pagination = True

    def __init__(
        self,
        api_client,
        playback_history_loader: Callable[[str], HistoryRecord | None] | None = None,
        playback_history_saver: Callable[[str, dict[str, object]], None] | None = None,
        http_get: Callable[..., object] = httpx.get,
        probe_interactive_video: bool = False,
    ) -> None:
        self._api_client = api_client
        self._playback_history_loader = playback_history_loader
        self._playback_history_saver = playback_history_saver
        self._http_get = http_get
        self._sponsor_cache = TTLCache(maxsize=128, ttl=600)
        self._sponsor_cache_lock = threading.Lock()
        # 互动视频探测要直连 B站 view 接口:单测默认关(免真实网络),生产在 app 接线处开启
        self._probe_interactive_video = probe_interactive_video

    def _extract_bilibili_danmaku(
        self, payload: dict[str, object]
    ) -> tuple[str, str]:
        """弹幕字段值域:旧纯 URL 字符串 / [{"name":..., "url":...}] 列表
        (alist-tvbox 58027b47 起对齐 TVBox 弹幕约定)。"""
        raw = payload.get("danmaku")
        candidates = raw if isinstance(raw, list) else [raw]
        for entry in candidates:
            value = entry.get("url") if isinstance(entry, dict) else entry
            url = str(value or "").strip()
            if match := _BILIBILI_DANMAKU_URL_RE.match(url):
                return url, match[1]
        return "", str(payload.get("cid") or "")

    def _build_danmaku_headers(self, headers: dict[str, str]) -> dict[str, str]:
        if not headers:
            return {}
        allowed = {"referer", "user-agent", "cookie"}
        return {key: value for key, value in headers.items() if key.lower() in allowed and value}

    def _load_bilibili_danmaku(self, item: PlayItem, payload: dict[str, object]) -> None:
        danmaku_url, item.bilibili_cid = self._extract_bilibili_danmaku(payload)
        if not danmaku_url:
            return
        headers = self._build_danmaku_headers(item.headers)
        try:
            response = self._http_get(
                danmaku_url,
                headers=headers,
                timeout=10.0,
                follow_redirects=True,
            )
        except Exception as exc:
            item.danmaku_error = str(exc)
            logger.warning("Bilibili danmaku fetch failed vod_id=%s url=%s error=%s", item.vod_id, danmaku_url, exc)
            return
        xml_text = str(getattr(response, "text", "") or "").strip()
        if not xml_text:
            return
        item.danmaku_xml = xml_text
        item.selected_danmaku_provider = "bilibili"
        item.selected_danmaku_url = danmaku_url
        item.selected_danmaku_title = (item.media_title or item.title).strip()
        item.danmaku_error = ""

    def _normalize_bilibili_subtitle_name(self, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        if text in {"关闭", "关闭字幕", "off", "OFF"}:
            return ""
        return f"{text} [B站]"

    def _parse_bilibili_subtitles(self, payload: dict[str, object]) -> list[ExternalSubtitleOption]:
        raw_subs = payload.get("subs")
        if not isinstance(raw_subs, list):
            return []
        subtitles: list[ExternalSubtitleOption] = []
        for raw_sub in raw_subs:
            if not isinstance(raw_sub, dict):
                continue
            url = str(raw_sub.get("url") or "").strip()
            name = self._normalize_bilibili_subtitle_name(raw_sub.get("name"))
            if not url or not name:
                continue
            subtitles.append(
                ExternalSubtitleOption(
                    name=name,
                    lang=str(raw_sub.get("lang") or "").strip(),
                    url=url,
                    format=str(raw_sub.get("format") or "").strip(),
                    source="bilibili",
                )
            )
        return subtitles

    def load_categories(self) -> list[DoubanCategory]:
        payload = self._api_client.list_bilibili_categories()
        return _map_categories(payload)

    def load_comments(self, vod_id: str, mode: int = 3, next_offset: str = "") -> dict[str, object]:
        """评论主列表(mode 3=热门/2=最新);由播放窗口评论对话框在后台线程调用。"""
        return self._api_client.list_bilibili_comments(vod_id, mode=mode, next_offset=next_offset)

    def load_comment_replies(self, vod_id: str, root: str, page: int = 1) -> dict[str, object]:
        """楼中楼:根评论(rpid)的子回复分页。"""
        return self._api_client.list_bilibili_comment_replies(vod_id, root, page=page)

    def run_comment_action(self, vod_id: str, rpid: str, on: bool) -> dict[str, object]:
        """评论点赞/取消;由评论对话框在后台线程调用。"""
        return self._api_client.run_bilibili_comment_action(vod_id, rpid, on)

    def reply_comment(self, vod_id: str, root: str, parent: str, message: str) -> dict[str, object]:
        """回复评论(root=根评论,回复一级评论时 parent=root);返回新评论对象。"""
        return self._api_client.reply_bilibili_comment(vod_id, root, parent, message)

    def post_comment(self, vod_id: str, message: str) -> dict[str, object]:
        """发表顶层评论(直接评论视频);返回新评论对象。"""
        return self._api_client.post_bilibili_comment(vod_id, message)

    def post_danmaku(
        self,
        vod_id: str,
        message: str,
        progress_ms: int = 0,
        mode: int = 1,
        color: int = 16777215,
        fontsize: int = 25,
    ) -> dict[str, object]:
        """发送弹幕(progress=进度毫秒,mode 1=滚动/4=底/5=顶)。

        由播放窗口输入条在后台线程调用。
        """
        return self._api_client.post_bilibili_danmaku(
            vod_id,
            message,
            progress_ms=progress_ms,
            mode=mode,
            color=color,
            fontsize=fontsize,
        )

    def _decorate_card_subtitle(self, item: VodItem) -> VodItem:
        subtitle_parts = [item.vod_year.strip(), item.vod_remarks.strip()]
        item.vod_remarks = " - ".join(part for part in subtitle_parts if part)
        return item

    def _map_bilibili_items(self, payload: dict) -> list[VodItem]:
        return [self._decorate_card_subtitle(_map_item(item)) for item in payload.get("list", [])]

    def _map_bilibili_detail(
        self,
        payload: dict[str, object],
        interactive: BilibiliInteractiveVideo | None = None,
    ) -> VodItem:
        detail = _map_vod_item(payload)
        ext_payload = payload.get("ext")
        detail.detail_fields = _map_bilibili_web_id_fields(payload.get("vod_id"), ext_payload)
        detail.detail_fields.extend(_map_bilibili_detail_fields(ext_payload, payload.get("vod_id")))
        if interactive is not None:
            # 置于标签行之前:标签动辄十来个,排在其后等于看不见
            detail.detail_fields.append(_map_bilibili_interactive_field(interactive))
            detail.interactive_video_url = interactive.url
            detail.interactive_node_count = interactive.node_count
        tags_field = _map_bilibili_tags_field(ext_payload)
        if tags_field is not None:
            detail.detail_fields.append(tags_field)
        detail.detail_style = "bilibili"
        return detail

    def load_items(
        self,
        category_id: str,
        page: int,
        filters: dict[str, str] | None = None,
    ) -> tuple[list[VodItem], int]:
        payload = self._api_client.list_bilibili_items(category_id, page=page, filters=filters)
        items = self._map_bilibili_items(payload)
        page_count = page_count_from_payload(payload, fallback_total=len(items), page_size=self._PAGE_SIZE)
        return items, page_count

    def search_items(self, keyword: str, page: int, category_id: str = "") -> tuple[list[VodItem], int]:
        payload = self._api_client.search_bilibili_items(keyword, page=page)
        items = self._map_bilibili_items(payload)
        page_count = page_count_from_payload(payload, fallback_total=len(items), page_size=self._PAGE_SIZE)
        return items, page_count

    def load_folder_items(self, vod_id: str, page: int = 1) -> tuple[list[VodItem], int]:
        payload = self._api_client.list_bilibili_items(vod_id, page=page)
        items = self._map_bilibili_items(payload)
        page_count = page_count_from_payload(payload, fallback_total=len(items), page_size=self._PAGE_SIZE)
        return items, page_count

    def _fetch_video_info(self, vod_id: str) -> dict | None:
        """匿名查 view 接口，供互动视频提示和社区广告查询使用。"""
        try:
            response = self._http_get(
                f"{_BILIBILI_VIEW_API}?{_bilibili_view_query(vod_id)}",
                headers={
                    "User-Agent": BROWSER_USER_AGENT,
                    "Referer": "https://www.bilibili.com/",
                },
                timeout=_BILIBILI_INTERACTIVE_PROBE_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
            payload = json.loads(str(getattr(response, "text", "") or ""))
        except Exception as exc:
            logger.debug(
                "Bilibili view request failed vod_id=%s error=%s", vod_id, exc
            )
            return None
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def load_sponsor_segments(
        self, vod_id: str, cid: str, server: str = DEFAULT_SPONSOR_SERVER
    ) -> list[tuple[int, int]]:
        """只用正在播放的条目定位分 P，不能沿用合集或上一个视频的 ID。"""
        match = re.fullmatch(r"(BV[0-9A-Za-z]{10}|[1-9]\d*)(?:-([1-9]\d*))?", vod_id)
        server = normalize_server(server)
        if not match or not server:
            return []
        video_id, part = match.groups()
        cid = part or cid
        # 续播会重新创建 PlayItem。只复用同一服务、视频和分 P 的完整标注。
        key = (server, video_id, cid)
        with self._sponsor_cache_lock:
            cached = self._sponsor_cache.get(key)
        if cached:
            return list(cached)
        bvid = video_id if video_id.startswith("BV") else ""
        if not bvid or not cid:
            data = self._fetch_video_info(video_id)
            if not data or (bvid and data.get("bvid") != bvid):
                return []
            bvid = str(data.get("bvid") or "")
            cid = cid or str(data.get("cid") or "")
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) or not re.fullmatch(r"[1-9]\d*", cid):
            return []
        url = sponsor_query_url(bvid, server)
        for attempt in range(2):
            try:
                response = self._http_get(url, timeout=4.0)
                status = getattr(response, "status_code", 200)
                if status in (502, 503, 504) and attempt == 0:
                    continue
                if status != 200:
                    return []
                payload = json.loads(str(getattr(response, "text", "")))
            except (httpx.TransportError, OSError) as exc:
                logger.debug("Bilibili sponsor transport failed: %s", exc)
                continue
            except (httpx.HTTPError, ValueError) as exc:
                logger.debug("Bilibili sponsor query failed: %s", exc)
                return []
            ranges = sponsor_ranges(payload, bvid, cid)
            if ranges:
                with self._sponsor_cache_lock:
                    self._sponsor_cache[key] = tuple(ranges)
            return ranges
        return []

    def _fetch_interactive_video(self, vod_id: str) -> BilibiliInteractiveVideo | None:
        data = self._fetch_video_info(vod_id)
        if data is None:
            return None
        rights = data.get("rights")
        bvid = str(data.get("bvid") or "").strip()
        if not isinstance(rights, dict) or not rights.get("is_stein_gate") or not bvid:
            return None
        try:
            node_count = max(0, int(data.get("videos") or 0))
        except (TypeError, ValueError):
            node_count = 0
        return BilibiliInteractiveVideo(
            url=f"https://www.bilibili.com/video/{bvid}",
            node_count=node_count,
            bvid=bvid,
        )

    def _start_interactive_video_probe(
        self, vod_id: str
    ) -> Callable[[], BilibiliInteractiveVideo | None] | None:
        """后台线程发起探测,返回"取结果"的回调;id 不是单视频或探测未开启时返回 None。"""
        if not self._probe_interactive_video:
            return None
        if _BILIBILI_VIDEO_ID_RE.match(vod_id) is None:
            return None
        results: list[BilibiliInteractiveVideo | None] = []
        thread = threading.Thread(
            target=lambda: results.append(self._fetch_interactive_video(vod_id)),
            daemon=True,
            name="bilibili-interactive-probe",
        )
        thread.start()

        def finish() -> BilibiliInteractiveVideo | None:
            thread.join(timeout=_BILIBILI_INTERACTIVE_PROBE_GRACE_SECONDS)
            return results[0] if results else None

        return finish

    def _load_video_detail(
        self, vod_id: str
    ) -> tuple[VodItem, BilibiliInteractiveVideo | None]:
        """详情请求(走后端)与互动视频探测(直连 B站)并行,返回详情与探测结果。"""
        take_probe = self._start_interactive_video_probe(vod_id)
        payload = self._api_client.get_bilibili_detail(vod_id)
        item_payload = payload["list"][0]
        interactive = take_probe() if take_probe is not None else None
        detail_vod_id = str(item_payload.get("vod_id") or "")
        if interactive is not None and detail_vod_id != interactive.bvid:
            # 探测的视频与详情对不上(不应发生):宁可不提示
            interactive = None
        return self._map_bilibili_detail(item_payload, interactive), interactive

    @staticmethod
    def _mark_interactive_item(item: PlayItem, url: str, node_count: int) -> None:
        item.interactive_video_url = url
        item.interactive_node_count = node_count

    def resolve_playlist_item(self, item: PlayItem) -> VodItem | None:
        if not item.vod_id:
            return None
        try:
            detail, interactive = self._load_video_detail(item.vod_id)
        except (KeyError, IndexError):
            return None
        if interactive is not None:
            # 详情就是按本条目 id 取的,探测结果即本条目所属视频
            self._mark_interactive_item(item, interactive.url, interactive.node_count)
        return detail

    def load_playback_item(self, item: PlayItem) -> None:
        if not item.vod_id:
            raise ValueError("缺少 B站 播放 ID")
        payload = self._api_client.get_bilibili_playback_source(item.vod_id)
        raw_url = payload.get("url")
        if isinstance(raw_url, list):
            candidates = [str(value or "").strip() for index, value in enumerate(raw_url) if index % 2 == 1]
            play_url = next((candidate for candidate in candidates if candidate), "")
        else:
            play_url = str(raw_url or "")
        if not play_url:
            raise ValueError(f"没有可用的播放地址: {item.title}")
        item.url = play_url
        item.headers = _parse_bilibili_headers(payload.get("header") or {})
        item.detail_actions = _map_detail_actions(payload.get("actions"))
        item.external_subtitles = self._parse_bilibili_subtitles(payload)
        item.chapters = _parse_bilibili_chapters(payload.get("chapters"))
        item.preview_thumbs = PreviewThumbs.from_payload(payload.get("preview_thumbs"))
        self._load_bilibili_danmaku(item, payload)

    def _run_detail_action(self, vod_id: str, action_id: str) -> list[PlaybackDetailAction]:
        payload = self._api_client.run_bilibili_detail_action(vod_id, action_id) or {}
        if isinstance(payload, dict):
            return _map_detail_actions(payload.get("actions"))
        return _map_detail_actions(payload)

    def _route_name(self, routes: list[str], group_index: int) -> str:
        route = routes[group_index] if group_index < len(routes) else ""
        route = route.strip()
        return route or f"线路 {group_index + 1}"

    def _mark_interactive_items(self, detail: VodItem, items: list[PlayItem]) -> None:
        """把详情上的互动视频判定落到属于本视频的条目上。

        同会话的相关视频/UP主视频各有各的判定,不能跟着本视频一起标记。
        """
        if not detail.interactive_video_url:
            return
        for item in items:
            if _bilibili_item_belongs_to_vod(item.vod_id, detail.vod_id):
                self._mark_interactive_item(
                    item, detail.interactive_video_url, detail.interactive_node_count
                )

    def _build_playlists(self, detail: VodItem) -> list[list[PlayItem]]:
        routes = [item.strip() for item in (detail.vod_play_from or "").split("$$$")]
        groups = (detail.vod_play_url or "").split("$$$")
        playlists: list[list[PlayItem]] = []
        for group_index, group in enumerate(groups):
            route = self._route_name(routes, group_index)
            playlist = _parse_playlist(group)
            for item_index, item in enumerate(playlist):
                item.index = item_index
                item.play_source = route
                item.media_title = detail.vod_name
            if len(playlist) == 1 and not playlist[0].vod_id:
                playlist[0].title = detail.vod_name or playlist[0].title
                playlist[0].vod_id = group.strip() or detail.vod_id
            self._mark_interactive_items(detail, playlist)
            if playlist:
                playlists.append(playlist)
        if not playlists and detail.vod_play_url:
            fallback_item = PlayItem(
                title=detail.vod_name or detail.vod_play_url,
                url="",
                vod_id=detail.vod_play_url.strip() or detail.vod_id,
                play_source=self._route_name(routes, 0),
                media_title=detail.vod_name,
            )
            self._mark_interactive_items(detail, [fallback_item])
            playlists = [[fallback_item]]
        return playlists

    def build_request(self, vod_id: str) -> OpenPlayerRequest:
        detail, _interactive = self._load_video_detail(vod_id)
        playlists = self._build_playlists(detail)
        if not playlists and detail.items:
            playlists = [list(detail.items)]
        if not playlists:
            raise ValueError(f"没有可播放的项目: {detail.vod_name}")
        playlist_index = 0
        playlist = playlists[playlist_index]
        history_loader = None
        history_saver = None
        if self._playback_history_loader is not None:
            history_loader = lambda source_vod_id=detail.vod_id: self._playback_history_loader(source_vod_id)
        if self._playback_history_saver is not None:
            history_saver = lambda payload, source_vod_id=detail.vod_id: self._playback_history_saver(
                source_vod_id,
                payload,
            )
        return OpenPlayerRequest(
            vod=detail,
            playlist=playlist,
            clicked_index=0,
            playlists=playlists,
            playlist_index=playlist_index,
            source_kind="bilibili",
            source_mode="detail",
            source_vod_id=detail.vod_id,
            use_local_history=False,
            detail_resolver=self.resolve_playlist_item,
            playback_loader=self.load_playback_item,
            async_playback_loader=True,
            detail_action_runner=lambda item, action_id, source_vod_id=detail.vod_id: self._run_detail_action(
                str(getattr(item, "vod_id", "") or source_vod_id),
                action_id,
            ),
            playback_history_loader=history_loader,
            playback_history_saver=history_saver,
        )
