"""本地媒体控制器:「本地媒体」库页面的目录浏览/搜索 + 播放请求构建。

请求构建被三类入口共用——打开文件/拖放(``build_request_from_paths``)、库页面
点卡片、播放记录与收藏回开(``build_request``,vod_id 既可能是文件也可能是被
收藏的目录)。会话与网盘文件夹播放同构:``source_kind="local"``、播放记录按
文件绝对路径存且 ``noSync``(本地路径只在当前机器有意义,不进多端同步)。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from atv_player import local_media
from atv_player import local_nfo
from atv_player.local_media import (
    LOCAL_LIBRARY_VIEW_BROWSE,
    LOCAL_LIBRARY_VIEW_POSTER,
    collect_media_files,
    count_media_files,
    expand_dropped_paths,
    find_sidecar_subtitles,
    folder_poster_path,
    format_mtime,
    format_size,
    is_media_file,
    list_directory_entries,
    natural_key,
    sort_paths_naturally,
)
from atv_player.models import (
    DoubanCategory,
    ExternalSubtitleOption,
    HistoryRecord,
    OpenPlayerRequest,
    PlayItem,
    VodItem,
)
from atv_player.subtitles.release_parser import parse_release_name

_SUBTITLE_FORMAT_HINTS = {".ass": "ass", ".ssa": "ssa", ".srt": "srt", ".vtt": "srt", ".sbv": "srt"}
#: 库内搜索的有界上限:最多访问的目录条目数 / 最多收集的命中数。
_SEARCH_MAX_ENTRIES = 20000
_SEARCH_MAX_MATCHES = 600
logger = logging.getLogger(__name__)


def _subtitle_format_hint(path: Path) -> str:
    return _SUBTITLE_FORMAT_HINTS.get(path.suffix.lower(), "")


#: 海报墙里"一部作品"条目的标记:目录作品点击下钻看文件,文件作品直接播。
WORK_VOD_TAG = "work"


class LocalMediaController:
    _PAGE_SIZE = 30
    # load_items/load_folder_items/search_items 的第二个返回值是页数(Emby 同款口径)。
    uses_page_count_for_pagination = True

    def __init__(
        self,
        config_loader: Callable[[], object] | None = None,
        playback_history_loader: Callable[[str], HistoryRecord | None] | None = None,
        playback_history_saver: Callable[[str, dict[str, object]], None] | None = None,
        work_metadata: object | None = None,
        poster_loader: Callable[[str], bytes | None] | None = None,
        write_back_enabled_loader: Callable[[], bool] | None = None,
    ) -> None:
        self._config_loader = config_loader
        self._playback_history_loader = playback_history_loader
        self._playback_history_saver = playback_history_saver
        # 海报墙的元数据入口(缓存优先填充 + 后台刮削);None=海报墙只出目录级兜底。
        self._work_metadata = work_metadata
        # 刮削结果落盘(nfo + poster)用的海报下载器与开关;没有下载器就只写 nfo。
        self._poster_loader = poster_loader
        self._write_back_enabled_loader = write_back_enabled_loader
        # 本会话里后台刮削已试过的作品(成功或失败都算),防止看一页刮一页死循环。
        self._scrape_attempted: set[str] = set()
        # 目录里已有 nfo 的作品:本地已整理,不再刮削、也不拿缓存覆盖 nfo 的内容。
        self._locally_indexed: set[str] = set()

    def write_back_enabled(self) -> bool:
        if self._write_back_enabled_loader is None:
            return False
        try:
            return bool(self._write_back_enabled_loader())
        except Exception:
            return False

    # ── 媒体库配置 ────────────────────────────────────────────────────────

    def library_roots(self) -> list[Path]:
        """配置里仍存在且可读的媒体目录,去重后保持配置顺序。"""
        if self._config_loader is None:
            return []
        config = self._config_loader()
        roots: list[Path] = []
        seen: set[str] = set()
        for raw in getattr(config, "local_library_roots", None) or []:
            text = str(raw or "").strip()
            if not text:
                continue
            path = Path(text).expanduser()
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            if path.is_dir():
                roots.append(path)
        return roots

    def library_view(self) -> str:
        """海报墙 / 目录浏览的当前偏好;没有配置读取器时按海报墙。"""
        if self._config_loader is None:
            return LOCAL_LIBRARY_VIEW_POSTER
        view = str(getattr(self._config_loader(), "local_library_view", "") or "")
        return view if view in {LOCAL_LIBRARY_VIEW_POSTER, LOCAL_LIBRARY_VIEW_BROWSE} else LOCAL_LIBRARY_VIEW_POSTER

    # ── 库页面控制器协议(load_categories/load_items/search_items/load_folder_items) ──

    def load_categories(self) -> list[DoubanCategory]:
        return [
            DoubanCategory(type_id=str(root), type_name=root.name or str(root))
            for root in self.library_roots()
        ]

    def load_items(
        self, category_id: str, page: int, filters: dict[str, str] | None = None
    ) -> tuple[list[VodItem], int]:
        del filters
        directory = Path(str(category_id or "").strip())
        if self.library_view() == LOCAL_LIBRARY_VIEW_POSTER:
            return self._list_works_page(directory, page)
        return self._list_directory_page(directory, page)

    def load_folder_items(self, folder_id: str, page: int = 1) -> tuple[list[VodItem], int]:
        # 下钻后一律目录浏览:作品内部的子目录/文件原样列出,嵌套目录不再当作品。
        return self._list_directory_page(Path(str(folder_id or "").strip()), page)

    def search_items(self, keyword: str, page: int, category_id: str = "") -> tuple[list[VodItem], int]:
        keyword = str(keyword or "").strip().casefold()
        if not keyword:
            return [], 0
        scope = Path(str(category_id or "").strip()) if str(category_id or "").strip() else None
        roots = [scope] if scope is not None and scope.is_dir() else self.library_roots()
        if not roots:
            return [], 0
        if self.library_view() == LOCAL_LIBRARY_VIEW_POSTER:
            matches = self._search_works(roots, keyword)
        else:
            matches = self._search_roots(roots, keyword)
        return self._page_slice(matches, page)

    # ── 海报墙:作品识别 ──────────────────────────────────────────────────

    def _list_works_page(self, directory: Path, page: int) -> tuple[list[VodItem], int]:
        """媒体目录的一层条目=作品:有直属媒体文件的目录是剧集,单个媒体文件是电影。
        既没媒体也没子目录的空目录不进海报墙;只有子目录的"分类目录"也不进
        (它们只是组织用的壳,交给目录浏览视图去看)。"""
        try:
            folders, files = list_directory_entries(directory)
        except OSError as exc:
            raise ValueError(f"目录不可读: {directory}") from exc
        works: list[VodItem] = []
        for folder in folders:
            episode_count = count_media_files(folder)
            if episode_count == 0:
                continue
            works.append(self._directory_work_item(folder, episode_count))
        for file in files:
            works.append(self._file_work_item(file))
        return self._page_slice(works, page)

    def _directory_work_item(self, directory: Path, episode_count: int) -> VodItem:
        release = parse_release_name(directory.name or "")
        title = release.title or directory.name or str(directory)
        year = str(release.year) if release.year else ""
        item = VodItem(
            vod_id=str(directory),
            vod_name=title,
            vod_year=year,
            vod_tag=WORK_VOD_TAG,
            # 集数标注只在多集时给:单文件目录就是一部电影,"1 集"是噪音。
            vod_remarks=f"{episode_count} 集" if episode_count > 1 else "",
            vod_pic=folder_poster_path(directory),
            path=str(directory),
            # 查询锚钉在原始目录名上:刮削会改写 vod_name/vod_year,而缓存按原始名存。
            local_query_title=title,
            local_query_year=year,
        )
        if episode_count > 1:
            item.type_name = "电视剧"
        if not self._apply_existing_nfo(item):
            self._enrich_work_cached(item)
        return item

    def _file_work_item(self, path: Path) -> VodItem:
        release = parse_release_name(path.name)
        title = release.title or path.stem or path.name
        year = str(release.year) if release.year else ""
        item = VodItem(
            vod_id=str(path),
            vod_name=title,
            vod_year=year,
            vod_tag="file",
            path=str(path),
            local_query_title=title,
            local_query_year=year,
        )
        item.type_name = "电影"
        if not self._apply_existing_nfo(item):
            self._enrich_work_cached(item)
        return item

    def _apply_existing_nfo(self, item: VodItem) -> bool:
        """目录里已有 nfo 就直接用,不依赖刮削缓存;返回是否命中。

        命中 = 本地已整理:之后不再排进刮削队列,缓存 enrich 也跳过——nfo 是用户或
        别的媒体服务器整理过的,比缓存可信,不能被缓存里的标题盖掉。
        """
        try:
            nfo_path = local_nfo.existing_nfo_path(item)
            if nfo_path is None:
                return False
            local_nfo.apply_nfo(item, local_nfo.read_nfo(nfo_path))
        except Exception:
            # 坏 nfo 不能挡住列表,回退到缓存/刮削。
            return False
        self._locally_indexed.add(str(item.vod_id))
        return True

    def _enrich_work_cached(self, item: VodItem) -> None:
        if self._work_metadata is None:
            return
        try:
            self._work_metadata.enrich_cached(item)
        except Exception:
            # 元数据是锦上添花:缓存读坏了也不能让目录列表失败。
            return

    def _search_works(self, roots: list[Path], keyword: str) -> list[VodItem]:
        """海报墙内按作品名过滤:匹配原始目录/文件名,也匹配刮削后的标题。"""
        matched: list[VodItem] = []
        visited = 0
        stack: list[Path] = list(roots)
        while stack and visited < _SEARCH_MAX_ENTRIES and len(matched) < _SEARCH_MAX_MATCHES:
            directory = stack.pop()
            try:
                works, _page_count = self._list_works_page(directory, 1)
                folders, _files = list_directory_entries(directory)
            except (OSError, ValueError):
                continue
            visited += len(works) + len(folders)
            for work in works:
                raw_name = Path(work.path).name
                if keyword in raw_name.casefold() or keyword in str(work.vod_name or "").casefold():
                    if len(matched) < _SEARCH_MAX_MATCHES:
                        matched.append(work)
            stack.extend(reversed(folders))
        matched.sort(key=lambda item: natural_key(Path(item.path).name))
        return matched

    # ── 海报墙:后台刮削与详情 ───────────────────────────────────────────

    def work_needs_scrape(self, item: VodItem) -> bool:
        """卡片要不要排进后台刮削队列:看"本地整理好没有",不是看卡片有没有图。

        整理好 = 目录里有 nfo。只要没 nfo 就该走一遍刮削——哪怕卡片已经从缓存拿到了
        海报 URL,这一遍的目的正是把 nfo 和 poster 落盘(命中缓存时不起网,很便宜)。
        曾按"有海报+有详情身份就不刮"判定,结果缓存命中的作品永远不落盘。
        """
        if self._work_metadata is None:
            return False
        vod_id = str(item.vod_id)
        # 本地已有 nfo = 已整理过,永远不刮(否则每次进海报墙都重刮一遍)。
        # 以磁盘为准而不是只看集合:用户手动删掉 nfo 就该重新排队。
        if local_nfo.existing_nfo_path(item) is not None:
            self._locally_indexed.add(vod_id)
            return False
        # 本轮已试过(成功失败都算):失败的作品磁盘状态不变,不拦住就会反复排队。
        return vod_id not in self._scrape_attempted

    def scrape_work(self, item: VodItem) -> VodItem | None:
        """后台线程:刮削一个作品并落盘(nfo + poster),返回刮削后的作品。

        调用方随后应当用缓存重新 enrich 列表上的那条,而不是直接用返回值替换
        ——保证海报墙与播放会话读同一份缓存。
        """
        if self._work_metadata is None:
            return None
        vod_id = str(item.vod_id)
        if vod_id in self._scrape_attempted:
            return None
        # 本地已有 nfo 就不刮:这道门不能只靠 work_needs_scrape,调用方可能直接调这里。
        if local_nfo.existing_nfo_path(item) is not None:
            self._locally_indexed.add(vod_id)
            return None
        self._scrape_attempted.add(vod_id)
        try:
            hydrated = self._work_metadata.hydrate(item)
        except Exception:
            return None
        if hydrated is None or str(hydrated.vod_id) != vod_id:
            return None
        nfo, poster = self.write_back_work(hydrated)
        if poster is not None:
            # 海报已落盘:卡片直接指向本地文件,刷新时不用再下载、也不依赖缓存。
            hydrated.vod_pic = str(poster)
        # 只有 nfo 真的落了盘才算"本地已整理";落盘关着/写失败时磁盘没变,
        # 下次进来照常按 nfo 判断(会再排一次队,由 _scrape_attempted 挡住重复)。
        if nfo is not None:
            self._locally_indexed.add(vod_id)
        return hydrated

    def _write_back_for_session(
        self, work: VodItem, *, overwrite_poster: bool = False
    ) -> None:
        """给播放窗口用的写回回调:失败只记日志,不能打断刮削应用。"""
        if not overwrite_poster and local_nfo.load_metadata_from_nfo(work) is not None:
            return
        self.write_back_work(work, overwrite_poster=overwrite_poster)

    def write_back_work(
        self, work: VodItem, *, overwrite_poster: bool = False
    ) -> tuple[Path | None, Path | None]:
        """把刮削结果写回媒体目录(nfo 一定写,海报按需下载后写)。

        开关关着或作品不在本地(没有路径)时什么都不写。播放窗口"应用刮削结果"
        时也调这里,两条路落盘格式一致。
        """
        if not self.write_back_enabled():
            return (None, None)
        # 什么都没刮出来就别写一个只有目录名的空 nfo——那会让作品从此被当成"已整理"。
        if not local_nfo.work_has_metadata(work):
            return (None, None)
        try:
            return local_nfo.write_back(
                work,
                poster_loader=self._poster_loader,
                overwrite_poster=overwrite_poster,
            )
        except Exception:
            logger.warning("本地作品刮削结果落盘失败 vod_id=%s", getattr(work, "vod_id", ""), exc_info=True)
            return (None, None)

    def work_detail_identity(self, item: VodItem) -> tuple[str, str] | None:
        """已刮削出 TMDB 身份的作品给 (media_type, tmdb_id),供「查看详情」。

        先看 nfo 里的 TMDB uniqueid(本地已整理的作品不用再翻缓存),没有再查缓存。
        """
        try:
            nfo_path = local_nfo.existing_nfo_path(item)
            if nfo_path is not None:
                data = local_nfo.read_nfo(nfo_path)
                tmdb_id = str(data.get("id_tmdb", "") or "").strip()
                if tmdb_id:
                    media_type = "tv" if nfo_path.name == "tvshow.nfo" else "movie"
                    return media_type, tmdb_id
        except Exception:
            pass
        if self._work_metadata is None:
            return None
        try:
            return self._work_metadata.detail_identity(item)
        except Exception:
            return None

    def enrich_work_cached(self, item: VodItem) -> None:
        """只读缓存就地刷新一张作品卡(后台刮削完成后页面调用)。"""
        self._enrich_work_cached(item)

    def reset_scrape_memory(self) -> None:
        """手动刷新后清掉"已试过"记忆,让失败的能再试一次。"""
        self._scrape_attempted.clear()

    # ── 目录列表映射 ──────────────────────────────────────────────────────

    def _search_roots(self, roots: list[Path], keyword: str) -> list[VodItem]:
        matched: list[VodItem] = []
        visited = 0
        stack: list[Path] = list(roots)
        while stack and visited < _SEARCH_MAX_ENTRIES and len(matched) < _SEARCH_MAX_MATCHES:
            directory = stack.pop()
            try:
                folders, files = list_directory_entries(directory)
            except OSError:
                continue
            visited += len(folders) + len(files)
            for folder in folders:
                if keyword in folder.name.casefold() and len(matched) < _SEARCH_MAX_MATCHES:
                    matched.append(self._folder_item(folder))
            for file in files:
                if keyword in file.name.casefold() and len(matched) < _SEARCH_MAX_MATCHES:
                    matched.append(self._file_item(file))
            stack.extend(reversed(folders))
        matched.sort(key=lambda item: natural_key(str(Path(item.path).name)))
        return matched

    # ── 目录列表映射 ──────────────────────────────────────────────────────

    def _list_directory_page(self, directory: Path, page: int) -> tuple[list[VodItem], int]:
        try:
            folders, files = list_directory_entries(directory)
        except OSError as exc:
            raise ValueError(f"目录不可读: {directory}") from exc
        entries = [self._folder_item(folder) for folder in folders]
        entries.extend(self._file_item(file) for file in files)
        return self._page_slice(entries, page)

    def _page_slice(self, entries: list, page: int) -> tuple[list, int]:
        page = max(1, int(page or 1))
        if not entries:
            return [], 0
        page_count = max(1, (len(entries) + self._PAGE_SIZE - 1) // self._PAGE_SIZE)
        start = (page - 1) * self._PAGE_SIZE
        return entries[start : start + self._PAGE_SIZE], page_count

    def _folder_item(self, directory: Path) -> VodItem:
        return VodItem(
            vod_id=str(directory),
            vod_name=directory.name or str(directory),
            vod_tag="folder",
            vod_pic=folder_poster_path(directory),
            path=str(directory),
        )

    def _file_item(self, path: Path) -> VodItem:
        try:
            size_text = format_size(path.stat().st_size)
        except OSError:
            size_text = ""
        modified_text = format_mtime(path)
        return VodItem(
            vod_id=str(path),
            vod_name=path.name,
            vod_tag="file",
            vod_remarks=" · ".join(part for part in (size_text, modified_text) if part),
            vod_time=modified_text,
            path=str(path),
        )

    # ── 播放请求构建 ──────────────────────────────────────────────────────

    def build_request(self, vod_id: str) -> OpenPlayerRequest:
        """播放记录/收藏/启动恢复的统一回开入口:vod_id 是文件或被收藏的目录。"""
        return self.build_request_from_path(vod_id)

    def build_request_from_paths(self, paths: list) -> OpenPlayerRequest:
        """打开文件与拖放入口。单一路径退化为文件所在目录的连播;多路径按给定
        顺序展开(目录先直属层、没有再递归兜底),互不掺入兄弟文件。"""
        candidates = [Path(str(path).strip()) for path in paths if str(path or "").strip()]
        if not candidates:
            raise ValueError("没有选择任何文件")
        if len(candidates) == 1:
            return self.build_request_from_path(candidates[0])
        files, rejected = expand_dropped_paths(candidates)
        if not files:
            hint = f": {rejected[0].name}" if rejected else ""
            raise ValueError(f"没有可播放的媒体文件{hint}")
        first = files[0]
        return self._build_session_request(
            playlist=[self._play_item(file, index) for index, file in enumerate(files)],
            clicked_index=0,
            vod=self._file_session_vod(first),
            source_path=str(first.parent),
            source_vod_id=str(first),
        )

    def build_request_from_path(self, path) -> OpenPlayerRequest:
        path = Path(str(path or "").strip()).expanduser()
        if not path.exists():
            raise ValueError(f"文件不存在或已移动: {path}")
        if path.is_dir():
            return self._build_directory_request(path)
        if not is_media_file(path):
            raise ValueError(f"不支持的文件类型: {path.name}")
        return self._build_file_request(path)

    def _build_directory_request(self, directory: Path) -> OpenPlayerRequest:
        files = collect_media_files(directory)
        if not files:
            raise ValueError(f"文件夹里没有可播放的媒体文件: {directory.name or directory}")
        release = parse_release_name(directory.name or "")
        vod = VodItem(
            vod_id=str(directory),
            vod_name=release.title or directory.name or str(directory),
            vod_year=str(release.year) if release.year else "",
            vod_pic=folder_poster_path(directory),
            path=str(directory),
            vod_tag=WORK_VOD_TAG,
            category_name="剧集" if len(files) > 1 else "电影",
        )
        return self._build_session_request(
            playlist=[self._play_item(file, index) for index, file in enumerate(files)],
            clicked_index=0,
            vod=vod,
            source_path=str(directory),
            source_vod_id=str(directory),
        )

    def _build_file_request(self, video_path: Path) -> OpenPlayerRequest:
        siblings = collect_media_files(video_path.parent)
        if video_path not in siblings:
            # 目录不可读或文件是拖进来的外乡文件:退化为只播这一个。
            siblings = sort_paths_naturally([*siblings, video_path])
        clicked_index = siblings.index(video_path)
        return self._build_session_request(
            playlist=[self._play_item(file, index) for index, file in enumerate(siblings)],
            clicked_index=clicked_index,
            vod=self._file_session_vod(video_path),
            source_path=str(video_path.parent),
            source_vod_id=str(video_path),
        )

    def _file_session_vod(self, video_path: Path) -> VodItem:
        release = parse_release_name(video_path.name)
        work_path = video_path
        directory = VodItem(
            vod_id=str(video_path.parent), vod_name=video_path.parent.name,
            path=str(video_path.parent),
        )
        file_work = VodItem(
            vod_id=str(video_path), vod_name=video_path.stem, path=str(video_path)
        )
        if local_nfo.existing_nfo_path(file_work) is None and (
            local_nfo.existing_nfo_path(directory) is not None
            or (
                release.episode is not None
                and count_media_files(video_path.parent) > 1
            )
        ):
            work_path = video_path.parent
        return VodItem(
            vod_id=str(video_path),
            vod_name=release.title or video_path.stem or video_path.name,
            vod_year=str(release.year) if release.year else "",
            path=str(work_path),
        )

    def _build_session_request(
        self,
        *,
        playlist: list[PlayItem],
        clicked_index: int,
        vod: VodItem,
        source_path: str,
        source_vod_id: str,
    ) -> OpenPlayerRequest:
        vod = local_nfo.load_metadata_from_nfo(vod) or vod
        work_path = Path(vod.path)
        for item in playlist:
            item_path = Path(item.path)
            if item_path == work_path or item_path.is_relative_to(work_path):
                item.media_title = vod.vod_name
        history_loader, history_saver = self._history_callbacks(source_vod_id)
        return OpenPlayerRequest(
            vod=vod,
            playlist=playlist,
            clicked_index=clicked_index,
            source_kind="local",
            source_mode="folder",
            source_path=source_path,
            source_vod_id=source_vod_id,
            source_clicked_vod_id=source_vod_id,
            # 没有自己的 loader 时绝不能让控制器去问后端(vod_id 是本地路径)。
            use_local_history=False,
            playback_history_loader=history_loader,
            playback_history_saver=history_saver,
            # 播放窗口"应用刮削结果"时把结果写回媒体目录(开关关着时写回器自己什么都不做)。
            local_metadata_writer=self._write_back_for_session,
        )

    def _history_callbacks(self, vod_id: str) -> tuple:
        loader = None
        if self._playback_history_loader is not None:
            def history_loader(source_vod_id=vod_id):
                return self._playback_history_loader(source_vod_id)

            loader = history_loader
        saver = None
        if self._playback_history_saver is not None:
            def history_saver(payload, source_vod_id=vod_id):
                # 本地路径只在当前机器有意义:强制 noSync,不进多端播放进度同步。
                if isinstance(payload, dict):
                    payload = dict(payload)
                    payload["noSync"] = True
                return self._playback_history_saver(source_vod_id, payload)

            saver = history_saver
        return loader, saver

    def _play_item(self, path: Path, index: int) -> PlayItem:
        release = parse_release_name(path.name)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        external_subtitles = [
            ExternalSubtitleOption(
                name=f"{label} [本地]",
                lang="",
                url=str(subtitle_path),
                format=_subtitle_format_hint(subtitle_path),
                # 复用 spider 语义:同目录自带外挂字幕,播放时自动挂载(可在字幕菜单关闭)。
                source="spider",
            )
            for label, subtitle_path in find_sidecar_subtitles(path)
        ]
        return PlayItem(
            # 条目标题用去扩展名的文件名: 播放列表与弹幕搜索都用它, "第01集.mkv" 带着
            # 扩展名只会污染查询词;url/path 才是需要完整文件名的地方。
            title=release.title or path.stem or path.name,
            url=str(path),
            original_title=path.stem or path.name,
            path=str(path),
            index=index,
            size=size,
            vod_id=str(path),
            external_subtitles=external_subtitles,
            season_number=release.season or 0,
        )


def looks_like_rejected_playlist_hint(paths: list) -> str | None:
    """拖入被拒收的路径里有没有播放列表文件,有就给"暂不支持"的提示词。"""
    for path in paths:
        if local_media.is_playlist_file(Path(path)):
            return str(path)
    return None
