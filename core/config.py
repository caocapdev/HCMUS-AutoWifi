import os
import re
import json
import sys
import time

APP_VERSION = "1.2.1"
AUTHOR_URL = "https://caocap.dev"
GITHUB_REPO_URL = "https://github.com/caocapdev/HCMUS-AutoWifi"

DEFAULT_CONFIG = {
    "version": APP_VERSION,
    "start_with_windows": True,
    "startup_mode": "task",
    "auto_login_enabled": True,
    "auto_connect_open_portals": True,
    "solver_mode": "both",
    "check_interval": 1,
    "scan_open_cooldown": 5,
    "max_browser_duration": 20,
    "max_portal_attempts": 2,
    "failed_ssid_cooldown": 120,
    "headless": True,
    "ignore_ssl_errors": True,
    "browser_speed_optimization": True,
    "debug_mode": False,
    "auto_check_updates": True,
    "auto_download_update": False,
    "notifications": False,
    "close_to_tray": True,
    "portal_redirect_url": "http://www.msftconnecttest.com/redirect",
    "connecttest_url": "http://www.msftconnecttest.com/connecttest.txt",
    "total_logins": 0,
    "last_login_time": "",
    "last_ssid": ""
}

def get_app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

def get_resource_path(relative_path: str) -> str:
    """Resolves path for resources in both source and PyInstaller bundle."""
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(get_app_dir(), relative_path)

def get_config_path():
    return os.path.join(get_app_dir(), "config.json")

class ConfigManager:
    def __init__(self):
        self.config_path = get_config_path()
        self.data = DEFAULT_CONFIG.copy()
        self.load()

    def load(self):
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    self.data.update(saved)
            except Exception as e:
                print(f"[Config] Error loading config: {e}")
        else:
            self.save()
        self.data["version"] = APP_VERSION

    def save(self):
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print(f"[Config] Error saving config: {e}")

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value
        self.save()

    def increment_logins(self, ssid: str):
        import datetime
        self.data["total_logins"] = self.data.get("total_logins", 0) + 1
        self.data["last_login_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.data["last_ssid"] = ssid
        self.save()

def make_debug_session_id(ssid: str = "") -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", (ssid or "").strip()).strip("_") or "wifi"
    return f"{safe[:40]}_{time.strftime('%Y%m%d_%H%M%S')}"


def save_debug_artifact(session_dir: str, filename: str, content: str):
    if not config.get("debug_mode", False) or not content:
        return
    try:
        folder = os.path.join(get_app_dir(), "debug_logs", session_dir)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, filename), "w", encoding="utf-8", errors="replace") as f:
            f.write(content)
    except Exception:
        pass

def append_debug_log(line: str):
    if not config.get("debug_mode", False):
        return
    try:
        folder = os.path.join(get_app_dir(), "debug_logs")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "autowifi.log"), "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:
        pass

config = ConfigManager()
