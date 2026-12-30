from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from math import isfinite
from urllib.parse import urlparse

import httpx

from atv_player.danmaku.errors import DanmakuResolveError
from atv_player.danmaku.models import DanmakuRecord, DanmakuSearchItem
from atv_player.danmaku.providers._concurrency import iter_bounded_settled
from atv_player.danmaku.utils import extract_episode_number, should_filter_name

_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "atv-player/0.1.0",
}
_MAX_SUBJECTS = 5

# danmu_api 7731093: bangumi.lat 已死(实测超时),镜像发布站 bangumi.wiki 的
# 推荐镜像切换为 agm.lat;发布页接口仍用于静态节点全灭时动态发现新镜像。
_MIRROR_PUBLISH_API = "https://bangumi.wiki/api/v1/mirrors"
_MIRROR_HOSTS_TTL_SECONDS = 600.0
_MAX_MIRROR_FALLBACK_HOSTS = 2
_MIRROR_HOST_PATTERN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)

_mirror_hosts_lock = threading.Lock()
_mirror_hosts_cache: tuple[str, ...] = ()
# 0.0 会在开机未满 TTL 时被误判为"缓存仍新鲜"(monotonic 自系统启动计秒,
# 小于 TTL 时 0.0 距今不足 TTL),初始化与重置都直接给一个必然过期的时刻。
_mirror_hosts_fetched_at = -_MIRROR_HOSTS_TTL_SECONDS


