"""Re:BilibiliSponsorBlock 的匿名查询与赞助广告时间段。"""

from __future__ import annotations

import hashlib
import math
from urllib.parse import urlsplit

DEFAULT_SPONSOR_SERVER = "https://bsb.prts.cc"
SPONSOR_SERVER_LIST = "https://nkbe.top/bilisponsorblock/servers.v4.json"


def normalize_server(value: object) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip().rstrip("/")
    if "\\" in url or any(ch.isspace() for ch in url):
        return ""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.port == 0
            or parts.username is not None
            or "?" in url
            or "#" in url
        ):
            return ""
    except ValueError:
        return ""
    return url


def sponsor_servers(payload: object) -> dict[str, str]:
    """V4 清单中每个 HTTPS 服务地址及其显示名称，保留原始顺序。"""
    if not isinstance(payload, dict) or payload.get("schemaVersion") != 4:
        return {}
    entries = payload.get("servers")
    if not isinstance(entries, list):
        return {}
    servers = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = normalize_server(entry.get("url"))
        if not url.startswith("https://") or url in servers:
            continue
        role = {"primary": "主站", "mirror": "镜像"}.get(str(entry.get("role")))
        if not role:
            continue
        region = str(entry.get("region") or "").strip()
        stack = entry.get("ipStack")
        details = [role, region, stack if stack in ("IPv4", "IPv6") else ""]
        servers[url] = " · ".join(filter(None, details))
    return servers


def sponsor_query_url(bvid: str, server: str) -> str:
    prefix = hashlib.sha256(bvid.encode("ascii")).hexdigest()[:4]
    return f"{server}/api/skipSegments/{prefix}?category=sponsor&actionType=skip"


def sponsor_ranges(payload: object, bvid: str, cid: str) -> list[tuple[int, int]]:
    """哈希前缀会命中多个视频，一个视频又可能有多个分 P。"""
    if not isinstance(payload, list) or not cid:
        return []
    ranges: list[tuple[int, int]] = []
    for video in payload:
        if not isinstance(video, dict) or video.get("videoID") != bvid:
            continue
        segments = video.get("segments")
        if not isinstance(segments, list):
            continue
        for entry in segments:
            if (
                not isinstance(entry, dict)
                or str(entry.get("cid")) != cid
                or entry.get("category") != "sponsor"
                or entry.get("actionType") != "skip"
            ):
                continue
            segment = entry.get("segment")
            if not isinstance(segment, list) or len(segment) != 2:
                continue
            start, end = segment
            if not all(type(t) in (int, float) for t in segment):
                continue
            if not 0 <= start < end < math.inf:
                continue
            # 播放器按整秒观察进度和定位。向上取整避免提前切走或落回广告内。
            start, end = math.ceil(start), math.ceil(end)
            if start < end:
                ranges.append((start, end))

    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
