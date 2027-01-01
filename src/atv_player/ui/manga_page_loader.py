"""漫画页图片加载:内存 LRU(解码后的 QImage)→ 磁盘缓存(原始字节)→ 网络。

解码放在后台线程(QImage 可以跨线程传递,QPixmap 不行),结果经 ``loaded`` 信号回主线程。
``token`` 由调用方的"加载世代"提供,切章/关窗后迟到的结果靠它丢弃。
"""

from __future__ import annotations

import heapq
import itertools
import logging
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from atv_player.network_proxy import ProxyDecider, build_httpx_kwargs_for_url
from atv_player.paths import app_cache_dir
from atv_player.ui.poster_loader import (
    POSTER_USER_AGENT,
    _decode_image_from_bytes,
    _effective_proxy_decider,
)

logger = logging.getLogger(__name__)

MANGA_PAGE_TIMEOUT_SECONDS = 20.0
MANGA_PAGE_CONCURRENCY = 4
# 解码后的页常驻内存上限;超出按最久未用淘汰。
MANGA_PAGE_MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
# 磁盘上的原始字节缓存上限,超出后按最久未访问删到一半。
MANGA_PAGE_DISK_LIMIT_BYTES = 512 * 1024 * 1024
MAX_LOOKAHEAD_PAGES = 12
_PREFETCH_BUDGET_BYTES = 96 * 1024 * 1024
_PRUNE_EVERY_WRITES = 40
_MAX_CACHEABLE_PAGE_BYTES = 64 * 1024 * 1024


