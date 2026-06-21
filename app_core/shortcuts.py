from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping

_SHORTCUT_NAME = "Rhodopsin pump GUI"


def _is_windows() -> bool:
    return os.name == "nt"


def _powershell_single_quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _windows_shortcut_paths(env: Mapping[str, str], home_dir: Path) -> tuple[Path, Path]:
    appdata = env.get("APPDATA")
    if not appdata:
        raise RuntimeError("APPDATA is not set; cannot locate Windows Start Menu path.")
    start_menu_link = (
        Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{_SHORTCUT_NAME}.lnk"
    )
    desktop_link = home_dir / "Desktop" / f"{_SHORTCUT_NAME}.lnk"
    return start_menu_link, desktop_link


def _pythonw_executable() -> Path:
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        return pythonw
    return exe


def _build_shortcut_script(
    *,
    shortcut_path: Path,
    target_path: Path,
    arguments: str,
    working_dir: Path,
    icon_path: Path | None,
) -> str:
    parts = [
        "$WshShell = New-Object -ComObject WScript.Shell",
        f"$Shortcut = $WshShell.CreateShortcut({_powershell_single_quoted(str(shortcut_path))})",
        f"$Shortcut.TargetPath = {_powershell_single_quoted(str(target_path))}",
        f"$Shortcut.Arguments = {_powershell_single_quoted(arguments)}",
        f"$Shortcut.WorkingDirectory = {_powershell_single_quoted(str(working_dir))}",
    ]
    if icon_path is not None:
        parts.append(f"$Shortcut.IconLocation = {_powershell_single_quoted(str(icon_path))}")
    parts.append("$Shortcut.Save()")
    return "; ".join(parts)


def _create_windows_shortcut(
    *,
    shortcut_path: Path,
    target_path: Path,
    arguments: str,
    working_dir: Path,
    icon_path: Path | None = None,
) -> None:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    script = _build_shortcut_script(
        shortcut_path=shortcut_path,
        target_path=target_path,
        arguments=arguments,
        working_dir=working_dir,
        icon_path=icon_path,
    )
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(f"Failed to create shortcut at {shortcut_path}: {details}") from exc


def install_windows_shortcuts(
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> tuple[Path, Path]:
    if not _is_windows():
        raise RuntimeError("Shortcut installation is only supported on Windows.")
    effective_env = os.environ if env is None else env
    effective_home_dir = Path.home() if home_dir is None else home_dir
    start_menu_link, desktop_link = _windows_shortcut_paths(effective_env, effective_home_dir)
    executable = _pythonw_executable()
    arguments = "-m app_core"
    
    # 1. Resolve path to your icon file (assuming it's sitting inside app_core/)
    icon_file = Path(__file__).parent / "assets" / "app_logo.ico"
    
    # Fallback to the executable icon if your custom icon file is missing
    icon_path = icon_file if icon_file.exists() else executable

    _create_windows_shortcut(
        shortcut_path=start_menu_link,
        target_path=executable,
        arguments=arguments,
        working_dir=effective_home_dir,
        icon_path=icon_path, # <--- Pass custom icon path
    )
    _create_windows_shortcut(
        shortcut_path=desktop_link,
        target_path=executable,
        arguments=arguments,
        working_dir=effective_home_dir,
        icon_path=icon_path, # <--- Pass custom icon path
    )
    return start_menu_link, desktop_link

def install_shortcuts_main() -> None:
    start_menu_link, desktop_link = install_windows_shortcuts()
    print(f"Created Start Menu shortcut: {start_menu_link}")
    print(f"Created Desktop shortcut: {desktop_link}")
