import os
import time
import json
import socket
import shutil
import tempfile
import subprocess
import urllib.request
import threading
import websocket
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from core.config import config, save_debug_artifact, make_debug_session_id
from core.network_checker import get_wifi_info, check_internet_fast
from core.portals import find_portal_strategy, BasePortal

# NCSI probe constants
_NCSI_URL = "http://www.msftconnecttest.com/connecttest.txt"
_NCSI_EXPECTED = "Microsoft Connect Test"

# Browser automation timing constants
_MAX_BROWSER_DURATION = 20
_NO_REDIRECT_ABORT_SEC = 8
_FORM_SUBMIT_WAIT_STEPS = 6
_QUICK_SUBMIT_WAIT_STEPS = 1
_FORM_SUBMIT_STEP_DELAY = 0.5
_QUICK_SUBMIT_STEP_DELAY = 0.2


def find_system_browser() -> str:
    """Finds installed Microsoft Edge or Google Chrome executable."""
    bases = [os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")]
    for b in bases:
        for rel in [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]:
            p = os.path.join(b, rel)
            if p and os.path.isfile(p):
                return p
    for name in ["msedge", "chrome"]:
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p
    return None

def _kill_proc_tree(proc):
    """Terminates the browser and all child processes so none linger on the lock screen."""
    if not proc:
        return
    try:
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
    except Exception:
        pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass

def find_available_port() -> int:
    """Finds an unused TCP port for remote debugging."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]

class PortalSolver:
    """
    Orchestrates captive portal authentication:
      1. Inspects the portal gateway response.
      2. Selects the appropriate portal strategy (HCMUS, AWING, Generic).
      3. Attempts fast API/HTTP authorization.
      4. Falls back to headless browser automation via Chrome DevTools Protocol.
    """

    def __init__(self, log_callback=None):
        self.log = log_callback or (lambda msg, tag="info": print(f"[{tag.upper()}] {msg}"))
        self._lock = threading.Lock()

    def _get_max_browser_duration(self) -> int:
        try:
            return max(5, int(config.get("max_browser_duration", _MAX_BROWSER_DURATION)))
        except (TypeError, ValueError):
            return _MAX_BROWSER_DURATION

    def solve(self, portal_url: str = None) -> dict:
        if not self._lock.acquire(blocking=False):
            self.log("Một tiến trình đăng nhập khác đang chạy, vui lòng đợi...", "warning")
            return {"success": False, "message": "Đang có tiến trình đăng nhập khác"}
        try:
            return self._solve_internal(portal_url)
        finally:
            self._lock.release()

    def _solve_internal(self, portal_url: str = None) -> dict:
        if not portal_url:
            try:
                from core.network_checker import check_captive_portal
                cap = check_captive_portal()
                p_url = cap.get("portal_url", "")
                if p_url and "msftconnecttest" not in p_url:
                    portal_url = p_url
            except Exception:
                pass

        target_url = portal_url or config.get("portal_redirect_url", "http://www.msftconnecttest.com/redirect")
        self.log(f"Kết nối portal: {target_url}", "info")

        # Discover portal landing URL
        session = requests.Session()
        session.verify = False
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
        })
        landing_url, page_html = target_url, ""
        for attempt in range(2):
            try:
                resp = session.get(target_url, timeout=2.5, allow_redirects=True, verify=False)
                if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                    resp.encoding = "utf-8"
                landing_url, page_html = resp.url, resp.text
                if page_html and "msftconnecttest" not in landing_url.lower():
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(0.8)

        if config.get("debug_mode", False):
            wifi = get_wifi_info()
            ssid = wifi.get("ssid", "") if wifi.get("connected") else ""
            dbg_id = make_debug_session_id(ssid)
            session._debug_dir = dbg_id
            save_debug_artifact(dbg_id, "00_meta.txt", f"ssid={ssid or 'unknown'}\ntarget_url={target_url}\nlanding_url={landing_url}\n")
            if page_html:
                save_debug_artifact(dbg_id, "01_landing.html", page_html)
            self.log(f"Debug: đã xuất portal vào debug_logs/{dbg_id}/", "info")

        portal_strategy = find_portal_strategy(landing_url, page_html)
        self.log(f"Nhận diện: {portal_strategy.name}", "info")

        if self.verify_internet(1.0):
            return self._build_success_result(portal_strategy.name)

        target = landing_url or target_url
        mode = config.get("solver_mode", "both")

        if mode == "http_only":
            res = self._run_http(session, target, page_html, portal_strategy)
            return res or {"success": False, "message": "HTTP chưa kết nối được Internet."}

        if mode == "browser_only":
            res = self._run_browser(target, portal_strategy)
            if res and res.get("success"):
                return self._build_success_result(portal_strategy.name, via="Trình duyệt")
            return res

        if mode == "http_then_browser":
            res = self._run_http(session, target, page_html, portal_strategy)
            if res:
                return res
            res_b = self._run_browser(target, portal_strategy)
            if res_b and res_b.get("success"):
                return self._build_success_result(portal_strategy.name, via="Trình duyệt")
            return res_b

        return self._solve_concurrent(session, target, page_html, portal_strategy)

    def _run_http(self, session, landing_url: str, page_html: str, strategy: BasePortal,
                  stop_event: threading.Event = None):
        try:
            res = strategy.solve_http(session, landing_url, page_html)
            if stop_event and stop_event.is_set():
                return None
            if res and res.get("success"):
                self.log(res.get("message", "Đã gửi xác thực HTTP"), "info")
                for step in range(8):
                    if stop_event and stop_event.is_set():
                        return None
                    time.sleep(0.2 if step == 0 else 0.4)
                    if self.verify_internet(1.0):
                        return self._build_success_result(strategy.name, via="HTTP") if not stop_event else {"success": True}
            elif res and res.get("message") and not stop_event:
                self.log(res["message"], "warning")
        except Exception as e:
            if not stop_event:
                self.log(f"Lỗi HTTP: {e}", "warning")
        return None

    def _run_browser(self, landing_url: str, strategy: BasePortal, stop_event: threading.Event = None) -> dict:
        browser_exe = find_system_browser()
        if not browser_exe:
            return {"success": False, "message": "Không tìm thấy Edge hoặc Chrome trên hệ thống."}
        self.log(f"Khởi chạy trình duyệt: {os.path.basename(browser_exe)}", "info")
        return self._solve_with_browser(browser_exe, landing_url, strategy, stop_event=stop_event)

    def _solve_concurrent(self, session, landing_url: str, page_html: str, strategy: BasePortal) -> dict:
        done_event = threading.Event()
        win_lock = threading.Lock()
        result_holder = [None]

        def _claim_win(via: str = None) -> bool:
            with win_lock:
                if done_event.is_set():
                    return False
                result_holder[0] = self._build_success_result(strategy.name, via=via)
                done_event.set()
                return True

        def _http_worker():
            res = self._run_http(session, landing_url, page_html, strategy, stop_event=done_event)
            if res and res.get("success"):
                _claim_win("HTTP")

        def _browser_worker():
            res = self._run_browser(landing_url, strategy, stop_event=done_event)
            if res and res.get("success"):
                _claim_win("Trình duyệt")

        threading.Thread(target=_http_worker, daemon=True).start()
        threading.Thread(target=_browser_worker, daemon=True).start()

        done_event.wait(timeout=self._get_max_browser_duration() + 5)

        if result_holder[0]:
            return result_holder[0]

        if self.verify_internet(1.2):
            _claim_win()
            return result_holder[0]

        return {"success": False, "message": "Đã thử HTTP và trình duyệt nhưng chưa kết nối được Internet."}

    def _solve_with_browser(self, browser_exe: str, target_url: str, strategy: BasePortal,
                            stop_event: threading.Event = None) -> dict:
        port = find_available_port()
        temp_dir = os.path.join(tempfile.gettempdir(), f"autowifi_profile_{port}")
        os.makedirs(temp_dir, exist_ok=True)

        headless = config.get("headless", True)
        ignore_ssl = config.get("ignore_ssl_errors", True)
        speed_opt = config.get("browser_speed_optimization", True)

        default_dir = os.path.join(temp_dir, "Default")
        os.makedirs(default_dir, exist_ok=True)
        try:
            with open(os.path.join(default_dir, "Preferences"), "w", encoding="utf-8") as f:
                json.dump({
                    "edge_automatic_https": 0,
                    "https_only_mode_enabled": False,
                    "https_first_balanced_mode_enabled": False,
                    "profile": {"password_manager_enabled": False},
                    "safebrowsing": {"enabled": False}
                }, f)
        except Exception:
            pass

        args = [
            browser_exe,
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={temp_dir}",
            "--guest",
            "--auth-server-allowlist=_",
            "--auth-schemes=",
            "--disable-signin-promo",
            "--no-first-run",
            "--no-default-browser-check",
            "--test-type",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--lang=vi-VN",
            "--window-size=1024,768"
        ]
        if headless:
            args.append("--headless=new")

        disabled_features = ["msImplicitSignin", "msAccountConsistency"]
        if ignore_ssl:
            args.extend([
                "--ignore-certificate-errors",
                "--ignore-ssl-errors",
                "--ignore-certificate-errors-spki-list",
                "--allow-insecure-localhost",
                "--allow-running-insecure-content",
                "--disable-web-security",
                "--https-upgrades-enabled=false"
            ])
            # Disable Edge HTTPS-First so HTTP-only portals are not blocked in Guest mode
            disabled_features.extend([
                "AutomaticHttps", "msAutomaticHttps", "HttpsUpgrades",
                "HttpsFirstMode", "HttpsFirstModeV2", "HttpsFirstBalancedModeAutoEnable",
                "InsecureDownloadWarnings", "MixedContentAutoupgrade"
            ])

        if speed_opt:
            args.extend([
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--disable-background-timer-throttling",
                "--disable-breakpad",
                "--disable-component-update",
                "--disable-domain-reliability",
                "--disable-client-side-phishing-detection",
                "--mute-audio"
            ])
            disabled_features.extend([
                "Translate", "OptimizationHints", "MediaRouter",
                "DialMediaRouteProvider", "CalculateNativeWinOcclusion",
                "InterestFeedContentSuggestions"
            ])

        args.append(f"--disable-features={','.join(dict.fromkeys(disabled_features))}")
        args.append("about:blank")

        proc, ws = None, None
        try:
            startupinfo = subprocess.STARTUPINFO()
            if headless and hasattr(subprocess, "STARTF_USESHOWWINDOW"):
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=startupinfo,
                creationflags=subprocess.CREATE_NO_WINDOW if headless and hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            )

            # Wait for CDP endpoint (up to 3.0s)
            json_url = f"http://127.0.0.1:{port}/json/list"
            targets = None
            for _ in range(30):
                if stop_event and stop_event.is_set():
                    return {"success": False}
                time.sleep(0.1)
                try:
                    with urllib.request.urlopen(json_url, timeout=0.25) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                        if targets:
                            break
                except Exception:
                    pass

            if not targets:
                return {"success": False, "message": "Không thể kết nối Chrome DevTools Protocol."}

            page_target = next((t for t in targets if t.get("type") == "page"), targets[0])
            ws = websocket.create_connection(page_target.get("webSocketDebuggerUrl"), timeout=5)

            msg_counter = 0
            def _cdp_call(method: str, params: dict = None, timeout: float = 3.0) -> dict:
                nonlocal msg_counter
                msg_counter += 1
                req_id = msg_counter
                payload = {"id": req_id, "method": method}
                if params:
                    payload["params"] = params
                ws.send(json.dumps(payload))

                deadline = time.time() + timeout
                while time.time() < deadline:
                    if stop_event and stop_event.is_set():
                        return {}
                    try:
                        raw = ws.recv()
                        if raw:
                            msg = json.loads(raw)
                            if msg.get("id") == req_id:
                                return msg
                    except Exception:
                        pass
                return {}

            if ignore_ssl:
                try:
                    _cdp_call("Security.enable")
                    _cdp_call("Security.setIgnoreCertificateErrors", {"ignore": True})
                except Exception:
                    pass

            _cdp_call("Page.navigate", {"url": target_url})
            start_time = time.time()
            max_duration = self._get_max_browser_duration()
            js_script = strategy.get_browser_script()
            late_http_tried = False
            time.sleep(0.5)

            while time.time() - start_time < max_duration:
                if stop_event and stop_event.is_set():
                    return {"success": False}

                if self.verify_internet(timeout=0.8):
                    return {"success": True}

                # Dynamically switch to AWING if redirected and try HTTP fast-path on the new URL
                try:
                    cur_url_res = _cdp_call("Runtime.evaluate", {
                        "expression": "window.location.href + ' ' + (document.title || '')",
                        "returnByValue": True
                    }, timeout=1.0)
                    cur_raw = cur_url_res.get("result", {}).get("result", {}).get("value", "") or ""
                    cur_info = cur_raw.lower()
                    cur_href = cur_raw.split(" ", 1)[0]
                    if "awing" not in strategy.name.lower() and any(k in cur_info for k in ["awing", "186.186.", "wi-fi | awing", "network-auth.com"]):
                        from core.portals.awing import AwingPortal
                        strategy = AwingPortal()
                        js_script = strategy.get_browser_script()
                        self.log(f"Nhận diện: {strategy.name}", "info")
                        if not late_http_tried and cur_href.startswith("http"):
                            late_http_tried = True
                            def _late_http(u=cur_href, st=strategy):
                                try:
                                    s = requests.Session()
                                    s.verify = False
                                    res = st.solve_http(s, u, "")
                                    if res and res.get("success"):
                                        self.log(res.get("message", "Đã gửi xác thực HTTP"), "info")
                                except Exception:
                                    pass
                            threading.Thread(target=_late_http, daemon=True).start()
                    elif (time.time() - start_time >= _NO_REDIRECT_ABORT_SEC
                          and (not cur_href or cur_href.startswith("about:") or "msftconnecttest.com" in cur_info)):
                        self.log("Trình duyệt không chuyển hướng được portal, hủy để thử lại.", "warning")
                        break
                except Exception:
                    pass

                # Dedicated SSL / Insecure connection interstitial bypass
                if ignore_ssl:
                    try:
                        interstitial_res = _cdp_call("Runtime.evaluate", {
                            "expression": """
                            (function() {
                                let btn = document.getElementById("proceed-button")
                                    || document.getElementById("proceed-link")
                                    || document.getElementById("details-button")
                                    || document.getElementById("primary-button")
                                    || Array.from(document.querySelectorAll("button, a, div[role='button'], input[type='button']")).find(el => {
                                        let t = (el.innerText || el.textContent || el.value || "").trim().toLowerCase();
                                        return t.includes("tiếp tục đến trang web") || t.includes("tiếp tục truy cập") || t.includes("continue to site") || (t.includes("proceed") && !t.includes("login"));
                                    });
                                if (btn) {
                                    try { btn.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); } catch(e) {}
                                    try { btn.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })); } catch(e) {}
                                    try { btn.dispatchEvent(new MouseEvent('mouseup', { bubbles: true })); } catch(e) {}
                                    btn.click();
                                    return { clicked: true, text: (btn.innerText || btn.textContent || btn.value || "Bỏ qua cảnh báo").trim() };
                                }
                                return null;
                            })()
                            """,
                            "returnByValue": True
                        }, timeout=1.0)
                        bypass_val = interstitial_res.get("result", {}).get("result", {}).get("value")
                        if bypass_val and bypass_val.get("clicked"):
                            self.log(f"Bỏ qua cảnh báo bảo mật: {bypass_val.get('text')}", "info")
                            time.sleep(0.4)
                            continue
                    except Exception:
                        pass

                # Execute strategy DOM script
                try:
                    res = _cdp_call("Runtime.evaluate", {
                        "expression": js_script,
                        "returnByValue": True
                    }, timeout=2.0)
                    val = res.get("result", {}).get("result", {}).get("value", {})
                    status = val.get("status")
                    button_name = val.get("buttonClicked")

                    if status == "clicked":
                        is_form_submit = any(k in (button_name or "").lower() for k in [
                            "frmlogin", "submit", "mikrotik", "extreme", "meraki", "xác thực", "completead", "authenticat", "grant", "giải cứu", "uam", "biểu mẫu"
                        ])
                        if is_form_submit:
                            self.log(f"Đã gửi xác thực ({button_name}). Đang đợi kết nối...", "success")
                        else:
                            self.log(f"Đã nhấn nút: {button_name}. Đang đợi kết nối...", "success")
                        max_wait_steps = _FORM_SUBMIT_WAIT_STEPS if is_form_submit else _QUICK_SUBMIT_WAIT_STEPS
                        step_delay = _FORM_SUBMIT_STEP_DELAY if is_form_submit else _QUICK_SUBMIT_STEP_DELAY

                        for _ in range(max_wait_steps):
                            if stop_event and stop_event.is_set():
                                return {"success": False}
                            time.sleep(step_delay)
                            if self.verify_internet(timeout=0.8):
                                return {"success": True}
                    elif status == "advanced_state":
                        # State machine advanced (e.g. AWING completeAd) – loop back fast
                        time.sleep(0.15)
                        continue
                    elif status == "waiting_ad_timer":
                        time.sleep(0.4)
                except Exception as eval_err:
                    self.log(f"Lỗi tương tác DOM: {eval_err}", "warning")

                time.sleep(0.25)

            if self.verify_internet(timeout=1.0):
                return {"success": True}

            return {"success": False, "message": "Đã bấm nút kết nối nhưng chưa nhận được tín hiệu Internet."}

        except Exception as e:
            self.log(f"Lỗi trình duyệt: {e}", "error")
            return {"success": False, "message": str(e)}
        finally:
            if ws:
                try: ws.close()
                except Exception: pass
            _kill_proc_tree(proc)
            if os.path.exists(temp_dir):
                threading.Thread(target=shutil.rmtree, args=(temp_dir,), kwargs={"ignore_errors": True}, daemon=True).start()

    def verify_internet(self, timeout: float = 1.2) -> bool:
        """Multi-probe internet check avoiding false negatives on NCSI blips."""
        return check_internet_fast(timeout=max(timeout, 0.8))

    def _build_success_result(self, portal_name: str, via: str = None) -> dict:
        wifi = get_wifi_info()
        ssid = wifi.get("ssid", "Wi-Fi")
        config.increment_logins(ssid)
        suffix = f" ({via})" if via else ""
        msg = f"Kết nối Internet thành công: {ssid} - {portal_name}{suffix}!"
        self.log(msg, "success")
        return {"success": True, "message": msg, "ssid": ssid, "via": via}
