"""本地作品的 NFO / 海报落盘:刮削结果写回媒体目录,与 Kodi/Jellyfin/Emby 互通。

- 目录作品写 ``<目录>/tvshow.nfo``(剧集)或 ``<目录>/movie.nfo``(单文件目录),
  海报写 ``<目录>/poster.jpg``;
- 散装单文件写同名 ``<文件名>.nfo``,海报写 ``<文件名>-poster.jpg``;
- 这些文件名正好是 :mod:`atv_player.local_media` 认的目录封面名,所以落盘后的
  海报墙不用等缓存就能直接出图,别的媒体服务器也能直接读。
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from atv_player.local_media import count_media_files, folder_poster_path
from atv_player.models import PlaybackDetailField, VodItem

logger = logging.getLogger(__name__)

_TVSHOW_NFO = "tvshow.nfo"
_MOVIE_NFO = "movie.nfo"
# 认别的 nfo 文件名(小写):自己写的那两种 + Kodi/Jellyfin/Emby 常见的同影片名 nfo
_KNOWN_NFO_NAMES = ("tvshow.nfo", "movie.nfo", "poster.nfo")
_DIRECTORY_POSTER = "poster.jpg"
_POSTER_SUFFIX = "-poster.jpg"
_XML_DECL = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>'
# 详情字段里这些标签当作外部 ID 写进 <uniqueid>
_TMDB_LABELS = {"tmdb id", "tmdb"}
_IMDB_LABELS = {"imdb id", "imdb"}
_DOUBAN_LABELS = {"豆瓣", "豆瓣 id", "豆瓣id"}
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def nfo_path_for(work: VodItem) -> Path | None:
    """作品该写到哪个 nfo;非本地作品(没有路径)返回 None。

    目录作品:多集目录写 ``tvshow.nfo``,单文件目录写 ``movie.nfo``;散装单文件写
    同名 ``.nfo``。
    """
    path = _work_path(work)
    if path is None:
        return None
    if path.is_dir():
        return path / (_TVSHOW_NFO if count_media_files(path) > 1 else _MOVIE_NFO)
    return path.with_suffix(".nfo")


def existing_nfo_path(work: VodItem) -> Path | None:
    """目录里已有的 nfo(自己写的或 Kodi/Jellyfin/Emby 写的都认),没有返回 None。"""
    path = _work_path(work)
    if path is None:
        return None
    candidates: list[Path]
    if path.is_dir():
        candidates = [path / name for name in _KNOWN_NFO_NAMES]
        # 与目录同名的 nfo(Emby/Kodi 的另一种习惯)
        candidates.append(path / f"{path.name}.nfo")
    else:
        candidates = [path.with_suffix(".nfo")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def read_nfo(path: Path) -> dict[str, str]:
    """从 nfo 读出能用的字段(title/year/plot/rating/genre/actor/director/外部 ID)。

    Kodi/Emby/Jellyfin 各家写法有差异,统一按"标签名小写、取第一个非空"读;
    解析失败返回空字典(坏 nfo 不能挡住刮削)。
    """
    try:
        root = ElementTree.parse(path).getroot()
    except (ElementTree.ParseError, OSError, ValueError):
        return {}
    data: dict[str, str] = {}
    root_tag = root.tag.split("}")[-1].casefold()
    if root_tag in {"movie", "tvshow"}:
        data["media_type"] = root_tag

    def put(key: str, value: object) -> None:
        text = str(value or "").strip()
        if text and not data.get(key):
            data[key] = text

    for child in root:
        tag = child.tag.split("}")[-1].casefold()
        text = (child.text or "").strip()
        if tag in {"title", "originaltitle", "sorttitle"} and text:
            put("title" if tag == "title" else "original_title", text)
        elif tag in {"year", "premiered", "aired", "releasedate"} and text:
            put("year", text[:4] if text[:4].isdigit() else text)
        elif tag in {"plot", "outline", "description"}:
            put("plot", text)
        elif tag in {"rating", "value"} and text:
            put("rating", text)
        elif tag == "genre":
            if text:
                data["genre"] = " / ".join(filter(None, [data.get("genre"), text]))
        elif tag in {"country", "studio"}:
            put("country", text)
        elif tag == "language":
            put("language", text)
        elif tag == "thumb":
            put("poster", text)
        elif tag in {"tmdbid", "imdbid"}:
            put(f"id_{tag[:-2]}", text)
        elif tag == "director":
            put("director", text)
        elif tag == "actor":
            for sub in child:
                if sub.tag.split("}")[-1].casefold() == "name" and (sub.text or "").strip():
                    data["actor"] = f"{data['actor']}, {sub.text.strip()}" if data.get("actor") else sub.text.strip()
        elif tag == "uniqueid":
            kind = str(child.get("type") or "").casefold()
            if kind and text:
                put(f"id_{kind}", text)
    if not data.get("rating"):
        put("rating", root.findtext("./ratings/rating/value"))
    return data


def apply_nfo(work: VodItem, data: dict[str, str]) -> bool:
    """把读出的 nfo 字段填到作品卡上;返回是否填了东西。

    元数据以 nfo 为准(可能是用户或别的媒体服务器整理过的,比缓存可信)。
    ``local_query_*`` 查询锚不动——它钉的是
    原始目录名,刮削缓存按它存。
    """
    changed = False

    def put(name: str, value: str, *, overwrite: bool) -> None:
        nonlocal changed
        if not value:
            return
        if overwrite or not getattr(work, name, ""):
            if getattr(work, name, "") != value:
                setattr(work, name, value)
                changed = True

    put("vod_name", data.get("title", ""), overwrite=True)
    put("vod_year", data.get("year", ""), overwrite=True)
    put("vod_remarks", data.get("rating", ""), overwrite=True)
    put("vod_content", data.get("plot", ""), overwrite=True)
    put("type_name", data.get("genre", ""), overwrite=True)
    put("vod_area", data.get("country", ""), overwrite=True)
    put("vod_lang", data.get("language", ""), overwrite=True)
    put("vod_actor", data.get("actor", ""), overwrite=True)
    put("vod_director", data.get("director", ""), overwrite=True)
    media_type = data.get("media_type", "")
    if media_type in {"movie", "tvshow"}:
        put(
            "category_name", "剧集" if media_type == "tvshow" else "电影", overwrite=True
        )
    ids = {"TMDB ID": data.get("id_tmdb"), "IMDb ID": data.get("id_imdb")}
    for label, value in ids.items():
        if value:
            work.detail_fields = [f for f in work.detail_fields if f.label != label]
            work.detail_fields.append(PlaybackDetailField(label=label, value=value))
            changed = True
    douban_id = data.get("id_douban", "")
    if douban_id.isdigit():
        work.dbid = int(douban_id)
        changed = True
    return changed


def load_metadata_from_nfo(work: VodItem) -> VodItem | None:
    """读取本地元数据快照;无有效 NFO 时返回 None,由调用方继续自动刮削。"""
    nfo = existing_nfo_path(work)
    if nfo is None:
        return None
    data = read_nfo(nfo)
    if not data:
        return None
    updated = replace(work, detail_fields=list(work.detail_fields))
    apply_nfo(updated, data)
    path = _work_path(work)
    poster = folder_poster_path(path) if path is not None and path.is_dir() else ""
    if not poster:
        target = poster_path_for(work)
        poster = str(target) if target is not None and target.is_file() else ""
    if poster or data.get("poster"):
        updated.vod_pic = poster or data["poster"]
        updated.poster_candidates = [updated.vod_pic]
    return updated


def poster_path_for(work: VodItem) -> Path | None:
    path = _work_path(work)
    if path is None:
        return None
    if path.is_dir():
        return path / _DIRECTORY_POSTER
    return path.with_name(f"{path.stem}{_POSTER_SUFFIX}")


def _work_path(work: VodItem) -> Path | None:
    raw = str(getattr(work, "path", "") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.exists() else None


def _text(value: object) -> str:
    return _CONTROL_CHARS.sub("", str(value or "").strip())


def _detail_field_text(work: VodItem, labels: set[str]) -> str:
    for field in getattr(work, "detail_fields", None) or []:
        if str(getattr(field, "label", "") or "").strip().casefold() not in labels:
            continue
        parts = [str(getattr(part, "label", "") or "") for part in getattr(field, "value_parts", None) or []]
        value = "".join(parts).strip()
        if value:
            return value
    return ""


def build_nfo_xml(work: VodItem) -> str:
    """按 Kodi 风格把作品写成 nfo 文档(目录作品按 tvshow/movie,散文件按 movie)。"""
    target = nfo_path_for(work)
    root = "tvshow" if target is not None and target.name == _TVSHOW_NFO else "movie"
    tmdb_id = _detail_field_text(work, _TMDB_LABELS)
    imdb_id = _detail_field_text(work, _IMDB_LABELS)
    douban_id = _detail_field_text(work, _DOUBAN_LABELS) or (str(work.dbid) if work.dbid else "")
    lines = [_XML_DECL, f"<{root}>"]
    title = _text(work.vod_name)
    if title:
        lines.append(f"  <title>{escape(title)}</title>")
    if work.vod_year:
        lines.append(f"  <year>{escape(_text(work.vod_year))}</year>")
    rating = _text(work.vod_remarks)
    # 作品卡上的 vod_remarks 可能是"N 集"而不是评分,只认像评分的
    if re.fullmatch(r"\d+(\.\d+)?", rating):
        lines.append(f"  <rating>{escape(rating)}</rating>")
    for genre in _split_names(work.type_name):
        lines.append(f"  <genre>{escape(_text(genre))}</genre>")
    if work.vod_area:
        lines.append(f"  <country>{escape(_text(work.vod_area))}</country>")
    if work.vod_lang:
        lines.append(f"  <language>{escape(_text(work.vod_lang))}</language>")
    for name in _split_names(work.vod_director):
        lines.append(f"  <director>{escape(_text(name))}</director>")
    for actor in _split_names(work.vod_actor):
        lines.append(f"  <actor><name>{escape(_text(actor))}</name></actor>")
    if tmdb_id:
        lines.append(f'  <uniqueid type="tmdb" default="true">{escape(_text(tmdb_id))}</uniqueid>')
        lines.append(f"  <tmdbid>{escape(_text(tmdb_id))}</tmdbid>")
    if imdb_id:
        lines.append(f'  <uniqueid type="imdb">{escape(_text(imdb_id))}</uniqueid>')
        lines.append(f"  <imdbid>{escape(_text(imdb_id))}</imdbid>")
    if douban_id:
        lines.append(f'  <uniqueid type="douban">{escape(_text(douban_id))}</uniqueid>')
    if work.vod_content:
        lines.append(f"  <plot>{escape(_text(work.vod_content))}</plot>")
    lines.append(f"</{root}>")
    return "\n".join(lines) + "\n"


def _split_names(value: object) -> list[str]:
    return [part.strip() for part in re.split(r"[,，/]", str(value or "")) if part.strip()]


def write_nfo(work: VodItem) -> Path | None:
    """把作品写成 nfo;返回写入路径,不可写/非本地作品返回 None(只记日志)。

    内容与现有文件相同就不重写——每次播放的自动水合都会调到这里,别把磁盘
    写个不停,也别把别的媒体服务器正在读的文件反复截断。
    """
    target = nfo_path_for(work)
    if target is None:
        return None
    xml = build_nfo_xml(work)
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == xml:
            return target
        target.write_text(xml, encoding="utf-8")
    except OSError:
        logger.warning("写 nfo 失败 path=%s", target, exc_info=True)
        return None
    return target


def write_poster(
    work: VodItem, image_bytes: bytes, *, overwrite: bool = False
) -> Path | None:
    """写作品海报;默认保留已有图片,手动刮削可指定覆盖。"""
    target = poster_path_for(work)
    if target is None or not image_bytes:
        return None
    if target.exists() and not overwrite:
        return target
    temporary: Path | None = None
    try:
        if not overwrite or not target.exists():
            target.write_bytes(image_bytes)
            return target
        with NamedTemporaryFile(
            dir=target.parent, prefix=f".{target.name}.", delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(image_bytes)
        temporary.chmod(S_IMODE(target.stat().st_mode))
        temporary.replace(target)
    except OSError:
        logger.warning("写海报失败 path=%s", target, exc_info=True)
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def work_has_nfo(work: VodItem) -> bool:
    target = nfo_path_for(work)
    return target is not None and target.is_file()


def work_has_metadata(work: VodItem) -> bool:
    """作品是否刮出了值得落盘的东西(海报/简介/评分/外部 ID 任一)。

    只有目录名解析出的标题不算——那是我们自己猜的,写下来只会把作品标记成"已整理"。
    """
    return bool(
        str(getattr(work, "vod_pic", "") or "").strip()
        or str(getattr(work, "vod_content", "") or "").strip()
        or str(getattr(work, "vod_remarks", "") or "").strip()
        or getattr(work, "dbid", 0)
        or getattr(work, "detail_fields", None)
    )


def write_back(
    work: VodItem, poster_loader=None, *, overwrite_poster: bool = False
) -> tuple[Path | None, Path | None]:
    """刮削成功后的统一回写:nfo 一定写,海报按需下载后写。

    ``poster_loader(vod_pic) -> bytes | None`` 由调用方注入(海报墙在后台线程、
    播放窗口在应用刮削的工作线程里调用,各自带自己的下载器/请求头)。
    手动应用结果指定 ``overwrite_poster=True``,下载成功后替换已有海报。
    """
    nfo = write_nfo(work)
    poster: Path | None = None
    poster_target = poster_path_for(work)
    poster_url = str(work.vod_pic or "").strip()
    if (
        poster_target is not None
        and (overwrite_poster or not poster_target.exists())
        and poster_url
        and callable(poster_loader)
    ):
        try:
            image_bytes = poster_loader(poster_url)
        except Exception:
            image_bytes = None
        if image_bytes:
            poster = write_poster(work, image_bytes, overwrite=overwrite_poster)
    return nfo, poster