def _int_or_zero(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _parse_mirror_api_hosts(payload: object) -> tuple[str, ...]:
    """发布页响应 → API 域名列表:权重降序、同权重推荐优先、同域名去重。

    仅接受多层级域名,剔除协议、路径、端口与 IP 字面量等非域名内容。
    """
    mirrors = payload.get("mirrors") if isinstance(payload, dict) else None
    if not isinstance(mirrors, list):
        return ()
    ranked: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for mirror in mirrors:
        services = mirror.get("services") if isinstance(mirror, dict) else None
        if not isinstance(services, list):
            continue
        for service in services:
            if not isinstance(service, dict) or service.get("id") != "api":
                continue
            hosts = service.get("hosts")
            if not isinstance(hosts, list):
                continue
            for host in hosts:
                text = str(host or "").strip().lower()
                if not _MIRROR_HOST_PATTERN.match(text):
                    continue
                if text.rsplit(".", 1)[-1].isdigit():
                    continue
                if text in seen:
                    continue
                seen.add(text)
                ranked.append(
                    (
                        -_int_or_zero(mirror.get("weight")),
                        0 if mirror.get("recommended") is True else 1,
                        len(ranked),
                        text,
                    )
                )
    return tuple(f"https://{host}" for _, _, _, host in sorted(ranked))


def _reset_mirror_hosts_cache() -> None:
    """重置发布页镜像缓存,供测试隔离模块级状态。"""
    global _mirror_hosts_cache, _mirror_hosts_fetched_at
    with _mirror_hosts_lock:
        _mirror_hosts_cache = ()
        _mirror_hosts_fetched_at = -_MIRROR_HOSTS_TTL_SECONDS


def _fallback_mirror_hosts(
    get: Callable[..., httpx.Response],
    exclude: Sequence[str],
) -> tuple[str, ...]:
    """静态搜索节点全部失败后,从发布页取兜底域名(10 分钟缓存,含空结果)。"""
    global _mirror_hosts_cache, _mirror_hosts_fetched_at
    with _mirror_hosts_lock:
        if time.monotonic() - _mirror_hosts_fetched_at >= _MIRROR_HOSTS_TTL_SECONDS:
            try:
                response = get(
                    _MIRROR_PUBLISH_API,
                    timeout=5.0,
                    follow_redirects=True,
                )
                payload = response.json() if response.status_code < 400 else None
            except (httpx.HTTPError, TypeError, ValueError):
                payload = None
            _mirror_hosts_cache = _parse_mirror_api_hosts(payload)
            _mirror_hosts_fetched_at = time.monotonic()
    skipped = set(exclude)
    return tuple(
        host for host in _mirror_hosts_cache if host not in skipped
    )[:_MAX_MIRROR_FALLBACK_HOSTS]


def _default_nodes() -> tuple[str, ...]:
    utc_offset = datetime.now().astimezone().utcoffset()
    if utc_offset == timedelta(hours=8):
        return (
            "https://api.animeko.org",
            "https://danmaku-global.myani.org",
            "https://danmaku-cn.myani.org",
            "https://s1.animeko.openani.org",
        )
    return (
        "https://danmaku-global.myani.org",
        "https://api.animeko.org",
        "https://s1.animeko.openani.org",
        "https://danmaku-cn.myani.org",
    )


class AnimekoDanmakuProvider:
    key = "animeko"

    def __init__(
        self,
        get: Callable[..., httpx.Response] = httpx.get,
        post: Callable[..., httpx.Response] = httpx.post,
        nodes: Sequence[str] | None = None,
        search_nodes: Sequence[str] = (
            # danmu_api 7731093: bangumi.lat 实测已死(000 超时),发布页推荐项
            # 换成 agm.lat(weight 1000/recommended);官方 bgm.tv 兜底
            "https://api.agm.lat",
            "https://api.bgm.tv",
        ),
    ) -> None:
        self._get = get
        self._post = post
        self._nodes = tuple(nodes or _default_nodes())
        self._search_nodes = tuple(search_nodes)
        self._subject_host = ""
        self._danmaku_host = ""

    def supports(self, page_url: str) -> bool:
        parsed = urlparse(page_url)
        return (
            parsed.scheme == self.key
            and parsed.netloc == "episode"
            and bool(parsed.path.strip("/"))
        )

    def search(
        self,
        name: str,
        original_name: str | None = None,
    ) -> list[DanmakuSearchItem]:
        requested_episode = extract_episode_number(original_name or name)
        subjects = self._search_subjects(name)
        items: list[DanmakuSearchItem] = []
        for batch in iter_bounded_settled(
            subjects[:_MAX_SUBJECTS],
            lambda subject: self._expand_subject(name, subject),
        ):
            for settled in batch:
                if settled.error is None and settled.value is not None:
                    items.extend(settled.value)
        if requested_episode is None:
            return items
        matched = [
            item
            for item in items
            if extract_episode_number(item.name) == requested_episode
        ]
        return matched if matched else items[:3]

    def _expand_subject(
        self,
        query_name: str,
        subject: object,
    ) -> list[DanmakuSearchItem]:
        if not isinstance(subject, dict):
            return []
        subject_id = str(subject.get("id") or "").strip()
        titles = [
            str(subject.get("name_cn") or "").strip(),
            str(subject.get("name") or "").strip(),
        ]
        title = next(
            (
                candidate
                for candidate in titles
                if candidate and not should_filter_name(query_name, candidate)
            ),
            "",
        )
        if not subject_id or not title:
            return []
        details = self._subject(subject_id)
        episodes = details.get("episodes") if isinstance(details, dict) else None
        if not isinstance(episodes, list):
            return []
        items: list[DanmakuSearchItem] = []
        for episode in episodes:
            if not isinstance(episode, dict) or episode.get("type") != "MAIN":
                continue
            episode_id = str(episode.get("episodeId") or "").strip()
            episode_no = str(episode.get("sort") or episode.get("ep") or "").strip()
            if not episode_id or not episode_no:
                continue
            episode_title = str(
                episode.get("nameCn") or episode.get("name") or ""
            ).strip()
            items.append(
                DanmakuSearchItem(
                    provider=self.key,
                    name=f"{title} 第{episode_no}集 {episode_title}".strip(),
                    url=f"animeko://episode/{episode_id}",
                    resolve_context={
                        "subject_id": subject_id,
                        "episode_id": episode_id,
                    },
                )
            )
        return items

    def resolve(self, page_url: str) -> list[DanmakuRecord]:
        episode_id = self._episode_id(page_url)
        failures: list[Exception] = []
        for host in self._ordered_nodes(self._danmaku_host):
            try:
                payload = self._get_json(f"{host}/v1/danmaku/{episode_id}")
            except (httpx.HTTPError, TypeError, ValueError) as exc:
                failures.append(exc)
                continue
            comments = payload.get("danmakuList") if isinstance(payload, dict) else None
            if not isinstance(comments, list):
                failures.append(ValueError("missing danmakuList"))
                continue
            self._danmaku_host = host
            return [
                record for row in comments if (record := self._record(row)) is not None
            ]
        error = DanmakuResolveError("Animeko弹幕获取失败")
        if failures:
            raise error from failures[-1]
        raise error

    def _search_subjects(self, keyword: str) -> list[object]:
        for host in self._search_nodes:
            data = self._search_subjects_from(host, keyword)
            if data is not None:
                return data
        for host in _fallback_mirror_hosts(self._get, self._search_nodes):
            data = self._search_subjects_from(host, keyword)
            if data is not None:
                return data
        return []

    def _search_subjects_from(self, host: str, keyword: str) -> list[object] | None:
        try:
            response = self._post(
                f"{host}/v0/search/subjects",
                json={"keyword": keyword, "filter": {"type": [2]}},
                headers=_HEADERS,
                params={"limit": 20, "offset": 0},
                timeout=5.0,
                follow_redirects=True,
            )
            if response.status_code >= 400:
                return None
            payload = response.json()
        except (httpx.HTTPError, TypeError, ValueError):
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            return data
        return None

    def _subject(self, subject_id: str) -> object:
        for host in self._ordered_nodes(self._subject_host):
            try:
                payload = self._get_json(f"{host}/v2/subjects/{subject_id}")
            except (httpx.HTTPError, TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("id"):
                self._subject_host = host
                return payload
        return {}

    def _get_json(self, url: str) -> object:
        response = self._get(
            url,
            headers=_HEADERS,
            timeout=3.0,
            follow_redirects=True,
        )
        if response.status_code >= 400:
            raise httpx.HTTPError(f"Animeko returned {response.status_code}")
        return response.json()

    def _ordered_nodes(self, preferred: str) -> tuple[str, ...]:
        if preferred not in self._nodes:
            return self._nodes
        return (preferred, *(node for node in self._nodes if node != preferred))

    def _episode_id(self, page_url: str) -> str:
        if not self.supports(page_url):
            raise DanmakuResolveError("Animeko弹幕地址无效")
        return urlparse(page_url).path.strip("/")

    def _record(self, row: object) -> DanmakuRecord | None:
        if not isinstance(row, dict):
            return None
        info = row.get("danmakuInfo")
        if not isinstance(info, dict):
            return None
        content = str(info.get("text") or "").strip()
        if not content:
            return None
        try:
            raw_time = float(str(info.get("playTime"))) / 1000.0
            color = int(str(info.get("color")))
        except (TypeError, ValueError):
            return None
        if not isfinite(raw_time):
            return None
        if color < 0 or color > 0xFFFFFF:
            color = 0xFFFFFF
        return DanmakuRecord(
            time_offset=max(0.0, raw_time),
            pos={"NORMAL": 1, "TOP": 5, "BOTTOM": 4}.get(
                str(info.get("location") or "").upper(),
                1,
            ),
            color=str(color),
            content=content,
        )
