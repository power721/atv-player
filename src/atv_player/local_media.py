"""本地媒体文件支持:扩展名识别、目录收集与文件名解析的工具函数。

本地播放会话与网盘文件夹播放同构——被点的文件作 vod、同目录媒体文件按自然
顺序排成播放列表,所以这里的输出只围绕"某个目录里有哪些可播文件"与"从文件名
能解析出什么"两件事;VodItem/PlayItem 的映射留在控制器层(models 属于应用
层,纯工具不反向依赖它)。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

#: 本地视频扩展名。远程蓝光 ISO 的播放依赖后端代理+pycdlib 的 HTTP Range 魔法,
#: 本地 ISO 直接交给 mpv 不可靠,刻意不收进来。
VIDEO_EXTENSIONS: tuple[str, ...] = (
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".flv", ".webm",
    ".ts", ".m2ts", ".mts", ".tp", ".mpg", ".mpeg", ".vob", ".rmvb", ".rm",
    ".3gp", ".ogv", ".asf", ".divx", ".f4v", ".mxf",
)
AUDIO_EXTENSIONS: tuple[str, ...] = (
    ".mp3", ".flac", ".ape", ".wav", ".wma", ".aac", ".m4a", ".ogg", ".opus",
    ".aiff", ".alac", ".dsf", ".wv", ".tak", ".caf",
)
MEDIA_EXTENSIONS: tuple[str, ...] = (*VIDEO_EXTENSIONS, *AUDIO_EXTENSIONS)
#: 播放列表文件不做展开,交给播放窗口时会当成单文件解析失败,调用方应提示。
PLAYLIST_EXTENSIONS: tuple[str, ...] = (".m3u", ".m3u8", ".pls")
#: 同名外挂字幕的扩展名(sidecar)。
SUBTITLE_EXTENSIONS: tuple[str, ...] = (
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".sbv", ".smi", ".lrc",
)
#: 目录级封面文件名:文件夹卡片和会话封面优先用它。
FOLDER_POSTER_NAMES: tuple[str, ...] = (
    "poster.jpg", "poster.png", "folder.jpg", "folder.png", "cover.jpg", "cover.png",
)

#: 本地媒体页视图: poster=海报墙(一层目录/文件识别为作品,刮削元数据), browse=目录浏览。
LOCAL_LIBRARY_VIEW_POSTER = "poster"
LOCAL_LIBRARY_VIEW_BROWSE = "browse"

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_SIZE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def _lower_suffix(path: Path) -> str:
    return path.suffix.lower()


def is_video_file(path: Path | str) -> bool:
    return _lower_suffix(Path(path)) in VIDEO_EXTENSIONS


def is_audio_file(path: Path | str) -> bool:
    return _lower_suffix(Path(path)) in AUDIO_EXTENSIONS


def is_media_file(path: Path | str) -> bool:
    """按扩展名判断是否本地可播放媒体文件(视频或音频)。"""
    return _lower_suffix(Path(path)) in MEDIA_EXTENSIONS


def is_playlist_file(path: Path | str) -> bool:
    return _lower_suffix(Path(path)) in PLAYLIST_EXTENSIONS


def natural_key(text: str) -> tuple[object, ...]:
    """自然排序键:"第2集"排在"第10集"前面。数字段按数值比较,其余段原样。"""
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in _NATURAL_SPLIT_RE.split(str(text or ""))
    )


def sort_paths_naturally(paths: list[Path]) -> list[Path]:
    return sorted(paths, key=lambda path: (natural_key(path.name), path.name.casefold()))


def list_directory_entries(directory: Path) -> tuple[list[Path], list[Path]]:
    """列目录(不递归),返回(子目录, 媒体文件),都按自然顺序。

    无权限或不存在时抛 OSError,由调用方转成用户可见的报错。
    """
    folders: list[Path] = []
    files: list[Path] = []
    with os.scandir(directory) as iterator:
        for entry in iterator:
            try:
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
                elif is_media_file(Path(entry.name)) and not entry.is_symlink() and entry.is_file():
                    files.append(Path(entry.path))
            except OSError:
                # 单个条目损坏(如悬空的符号链接)不该拖垮整个目录列表。
                continue
    return sort_paths_naturally(folders), sort_paths_naturally(files)


def collect_media_files(directory: Path) -> list[Path]:
    """目录直属层的媒体文件,自然顺序;空目录/不可读返回空列表。"""
    try:
        return list_directory_entries(directory)[1]
    except OSError:
        return []


def count_media_files(directory: Path) -> int:
    """目录直属层的媒体文件数(海报墙的「N 集」标注与电影/剧集判定用)。"""
    return len(collect_media_files(directory))


def expand_dropped_paths(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """把拖入/选中的路径展开成待播列表与被拒收的路径。

    文件保持给定顺序;目录先收直属层,直属层没有媒体再向下递归兜底(上限
    ``_EXPAND_MAX_ENTRIES`` 个条目)。播放列表文件(.m3u 等)不展开,进拒收
    列表由调用方提示"暂不支持"。
    """
    expanded: list[Path] = []
    rejected: list[Path] = []
    for path in paths:
        if path.is_dir():
            collected = collect_media_files(path)
            if not collected:
                collected = _collect_media_files_recursive(path)
            if collected:
                expanded.extend(collected)
            else:
                rejected.append(path)
        elif is_playlist_file(path):
            rejected.append(path)
        elif is_media_file(path):
            expanded.append(path)
        else:
            rejected.append(path)
    return expanded, rejected


_EXPAND_MAX_ENTRIES = 5000


def _collect_media_files_recursive(root: Path) -> list[Path]:
    """有界递归收集(目录直属层为空时的兜底),按路径自然顺序。"""
    collected: list[Path] = []
    visited = 0
    stack = [root]
    while stack and visited < _EXPAND_MAX_ENTRIES:
        directory = stack.pop()
        try:
            folders, files = list_directory_entries(directory)
        except OSError:
            continue
        visited += len(folders) + len(files)
        collected.extend(files)
        stack.extend(reversed(folders))
    return sort_paths_naturally(collected)


def find_sidecar_subtitles(video_path: Path) -> list[tuple[str, Path]]:
    """找视频同目录里的同名外挂字幕。

    匹配 "视频名.扩展名" 与 "视频名.任意语言标签.扩展名"(如 ``电影.zh.srt``、
    ``Movie.chs&eng.ass``)。返回 (展示名, 字幕路径),按展示名排序。
    """
    directory = video_path.parent
    stem = video_path.stem
    if not stem:
        return []
    results: list[tuple[str, Path]] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    for candidate in entries:
        if not candidate.is_file() or _lower_suffix(candidate) not in SUBTITLE_EXTENSIONS:
            continue
        candidate_stem = candidate.stem
        if candidate_stem == stem or candidate_stem.startswith(f"{stem}."):
            results.append((candidate.name, candidate))
    results.sort(key=lambda pair: natural_key(pair[0]))
    return results


def folder_poster_path(directory: Path) -> str:
    """目录级封面文件(poster/folder/cover 图)的绝对路径,没有返回空串。"""
    try:
        names = {entry.name.lower(): entry for entry in directory.iterdir() if entry.is_file()}
    except OSError:
        return ""
    for poster_name in FOLDER_POSTER_NAMES:
        candidate = names.get(poster_name)
        if candidate is not None:
            return str(candidate)
    return ""


def format_size(size_bytes: int) -> str:
    """字节大小的人读格式(与网盘文件列表的展示口径一致,1024 进制)。"""
    value = float(size_bytes)
    for unit in _SIZE_UNITS:
        if value < 1024 or unit == _SIZE_UNITS[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


def format_mtime(path: Path) -> str:
    """文件修改时间的展示格式,取不到返回空串。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
    except OSError:
        return ""
