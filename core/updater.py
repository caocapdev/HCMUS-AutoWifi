import os
import re
import sys
import subprocess
import tempfile
import webbrowser
from itertools import zip_longest
import requests
from core.config import APP_VERSION, GITHUB_REPO_URL


def parse_version(version_str: str) -> tuple:
    """Parse version string like 'v1.2.0' into a normalized integer tuple."""
    if not version_str:
        return (0,)
    core = str(version_str).strip().lstrip("vV").split("-", 1)[0]
    parts = [int(x) for x in re.findall(r"\d+", core)]
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    for a, b in zip_longest(parse_version(latest), parse_version(current), fillvalue=0):
        if a != b:
            return a > b
    return False


def get_latest_release_api_url(repo_url: str = GITHUB_REPO_URL) -> str:
    clean = (repo_url or "").strip().rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    prefix = "https://github.com/"
    if clean.startswith(prefix):
        owner_repo = clean[len(prefix):]
        return f"https://api.github.com/repos/{owner_repo}/releases/latest"
    return clean


def check_github_update(timeout: float = 6.0) -> dict:
    """Check GitHub Releases latest tag against APP_VERSION."""
    api_url = get_latest_release_api_url()
    fallback_url = f"{GITHUB_REPO_URL.rstrip('/')}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"HCMUS-AutoWifi/{APP_VERSION}",
    }
    try:
        resp = requests.get(api_url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "has_update": False, "error": f"HTTP {resp.status_code}"}
        data = resp.json()
        tag_name = str(data.get("tag_name") or "").strip()
        if not tag_name:
            return {"ok": False, "has_update": False, "error": "Không có tag release"}

        latest_version = tag_name.lstrip("vV")
        release_url = data.get("html_url") or fallback_url
        download_url = ""
        for asset in data.get("assets") or []:
            name = str(asset.get("name") or "").lower()
            url = asset.get("browser_download_url") or ""
            if name == "hcmus_autowifi.exe" and url:
                download_url = url
                break
            if name.endswith(".exe") and url and not download_url:
                download_url = url

        return {
            "ok": True,
            "has_update": is_newer_version(latest_version, APP_VERSION),
            "current_version": APP_VERSION,
            "latest_version": latest_version,
            "tag_name": tag_name,
            "release_url": release_url,
            "download_url": download_url,
            "notes": str(data.get("body") or "").strip(),
        }
    except Exception as e:
        return {"ok": False, "has_update": False, "error": str(e)}


def _clean_updater_env() -> dict:
    """Strip PyInstaller onefile temp env vars so relaunched exe extracts a fresh _MEI dir."""
    env = os.environ.copy()
    for key in list(env.keys()):
        if key.startswith("_MEI") or key.startswith("_PYI") or key in ("TCL_LIBRARY", "TK_LIBRARY", "PYTHONHOME"):
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def download_and_apply_update(download_url: str, release_url: str, relaunch_tray: bool = False, progress_cb=None) -> dict:
    """Download new .exe and swap via detached batch script when frozen, else open release page."""
    if not getattr(sys, "frozen", False) or not download_url:
        if release_url:
            webbrowser.open(release_url)
        return {"ok": True, "restart": False, "message": "Đã mở trang tải bản cập nhật trên trình duyệt."}

    exe_path = os.path.abspath(sys.executable)
    exe_dir = os.path.dirname(exe_path)
    new_path = exe_path + ".new"
    old_path = exe_path + ".old"

    try:
        with requests.get(download_url, stream=True, timeout=60, headers={"User-Agent": f"HCMUS-AutoWifi/{APP_VERSION}"}) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            downloaded = 0
            last_pct = -1
            last_reported_bytes = 0
            with open(new_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        if total > 0:
                            pct = min(100, int(downloaded * 100 / total))
                            if pct > last_pct:
                                last_pct = pct
                                progress_cb(pct, downloaded, total)
                        elif downloaded - last_reported_bytes >= 524288:
                            last_reported_bytes = downloaded
                            progress_cb(None, downloaded, 0)
            if progress_cb and total > 0 and last_pct < 100:
                progress_cb(100, downloaded, total)

        if not os.path.isfile(new_path) or os.path.getsize(new_path) < 1024:
            raise ValueError("File tải về không hợp lệ")
        with open(new_path, "rb") as f:
            if f.read(2) != b"MZ":
                raise ValueError("File tải về không phải định dạng .exe")

        tray_arg = " --tray" if relaunch_tray else ""
        pid = os.getpid()
        bat_path = os.path.join(tempfile.gettempdir(), f"autowifi_update_{pid}.bat")
        bat_content = (
            "@echo off\r\n"
            "chcp 65001 > nul\r\n"
            "set \"_MEIPASS=\"\r\n"
            "set \"_MEIPASS2=\"\r\n"
            "set \"PYINSTALLER_RESET_ENVIRONMENT=1\"\r\n"
            "set /a tries=0\r\n"
            ":waitpid\r\n"
            "ping 127.0.0.1 -n 2 > nul\r\n"
            f"tasklist /FI \"PID eq {pid}\" /FO CSV /NH 2>nul | find \",\\\"{pid}\\\",\" >nul\r\n"
            "if not errorlevel 1 (\r\n"
            "    set /a tries+=1\r\n"
            f"    if %tries%==4 taskkill /F /PID {pid} > nul 2>&1\r\n"
            "    if %tries% lss 20 goto waitpid\r\n"
            ")\r\n"
            "ping 127.0.0.1 -n 2 > nul\r\n"
            f"if exist \"{old_path}\" del /F /Q \"{old_path}\" > nul 2>&1\r\n"
            f"move /Y \"{exe_path}\" \"{old_path}\" > nul 2>&1\r\n"
            f"move /Y \"{new_path}\" \"{exe_path}\" > nul 2>&1\r\n"
            f"start \"\" /D \"{exe_dir}\" \"{exe_path}\"{tray_arg}\r\n"
            f"if exist \"{old_path}\" del /F /Q \"{old_path}\" > nul 2>&1\r\n"
            "del /F /Q \"%~f0\" > nul 2>&1\r\n"
        )
        with open(bat_path, "w", encoding="utf-8") as bf:
            bf.write(bat_content)

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(["cmd", "/c", bat_path], creationflags=flags, env=_clean_updater_env())
        return {"ok": True, "restart": True, "message": "Đang cài đặt bản cập nhật và khởi động lại..."}
    except Exception as e:
        if os.path.exists(new_path):
            try:
                os.remove(new_path)
            except OSError:
                pass
        return {"ok": False, "restart": False, "message": str(e)}
