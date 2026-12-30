from __future__ import annotations

import hashlib
import html
import json
import math
import re
import time
from dataclasses import replace
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

import httpx

from atv_player.danmaku.errors import DanmakuResolveError, DanmakuSearchError
from atv_player.danmaku.models import DanmakuRecord, DanmakuSearchItem
from atv_player.danmaku.providers._concurrency import iter_bounded_settled
from atv_player.danmaku.utils import (
    extract_episode_number,
    normalize_name,
    similarity_score,
)


_SEARCH_TYPE_PRIORITY = {"media_bangumi": 0, "media_ft": 1}
_RISK_CONTROL_CODES = {-352, -412}
_DIRECT_COMMENT_XML_RE = re.compile(r"^https?://comment\.bilibili\.com/\d+\.xml(?:\?.*)?$", re.IGNORECASE)
_BROWSER_HEADERS = {
    "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "referer": "https://www.bilibili.com/",
    "origin": "https://www.bilibili.com",
    "accept-language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7,ja;q=0.6,zh-TW;q=0.5",
    "accept": "*/*",
}
_MIXIN_KEY_ENC_TAB = [
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
]

# 预告集标题形态:整串仅"预告"或"第N集预告"式(对齐 danmu_api #589)。预告与
# 正片共用集号,不能靠名字含"预告"二字粗筛——正片标题"来自杀手的预告"会误杀。
_PREVIEW_TITLE_RE = re.compile(r"(?:第\s*)?\d+\s*[集话話期]?\s*预告")