def _prefetch_budget(memory_limit_bytes: int) -> int:
    # 给正在显示的页、回翻和渲染留出空间。部分平台不提供物理内存查询。
    budget = min(_PREFETCH_BUDGET_BYTES, memory_limit_bytes // 2)
    try:
        physical_bytes = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return budget
    return min(budget, physical_bytes // 32) if physical_bytes > 0 else budget


def manga_page_cache_dir() -> Path:
    cache_dir = app_cache_dir() / "manga"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def page_cache_key(image_url: str) -> str:
    if is_cache_reference(image_url):
        return image_url
    return "cache:" + sha256(str(image_url or "").strip().encode("utf-8")).hexdigest()


def is_cache_reference(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"cache:[0-9a-f]{64}", value) is not None


def manga_page_cache_path(image_url: str) -> Path:
    return manga_page_cache_dir() / (page_cache_key(image_url).removeprefix("cache:") + ".img")


def prune_manga_page_cache(
    limit_bytes: int = MANGA_PAGE_DISK_LIMIT_BYTES,
    *,
    cache_dir: Path | None = None,
) -> int:
    """磁盘页缓存超过上限时,按最久未访问优先删到上限的一半;返回释放的字节数。"""
    try:
        entries = [(path, path.stat()) for path in (cache_dir or manga_page_cache_dir()).iterdir() if path.is_file()]
    except OSError:
        return 0
    total = sum(stat.st_size for _, stat in entries)
    if total <= limit_bytes:
        return 0
    target = limit_bytes // 2
    freed = 0
    for path, stat in sorted(entries, key=lambda entry: entry[1].st_mtime):
        if total <= target:
            break
        try:
            path.unlink()
        except OSError:
            continue
        total -= stat.st_size
        freed += stat.st_size
    if freed:
        logger.info("Manga page cache pruned freed_bytes=%s", freed)
    return freed


def _summarize_url(image_url: str) -> str:
    parts = urlsplit(str(image_url or ""))
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else str(image_url or "")[:120]


def _request_headers(headers: dict[str, str] | None) -> dict[str, str]:
    merged = {"User-Agent": POSTER_USER_AGENT}
    for key, value in (headers or {}).items():
        text = str(value or "").strip()
        if text:
            merged[str(key)] = text
    return merged


_PageJob = tuple[int, str, dict[str, str]]  # token, 图片地址, 请求头


class _PageJobQueue:
    """图片任务队列:正在看的页(前台)排在预取前面;还没开始的预取可以整批作废。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._entries: list[tuple[int, int, _PageJob]] = []  # (优先级, 序号, 任务) 的最小堆
        self._sequence = itertools.count()
        self._closed = False

    def put(self, job: _PageJob, *, prefetch: bool = False) -> None:
        with self._condition:
            heapq.heappush(self._entries, (1 if prefetch else 0, next(self._sequence), job))
            self._condition.notify()

    def discard_prefetches(self) -> list[str]:
        """移除还没开始的预取任务,返回它们的图片地址;已经在执行的不受影响。"""
        with self._condition:
            dropped = [job[1] for priority, _sequence, job in self._entries if priority]
            if dropped:
                self._entries = [entry for entry in self._entries if not entry[0]]
                heapq.heapify(self._entries)
            return dropped

    def close(self) -> None:
        """清空队列并唤醒工作线程退出。"""
        with self._condition:
            self._closed = True
            self._entries.clear()
            self._condition.notify_all()

    def get(self) -> _PageJob | None:
        with self._condition:
            while not self._entries and not self._closed:
                self._condition.wait()
            return heapq.heappop(self._entries)[2] if self._entries else None


class MangaPageLoader(QObject):
    """不设 parent:工作线程持有自身引用,窗口销毁后在途结果发到的仍是一个活着的信号(接收方已断开)。"""

    loaded = Signal(int, str, object)  # token, url, QImage | None

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        get: Callable[..., httpx.Response] = httpx.get,
        proxy_decider: ProxyDecider | None = None,
        max_workers: int = MANGA_PAGE_CONCURRENCY,
        memory_limit_bytes: int = MANGA_PAGE_MEMORY_LIMIT_BYTES,
        disk_limit_bytes: int = MANGA_PAGE_DISK_LIMIT_BYTES,
        fixed_lookahead_count: int | None = None,
    ) -> None:
        super().__init__()
        self._cache_dir = cache_dir
        self._get = get
        self._proxy_decider = proxy_decider
        self._disk_limit_bytes = disk_limit_bytes
        self._max_workers = max(1, max_workers)
        self._jobs = _PageJobQueue()
        self._workers: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._memory: OrderedDict[str, QImage] = OrderedDict()
        self._memory_sizes: dict[str, int] = {}
        self._memory_bytes = 0
        self._memory_limit_bytes = memory_limit_bytes
        self._prefetch_budget = _prefetch_budget(memory_limit_bytes)
        # 用户在高级设置里固定了预取张数(关闭自适应):不再按网速/页大小收缩。
        self._fixed_lookahead_count = fixed_lookahead_count
        self._download_seconds: float | None = None
        self._page_bytes = 0
        # 排队中或在途的任务数,按图片地址计:同一页不重复下载。
        self._pending: dict[str, int] = {}
        self._writes_since_prune = 0
        self._closed = False

    def request(self, token: int, image_url: str, headers: dict[str, str] | None = None, *, prefetch: bool = False) -> None:
        """请求一页。``prefetch=True`` 的排在所有前台请求后面;同一页已有任务在排队或在途时忽略。"""
        if self._closed or not image_url:
            return
        with self._lock:
            if image_url in self._pending:
                return
            self._pending[image_url] = 1
        self._ensure_workers()
        self._jobs.put((token, image_url, dict(headers or {})), prefetch=prefetch)

    @property
    def lookahead_count(self) -> int:
        """按近期下载耗时和解码后的页大小估算预取量,至少备两页;固定张数模式原样返回。"""
        if self._fixed_lookahead_count is not None:
            return max(1, self._fixed_lookahead_count)
        with self._lock:
            seconds = self._download_seconds or 0
            page_bytes = self._page_bytes
        limit = MAX_LOOKAHEAD_PAGES
        if seconds >= 2:
            limit = 3
        elif seconds >= 1:
            limit = 6
        if page_bytes:
            limit = min(limit, self._prefetch_budget // page_bytes)
        return max(2, limit)

    def discard_prefetches(self) -> list[str]:
        """作废还没开始的预取(读者已经翻走,那些页不用再下);正在下载的照常完成。"""
        dropped = self._jobs.discard_prefetches()
        for image_url in dropped:
            self._release(image_url)
        return dropped

    def is_pending(self, image_url: str) -> bool:
        """这一页是否已排上队或正在下载/解码。"""
        with self._lock:
            return image_url in self._pending

    def shutdown(self) -> None:
        """丢弃排队中的任务并唤醒工作线程退出;守护线程,已在途的下载不阻塞应用退出。"""
        self._closed = True
        self._jobs.close()
        with self._lock:
            self._pending.clear()
            self._memory.clear()
            self._memory_sizes.clear()
            self._memory_bytes = 0

    def cached_image(self, image_url: str) -> QImage | None:
        key = page_cache_key(image_url)
        with self._lock:
            return self._memory.get(key)

    def has_cached_page(self, key: str) -> bool:
        try:
            return self.cached_image(key) is not None or self._cache_path(key).is_file()
        except OSError:
            return False

    def cached_bytes(self, image_url: str) -> bytes | None:
        """磁盘缓存里的原始字节(只读缓存,不走网络);没有就返回 None。"""
        return self._read_disk(image_url)

    def _release(self, image_url: str) -> None:
        with self._lock:
            if self._pending.get(image_url, 0) <= 1:
                self._pending.pop(image_url, None)
            else:
                self._pending[image_url] -= 1

    def _ensure_workers(self) -> None:
        # request 只在主线程调用,无需加锁。
        while len(self._workers) < self._max_workers:
            worker = threading.Thread(target=self._worker, name=f"manga-page-{len(self._workers)}", daemon=True)
            self._workers.append(worker)
            worker.start()

    def _worker(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            try:
                self._run(*job)
            finally:
                self._release(job[1])

    def _run(self, token: int, image_url: str, headers: dict[str, str]) -> None:
        image: QImage | None = None
        try:
            image = self.load(image_url, headers)
        except Exception:  # noqa: BLE001 - 单页失败不能拖垮加载线程
            logger.exception("Manga page load failed url=%s", _summarize_url(image_url))
        if self._closed:
            return
        self.loaded.emit(token, image_url, image)

    def load(self, image_url: str, headers: dict[str, str] | None = None) -> QImage | None:
        key = page_cache_key(image_url)
        cached = self._memory_get(key)
        if cached is not None:
            return cached
        data = self._read_disk(image_url)
        if is_cache_reference(image_url):
            # 只读本地缓存。缺页、坏图等真实章节带回新地址和请求头后再补。
            image = _decode_image_from_bytes(data) if data else None
            if image is not None:
                self._memory_put(key, image)
            return image
        cacheable = False
        if data is None:
            data = self._download(image_url, headers)
            cacheable = True
        image = _decode_image_from_bytes(data) if data is not None else None
        if image is None and data is not None and not cacheable:
            # 磁盘上的缓存坏了:删掉重下一次,免得这一页永远打不开。
            logger.warning("Manga page cache is corrupt, refetching url=%s", _summarize_url(image_url))
            self._delete_disk(image_url)
            data = self._download(image_url, headers)
            cacheable = True
            image = _decode_image_from_bytes(data) if data is not None else None
        if image is None:
            if data is not None:
                # 解不开的图不落盘,否则坏文件会被一直命中。
                logger.warning("Manga page decode failed url=%s bytes=%s", _summarize_url(image_url), len(data))
            return None
        if cacheable:
            self._write_disk(image_url, data)
        self._memory_put(key, image)
        return image

    def _download(self, image_url: str, headers: dict[str, str] | None) -> bytes | None:
        started = monotonic()
        try:
            response = self._get(
                image_url,
                headers=_request_headers(headers),
                timeout=MANGA_PAGE_TIMEOUT_SECONDS,
                follow_redirects=True,
                **build_httpx_kwargs_for_url(_effective_proxy_decider(self._proxy_decider), image_url),
            )
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - httpx 的异常体系随版本变化,统一按失败处理
            logger.warning("Manga page download failed url=%s error=%s", _summarize_url(image_url), exc)
            return None
        finally:
            # 只统计实际网络请求,内存或磁盘命中不会冲淡慢网样本。
            elapsed = monotonic() - started
            with self._lock:
                if self._download_seconds is None:
                    self._download_seconds = elapsed
                else:
                    self._download_seconds = (3 * self._download_seconds + elapsed) / 4
        return response.content

    def _memory_get(self, key: str) -> QImage | None:
        with self._lock:
            image = self._memory.get(key)
            if image is not None:
                self._memory.move_to_end(key)
            return image

    def _memory_put(self, key: str, image: QImage) -> None:
        size = max(1, image.sizeInBytes())
        with self._lock:
            # 大图立即收紧预取范围,随后按较小的页逐渐恢复。
            self._page_bytes = max(size, (3 * self._page_bytes + size) // 4)
            if size > self._memory_limit_bytes:
                # 单页就超限的超长条漫不常驻,下次从磁盘缓存重新解码。
                return
            previous = self._memory_sizes.pop(key, None)
            if previous is not None:
                self._memory_bytes -= previous
                del self._memory[key]
            self._memory[key] = image
            self._memory_sizes[key] = size
            self._memory_bytes += size
            while self._memory_bytes > self._memory_limit_bytes:
                evicted_key, _ = self._memory.popitem(last=False)
                self._memory_bytes -= self._memory_sizes.pop(evicted_key)

    def _cache_path(self, image_url: str) -> Path:
        if self._cache_dir is not None:
            return self._cache_dir / (page_cache_key(image_url).removeprefix("cache:") + ".img")
        return manga_page_cache_path(image_url)

    def _read_disk(self, image_url: str) -> bytes | None:
        cache_path = self._cache_path(image_url)
        if cache_path is None:
            return None
        try:
            data = cache_path.read_bytes()
        except OSError:
            return None
        try:
            # 刷新访问时间:清理时最久未读的页先走。
            os.utime(cache_path, None)
        except OSError:
            pass
        return data

    def _delete_disk(self, image_url: str) -> None:
        cache_path = self._cache_path(image_url)
        if cache_path is None:
            return
        try:
            cache_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_disk(self, image_url: str, data: bytes) -> None:
        if len(data) > _MAX_CACHEABLE_PAGE_BYTES:
            return
        cache_path = self._cache_path(image_url)
        if cache_path is None:
            return
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            # 先写临时文件再替换,避免读到写了一半的图片。
            temp_path = cache_path.with_name(f"{cache_path.name}.{threading.get_ident()}.tmp")
            temp_path.write_bytes(data)
            os.replace(temp_path, cache_path)
        except OSError as exc:
            logger.debug("Manga page cache write skipped url=%s error=%s", _summarize_url(image_url), exc)
            return
        with self._lock:
            self._writes_since_prune += 1
            due = self._writes_since_prune >= _PRUNE_EVERY_WRITES
            if due:
                self._writes_since_prune = 0
        if due:
            try:
                prune_manga_page_cache(self._disk_limit_bytes, cache_dir=self._cache_dir)
            except OSError:
                pass
