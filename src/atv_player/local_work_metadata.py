"""本地作品(海报墙)的元数据:缓存优先的离线填充与后台刮削。

海报墙在列表线程里只读缓存(绝不起网——否则一页 30 个作品能把加载卡成半分钟),
后台刮削走与播放会话同一套 ``MetadataHydrator``:同一套搜索/详情缓存、同一套
绑定键(标题+年份),所以播放窗口里手动刮削纠正过的绑定,海报墙下次刷新直接吃上。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from atv_player.metadata.bindings import is_query_redirect_binding
from atv_player.metadata.cache import MetadataCache
from atv_player.metadata.cache_key import provider_search_cache_key
from atv_player.metadata.hydrator import MetadataHydrator
from atv_player.metadata.matching import is_confident_match, score_match
from atv_player.metadata.merge import replace_metadata_record
from atv_player.metadata.models import MetadataContext, MetadataQuery, MetadataRecord
from atv_player.models import VodItem


class LocalWorkMetadata:
    """海报墙作品的元数据入口;三个能力互不重叠:

    - ``enrich_cached``: 只读缓存填充卡片(标题/海报/年份/评分),列表线程里同步调用;
    - ``detail_identity``: 取已刮削出的 TMDB 身份(有才给「查看详情」入口);
    - ``hydrate``: 后台线程调用,允许网络,成功后缓存自动落盘供下次离线读取。
    """

    def __init__(
        self,
        cache: MetadataCache,
        providers_factory: Callable[[], list],
        binding_repository=None,
        enabled_loader: Callable[[], bool] | None = None,
    ) -> None:
        self._cache = cache
        self._providers_factory = providers_factory
        self._binding_repository = binding_repository
        self._enabled_loader = enabled_loader or (lambda: True)

    def _enabled(self) -> bool:
        try:
            return bool(self._enabled_loader())
        except Exception:
            return False

    def enrich_cached(self, work: VodItem) -> None:
        """用缓存里的搜索/详情结果就地填充作品卡片。绝不发起网络请求。"""
        if not self._enabled():
            return
        record = self._cached_record_for(work)
        if record is None:
            return
        replace_metadata_record(work, record)

    def detail_identity(self, work: VodItem) -> tuple[str, str] | None:
        """已刮削作品的 TMDB 身份 ``(media_type, tmdb_id)``;没有返回 None。

        只有 TMDB 记录才给详情入口——媒体详情页(赛季/集数/相关推荐)按
        ``tmdb:{type}:{id}`` 取数,别家记录的 tmdb_id 拿不到正确的类型。
        """
        if not self._enabled():
            return None
        record = self._cached_record_for(work)
        return _tmdb_identity(record)

    def hydrate(self, work: VodItem) -> VodItem:
        """后台刮削一个作品(允许网络)。成功与否,搜索/详情缓存都会落盘。"""
        if not self._enabled():
            return work
        hydrator = MetadataHydrator(
            self._cache,
            list(self._providers_factory()),
            self._binding_repository,
        )
        return hydrator.hydrate(
            MetadataContext(vod=work, source_kind="local", source_key="local")
        )

    # ── 缓存读取 ─────────────────────────────────────────────────────────

    def _cached_record_for(self, work: VodItem) -> MetadataRecord | None:
        query = _work_query(work)
        providers = list(self._providers_factory())
        by_name = {provider.name: provider for provider in providers}
        query = self._apply_query_redirect(query)
        bound = self._bound_cached_record(query, by_name)
        if bound is not None:
            return bound
        return self._best_searched_record(query, providers)

    def _apply_query_redirect(self, query: MetadataQuery) -> MetadataQuery:
        # 播放窗口刮削对话框"自动刮削"存下的标题修正:跟水合器同一套语义。
        if self._binding_repository is None:
            return query
        load_redirect = getattr(self._binding_repository, "load_query_redirect", None)
        if not callable(load_redirect) or not str(query.title or "").strip():
            return query
        try:
            redirect = load_redirect(query.title, query.year)
        except Exception:
            return query
        if redirect is None:
            return query
        new_title, new_year = (str(redirect[0] or "").strip(), str(redirect[1] or "").strip())
        if not new_title or (new_title == query.title and new_year == str(query.year or "").strip()):
            return query
        return replace(query, title=new_title, year=new_year or query.year)

    def _bound_cached_record(self, query: MetadataQuery, providers_by_name: dict) -> MetadataRecord | None:
        # 手动刮削(播放窗口"应用结果")存下的绑定:直接按 provider_id 读详情缓存。
        if self._binding_repository is None:
            return None
        try:
            binding = self._binding_repository.load(query.title, query.year)
        except Exception:
            return None
        if binding is None or is_query_redirect_binding(binding):
            return None
        provider = providers_by_name.get(binding.provider)
        if provider is None:
            return None
        detail_cache_key = _detail_cache_key(provider, binding.provider_id)
        try:
            return self._cache.load_detail(binding.provider, detail_cache_key, ttl_seconds=0)
        except Exception:
            return None

    def _best_searched_record(self, query: MetadataQuery, providers: list) -> MetadataRecord | None:
        # 各家搜索缓存里挑置信度最高的一条,再读它的详情缓存;任一环没有就当未刮削。
        best: tuple[float, object, object] | None = None
        for provider in providers:
            cache_title, cache_year = provider_search_cache_key(provider, query)
            try:
                matches = self._cache.load_search(
                    provider.name, cache_title, cache_year, ttl_seconds=0
                )
            except Exception:
                continue
            for match in matches or []:
                try:
                    score = float(score_match(query, match))
                except Exception:
                    continue
                if not is_confident_match(score):
                    continue
                if best is None or score > best[0]:
                    best = (score, provider, match)
        if best is None:
            return None
        _score, provider, match = best
        try:
            return self._cache.load_detail(
                match.provider, _detail_cache_key(provider, match.provider_id), ttl_seconds=0
            )
        except Exception:
            return None


def _detail_cache_key(provider: object, provider_id: object) -> str:
    detail_cache_key = getattr(provider, "detail_cache_key", None)
    if callable(detail_cache_key):
        return str(detail_cache_key(str(provider_id or "")))
    return str(provider_id or "")


def _work_query(work: VodItem) -> MetadataQuery:
    """作品的查询锚:原始目录/文件名,而不是可能已被刮削改写的 vod_name。

    enrich 会把 vod_name 换成刮削后的标题;再拿新标题查缓存就查不到按原始名
    存的搜索结果,详情身份会随着一次卡片刷新丢掉。``local_query_title`` 由控制器
    从目录名解析出来并固定在条目上;没有时退回 vod_name。
    """
    title = str(getattr(work, "local_query_title", "") or "").strip() or str(work.vod_name or "").strip()
    year = str(getattr(work, "local_query_year", "") or "").strip() or str(work.vod_year or "").strip()
    return MetadataQuery(
        title=title,
        year=year,
        source_kind="local",
        type_name=str(work.type_name or "").strip(),
    )


def _tmdb_identity(record: MetadataRecord | None) -> tuple[str, str] | None:
    if record is None:
        return None
    tmdb_id = str(getattr(record, "tmdb_id", "") or "").strip()
    if not tmdb_id:
        return None
    if str(record.provider or "") != "tmdb":
        return None
    provider_id = str(record.provider_id or "")
    for kind in ("tv", "movie"):
        if provider_id.startswith(f"{kind}:"):
            return kind, tmdb_id
    return None