class BilibiliDanmakuProvider:
    key = "bilibili"

    def __init__(self, get=httpx.get) -> None:
        self._get = get
        self._metadata_by_url: dict[str, DanmakuSearchItem] = {}

    @staticmethod
    def _is_preview_episode(episode: dict) -> bool:
        # B 站用 badge 标注预告;badge 缺失时看各标题字段是否为整串预告形态。
        if str(episode.get("badge") or "").strip() == "预告":
            return True
        for field in ("share_copy", "long_title", "show_title", "title"):
            title = str(episode.get(field) or "").strip()
            if title and (title == "预告" or _PREVIEW_TITLE_RE.fullmatch(title)):
                return True
        return False

    def supports(self, page_url: str) -> bool:
        return "bilibili.com" in page_url or "b23.tv" in page_url

    def search(self, name: str, original_name: str | None = None) -> list[DanmakuSearchItem]:
        normalized = normalize_name(name)
        self._prime_web_state()
        items: list[DanmakuSearchItem] = []
        for search_type in ("media_bangumi", "media_ft"):
            payload = self._search_payload(normalized, search_type)
            items.extend(self._parse_search_results(payload, normalized, search_type))
        # if not items:
        #     payload = self._search_payload(normalized, "video")
        #     items.extend(self._parse_search_results(payload, normalized, "video"))
        items = self._expand_season_search_items(items, normalized)
        items.sort(key=lambda item: (_SEARCH_TYPE_PRIORITY.get(item.search_type, 99), -item.ratio, -item.simi))
        for item in items:
            self._metadata_by_url[item.url] = item
        return items

    def expand_page_url(self, page_url: str, query_name: str) -> list[DanmakuSearchItem]:
        # Douban discovery gives a bangumi season URL (.../play/ss{id}); expand it
        # into per-episode candidates by reusing the season API path. No wbi/SPI
        # priming is needed — only the search endpoint requires it.
        candidate = self._candidate_from_page_url(page_url)
        if candidate.season_id is None and candidate.ep_id is None:
            return []
        candidate = replace(candidate, name=normalize_name(query_name) or candidate.name)
        items = self._expand_season_search_items([candidate], normalize_name(query_name))
        for item in items:
            self._metadata_by_url[item.url] = item
        return items

    def resolve(self, page_url: str) -> list[DanmakuRecord]:
        if _DIRECT_COMMENT_XML_RE.match(page_url):
            xml_text = self._get(
                page_url,
                headers={"user-agent": "Mozilla/5.0", "referer": "https://www.bilibili.com/"},
                timeout=10.0,
                follow_redirects=True,
            ).text
            return self._parse_xml_records(xml_text)
        candidate = self._metadata_by_url.get(page_url) or self._candidate_from_page_url(page_url)
        cid, duration_seconds = self._resolve_danmaku_target(candidate)
        if duration_seconds > 0:
            try:
                records = self._resolve_seg_records(candidate.url, cid, duration_seconds)
            except DanmakuResolveError:
                records = []
            if records:
                return records
        xml_text = self._get(
            f"https://comment.bilibili.com/{cid}.xml",
            headers={"user-agent": "Mozilla/5.0", "referer": page_url},
            timeout=10.0,
            follow_redirects=True,
        ).text
        return self._parse_xml_records(xml_text)

    def _search_payload(self, keyword: str, search_type: str) -> dict:
        params = {"keyword": keyword, "search_type": search_type}
        params.update(self._build_wbi_params(params))
        payload = self._request_search(params)
        if payload.get("code") in _RISK_CONTROL_CODES:
            self._refresh_ticket()
            retry_params = {"keyword": keyword, "search_type": search_type}
            retry_params.update(self._build_wbi_params(retry_params))
            payload = self._request_search(retry_params)
        if payload.get("code") != 0:
            raise DanmakuSearchError(f"Bilibili search failed: {payload.get('code')}")
        return payload

    def _request_search(self, params: dict[str, str]) -> dict:
        return self._request_json(
            "https://api.bilibili.com/x/web-interface/wbi/search/type",
            params=params,
            headers=_BROWSER_HEADERS,
            error_cls=DanmakuSearchError,
            context="search",
        )

    def _build_wbi_params(self, params: dict[str, str]) -> dict[str, str]:
        nav = self._request_json(
            "https://api.bilibili.com/x/web-interface/nav",
            headers=_BROWSER_HEADERS,
            error_cls=DanmakuSearchError,
            context="nav",
        )
        wbi_img = (nav.get("data") or {}).get("wbi_img") or {}
        img_key = str(wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
        sub_key = str(wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
        mixin_source = img_key + sub_key
        mixin = "".join(mixin_source[index] for index in _MIXIN_KEY_ENC_TAB if index < len(mixin_source))[:32]
        signed = {key: str(value) for key, value in params.items()}
        signed["wts"] = str(int(time.time()))
        query = urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5(f"{query}{mixin}".encode()).hexdigest()
        return signed

    def _refresh_ticket(self) -> None:
        self._get(
            "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
            params={"key_id": "ec02", "hexsign": "ignored", "context[ts]": str(int(time.time()))},
            headers=_BROWSER_HEADERS,
            timeout=10.0,
            follow_redirects=True,
        )

    def _prime_web_state(self) -> None:
        self._request_json(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers=_BROWSER_HEADERS,
            error_cls=DanmakuSearchError,
            context="spi",
        )

    def _parse_search_results(self, payload: dict, query_name: str, search_type: str) -> list[DanmakuSearchItem]:
        output: list[DanmakuSearchItem] = []
        for raw in ((payload.get("data") or {}).get("result") or []):
            title = html.unescape(re.sub(r"<[^>]+>", "", str(raw.get("title") or ""))).strip()
            url = str(raw.get("url") or raw.get("arcurl") or "").strip()
            if url.startswith("//"):
                url = f"https:{url}"
            if not title or not url:
                continue
            ratio = similarity_score(query_name, title)
            output.append(
                DanmakuSearchItem(
                    provider=self.key,
                    name=title,
                    url=url,
                    ratio=ratio,
                    simi=ratio,
                    duration_seconds=self._parse_duration_seconds(raw.get("duration") or raw.get("length")),
                    cid=self._to_int(raw.get("cid")),
                    bvid=str(raw.get("bvid") or ""),
                    aid=self._to_int(raw.get("aid")),
                    ep_id=self._to_int(raw.get("ep_id")),
                    season_id=self._to_int(raw.get("season_id")),
                    search_type=search_type,
                )
            )
        return output

    def _expand_season_search_items(
        self,
        items: list[DanmakuSearchItem],
        query_name: str,
    ) -> list[DanmakuSearchItem]:
        expanded: list[DanmakuSearchItem] = []
        for item in items:
            if item.season_id is None or item.ep_id is not None:
                expanded.append(item)
                continue
            try:
                payload = self._season_payload(ep_id=None, season_id=item.season_id)
            except DanmakuResolveError:
                expanded.append(item)
                continue
            season_items = self._season_search_items_from_payload(item, payload, query_name)
            expanded.extend(season_items or [item])
        return expanded

    def _season_search_items_from_payload(
        self,
        item: DanmakuSearchItem,
        payload: dict,
        query_name: str,
    ) -> list[DanmakuSearchItem]:
        output: list[DanmakuSearchItem] = []
        for episode in self._season_episodes(payload):
            ep_id = self._to_int(episode.get("ep_id"))
            if ep_id is None or ep_id == 0:
                continue
            if self._is_preview_episode(episode):
                continue
            section_type = self._to_int(episode.get("section_type"))
            if section_type is not None and section_type != 0:
                continue
            name = self._season_episode_name(item.name, episode)
            if not name:
                continue
            ratio = similarity_score(query_name, name)
            output.append(
                DanmakuSearchItem(
                    provider=self.key,
                    name=name,
                    url=f"https://www.bilibili.com/bangumi/play/ep{ep_id}",
                    ratio=ratio,
                    simi=ratio,
                    duration_seconds=self._parse_duration_seconds(episode.get("duration")),
                    cid=self._to_int(episode.get("cid")),
                    bvid=str(episode.get("bvid") or item.bvid or ""),
                    aid=self._to_int(episode.get("aid")) or item.aid,
                    ep_id=ep_id,
                    season_id=item.season_id,
                    search_type=item.search_type,
                )
            )
        # 详情接口返回的分集顺序可能与集号不一致(ep_id 还常与集号反向);
        # 集号全部可提取时按集号升序,任一提取失败保持接口原序(对齐 danmu_api #565)。
        episode_numbers = [extract_episode_number(entry.name) for entry in output]
        if output and all(number is not None for number in episode_numbers):
            output = [
                entry
                for _number, entry in sorted(
                    zip(episode_numbers, output, strict=True),
                    key=lambda pair: pair[0],
                )
            ]
        return output

    def _season_episode_name(self, series_title: str, episode: dict) -> str:
        share_copy = normalize_name(str(episode.get("share_copy") or ""))
        if share_copy:
            return share_copy
        title = normalize_name(str(episode.get("long_title") or episode.get("show_title") or episode.get("title") or ""))
        if not title:
            return ""
        base = normalize_name(series_title)
        if base and base not in title:
            return f"{base} {title}".strip()
        return title

    def _resolve_cid(self, candidate: DanmakuSearchItem) -> int:
        cid, _duration_seconds = self._resolve_danmaku_target(candidate)
        return cid

    def _resolve_danmaku_target(self, candidate: DanmakuSearchItem) -> tuple[int, int]:
        if candidate.cid is not None:
            return candidate.cid, max(0, int(candidate.duration_seconds))
        if candidate.ep_id is not None:
            cid, duration_seconds = self._cid_duration_from_season(
                ep_id=candidate.ep_id,
                season_id=candidate.season_id,
                title=candidate.name,
            )
            if cid is not None:
                return cid, duration_seconds
        if candidate.season_id is not None:
            cid, duration_seconds = self._cid_duration_from_season(
                ep_id=None,
                season_id=candidate.season_id,
                title=candidate.name,
            )
            if cid is not None:
                return cid, duration_seconds
        if candidate.bvid or candidate.aid is not None:
            cid, duration_seconds = self._cid_duration_from_pagelist(candidate)
            if cid is not None:
                return cid, duration_seconds
        cid = self._cid_from_html(candidate.url)
        if cid is None:
            raise DanmakuResolveError(f"Bilibili page missing cid: {candidate.url}")
        return cid, 0

    def _cid_duration_from_season(self, ep_id: int | None, season_id: int | None, title: str) -> tuple[int | None, int]:
        payload = self._season_payload(ep_id=ep_id, season_id=season_id)
        episodes = self._season_episodes(payload)
        if ep_id is not None:
            for episode in episodes:
                if self._to_int(episode.get("ep_id")) == ep_id:
                    cid = self._to_int(episode.get("cid"))
                    if cid is not None:
                        return cid, self._parse_duration_seconds(episode.get("duration"))
        target = normalize_name(title)
        if target:
            for episode in episodes:
                candidate_name = normalize_name(
                    str(episode.get("share_copy") or episode.get("long_title") or episode.get("title") or "")
                )
                if candidate_name == target:
                    cid = self._to_int(episode.get("cid"))
                    if cid is not None:
                        return cid, self._parse_duration_seconds(episode.get("duration"))
        if episodes:
            return self._to_int(episodes[0].get("cid")), self._parse_duration_seconds(episodes[0].get("duration"))
        return None, 0

    def _season_payload(self, ep_id: int | None, season_id: int | None) -> dict:
        params = {"ep_id": ep_id} if ep_id is not None else {"season_id": season_id}
        return self._request_json(
            "https://api.bilibili.com/pgc/view/web/season",
            params=params,
            headers=_BROWSER_HEADERS,
            error_cls=DanmakuResolveError,
            context="season",
        )

    def _season_episodes(self, payload: dict) -> list[dict]:
        result = payload.get("result") or {}
        episodes: list[dict] = []
        main_section = result.get("main_section") or {}
        if isinstance(main_section, dict):
            for episode in main_section.get("episodes") or []:
                if isinstance(episode, dict):
                    episodes.append(episode)
        for episode in result.get("episodes") or []:
            if isinstance(episode, dict):
                episodes.append(episode)
        for section in result.get("section") or []:
            if not isinstance(section, dict):
                continue
            for episode in section.get("episodes") or []:
                if isinstance(episode, dict):
                    episodes.append(episode)
        return episodes

    def _cid_duration_from_pagelist(self, candidate: DanmakuSearchItem) -> tuple[int | None, int]:
        params = {"bvid": candidate.bvid} if candidate.bvid else {"aid": candidate.aid}
        try:
            payload = self._request_json(
                "https://api.bilibili.com/x/player/pagelist",
                params=params,
                error_cls=DanmakuResolveError,
                context="pagelist",
            )
        except DanmakuResolveError:
            return None, 0
        pages = payload.get("data") or []
        target = normalize_name(candidate.name)
        for page in pages:
            part = normalize_name(str(page.get("part") or ""))
            if part and target and (part == target or part in target or target in part):
                return self._to_int(page.get("cid")), self._parse_duration_seconds(page.get("duration"))
        if pages:
            return self._to_int(pages[0].get("cid")), self._parse_duration_seconds(pages[0].get("duration"))
        return None, 0

    def _resolve_seg_records(self, page_url: str, cid: int, duration_seconds: int) -> list[DanmakuRecord]:
        max_segments = max(1, int(math.ceil(max(1, duration_seconds) / 360)))
        records: list[DanmakuRecord] = []
        stop_after_batch = False
        for batch in iter_bounded_settled(
            range(1, max_segments + 1),
            lambda segment_index: self._fetch_seg_response(page_url, cid, segment_index),
        ):
            for settled in batch:
                if settled.error is not None:
                    raise settled.error
                response = settled.value
                if getattr(response, "status_code", 200) >= 400:
                    stop_after_batch = True
                    break
                payload = bytes(getattr(response, "content", b"") or b"")
                if not payload:
                    continue
                records.extend(self._parse_seg_records(payload))
            if stop_after_batch:
                break
        records.sort(key=lambda record: record.time_offset)
        return records

    def _fetch_seg_response(self, page_url: str, cid: int, segment_index: int):
        return self._get(
            "https://api.bilibili.com/x/v2/dm/web/seg.so",
            params={"type": 1, "oid": cid, "segment_index": segment_index},
            headers={"user-agent": "Mozilla/5.0", "referer": page_url},
            timeout=10.0,
            follow_redirects=True,
        )

    def _parse_seg_records(self, payload: bytes) -> list[DanmakuRecord]:
        index = 0
        records: list[DanmakuRecord] = []
        while index < len(payload):
            tag, index = self._read_varint(payload, index)
            field_number = tag >> 3
            wire_type = tag & 0x07
            if field_number == 1 and wire_type == 2:
                size, index = self._read_varint(payload, index)
                end = min(len(payload), index + size)
                record = self._parse_seg_elem(payload[index:end])
                if record is not None:
                    records.append(record)
                index = end
                continue
            index = self._skip_wire_value(payload, index, wire_type)
        return records

    def _parse_seg_elem(self, payload: bytes) -> DanmakuRecord | None:
        index = 0
        progress_ms = 0
        pos = 1
        color = 16777215
        content = ""
        while index < len(payload):
            tag, index = self._read_varint(payload, index)
            field_number = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 0:
                value, index = self._read_varint(payload, index)
                if field_number == 2:
                    progress_ms = value
                elif field_number == 3:
                    pos = value
                elif field_number == 5:
                    color = value
                continue
            if wire_type == 2:
                size, index = self._read_varint(payload, index)
                end = min(len(payload), index + size)
                if field_number == 7:
                    content = payload[index:end].decode("utf-8", errors="ignore").strip()
                index = end
                continue
            index = self._skip_wire_value(payload, index, wire_type)
        if not content:
            return None
        return DanmakuRecord(
            time_offset=max(0.0, float(progress_ms) / 1000.0),
            pos=max(1, int(pos)),
            color=str(max(0, int(color))),
            content=content,
        )

    def _read_varint(self, payload: bytes, index: int) -> tuple[int, int]:
        shift = 0
        value = 0
        while index < len(payload):
            byte = payload[index]
            index += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, index
            shift += 7
            if shift >= 64:
                break
        raise DanmakuResolveError("Bilibili seg payload is invalid")

    def _skip_wire_value(self, payload: bytes, index: int, wire_type: int) -> int:
        if wire_type == 0:
            _value, index = self._read_varint(payload, index)
            return index
        if wire_type == 1:
            return min(len(payload), index + 8)
        if wire_type == 2:
            size, index = self._read_varint(payload, index)
            return min(len(payload), index + size)
        if wire_type == 5:
            return min(len(payload), index + 4)
        raise DanmakuResolveError("Bilibili seg payload uses unsupported wire type")

    def _cid_from_html(self, page_url: str) -> int | None:
        text = self._get(
            page_url,
            headers={"user-agent": "Mozilla/5.0"},
            timeout=10.0,
            follow_redirects=True,
        ).text
        state_match = re.search(r"__INITIAL_STATE__=(\{.*?\})</script>", text)
        if state_match:
            payload = json.loads(state_match.group(1))
            video_data = payload.get("videoData") or {}
            cid = self._to_int(video_data.get("cid"))
            if cid is not None:
                return cid
        match = re.search(r'"cid"\s*:\s*(\d+)', text)
        if match is not None:
            return int(match.group(1))
        return None

    def _candidate_from_page_url(self, page_url: str) -> DanmakuSearchItem:
        ep_match = re.search(r"/bangumi/play/ep(\d+)", page_url)
        ss_match = re.search(r"/bangumi/play/ss(\d+)", page_url)
        bv_match = re.search(r"/video/([Bb][Vv][A-Za-z0-9]+)", page_url)
        return DanmakuSearchItem(
            provider=self.key,
            name="",
            url=page_url,
            ep_id=int(ep_match.group(1)) if ep_match is not None else None,
            season_id=int(ss_match.group(1)) if ss_match is not None else None,
            bvid=bv_match.group(1) if bv_match is not None else "",
        )

    def _parse_xml_records(self, xml_text: str) -> list[DanmakuRecord]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise DanmakuResolveError("Bilibili danmaku XML is invalid") from exc
        records: list[DanmakuRecord] = []
        for element in root.findall("d"):
            params = str(element.attrib.get("p") or "").split(",")
            if len(params) < 4:
                continue
            content = (element.text or "").strip()
            if not content:
                continue
            records.append(
                DanmakuRecord(
                    time_offset=float(params[0]),
                    pos=int(params[1]),
                    color=str(params[3]),
                    content=content,
                )
            )
        return records

    def _parse_duration_seconds(self, value) -> int:
        text = str(value or "").strip()
        if not text:
            return 0
        if ":" in text:
            parts = text.split(":")
            try:
                numbers = [int(part) for part in parts]
            except ValueError:
                return 0
            if len(numbers) == 3:
                hours, minutes, seconds = numbers
                return hours * 3600 + minutes * 60 + seconds
            if len(numbers) == 2:
                minutes, seconds = numbers
                return minutes * 60 + seconds
            return 0
        try:
            number = float(text)
        except ValueError:
            return 0
        if number > 100000:
            return max(0, int(math.ceil(number / 1000.0)))
        return max(0, int(math.ceil(number)))

    @staticmethod
    def _to_int(value: object) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _request_json(
        self,
        url: str,
        *,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        error_cls: type[Exception],
        context: str,
    ) -> dict:
        response = self._get(
            url,
            params=params,
            headers=headers,
            timeout=10.0,
            follow_redirects=True,
        )
        try:
            return response.json()
        except Exception as exc:
            status_code = getattr(response, "status_code", None)
            if status_code is not None:
                raise error_cls(f"Bilibili {context} request failed with HTTP {status_code}") from exc
            raise error_cls(f"Bilibili {context} returned a non-JSON response") from exc
