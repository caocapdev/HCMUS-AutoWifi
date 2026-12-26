import sys
import os
import time
import socket
import threading
import argparse

for s in (sys.stdout, sys.stderr):
    if s:
        s.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.config import config, APP_VERSION
from core.startup_manager import (
    set_startup_mode,
    apply_startup_mode_internal,
    get_current_startup_mode,
    is_task_enabled,
    enable_registry
)
from core.network_checker import (
    get_wifi_info,
    check_captive_portal,
    check_internet_fast,
    get_known_wifi_profiles,
    scan_available_networks,
    get_switch_candidates,
    connect_to_wifi
)
from core.portal_solver import PortalSolver
from core.notifier import show_notification
from core.updater import check_github_update, download_and_apply_update
from ui.main_window import MainWindow
from ui.tray_icon import TrayIconManager

SINGLE_INSTANCE_PORT = 49382
_MAX_PORTAL_ATTEMPTS = 2
_FAILED_SSID_COOLDOWN = 120
_OFFLINE_SWITCH_STREAK = 3

class AutoWifiApp:
    def __init__(self, start_in_tray=False):
        self.start_in_tray = start_in_tray
        self.is_running = True
        self.is_logging_in = False
        self.last_attempt_time = 0
        self.last_scan_attempt_time = 0
        self._is_connecting_open = False
        self._failed_open_ssids = {}
        self._portal_attempts = {}
        self._offline_streak = 0
        self._last_connected_ssid = None
        self._update_checked = False
        self._checking_update = False
        self._applying_update = False
        self._stop_event = threading.Event()

        callbacks = {
            "show_window": self.show_window,
            "manual_login": self.trigger_manual_login,
            "check_now": self.trigger_check_now,
            "check_updates": self.trigger_check_updates,
            "exit_app": self.exit_app,
            "on_startup_changed": lambda: self.main_window.sync_startup_mode_ui()
        }

        self.main_window = MainWindow(callbacks)
        self.tray = TrayIconManager(callbacks)
        self.solver = PortalSolver(log_callback=self.main_window.log)

        self.tray.run_detached()
        self._start_single_instance_listener()

        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

        if self.start_in_tray:
            self.main_window.hide_to_tray()
            self.main_window.log("Đang chạy ngầm trong khay hệ thống.", "info")

        self.main_window.root.after(600, self._setup_startup_on_first_run)

    def _setup_startup_on_first_run(self):
        def _task():
            if not config.get("start_with_windows", True):
                return
            configured_mode = config.get("startup_mode", "task")
            current_mode = get_current_startup_mode()

            if current_mode != configured_mode or (configured_mode == "task" and not is_task_enabled()):
                self.main_window.log("Cài đặt khởi động Task Scheduler...", "info")
                ok, _ = set_startup_mode(configured_mode)
                if ok and is_task_enabled():
                    self.main_window.log("Đã cài đặt khởi động Task Scheduler.", "success")
                elif not ok and configured_mode == "task" and not is_task_enabled():
                    self.main_window.log("Chưa thể bật Task Scheduler, chuyển sang Registry...", "warning")
                    enable_registry()
                    config.set("startup_mode", "registry")
                    self.main_window.log("Đã kích hoạt khởi động Registry.", "info")
            elif configured_mode == "task" and is_task_enabled():
                self.main_window.log("Khởi động cùng Windows: Task Scheduler.", "info")

            self.main_window.sync_startup_mode_ui()

        threading.Thread(target=_task, daemon=True).start()

    def _start_single_instance_listener(self):
        def _listen():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    server.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
                    server.listen(2)
                    while self.is_running:
                        client, _ = server.accept()
                        with client:
                            data = client.recv(64).decode("utf-8", errors="ignore")
                            if "SHOW" in data:
                                self.main_window.root.after(0, self.show_window)
            except Exception:
                pass
        threading.Thread(target=_listen, daemon=True).start()

    def show_window(self):
        self.main_window.show_window()

    def trigger_check_now(self):
        self.main_window.log("Kiểm tra kết nối mạng...", "info")
        self._failed_open_ssids.clear()
        self._portal_attempts.clear()
        self._offline_streak = 0
        self.last_scan_attempt_time = 0
        threading.Thread(target=self._check_network_once, daemon=True).start()

    def trigger_manual_login(self):
        if self.is_logging_in:
            self.main_window.log("Đang đăng nhập, vui lòng đợi...", "warning")
            return
        self.main_window.log("Bắt đầu đăng nhập Wi-Fi...", "info")
        cap = check_captive_portal()
        threading.Thread(target=self._perform_login, args=(cap.get("portal_url", ""),), daemon=True).start()

    def _monitor_loop(self):
        self._stop_event.wait(1.0)
        last_tick = time.time()
        while self.is_running and not self._stop_event.is_set():
            now = time.time()
            elapsed = now - last_tick
            interval = max(1, config.get("check_interval", 1))

            # Resume from sleep
            if elapsed > interval + 3.0:
                self._handle_system_resume(elapsed)

            try:
                self._check_network_once()
            except Exception as e:
                self.main_window.log(f"Lỗi vòng lặp giám sát: {e}", "error")

            last_tick = time.time()
            self._stop_event.wait(interval)

    def _handle_system_resume(self, elapsed: float):
        self.tray.update_status("working", "Khôi phục kết nối Wi-Fi sau Sleep...")

        self._failed_open_ssids.clear()
        self._portal_attempts.clear()
        self._offline_streak = 0
        self._is_connecting_open = False
        self.last_scan_attempt_time = 0
        self._last_connected_ssid = None

        # Reinitialize Wi-Fi radio delay
        time.sleep(1.5)

    def _purge_expired_failures(self, now: float):
        cooldown = max(10, int(config.get("failed_ssid_cooldown", _FAILED_SSID_COOLDOWN)))
        self._failed_open_ssids = {
            k: v for k, v in self._failed_open_ssids.items()
            if now - v < cooldown
        }

    def _check_network_once(self):
        captive = check_captive_portal()
        wifi = get_wifi_info()
        self.main_window.update_network_status(wifi, captive)
        is_connected = wifi.get("connected", False)
        ssid = wifi.get("ssid", "")
        ssid_key = ssid.strip().lower() if (is_connected and ssid) else ""
        now = time.time()
        self._purge_expired_failures(now)

        if is_connected and ssid:
            self._last_connected_ssid = ssid
        else:
            self._last_connected_ssid = None

        if captive.get("has_internet"):
            self._offline_streak = 0
            if ssid_key:
                self._failed_open_ssids.pop(ssid_key, None)
                self._portal_attempts.pop(ssid_key, None)
            self.tray.update_status("online", f"Đã kết nối: {ssid or 'Wi-Fi'}")
            if not self._update_checked and config.get("auto_check_updates", True):
                self._update_checked = True
                self.trigger_check_updates(manual=False)
            return

        if captive.get("is_captive"):
            self._offline_streak = 0
            self.tray.update_status("captive", f"Yêu cầu đăng nhập: {ssid or 'Wi-Fi'}")
            if not config.get("auto_login_enabled", True) or self.is_logging_in or self._is_connecting_open:
                return

            # Avoid hammering the same failing SSID while locked; switch Wi-Fi if available
            if ssid_key and ssid_key in self._failed_open_ssids:
                scan_cooldown = max(5, config.get("scan_open_cooldown", 12))
                if config.get("auto_connect_open_portals", True) and (now - self.last_scan_attempt_time >= scan_cooldown):
                    self.last_scan_attempt_time = now
                    threading.Thread(target=self._scan_and_connect_open_portal, args=(True,), daemon=True).start()
                return

            if now - self.last_attempt_time >= 8:
                self.last_attempt_time = now
                self.main_window.log(f"Phát hiện '{ssid or 'Wi-Fi'}' yêu cầu đăng nhập portal.", "warning")
                threading.Thread(target=self._perform_login, args=(captive.get("portal_url", ""),), daemon=True).start()
            return

        self.tray.update_status("offline", "Không có kết nối mạng")
        scan_cooldown = max(5, config.get("scan_open_cooldown", 12))
        if not config.get("auto_connect_open_portals", True) or self.is_logging_in or self._is_connecting_open:
            return

        if not is_connected:
            self._offline_streak = 0
            if now - self.last_scan_attempt_time >= scan_cooldown:
                self.last_scan_attempt_time = now
                threading.Thread(target=self._scan_and_connect_open_portal, args=(False,), daemon=True).start()
        else:
            # Wait a few ticks before switching off a connected Wi-Fi so brief DHCP blips settle
            self._offline_streak += 1
            if self._offline_streak >= _OFFLINE_SWITCH_STREAK and (now - self.last_scan_attempt_time >= scan_cooldown):
                self._offline_streak = 0
                if ssid_key:
                    self._failed_open_ssids[ssid_key] = now
                self.last_scan_attempt_time = now
                threading.Thread(target=self._scan_and_connect_open_portal, args=(True,), daemon=True).start()

    def _scan_and_connect_open_portal(self, allow_when_connected: bool = False):
        if self._is_connecting_open or self.is_logging_in:
            return
        self._is_connecting_open = True
        try:
            if check_internet_fast(1.0):
                return

            cur_wifi = get_wifi_info()
            if not allow_when_connected and cur_wifi.get("connected"):
                return

            visible = scan_available_networks(trigger_active_scan=True)
            if not visible or not self.is_running:
                return

            # Re-verify after the 1.2s scan sleep so we never switch away from a newly working connection
            cap_now = check_captive_portal()
            if cap_now.get("has_internet"):
                return

            cur_wifi = get_wifi_info()
            cur_ssid = cur_wifi.get("ssid", "") if cur_wifi.get("connected") else ""
            cur_key = cur_ssid.strip().lower() if cur_ssid else ""
            if not allow_when_connected and cur_wifi.get("connected"):
                return

            now = time.time()
            self._purge_expired_failures(now)
            excluded = set(self._failed_open_ssids.keys())
            if cur_key:
                excluded.add(cur_key)

            known_profiles = get_known_wifi_profiles()
            candidates = get_switch_candidates(visible, known_profiles=known_profiles, excluded_ssids=excluded)
            if not candidates or not self.is_running:
                return

            target = candidates[0]
            target_ssid = target["ssid"]
            target_key = target_ssid.strip().lower()
            target_sig = target.get("signal", 0)
            kind = "quen thuộc" if target.get("_is_known") else "mở"

            if check_internet_fast(0.8):
                return

            self.main_window.log(f"Tìm thấy Wi-Fi {kind}: {target_ssid} ({target_sig}%). Đang chuyển kết nối...", "info")
            self.tray.update_status("working", f"Kết nối: {target_ssid}...")

            if not connect_to_wifi(target_ssid, timeout=7.0):
                self.main_window.log(f"Không thể kết nối đến Wi-Fi {target_ssid}.", "warning")
                self._failed_open_ssids[target_key] = time.time()
                return

            self.main_window.log(f"Đã kết nối vào {target_ssid}. Đang kiểm tra mạng...", "info")
            time.sleep(1.8)

            cap = check_captive_portal()
            if cap.get("has_internet"):
                self.main_window.log(f"Đã kết nối thành công vào {target_ssid} (Có sẵn Internet).", "success")
                self.tray.update_status("online", f"Đã kết nối: {target_ssid}")
            elif cap.get("is_captive"):
                self.main_window.log(f"Phát hiện '{target_ssid}' có Captive Portal! Đang đăng nhập...", "warning")
                self._perform_login(portal_url=cap.get("portal_url", ""))
            else:
                self.main_window.log(f"Wi-Fi '{target_ssid}' không có Captive Portal hoặc Internet.", "warning")
                self._failed_open_ssids[target_key] = time.time()

        except Exception as e:
            self.main_window.log(f"Lỗi quét và kết nối mạng: {e}", "error")
        finally:
            self._is_connecting_open = False

    def _perform_login(self, portal_url=None):
        if self.is_logging_in:
            return
        self.is_logging_in = True
        self.tray.update_status("working", "Đang đăng nhập...")
        should_switch = False
        try:
            cap_pre = check_captive_portal()
            wifi = get_wifi_info()
            ssid = wifi.get("ssid", "Wi-Fi") if wifi.get("connected") else ""
            ssid_key = ssid.strip().lower()

            if cap_pre.get("has_internet"):
                if ssid_key:
                    self._failed_open_ssids.pop(ssid_key, None)
                    self._portal_attempts.pop(ssid_key, None)
                self.tray.update_status("online", f"Đã kết nối: {ssid or 'Wi-Fi'}")
                return

            res = self.solver.solve(portal_url=portal_url)
            if res.get("success"):
                if ssid_key:
                    self._failed_open_ssids.pop(ssid_key, None)
                    self._portal_attempts.pop(ssid_key, None)
                msg = res.get("message", "Đã kết nối Internet thành công!")
                self.tray.update_status("online", f"Đã kết nối: {ssid or 'Wi-Fi'}")
                show_notification("HCMUS AutoWifi", msg)
            elif check_internet_fast(1.0):
                if ssid_key:
                    self._failed_open_ssids.pop(ssid_key, None)
                    self._portal_attempts.pop(ssid_key, None)
                self.tray.update_status("online", f"Đã kết nối: {ssid or 'Wi-Fi'}")
            else:
                self.main_window.log(res.get("message", "Đăng nhập thất bại."), "warning")
                self.tray.update_status("captive", "Đăng nhập thất bại, thử lại sau.")
                if ssid_key:
                    max_attempts = max(1, int(config.get("max_portal_attempts", _MAX_PORTAL_ATTEMPTS)))
                    attempts = self._portal_attempts.get(ssid_key, 0) + 1
                    self._portal_attempts[ssid_key] = attempts
                    if attempts >= max_attempts:
                        self._failed_open_ssids[ssid_key] = time.time()
                        self._portal_attempts[ssid_key] = 0
                        self.main_window.log(
                            f"Thử '{ssid}' {attempts} lần không thành công. Tạm bỏ qua và tìm Wi-Fi khác...",
                            "warning"
                        )
                        should_switch = config.get("auto_connect_open_portals", True)
        except Exception as e:
            self.main_window.log(f"Lỗi quá trình đăng nhập: {e}", "error")
        finally:
            self.last_attempt_time = time.time()
            self.is_logging_in = False
            if should_switch:
                self.last_scan_attempt_time = time.time()
            self._check_network_once()

        if should_switch and not self._is_connecting_open:
            threading.Thread(target=self._scan_and_connect_open_portal, args=(True,), daemon=True).start()

    def trigger_check_updates(self, manual: bool = True):
        if self._checking_update or self._applying_update:
            return
        self._checking_update = True
        self.main_window.set_update_status("Đang kiểm tra cập nhật...", busy=True)
        threading.Thread(target=self._check_updates_worker, args=(manual,), daemon=True).start()

    def _apply_update_worker(self, info: dict):
        if self._applying_update:
            return
        self._applying_update = True
        latest = info.get("latest_version", "")
        last_milestone = [0]
        try:
            self.main_window.set_update_status(f"Đang tải bản v{latest}: 0%", busy=True, btn_text="Đang tải 0%...")
            self.main_window.log(f"Bắt đầu tải bản cập nhật v{latest}...", "info")

            def _on_progress(pct, downloaded, total):
                mb_done = downloaded / 1048576
                if pct is not None:
                    mb_tot = total / 1048576
                    self.main_window.set_update_status(
                        f"Đang tải v{latest}: {pct}% ({mb_done:.1f}/{mb_tot:.1f} MB)",
                        busy=True,
                        btn_text=f"Đang tải {pct}%..."
                    )
                    milestone = (pct // 25) * 25
                    if milestone in (25, 50, 75, 100) and milestone > last_milestone[0]:
                        last_milestone[0] = milestone
                        self.main_window.log(f"Đang tải bản cập nhật v{latest}: {milestone}% ({mb_done:.1f}/{mb_tot:.1f} MB)", "info")
                else:
                    self.main_window.set_update_status(f"Đang tải v{latest}: {mb_done:.1f} MB", busy=True, btn_text="Đang tải...")

            res = download_and_apply_update(
                info.get("download_url", ""),
                info.get("release_url", ""),
                relaunch_tray=self.start_in_tray,
                progress_cb=_on_progress,
            )
            if res.get("ok"):
                self.main_window.log(res.get("message", "Đang cập nhật..."), "success")
                if res.get("restart"):
                    self.main_window.set_update_status(f"Đang cài đặt v{latest} và khởi động lại...", "#10b981", busy=True, btn_text="Đang khởi động lại...")
                    self.main_window.root.after(200, self.exit_app)
                else:
                    self.main_window.set_update_status(f"Đã mở trang tải v{latest}")
            else:
                err = res.get("message", "Lỗi không xác định")
                self.main_window.log(f"Cập nhật thất bại: {err}", "error")
                self.main_window.set_update_status("Cập nhật thất bại", "#ef4444")
        finally:
            self._applying_update = False

    def _check_updates_worker(self, manual: bool):
        try:
            info = check_github_update()
            if not info.get("ok"):
                err = info.get("error", "Lỗi kết nối")
                self.main_window.set_update_status("Không thể kiểm tra cập nhật", "#f59e0b")
                if manual:
                    self.main_window.log(f"Không kiểm tra được cập nhật: {err}", "warning")
                return

            latest = info.get("latest_version", "")
            if not info.get("has_update"):
                self.main_window.set_update_status(f"Đang dùng bản mới nhất (v{APP_VERSION})", "#10b981")
                if manual:
                    self.main_window.log(f"Bạn đang dùng phiên bản mới nhất (v{APP_VERSION}).", "success")
                return

            self.main_window.set_update_status(f"Có bản mới: v{latest} (hiện tại v{APP_VERSION})", "#38bdf8")
            self.main_window.log(f"Có bản cập nhật mới: v{latest}", "info")
            show_notification("Có bản cập nhật mới", f"HCMUS AutoWifi v{latest} đã sẵn sàng.")

            def _start_apply():
                threading.Thread(target=self._apply_update_worker, args=(info,), daemon=True).start()

            if config.get("auto_download_update", False):
                _start_apply()
            elif manual:
                self.main_window.prompt_update(info, _start_apply)
        finally:
            self._checking_update = False

    def exit_app(self):
        self.is_running = False
        self._stop_event.set()
        try:
            self.tray.stop()
        except Exception:
            pass
        try:
            self.main_window.root.quit()
            self.main_window.root.destroy()
        except Exception:
            pass
        sys.exit(0)

    def run(self):
        self.main_window.root.mainloop()

def check_single_instance() -> bool:
    """Checks if another instance is running on localhost port 49382."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            sock.connect(("127.0.0.1", SINGLE_INSTANCE_PORT))
            sock.sendall(b"SHOW")
            return False
    except Exception:
        return True

def main():
    parser = argparse.ArgumentParser(description="HCMUS AutoWifi - Tự động đăng nhập Wi-Fi")
    parser.add_argument("--version", "-v", action="version", version=f"%(prog)s {APP_VERSION}")
    parser.add_argument("--tray", action="store_true", help="Khởi động ẩn trong khay hệ thống")
    parser.add_argument("--login-now", action="store_true", help="Đăng nhập ngay rồi thoát")
    parser.add_argument("--set-startup-elevated", type=str, choices=["none", "registry", "task"], help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.set_startup_elevated:
        ok, msg = apply_startup_mode_internal(args.set_startup_elevated)
        print(f"[Khởi động] Cài đặt '{args.set_startup_elevated}': ok={ok}, msg={msg}")
        sys.exit(0 if ok else 1)

    if args.login_now:
        print("[CLI] Đang đăng nhập portal...")
        res = PortalSolver().solve()
        print(f"[CLI] Kết quả: {res.get('message', res)}")
        sys.exit(0 if res.get("success") else 1)

    if not check_single_instance():
        print("[App] AutoWifi đang chạy. Đã hiện cửa sổ.")
        sys.exit(0)

    app = AutoWifiApp(start_in_tray=args.tray)
    app.run()

if __name__ == "__main__":
    main()
