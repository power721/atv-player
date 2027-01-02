"""本地文件拖放的小工具:从 Qt 拖放数据里取本地文件路径。

主窗口、播放窗口、视频区(mpv wid 子窗口上方那层 Qt 窗口)三处都要用同一套
判定,放这里避免各自抄一份(也避免 main_window/player_window 互相 import)。
"""

from __future__ import annotations

from PySide6.QtCore import QMimeData


def local_paths_from_mime(mime_data: QMimeData) -> list[str]:
    """拖放数据里的本地文件路径;远程 URL 拖放(拖的只是链接)不在此入口处理。"""
    paths: list[str] = []
    for url in mime_data.urls():
        if url.isLocalFile():
            local_path = url.toLocalFile()
            if local_path:
                paths.append(local_path)
    return paths


def mime_has_local_files(mime_data: QMimeData) -> bool:
    return bool(local_paths_from_mime(mime_data))
