from __future__ import annotations

import html
import json
import re
from collections.abc import Callable
from urllib.parse import quote, urlparse

import httpx

from atv_player.danmaku.errors import DanmakuResolveError, DanmakuSearchError
from atv_player.danmaku.models import DanmakuRecord, DanmakuSearchItem
from atv_player.danmaku.providers._concurrency import iter_bounded_settled
from atv_player.danmaku.utils import should_filter_name, similarity_score

_SEARCH_URL = "https://m.ixigua.com/s/"
_DETAIL_URL = "https://m.ixigua.com/video/"
_DANMAKU_URL = "https://api.ixigua.com/vapp/danmaku/list/v1/"
_SEGMENT_MS = 300_000
_MAX_CARDS = 8
_MAX_EPISODES = 500
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) AppleWebKit/603.1.30 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15A5370a Safari/602.1"
)
_HEADERS = {"user-agent": _MOBILE_UA}
_RETRYABLE_STATUS = {500, 502, 503, 504}

# 搜索结果"相关视频"区块(长视频卡片)。西瓜已并入抖音系,本节残留完整影视
# 条目;正则与 danmu_api xigua.js 保持同构,活页验证可解析。
_SECTION_RE = re.compile(
    r'<section class="search-section">[\s\S]*?<h2 class="search-section-title">'
    r"[\s\S]*?相关视频[\s\S]*?</h2>[\s\S]*?<div"
    r' class="s-long-video-card">([\s\S]*?)</div></div></div>'
)
_CARD_RE = re.compile(
    r'<div class="s-long-video">[\s\S]*?(?=<div class="s-long-video">|$)'
)
_CARD_TITLE_RE = re.compile(
    r'<h3 class="s-long-video-info-title">[\s\S]*?title="([^"]+)"'
)
_CARD_TYPE_YEAR_RE = re.compile(r"<p>([^<]+/[^<]+/(\d{4}))</p>")
_DURATION_RE = re.compile(r'"duration"\s*:\s*([\d.]+)')
# 详情页内嵌 JSON 的 episodes_list(剧集分集)。非贪婪到末元素 `}` 后的 `]`,
# group(0) 去掉键名前缀后恰为合法 JSON 数组(danmu_api 同款技巧,活页 52 集
# 验证通过);空数组/缺失不匹配,按无分集处理。
_EPISODES_RE = re.compile(r'"episodes_list"\s*:\s*(\[[\s\S]*?\})\s*\]')
_EPISODES_PREFIX_RE = re.compile(r'"episodes_list"\s*:\s*')
_ITEM_ID_RE = re.compile(r"/video/(\d+)")


