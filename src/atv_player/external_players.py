from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ExternalPlayer:
    id: str
    name: str
    path: str


def _windows_installed_exes() -> dict[str, str]:
    if not sys.platform.startswith("win"):
        return {}
    import winreg

    result: dict[str, str] = {}
    roots = (
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
    )
    for root, key_path in roots:
        try:
            with winreg.OpenKey(root, key_path) as key:
                names = [
                    winreg.EnumKey(key, index)
                    for index in range(winreg.QueryInfoKey(key)[0])
                ]
        except OSError:
            continue
        for name in names:
            try:
                with winreg.OpenKey(root, key_path + "\\" + name) as key:
                    icon = (
                        str(winreg.QueryValueEx(key, "DisplayIcon")[0])
                        .split(",", 1)[0]
                        .strip()
                        .strip('"')
                    )
            except OSError:
                continue
            executable = Path(icon).name.casefold()
            if (
                executable.endswith(".exe")
                and executable not in result
                and Path(icon).is_file()
            ):
                result[executable] = icon
    return result


def detect_external_players() -> list[ExternalPlayer]:
    players: list[ExternalPlayer] = []
    installed = _windows_installed_exes()

    def add(player_id: str, name: str, *candidates: str) -> None:
        for candidate in candidates:
            if not candidate:
                continue
            resolved = (
                shutil.which(candidate)
                if not any(sep in candidate for sep in ("/", "\\"))
                else candidate
            )
            if resolved and Path(resolved).exists():
                players.append(ExternalPlayer(player_id, name, str(resolved)))
                return

    if sys.platform == "darwin":
        home = Path.home()
        add(
            "iina",
            "IINA",
            "/Applications/IINA.app",
            str(home / "Applications/IINA.app"),
        )
        add("mpv", "mpv", "mpv", "/opt/homebrew/bin/mpv", "/usr/local/bin/mpv")
        infuse = ["/Applications/Infuse.app", str(home / "Applications/Infuse.app")]
        infuse.extend(str(path) for path in Path("/Applications").glob("Infuse*.app"))
        add("infuse", "Infuse", *infuse)
        add("vlc", "VLC", "/Applications/VLC.app", str(home / "Applications/VLC.app"))
    elif sys.platform.startswith("win"):
        pf, pf86 = (
            os.environ.get("ProgramFiles", ""),
            os.environ.get("ProgramFiles(x86)", ""),
        )
        local, home = (
            os.environ.get("LOCALAPPDATA", ""),
            os.environ.get("USERPROFILE", ""),
        )

        def under(base: str, *parts: str) -> str:
            return str(Path(base, *parts)) if base else ""

        add(
            "potplayer",
            "PotPlayer",
            "PotPlayerMini64.exe",
            "PotPlayerMini.exe",
            under(pf, "DAUM", "PotPlayer", "PotPlayerMini64.exe"),
            under(pf, "PotPlayer", "PotPlayerMini64.exe"),
            under(pf86, "DAUM", "PotPlayer", "PotPlayerMini.exe"),
            installed.get("potplayermini64.exe", ""),
            installed.get("potplayermini.exe", ""),
        )
        add(
            "mpv",
            "mpv",
            "mpv.exe",
            under(pf, "mpv", "mpv.exe"),
            under(local, "Programs", "mpv", "mpv.exe"),
            under(home, "scoop", "apps", "mpv", "current", "mpv.exe"),
            installed.get("mpv.exe", ""),
        )
        add(
            "vlc",
            "VLC",
            "vlc.exe",
            under(pf, "VideoLAN", "VLC", "vlc.exe"),
            under(pf86, "VideoLAN", "VLC", "vlc.exe"),
            installed.get("vlc.exe", ""),
        )
        add(
            "mpc-hc",
            "MPC-HC",
            "mpc-hc64.exe",
            under(pf, "MPC-HC", "mpc-hc64.exe"),
            under(pf86, "K-Lite Codec Pack", "MPC-HC64", "mpc-hc64.exe"),
            installed.get("mpc-hc64.exe", ""),
        )
    else:
        add("mpv", "mpv", "mpv")
        add("vlc", "VLC", "vlc")
    return players


def launch_external_player(
    player: ExternalPlayer,
    url: str,
    title: str = "",
    headers: dict[str, str] | None = None,
) -> None:
    if player.path.endswith(".app"):
        subprocess.Popen(["open", "-a", player.path, url], start_new_session=True)
        return
    args: list[str] = []
    player_id = player.id.casefold()
    if player_id == "mpv":
        if title:
            args.append(f"--force-media-title={title}")
        for key, value in (headers or {}).items():
            if key.casefold() == "user-agent":
                args.append(f"--user-agent={value}")
            elif key.casefold() == "referer":
                args.append(f"--referrer={value}")
        args.extend(["--", url])
    elif player_id == "vlc":
        if title:
            args.append(f"--meta-title={title}")
        for key, value in (headers or {}).items():
            if key.casefold() == "user-agent":
                args.append(f"--http-user-agent={value}")
            elif key.casefold() == "referer":
                args.append(f"--http-referrer={value}")
        args.extend(["--", url])
    elif player_id == "potplayer":
        args.append(url)
        for key, value in (headers or {}).items():
            if key.casefold() == "user-agent":
                args.append(f"/user_agent={value}")
            elif key.casefold() == "referer":
                args.append(f"/referer={value}")
    else:
        args.append(url)
    subprocess.Popen(
        [player.path, *args], start_new_session=not sys.platform.startswith("win")
    )