class XiguaDanmakuProvider:
    """西瓜视频弹幕源:搜索页"相关视频"长视频卡片 + 明文弹幕分段接口。

    长视频多为 UGC 整季搬运(有弹幕,密度可观)或平台版权片(常被
    "not allow danmaku" 拒绝或已迁抖音 404);搜索时详情页 404/无分集的
    卡片按单视频保留,解析不出弹幕时由服务层回退其它源。
    """

    key = "xigua"

    def __init__(self, get: Callable[..., httpx.Response] = httpx.get) -> None:
        self._get = get
        # search 阶段已取过的详情(时长/分集)按 item_id 缓存,resolve 免二次拉取。
        self._duration_by_id: dict[str, float] = {}

    def supports(self, page_url: str) -> bool:
        parsed = urlparse(page_url)
        if parsed.scheme not in ("http", "https"):
            return False
        if "ixigua.com" not in (parsed.hostname or ""):
            return False
        return _ITEM_ID_RE.search(parsed.path) is not None

    def search(
        self,
        name: str,
        original_name: str | None = None,
    ) -> list[DanmakuSearchItem]:
        cards = self._search_cards(name)
        items: list[DanmakuSearchItem] = []
        for batch in iter_bounded_settled(
            cards[:_MAX_CARDS],
            lambda card: self._expand_card(name, card),
        ):
            for settled in batch:
                if settled.error is None and settled.value is not None:
                    items.extend(settled.value)
        return items

    def resolve(self, page_url: str) -> list[DanmakuRecord]:
        item_id = self._item_id(page_url)
        duration_seconds = self._duration_by_id.get(item_id)
        if duration_seconds is None:
            duration_seconds = self._detail_duration(item_id)
        if duration_seconds <= 0:
            # 无时长则无法枚举分段(视频已删/迁抖音);空结果交由服务层回退。
            return []
        records: list[DanmakuRecord] = []
        seen: set[tuple[float, str]] = set()
        total_ms = int(duration_seconds * 1000)
        start = 0
        while start < total_ms:
            end = min(start + _SEGMENT_MS, total_ms)
            try:
                response = self._get(
                    _DANMAKU_URL,
                    params={
                        "item_id": item_id,
                        "start_time": start,
                        "end_time": end,
                        "format": "json",
                    },
                    headers=dict(_HEADERS),
                    timeout=10.0,
                    follow_redirects=True,
                )
                rows = []
                if response.status_code < 400:
                    rows = (response.json() or {}).get("data") or []
            except (httpx.HTTPError, ValueError):
                rows = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                record = self._record(row)
                if record is None:
                    continue
                dedupe_key = (record.time_offset, record.content)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                records.append(record)
            start = end
        records.sort(key=lambda record: record.time_offset)
        return records

    def _search_cards(self, query: str) -> list[dict]:
        page_html = self._search_html(query)
        section = _SECTION_RE.search(page_html)
        if section is None:
            return []
        cards: list[dict] = []
        for chunk in _CARD_RE.findall(section.group(1)):
            url_match = re.search(r'href="(/video/(\d+))"', chunk)
            title_match = _CARD_TITLE_RE.search(chunk)
            type_year_match = _CARD_TYPE_YEAR_RE.search(chunk)
            if url_match is None or title_match is None:
                continue
            title = html.unescape(title_match.group(1)).strip()
            if not title or should_filter_name(query, title):
                continue
            type_text = ""
            if type_year_match is not None:
                type_text = type_year_match.group(1).split("/")[0].strip()
            cards.append(
                {
                    "item_id": url_match.group(2),
                    "title": title,
                    "type": type_text.strip(),
                    "year": type_year_match.group(2) if type_year_match else "",
                }
            )
        return cards

    def _search_html(self, query: str) -> str:
        url = f"{_SEARCH_URL}{quote(query)}"
        for attempt in range(2):
            try:
                response = self._get(
                    url,
                    headers=dict(_HEADERS),
                    timeout=10.0,
                    follow_redirects=True,
                )
            except httpx.HTTPError as exc:
                raise DanmakuSearchError(f"西瓜视频搜索失败: {exc}") from exc
            if response.status_code in _RETRYABLE_STATUS and attempt == 0:
                continue
            if response.status_code >= 400:
                raise DanmakuSearchError(f"西瓜视频搜索 HTTP {response.status_code}")
            return response.text
        raise DanmakuSearchError("西瓜视频搜索失败")

    def _expand_card(self, query: str, card: dict) -> list[DanmakuSearchItem]:
        item_id = str(card["item_id"])
        title = str(card["title"])
        detail_html = self._detail_html(item_id)
        if detail_html is None:
            # 详情 404(已删/迁抖音)的条目 resolve 同样拿不到时长,不进候选。
            return []
        duration_seconds = self._parse_duration(detail_html)
        self._duration_by_id[item_id] = duration_seconds
        episodes = self._parse_episodes(detail_html)[:_MAX_EPISODES]
        if len(episodes) > 1:
            items: list[DanmakuSearchItem] = []
            for episode in episodes:
                if not isinstance(episode, dict):
                    continue
                gid = str(episode.get("gid") or "").strip()
                seq = episode.get("seq_num")
                if not gid.isdigit() or not isinstance(seq, int):
                    continue
                episode_title = str(episode.get("title") or "").strip()
                candidate_name = f"{title} 第{seq}集 {episode_title}".strip()
                ratio = similarity_score(query, candidate_name)
                items.append(
                    DanmakuSearchItem(
                        provider=self.key,
                        name=candidate_name,
                        url=f"https://m.ixigua.com/video/{gid}",
                        ratio=ratio,
                        simi=ratio,
                        duration_seconds=int(duration_seconds),
                    )
                )
            return items
        ratio = similarity_score(query, title)
        return [
            DanmakuSearchItem(
                provider=self.key,
                name=title,
                url=f"https://m.ixigua.com/video/{item_id}",
                ratio=ratio,
                simi=ratio,
                duration_seconds=int(duration_seconds),
            )
        ]

    def _detail_html(self, item_id: str) -> str | None:
        try:
            response = self._get(
                f"{_DETAIL_URL}{item_id}",
                headers=dict(_HEADERS),
                timeout=10.0,
                follow_redirects=True,
            )
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None
        return response.text

    def _detail_duration(self, item_id: str) -> float:
        detail_html = self._detail_html(item_id) or ""
        return self._parse_duration(detail_html)

    @staticmethod
    def _parse_duration(detail_html: str) -> float:
        match = _DURATION_RE.search(detail_html)
        if match is None:
            return 0.0
        try:
            return float(match.group(1))
        except ValueError:
            return 0.0

    @staticmethod
    def _parse_episodes(detail_html: str) -> list[dict]:
        match = _EPISODES_RE.search(detail_html)
        if match is None:
            return []
        raw = _EPISODES_PREFIX_RE.sub("", match.group(0), count=1)
        try:
            episodes = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return episodes if isinstance(episodes, list) else []

    @staticmethod
    def _item_id(page_url: str) -> str:
        match = _ITEM_ID_RE.search(urlparse(page_url).path)
        if match is None:
            raise DanmakuResolveError("西瓜视频弹幕地址无效")
        return match.group(1)

    @staticmethod
    def _record(row: dict) -> DanmakuRecord | None:
        content = str(row.get("text") or "").strip()
        if not content:
            return None
        try:
            offset_ms = int(float(str(row.get("offset_time") or 0)))
        except ValueError:
            return None
        color_text = str(row.get("text_color") or "").strip()
        # 活数据为 "0xRRGGBB";缺失/非法回退纯白。position/move 字段恒 0,
        # 不携带模式信息,位置固定滚动。
        try:
            color = int(color_text, 16) if color_text else 16777215
        except ValueError:
            color = 16777215
        if not 0 <= color <= 0xFFFFFF:
            color = 16777215
        return DanmakuRecord(
            time_offset=max(0.0, offset_ms / 1000.0),
            pos=1,
            color=str(color),
            content=content,
        )
